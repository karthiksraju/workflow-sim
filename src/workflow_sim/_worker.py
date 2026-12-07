"""Private process entrypoint. The parent owns wall time and process cleanup."""
from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import socket
import subprocess
import sys
import time
from dataclasses import asdict
from datetime import datetime, timedelta

from .provenance import provenance
from . import diagnostics as _diag
from .contracts import SCHEMA_VERSION, MAX_RESULT_BYTES, DEFAULT_START_AT, digest, encode, validate_request, verdict, configuration, normalize_start_at



def adapter_closure(project):
    """Hash the adapter's first-party import closure as observed when evidence
    freezes: every imported Python source module resolved under project_dir,
    including callback-time imports made during execution. Excludes the
    workflow_sim runtime itself (covered by library_sha256), the interpreter's
    standard library by source location (stdlib/platstdlib roots, so a
    uv-managed interpreter under project_dir cannot pollute the closure, while
    first-party files that shadow stdlib names stay attributed), anything
    under site/dist-packages (third-party, including a project-local .venv),
    editable-install shims and extension or bytecode-only modules (no source
    to hash). Additive worker-claimed evidence like source_sha256, which the
    parent does not recompute: it detects changes, it does not attest them.
    Dynamic imports with no __file__ and sources outside project_dir stay
    invisible."""
    import sysconfig
    # --path roots count too: a before/after comparison must hash the app tree
    # under test, not only the adapter. Their files are keyed path[i]/<rel>.
    roots = [(None, Path(project).resolve())] + [
        (f'path[{i}]', Path(x).resolve()) for i, x in
        enumerate(x for x in os.environ.get('WORKFLOW_SIM_PATH', '').split(os.pathsep) if x)]
    ignored_dirs = {'site-packages', 'dist-packages', '.venv'}
    stdlib_roots = {Path(sysconfig.get_path(kind)).resolve()
                    for kind in ('stdlib', 'platstdlib')
                    if sysconfig.get_path(kind)}
    files = {}
    for name, mod in sorted(sys.modules.items()):
        path = getattr(mod, '__file__', None)
        if not path or not path.endswith('.py'):
            continue
        top = name.split('.')[0]
        if top in ('workflow_sim', '__main__', '__mp_main__') or top.startswith('__editable__'):
            continue
        resolved = Path(path).resolve()
        if any(resolved == stdlib_root or stdlib_root in resolved.parents
               for stdlib_root in stdlib_roots):
            continue
        for label, root in roots:
            try:
                rel = resolved.relative_to(root)
            except ValueError:
                continue
            if ignored_dirs & set(rel.parts):
                break
            key = rel.as_posix() if label is None else f'{label}/{rel.as_posix()}'
            files[key] = hashlib.sha256(resolved.read_bytes()).hexdigest()
            break
    return {'closure_sha256': digest(files), 'closure_files': files}


# Known import-time phone-homes and their offline switches (PROTOTYPE). Applied
# with setdefault before the adapter imports anything; listed in the evidence.
OFFLINE_ENV = {
    'LITELLM_LOCAL_MODEL_COST_MAP': 'True',     # litellm fetches a cost map at import
    'AWS_EC2_METADATA_DISABLED': 'true',        # botocore IMDS credential/region lookup
    'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1',
    'DO_NOT_TRACK': '1', 'POSTHOG_DISABLED': '1', 'SENTRY_DSN': '',
    'OTEL_SDK_DISABLED': 'true',
}
blocked_sites = []


def _caller_site():
    """First frame outside workflow_sim and the socket/subprocess stdlib, plus the
    first third-party/app frame chain, so the user can see who phoned home."""
    import traceback
    frames = [f for f in traceback.extract_stack()[:-3]
              if '/workflow_sim/' not in f.filename and '/socket.py' not in f.filename
              and '/subprocess.py' not in f.filename]
    if not frames:
        return 'unknown caller'
    innermost = frames[-1]
    owners = []
    for f in frames:
        parts = Path(f.filename).parts
        if 'site-packages' in parts:
            owners.append(parts[parts.index('site-packages') + 1])
    origin = f'{innermost.filename.rsplit("site-packages/", 1)[-1]}:{innermost.lineno}'
    return origin + (f' (package {owners[-1]})' if owners else '')


def _honesty(lua, audit, engine):
    """Things that make a PASS untrustworthy, reported as UNSUPPORTED reasons."""
    out = [f'blocked {b}' for b in blocked_sites[:5]]
    finding = lua.finding()
    if finding:
        out.append(finding)
    undeclared, used = audit.findings()
    for desc in undeclared:
        out.append(f'live socket outside the Python socket guard: {desc} (a C client such as libpq?).'
                   ' Model it, or declare it with ctx.declare_boundary(name, host=..., port=...)')
    for desc in used:
        engine.ledger.add('boundary', 'declared_boundary_used', data={'socket': desc})
    return out


def _install_dist_shims(scratch):
    """Package metadata for source trees put on sys.path with --path/--project-dir
    (no dist-info, so importlib.metadata.version() and entry points fail).
    WORKFLOW_SIM_DISTS: JSON list of {"name", "version", "entry_points"?}; plus any
    pyproject.toml / setup.cfg found at the root of a --path entry."""
    import json as _json
    from .dists import discover, write_shims
    specs = _json.loads(os.environ.get('WORKFLOW_SIM_DISTS') or '[]')
    for extra in [x for x in os.environ.get('WORKFLOW_SIM_PATH', '').split(os.pathsep) if x]:
        specs += discover(extra)
    if specs:
        target = os.path.join(scratch, '_wsim_dists')
        if write_shims(target, specs):
            sys.path.append(target)


def guard(violations):
    from . import boundary

    def deny(kind, original=None):
        def blocked(*args, **kwargs):
            if original is not None and any(boundary.allows(a) for a in args[:2]):
                # A boundary the adapter declared with ctx.declare_boundary.
                return original(*args, **kwargs)
            violations.append(kind)
            target = next((f' {str(a)[:80]!r}' for a in args if isinstance(a, (str, tuple))), '')
            site = _caller_site()
            blocked_sites.append(f'{kind}{target} from {site}')
            hint = ''
            if 'litellm' in site:
                hint = ' Set LITELLM_LOCAL_MODEL_COST_MAP=True.'
            elif 'botocore' in site or 'boto3' in site:
                hint = ' Set AWS_EC2_METADATA_DISABLED=true and fake AWS credentials.'
            raise RuntimeError(f'workflow-sim blocks {kind}{target} from {site};'
                               f' replace the external boundary in your adapter.{hint}')
        return blocked
    # Best-effort guards for trusted adapters, deliberately not called a sandbox.
    for name in ('connect', 'connect_ex', 'sendto', 'sendmsg'):
        if hasattr(socket.socket, name):
            setattr(socket.socket, name, deny('network', getattr(socket.socket, name)))
    socket.create_connection = deny('network', socket.create_connection)
    socket.getaddrinfo = deny('DNS', socket.getaddrinfo)
    subprocess.Popen = deny('subprocess')
    os.system = deny('subprocess')
    for name in ('fork', 'forkpty', 'posix_spawn', 'posix_spawnp', 'popen',
                 'execl', 'execle', 'execlp', 'execlpe', 'execv', 'execve', 'execvp', 'execvpe'):
        if hasattr(os, name):
            setattr(os, name, deny('subprocess'))


def execute(request, attempt, project, scratch):
    validate_request(request)
    result = {'schema_version': SCHEMA_VERSION, 'attempt': attempt,
              'request_sha256': digest(request), 'outcome': 'HARNESS_ERROR',
              'evidence': None, 'evidence_sha256': None, 'error': None,
              'provenance': {**provenance(), 'configuration': configuration(request)}}
    violations = []
    for k, v in OFFLINE_ENV.items():
        os.environ.setdefault(k, v)
    from . import boundary
    boundary.patch_find_library()
    boundary.pin_uuid_node(request['seed'])
    lua = boundary.LuaWatch()
    audit = boundary.SocketAudit()
    _install_dist_shims(scratch)
    guard(violations)
    audit.start()
    _diag.on_phase(audit.sample)
    try:
        from .clock import adapter_phase
        from .engine import Engine
        from .context import Context
        from .ledger import canonical
        start = datetime.fromisoformat(normalize_start_at(request.get('start_at', DEFAULT_START_AT)))
        engine = Engine(start=start, seed=request['seed'], max_steps=request['max_steps'],
                        strict_lifecycle=True, schedule=request.get('schedule', 'fifo'))
        with engine:
            module_name, function_name = request['adapter'].split(':')
            token = adapter_phase.set(True)
            try:
                _diag.phase(f'importing adapter module {module_name}')
                module = importlib.import_module(module_name)
                source = Path(module.__file__)
                result['provenance']['adapter'] = {'module': module_name, 'source_sha256': hashlib.sha256(source.read_bytes()).hexdigest()}
                context = Context(engine, request['inputs'], Path(project), Path(scratch))
                _diag.phase(f'calling {request["adapter"]}(ctx)')
                returned = getattr(module, function_name)(context)
                if returned is not None:
                    raise TypeError('adapter must configure the context and return None')
            finally:
                adapter_phase.reset(token)
            report = engine.run_until(start + timedelta(seconds=request['duration']))
            token = adapter_phase.set(True)
            try:
                _diag.phase('evaluating checks')
                checks = context._evaluate()
            finally:
                adapter_phase.reset(token)
            _diag.phase('running cleanups')
            for problem in context._run_cleanups():
                engine.ledger.add('harness', 'cleanup_failed', level='warning', data={'error': problem})
            context = None  # cleanups done
            # Assertions are adapter code too: incorporate failures or work they
            # create before freezing the evidence (without running it implicitly).
            report = engine._report(report.stop_reason, report.started_at,
                                    engine._steps - report.steps)
        # Snapshot the closure at freeze time so factory and callback-time
        # imports are all attributed.
        result['provenance']['adapter'].update(adapter_closure(project))
        # Include violations from setup, execution, assertions, and teardown.
        evidence = {'report': canonical(asdict(report)), 'checks': checks,
                    'ledger': engine.ledger.records(), 'violations': violations,
                    # Blocked calls the app swallowed still name their caller (PROTOTYPE).
                    'unsupported': engine.unsupported + _honesty(lua, audit, engine)}
        result.update(evidence=evidence, evidence_sha256=digest(evidence), outcome=verdict(evidence))


    except BaseException as exc:
        # Setup or the run raised: still release what the adapter acquired
        # (for example a cloned database), outside the evidence.
        pending = locals().get('context')
        if pending is not None:
            pending._run_cleanups()
        from .diagnostics import trim
        error = f'{type(exc).__name__}: {exc}'
        tb = trim(exc)
        if tb.count('\n'):
            error += '\nTraceback (application frames first, trimmed):\n' + tb
        if isinstance(exc, ModuleNotFoundError):
            error += ('. The worker drops PYTHON* variables and puts only --project-dir'
                      f' ({project}) and --path entries on sys.path.')
            if os.environ.get('WORKFLOW_SIM_CALLER_PYTHONPATH'):
                error += f" Your PYTHONPATH was {os.environ['WORKFLOW_SIM_CALLER_PYTHONPATH']!r}: pass it with --path."
        if blocked_sites and blocked_sites[0] not in error:
            error += f'; blocked calls: {blocked_sites[:3]}'
        result.update(outcome='UNSUPPORTED' if violations or type(exc).__name__ in ('UnsupportedFeature', 'UnsupportedCeleryFeature', 'ClockRangeError') else 'HARNESS_ERROR',
                      error=error)
    return result


def main():
    if hasattr(time, 'tzset'):
        time.tzset()
    request_path, output_path, attempt, project, scratch = sys.argv[1:]
    root = os.path.dirname(output_path)
    _diag.set_phase_file(os.path.join(root, 'phase'))
    _diag.set_roots([project] + [x for x in os.environ.get('WORKFLOW_SIM_PATH', '').split(os.pathsep) if x])
    _diag.phase('starting worker')
    dump_after = os.environ.get('WORKFLOW_SIM_STACK_DUMP_AFTER')
    if dump_after:
        import faulthandler
        # All-thread stack sample shortly before the parent's wall timeout.
        faulthandler.dump_traceback_later(float(dump_after), exit=False,
                                          file=open(os.path.join(root, 'stacks.txt'), 'w'))
    request = json.loads(Path(request_path).read_bytes())
    sys.path.insert(0, project)
    for extra in reversed([x for x in os.environ.get('WORKFLOW_SIM_PATH', '').split(os.pathsep) if x]):
        sys.path.insert(1, extra)
    os.chdir(scratch)
    result = execute(request, attempt, project, scratch)
    data = encode(result)
    if len(data) > MAX_RESULT_BYTES:
        raise RuntimeError('result exceeds 8 MB')
    temporary = Path(output_path + '.tmp')
    temporary.write_bytes(data)
    temporary.replace(output_path)
    sys.stdout.flush()
    sys.stderr.flush()
    # Abandoned, fenced threads intentionally survive until process exit.
    os._exit(0)


if __name__ == '__main__':
    main()
