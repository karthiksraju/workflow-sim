"""Small local CLI; never sends results to a service."""
import argparse
import json
from pathlib import Path
from . import __version__, run
from .contracts import encode


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _output_on_parse_error(argv):
    # Let argparse resolve the explicit option, including --output= and the --
    # terminator. Disable abbreviations; never guess a target from token substrings.
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    parser.add_argument('--output', type=Path)
    try:
        return parser.parse_known_args(argv)[0].output
    except argparse.ArgumentError:
        return None  # Missing/ambiguous output value: no safe target to invalidate.


def summarize(result) -> str:
    lines = [f"outcome: {result['outcome']}"]
    if result.get('error'):
        lines.append('error: ' + result['error'])
    ev = result.get('evidence') or {}
    for c in ev.get('checks', []):
        if encode(c['actual']) != encode(c['expected']):
            lines.append(f"FAILED {c['name']}\n  expected: {json.dumps(c['expected'])[:400]}\n  actual:   {json.dumps(c['actual'])[:400]}")
    report = ev.get('report') or {}
    for key in ('task_failures', 'callback_failures', 'in_flight', 'pending_tasks', 'pending_items'):
        for item in (report.get(key) or [])[:3]:
            lines.append(f'{key}: ' + json.dumps(item)[:600])
    for u in ev.get('unsupported', [])[:5]:
        lines.append('unsupported: ' + u)
    if ev:
        lines.append(f"checks: {len(ev.get('checks', []))}, ledger entries: {len(ev.get('ledger', []))}")
    return '\n'.join(lines)


def main(argv=None):
    import sys
    args_list = sys.argv[1:] if argv is None else list(argv)
    if args_list[:1] == ['doctor']:
        from .doctor import main as doctor_main
        return doctor_main(args_list[1:])
    parser = _Parser(allow_abbrev=False, description='Run a trusted workflow adapter in an isolated process')
    parser.add_argument('--version', action='version', version=__version__)
    parser.add_argument('adapter', help='module:function')
    parser.add_argument('--inputs', help='JSON object file, or inline JSON starting with {')
    parser.add_argument('--path', action='append', default=[], help='extra sys.path entry for the worker (repeatable)')
    parser.add_argument('--dist', action='append', default=[], metavar='NAME=VERSION',
                        help='package metadata for an uninstalled tree (importlib.metadata.version)')
    parser.add_argument('--summary', action='store_true',
                        help='print a short summary instead of the full result JSON (use with --output)')
    parser.add_argument('--duration', type=float, default=60)
    parser.add_argument('--start-at', help='Timezone-aware ISO clock origin (default: 2099-01-01T00:00:00Z)')
    parser.add_argument('--seed', type=int, default=0)
    parser.add_argument('--max-steps', type=int, default=100000)
    parser.add_argument('--wall-timeout', type=float, default=30)
    parser.add_argument('--project-dir', type=Path)
    parser.add_argument('--output', type=Path)
    args = None
    try:
        args = parser.parse_args(argv)
        if args.output:
            args.output.unlink(missing_ok=True)
        result = run(args.adapter, inputs=(json.loads(args.inputs) if args.inputs and args.inputs.lstrip().startswith('{')
                             else json.loads(Path(args.inputs).read_text()) if args.inputs else {}),
                     duration=args.duration, seed=args.seed, max_steps=args.max_steps,
                     wall_timeout=args.wall_timeout, project_dir=args.project_dir, start_at=args.start_at, path=args.path,
                     dists=[dict(zip(('name', 'version'), d.split('=', 1))) for d in args.dist])
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            temporary = args.output.with_name(args.output.name + '.tmp')
            temporary.write_bytes(encode(result) + b'\n')
            temporary.replace(args.output)
        print(summarize(result) if args.summary else json.dumps(result, indent=2))
        return {'PASS': 0, 'ASSERTION_FAILED': 1, 'INCOMPLETE': 2, 'UNSUPPORTED': 3}.get(result['outcome'], 4)
    except (ValueError, OSError, RuntimeError) as exc:
        if args is None:
            output = _output_on_parse_error(argv)
            if output is not None:
                try:
                    output.unlink(missing_ok=True)
                except OSError as cleanup_error:
                    parser.exit(4, f'{exc}; could not invalidate output: {cleanup_error}\n')
        parser.exit(4, f'{type(exc).__name__}: {exc}\n')


if __name__ == '__main__':
    raise SystemExit(main())
