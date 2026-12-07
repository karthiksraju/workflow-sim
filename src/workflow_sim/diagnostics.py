"""Failure diagnostics: trimmed tracebacks and the run phase (Stage 1).

Tracebacks put application frames first: frames inside workflow_sim, Celery,
kombu, billiard, asyncio, concurrent.futures and threading are dropped unless
nothing else is left. The phase file lets the parent say what was running when
it had to kill the worker at the wall timeout.
"""
from __future__ import annotations

import os
import time
import traceback
from typing import Optional

_real_monotonic = time.monotonic

_NOISE = ('/workflow_sim/', '/celery/', '/kombu/', '/billiard/', '/asyncio/',
          '/concurrent/futures/', '/threading.py', '/contextvars', '/time_machine',
          '<frozen importlib', '/importlib/__init__.py')
_phase_path: Optional[str] = None
_hooks: list = []


def on_phase(fn) -> None:
    """Run ``fn()`` at every phase change (cheap samplers only)."""
    _hooks.append(fn)


_roots: list = []


def set_roots(paths) -> None:
    """Project and --path roots: frames under them are shown first."""
    _roots[:] = [os.path.realpath(p) for p in paths if p]


def _pick(frames, limit):
    useful = [f for f in frames if not any(n in f.filename for n in _NOISE)]
    pool = useful or frames
    mine = [f for f in pool if any(os.path.realpath(f.filename).startswith(r) for r in _roots)]
    if not mine:
        return pool[-limit:]
    # The adapter/app frames, plus the innermost frames where the error happened.
    keep = set(map(id, mine[-(limit - 4):])) | set(map(id, pool[-4:]))
    return [f for f in pool if id(f) in keep]


def trim(exc: BaseException, limit: int = 12) -> str:
    frames = traceback.extract_tb(exc.__traceback__)
    shown = _pick(frames, limit)
    lines = [f'{_short(f.filename)}:{f.lineno} in {f.name}: {(f.line or "").strip()}' for f in shown]
    lines.append(f'{type(exc).__name__}: {exc}')
    return '\n'.join(lines)


def trim_text(tb: Optional[str], limit: int = 12) -> Optional[str]:
    """Trim a formatted traceback string (Celery ExceptionInfo.traceback)."""
    if not tb:
        return None
    rows = tb.rstrip().splitlines()
    tail = rows[-1:]
    frames, i = [], 0
    while i < len(rows) - 1:
        if rows[i].lstrip().startswith('File "'):
            code = rows[i + 1].strip() if i + 1 < len(rows) - 1 and not rows[i + 1].lstrip().startswith('File "') else ''
            frames.append((rows[i].strip(), code))
        i += 1
    useful = [f for f in frames if not any(n in f[0] for n in _NOISE)]
    shown = (useful or frames)[-limit:]
    return '\n'.join([f'{_short(a)}: {b}' for a, b in shown] + tail)


def _short(path: str) -> str:
    for marker in ('site-packages/', 'dist-packages/'):
        if marker in path:
            return path.split(marker, 1)[1]
    return path


_phase_fd: Optional[int] = None
_last_hook = 0.0


def set_phase_file(path: str) -> None:
    global _phase_path, _phase_fd
    _phase_path = path
    try:
        _phase_fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    except OSError:
        _phase_fd = None


def phase(text: str) -> None:
    """Record the current phase (best effort, never raises). One in-place write;
    samplers run at most every 50 ms of real time."""
    global _last_hook
    if _hooks:
        now = _real_monotonic()
        if now - _last_hook >= 0.05:
            _last_hook = now
            for fn in _hooks:
                try:
                    fn()
                except Exception:  # noqa: BLE001 - a sampler must never break a run
                    pass
    if _phase_fd is None:
        return
    try:
        data = text[:500].encode('utf-8', 'replace')
        os.pwrite(_phase_fd, data.ljust(512), 0)
    except OSError:
        pass
