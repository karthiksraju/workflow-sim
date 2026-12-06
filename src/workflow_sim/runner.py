"""Public process supervisor; importing this module does not patch the caller."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import platform
import selectors
import signal
import subprocess
import sys
import tempfile
import time
import uuid

from .provenance import provenance
from .contracts import (SCHEMA_VERSION, MAX_OUTPUT_BYTES, MAX_RESULT_BYTES,
                        digest, encode, validate_request, validate_result, configuration, normalize_start_at)


def _read(path: Path) -> str:
    try:
        return path.read_text(errors='replace').strip()
    except OSError:
        return ''


def _app_stack(dump: str, limit: int = 15) -> str:
    """Pick the busiest application frames out of a faulthandler dump."""
    if not dump:
        return ''
    noise = ('/workflow_sim/', '/threading.py', '/selectors.py', '/asyncio/', '/concurrent/',
             '/queue.py', '/celery/', '/kombu/', '<frozen ', '/runpy.py')
    blocks, cur = [], []
    for line in dump.splitlines():
        if line.startswith(('Thread ', 'Current thread ')):
            if cur:
                blocks.append(cur)
            cur = [line]
        elif line.strip().startswith('File "'):
            cur.append(line.strip())
    if cur:
        blocks.append(cur)
    best = max(blocks, key=lambda b: sum(1 for x in b[1:] if not any(n in x for n in noise)), default=[])
    frames = [x for x in best[1:] if not any(n in x for n in noise)]
    # faulthandler prints innermost first; show outermost → innermost.
    return '\n'.join(reversed(frames[:limit]))


def run(adapter: str, *, inputs: dict | None = None, duration: float = 60,
        seed: int = 0, max_steps: int = 100_000, wall_timeout: float = 30,
        project_dir: str | Path | None = None, start_at: str | None = None,
        path: list | None = None, dists: list | None = None,
        schedule: str | None = None) -> dict:
    """Run one trusted adapter in a fresh process and return a JSON result.

    Invalid caller configuration raises ValueError. Execution failures return an
    explicit non-PASS outcome. See docs/contracts.md for coverage and limits.
    start_at is a timezone-aware ISO timestamp; None preserves the 2099 UTC default.
    """
    if platform.python_implementation() != 'CPython' or sys.version_info[:2] not in ((3, 12), (3, 13)) or sys.platform not in ('linux', 'darwin'):
        raise RuntimeError('alpha supports CPython 3.12 on Linux and macOS')
    request = {'schema_version': SCHEMA_VERSION, 'adapter': adapter, 'inputs': {} if inputs is None else inputs,
               'duration': duration, 'seed': seed, 'max_steps': max_steps}
    if start_at is not None:
        request['start_at'] = normalize_start_at(start_at)
    if schedule is not None and schedule != 'fifo':
        request['schedule'] = schedule
    elif schedule == 'fifo':
        pass
    validate_request(request)
    if type(wall_timeout) not in (int, float) or not math.isfinite(wall_timeout) or not 0 < wall_timeout <= 3600:
        raise ValueError('wall_timeout must be finite seconds in (0, 3600]')
    project = Path(project_dir or Path.cwd()).resolve(strict=True)
    if not project.is_dir():
        raise ValueError('project_dir must be a directory')
    attempt = str(uuid.uuid4())
    base = {'schema_version': SCHEMA_VERSION, 'attempt': attempt, 'request_sha256': digest(request),
            'outcome': 'HARNESS_ERROR', 'evidence': None, 'evidence_sha256': None,
            'provenance': {**provenance(), 'configuration': configuration(request)}, 'error': None}
    with tempfile.TemporaryDirectory(prefix='workflow-sim-') as directory:
        root = Path(directory)
        (root / 'request.json').write_bytes(encode(request))
        (root / 'scratch').mkdir()
        command = [sys.executable, '-s', '-P', '-m', 'workflow_sim._worker', str(root / 'request.json'),
                   str(root / 'result.json'), attempt, str(project), str(root / 'scratch')]
        # Ignore caller Python overrides while fixing hash iteration order and timezone.
        env = {k: v for k, v in os.environ.items() if not k.startswith('PYTHON')}
        env['PYTHONHASHSEED'] = str(seed % 2**32)
        env['TZ'] = 'UTC'
        env['WORKFLOW_SIM_STACK_DUMP_AFTER'] = str(max(0.5, wall_timeout * 0.9))
        if os.environ.get('PYTHONPATH'):
            env['WORKFLOW_SIM_CALLER_PYTHONPATH'] = os.environ['PYTHONPATH']
        if path:
            env['WORKFLOW_SIM_PATH'] = os.pathsep.join(str(Path(x).resolve()) for x in path)
        if dists:
            env['WORKFLOW_SIM_DISTS'] = json.dumps(dists)
        proc = subprocess.Popen(command, cwd=root, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)
        output = bytearray()
        tail = bytearray()
        dropped = 0
        failure = None
        deadline = time.monotonic() + wall_timeout
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        failure = ('INCOMPLETE', 'wall time budget exhausted')
                        break
                    for key, _ in selector.select(min(remaining, 0.05)):
                        chunk = os.read(key.fileobj.fileno(), 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                        # Bounded memory without losing the run: keep the first
                        # half of the budget and a rolling tail, count the rest.
                        room = MAX_OUTPUT_BYTES // 2 - len(output)
                        if room > 0:
                            output.extend(chunk[:room])
                            chunk = chunk[room:]
                        if chunk:
                            tail.extend(chunk)
                            if len(tail) > MAX_OUTPUT_BYTES // 2:
                                dropped += len(tail) - MAX_OUTPUT_BYTES // 2
                                del tail[:len(tail) - MAX_OUTPUT_BYTES // 2]
                    if proc.poll() is not None and not selector.get_map():
                        break
        finally:
            # Reap owned descendants even on success or caller interruption.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            proc.stdout.close()
        if failure:
            detail = failure[1]
            if failure[1].startswith('wall time'):
                detail += f' (--wall-timeout {wall_timeout:g}s)'
                phase = _read(root / 'phase').rstrip()
                if phase:
                    detail += f'; phase: {phase}'
                stacks = _app_stack(_read(root / 'stacks.txt'))
                if stacks:
                    detail += '\nStack sample (application frames, innermost last):\n' + stacks
            base.update(outcome=failure[0], error=detail)
            base['provenance']['runner'] = {'wall_timeout': wall_timeout, 'output_dropped_bytes': dropped}
            return base
        if proc.returncode != 0:
            base['error'] = f'worker exited with code {proc.returncode}: ' + (bytes(output) + bytes(tail)).decode('utf-8', errors='replace')[-4000:]
            return base
        try:
            path = root / 'result.json'
            if path.stat().st_size > MAX_RESULT_BYTES:
                raise ValueError('result exceeds 8 MB')
            result = json.loads(path.read_bytes())
            validate_result(result, request, attempt)
            if result['provenance']['library_sha256'] != base['provenance']['library_sha256']:
                raise ValueError('worker loaded a different library source')
            # Runner-side settings: not part of the request hash, recorded for readers.
            result['provenance']['runner'] = {'wall_timeout': wall_timeout, 'output_dropped_bytes': dropped}
            return result
        except (OSError, ValueError, TypeError, KeyError) as exc:
            base['error'] = f'invalid worker result: {type(exc).__name__}: {exc}'
            return base
