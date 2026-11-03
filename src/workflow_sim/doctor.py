"""``workflow-sim doctor ADAPTER``: preflight before the first real run (Stage 1).

Static checks (interpreter, Celery support, fakeredis/lupa, PYTHONPATH), then a
smoke run of the adapter at t=0 in the normal guarded worker. Prints what will
go wrong and the fix, using the causes measured across past harness errors.
"""
from __future__ import annotations

import importlib.util
import json
import os
import platform
import re
import sys

from . import run


def _advice(result: dict) -> list[str]:
    out = []
    err = result.get('error') or ''
    ev = result.get('evidence') or {}
    m = re.search(r"No module named '([^']+)'", err)
    removed = {'distutils': '3.12', 'imp': '3.12', 'asynchat': '3.12', 'asyncore': '3.12', 'smtpd': '3.12',
               'cgi': '3.13', 'cgitb': '3.13', 'crypt': '3.13', 'telnetlib': '3.13', 'pipes': '3.13',
               'nntplib': '3.13', 'imghdr': '3.13', 'sndhdr': '3.13', 'uu': '3.13', 'xdrlib': '3.13',
               'aifc': '3.13', 'audioop': '3.13', 'chunk': '3.13', 'mailcap': '3.13', 'msilib': '3.13',
               'nis': '3.13', 'ossaudiodev': '3.13', 'spwd': '3.13', 'sunau': '3.13'}
    if m and m.group(1).split('.')[0] in removed:
        mod = m.group(1).split('.')[0]
        out.append(f"'{mod}' was removed from the standard library in Python {removed[mod]}: the app (or a pinned "
                   f"dependency) predates it. Upgrade that dependency, install a backport (for example "
                   f"setuptools for distutils), or use Python 3.12 if only 3.13 removed it")
        m = None
    if m:
        mod = m.group(1)
        if importlib.util.find_spec(mod.split('.')[0]) is not None:
            out.append(f"'{mod}' imports here but not in the worker: pass its root with --path")
        else:
            out.append(f"'{mod}' is not installed in this venv: install the app's dependencies here, or pass the source root with --path")
    if 'PackageNotFoundError' in err:
        out.append('the app reads its own package metadata: add --dist NAME=VERSION or point --path at a tree with pyproject.toml/setup.cfg')
    if 'non-JSON value' in err:
        out.append('a check or record returns a non-JSON value: convert it at the path shown (list(), sorted(), .isoformat())')
    for u in ev.get('unsupported', []):
        if u.startswith('blocked'):
            out.append(f'{u}: fake this call at its boundary, or set the offline switch for the package that made it')
        elif 'Lua engine' in u:
            out.append('install lupa next to fakeredis')
        elif 'live socket' in u:
            out.append(u)
        else:
            out.append(f'unsupported: {u}')
    if result['outcome'] == 'INCOMPLETE' and 'wall time' in err:
        out.append('the smoke run hit the wall timeout: raise --wall-timeout for slow app imports')
    return out


def main(argv) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog='workflow-sim doctor')
    ap.add_argument('adapter')
    ap.add_argument('--project-dir')
    ap.add_argument('--path', action='append', default=[])
    ap.add_argument('--dist', action='append', default=[])
    ap.add_argument('--inputs')
    ap.add_argument('--wall-timeout', type=float, default=120)
    a = ap.parse_args(argv)
    ok = True
    print(f'python {platform.python_version()} ({sys.executable})')
    if sys.version_info[:2] not in ((3, 12), (3, 13)):
        ok = False
        print('  PROBLEM: workflow-sim needs CPython 3.12 or 3.13. Make a separate venv:\n'
              '    uv venv --python 3.12 .wsim-venv && uv pip install --python .wsim-venv/bin/python -r <app requirements> workflow-sim[celery]')
    from .celery_driver import CELERY_PROBLEM
    print('celery: ' + ('supported' if CELERY_PROBLEM is None else CELERY_PROBLEM))
    if importlib.util.find_spec('fakeredis') and not importlib.util.find_spec('lupa'):
        print('  WARNING: fakeredis without lupa: Lua scripts (locks, EVAL) cannot run. pip install lupa')
    if os.environ.get('PYTHONPATH') and not a.path:
        print(f"  WARNING: PYTHONPATH={os.environ['PYTHONPATH']!r} is dropped by the worker: use --path")
    inputs = {}
    if a.inputs:
        inputs = json.loads(a.inputs) if a.inputs.lstrip().startswith('{') else json.load(open(a.inputs))
    print(f'smoke run: {a.adapter} at t=0 ...')
    result = run(a.adapter, inputs=inputs, duration=0, wall_timeout=a.wall_timeout,
                 project_dir=a.project_dir, path=a.path,
                 dists=[dict(zip(('name', 'version'), d.split('=', 1))) for d in a.dist])
    ev = result.get('evidence') or {}
    checks = len(ev.get('checks', []))
    note = ' (expected for a t=0 smoke run: later work is still pending)' if result['outcome'] == 'INCOMPLETE' and checks else ''
    print(f"  outcome {result['outcome']}; {checks} check(s) registered{note}")
    if result.get('error'):
        print('  error: ' + result['error'].replace('\n', '\n         '))
    advice = _advice(result)
    if result['outcome'] in ('HARNESS_ERROR', 'UNSUPPORTED') or advice:
        ok = ok and result['outcome'] not in ('HARNESS_ERROR', 'UNSUPPORTED')
    if checks == 0 and result['outcome'] not in ('HARNESS_ERROR', 'UNSUPPORTED'):
        advice.append('no ctx.expect/ctx.invariant registered: a run without checks is INCOMPLETE')
    for line in advice:
        print('  FIX: ' + line)
    print('ready' if ok and not advice else 'not ready')
    return 0 if ok and not advice else 1
