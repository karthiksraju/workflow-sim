"""Multi-gate projection verifier: determinism, schedule exploration, hermeticity and negative controls."""
from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from .contracts import SCHEMA_VERSION, digest, encode
from .provenance import provenance
from .runner import run


def _failed_checks(result: dict) -> list[dict]:
    ev = result.get('evidence') or {}
    return [c for c in ev.get('checks', []) if encode(c['actual']) != encode(c['expected'])]


def _declared_boundaries(result: dict) -> tuple[list[dict], list[str]]:
    ev = result.get('evidence') or {}
    declared, used = [], []
    for entry in ev.get('ledger', []):
        if entry.get('kind') == 'boundary':
            if entry.get('event_id') == 'declared_boundary':
                declared.append(entry.get('data') or {})
            elif entry.get('event_id') == 'declared_boundary_used':
                sock = (entry.get('data') or {}).get('socket')
                if sock:
                    used.append(sock)
    return declared, used


def _reproduce_cmd(adapter: str, *, inputs: dict, duration: float, seed: int, schedule: str,
                   max_steps: int, wall_timeout: float, project_dir: str | Path | None,
                   start_at: str | None, path: list | None) -> str:
    parts = ['workflow-sim', adapter, '--duration', str(duration), '--seed', str(seed)]
    if schedule != 'fifo':
        parts += ['--schedule', schedule]
    if inputs:
        parts += ['--inputs', json.dumps(inputs, sort_keys=True)]
    if start_at is not None:
        parts += ['--start-at', start_at]
    if max_steps != 100_000:
        parts += ['--max-steps', str(max_steps)]
    if wall_timeout != 30:
        parts += ['--wall-timeout', str(wall_timeout)]
    if project_dir is not None:
        parts += ['--project-dir', str(project_dir)]
    for p in (path or ()):
        parts += ['--path', str(p)]
    return ' '.join(shlex.quote(p) for p in parts)


def _diff_summary(first: dict, second: dict) -> list[str]:
    diffs = []
    ev1, ev2 = first.get('evidence') or {}, second.get('evidence') or {}
    for key in ('checks', 'report', 'ledger', 'violations', 'unsupported'):
        if encode(ev1.get(key)) != encode(ev2.get(key)):
            diffs.append(key)
    return diffs


def verify(
    adapter: str,
    *,
    inputs: dict | None = None,
    broken_inputs: dict | None = None,
    expected_broken_checks: list[str] | None = None,
    duration: float = 60,
    seed: int = 0,
    schedules: int = 8,
    repeat_determinism: int = 2,
    require_hermetic: bool = True,
    max_steps: int = 100_000,
    wall_timeout: float = 30,
    project_dir: str | Path | None = None,
    start_at: str | None = None,
    path: list | None = None,
    dists: list | None = None,
) -> dict[str, Any]:
    """Certify a scenario projection across determinism, schedule exploration,
    hermeticity, and an optional negative control.

    Returns a JSON-compatible verification report with verdict:
      - ``CERTIFIED``: all gates passed, including a verified negative control.
      - ``PASS_UNCONTROLLED``: baseline, hermeticity, determinism, and schedule
        robustness passed, but no negative control was supplied.
      - ``FAILED``: at least one gate failed (with minimal reproducible counterexample).
    """
    if type(schedules) is not int or not 1 <= schedules <= 256:
        raise ValueError('schedules must be an integer between 1 and 256')
    if type(repeat_determinism) is not int or not 1 <= repeat_determinism <= 16:
        raise ValueError('repeat_determinism must be an integer between 1 and 16')
    if expected_broken_checks is not None and broken_inputs is None:
        raise ValueError('expected_broken_checks requires broken_inputs')
    if expected_broken_checks is not None:
        if not isinstance(expected_broken_checks, list) or not all(isinstance(x, str) and x for x in expected_broken_checks):
            raise ValueError('expected_broken_checks must be a list of nonempty strings')

    base_inputs = {} if inputs is None else inputs
    common = dict(duration=duration, max_steps=max_steps, wall_timeout=wall_timeout,
                  project_dir=project_dir, start_at=start_at, path=path, dists=dists)

    # Gate 1: Baseline canonical FIFO run.
    baseline = run(adapter, inputs=base_inputs, seed=seed, schedule='fifo', **common)
    gates: dict[str, Any] = {
        'baseline': {
            'status': 'passed' if baseline['outcome'] == 'PASS' else 'failed',
            'outcome': baseline['outcome'],
            'evidence_sha256': baseline['evidence_sha256'],
            'checks': len((baseline.get('evidence') or {}).get('checks', [])),
            'failed_checks': [c['name'] for c in _failed_checks(baseline)],
            'error': baseline.get('error'),
        },
        'hermeticity': {'status': 'not_run'},
        'determinism': {'status': 'not_run'},
        'schedule_robustness': {'status': 'not_run'},
        'negative_control': {'status': 'not_run'},
    }
    counterexample = None
    unverified_assumptions = [
        'Adapter boundary fakes are not certified against live services unless backed by a conformance-verified boundary pack.',
        'Schedule exploration covers equal-timestamp tie-breaking across items, Celery tasks, and asyncio timers; arbitrary OS-level C/thread interleavings are not exhaustively explored.',
    ]

    if baseline['outcome'] != 'PASS':
        counterexample = {
            'gate': 'baseline',
            'seed': seed,
            'schedule': 'fifo',
            'outcome': baseline['outcome'],
            'failed_checks': _failed_checks(baseline),
            'error': baseline.get('error'),
            'reproduce_command': _reproduce_cmd(
                adapter, inputs=base_inputs, duration=duration, seed=seed, schedule='fifo',
                max_steps=max_steps, wall_timeout=wall_timeout, project_dir=project_dir,
                start_at=start_at, path=path),
        }
        return _finalize(adapter, gates, counterexample, unverified_assumptions, baseline,
                         seed=seed, schedules=schedules, repeat_determinism=repeat_determinism,
                         require_hermetic=require_hermetic, has_negative_control=broken_inputs is not None)

    # Gate 2: Hermeticity accounting.
    declared, used_sockets = _declared_boundaries(baseline)
    is_hermetic = not declared and not used_sockets
    hermetic_ok = is_hermetic or not require_hermetic
    gates['hermeticity'] = {
        'status': 'passed' if hermetic_ok else 'failed',
        'hermetic': is_hermetic,
        'require_hermetic': require_hermetic,
        'declared_boundaries': declared,
        'used_live_sockets': used_sockets,
    }
    if not is_hermetic:
        unverified_assumptions.append(
            f'Run used declared live boundary service(s): {[b.get("name") for b in declared]}; external state is outside simulator hermeticity.')
        if not hermetic_ok:
            counterexample = {
                'gate': 'hermeticity',
                'seed': seed,
                'schedule': 'fifo',
                'outcome': 'NON_HERMETIC',
                'failed_checks': [],
                'error': (f'run used declared live boundary service(s): {[b.get("name") for b in declared]} '
                          f'(sockets: {used_sockets}); pass require_hermetic=False / --allow-declared-boundaries to permit'),
                'reproduce_command': _reproduce_cmd(
                    adapter, inputs=base_inputs, duration=duration, seed=seed, schedule='fifo',
                    max_steps=max_steps, wall_timeout=wall_timeout, project_dir=project_dir,
                    start_at=start_at, path=path),
            }

    # Gate 3: Repeat determinism check under identical seed & schedule.
    baseline_digest = baseline['evidence_sha256']
    repeat_digests = [baseline_digest]
    diverged = None
    for idx in range(1, repeat_determinism):
        rep = run(adapter, inputs=base_inputs, seed=seed, schedule='fifo', **common)
        repeat_digests.append(rep['evidence_sha256'])
        if rep['outcome'] != 'PASS' or rep['evidence_sha256'] != baseline_digest:
            diverged = {
                'repeat_index': idx + 1,
                'outcome': rep['outcome'],
                'evidence_sha256': rep['evidence_sha256'],
                'baseline_sha256': baseline_digest,
                'diverging_sections': _diff_summary(baseline, rep) if rep.get('evidence') else ['error'],
                'error': rep.get('error'),
            }
            break
    if repeat_determinism == 1:
        gates['determinism'] = {
            'status': 'not_run',
            'repeats': 1,
            'evidence_sha256': repeat_digests,
        }
        unverified_assumptions.append('Repeat determinism was skipped (repeat_determinism=1).')
    else:
        gates['determinism'] = {
            'status': 'passed' if diverged is None else 'failed',
            'repeats': len(repeat_digests),
            'target_repeats': repeat_determinism,
            'evidence_sha256': repeat_digests,
            'divergence': diverged,
        }
        if diverged is not None and counterexample is None:
            counterexample = {
                'gate': 'determinism',
                'seed': seed,
                'schedule': 'fifo',
                'outcome': diverged['outcome'],
                'failed_checks': [],
                'error': (f"non-deterministic evidence on repeat {diverged['repeat_index']}: "
                          f"sections {diverged['diverging_sections']} diverged "
                          f"({diverged['baseline_sha256'][:12]} != {str(diverged['evidence_sha256'])[:12]})"),
                'reproduce_command': _reproduce_cmd(
                    adapter, inputs=base_inputs, duration=duration, seed=seed, schedule='fifo',
                    max_steps=max_steps, wall_timeout=wall_timeout, project_dir=project_dir,
                    start_at=start_at, path=path),
            }

    # Gate 4: Systematic multi-schedule exploration (fifo, reverse, random seeds).
    plan: list[tuple[int, str]] = [(seed, 'fifo')]
    if schedules >= 2:
        plan.append((seed, 'reverse'))
    for i in range(1, max(0, schedules - 1)):
        plan.append(((seed + i) % (2**64), 'random'))

    explored = [{'seed': seed, 'schedule': 'fifo', 'outcome': baseline['outcome'],
                 'evidence_sha256': baseline_digest}]
    unique_digests = {baseline_digest}
    schedule_failure = None
    for s_seed, s_policy in plan[1:]:
        res = run(adapter, inputs=base_inputs, seed=s_seed, schedule=s_policy, **common)
        explored.append({
            'seed': s_seed,
            'schedule': s_policy,
            'outcome': res['outcome'],
            'evidence_sha256': res['evidence_sha256'],
        })
        if res['evidence_sha256'] is not None:
            unique_digests.add(res['evidence_sha256'])
        if res['outcome'] != 'PASS':
            schedule_failure = {
                'gate': 'schedule_robustness',
                'seed': s_seed,
                'schedule': s_policy,
                'outcome': res['outcome'],
                'failed_checks': _failed_checks(res),
                'error': res.get('error'),
                'reproduce_command': _reproduce_cmd(
                    adapter, inputs=base_inputs, duration=duration, seed=s_seed, schedule=s_policy,
                    max_steps=max_steps, wall_timeout=wall_timeout, project_dir=project_dir,
                    start_at=start_at, path=path),
            }
            break

    gates['schedule_robustness'] = {
        'status': 'passed' if schedule_failure is None else 'failed',
        'planned': len(plan),
        'executed': len(explored),
        'unique_evidence_digests': len(unique_digests),
        'runs': explored,
    }
    if schedule_failure is not None:
        counterexample = schedule_failure

    # Gate 5: Negative control sensitivity proof.
    if broken_inputs is not None:
        broken = run(adapter, inputs=broken_inputs, seed=seed, schedule='fifo', **common)
        broken_failed = _failed_checks(broken)
        failed_names = [c['name'] for c in broken_failed]
        missing_expected = [n for n in (expected_broken_checks or []) if n not in failed_names]
        neg_ok = (broken['outcome'] == 'ASSERTION_FAILED' and bool(broken_failed) and not missing_expected)
        gates['negative_control'] = {
            'status': 'passed' if neg_ok else 'failed',
            'outcome': broken['outcome'],
            'evidence_sha256': broken['evidence_sha256'],
            'failed_checks': failed_names,
            'expected_broken_checks': expected_broken_checks,
            'missing_expected_checks': missing_expected,
            'error': broken.get('error'),
        }
        if not neg_ok and counterexample is None:
            counterexample = {
                'gate': 'negative_control',
                'seed': seed,
                'schedule': 'fifo',
                'outcome': broken['outcome'],
                'failed_checks': broken_failed,
                'error': broken.get('error') or (
                    f'expected ASSERTION_FAILED on {expected_broken_checks}, got {broken["outcome"]} (failed checks: {failed_names})'
                    if expected_broken_checks else
                    f'broken_inputs produced {broken["outcome"]} instead of ASSERTION_FAILED'
                ),
                'reproduce_command': _reproduce_cmd(
                    adapter, inputs=broken_inputs, duration=duration, seed=seed, schedule='fifo',
                    max_steps=max_steps, wall_timeout=wall_timeout, project_dir=project_dir,
                    start_at=start_at, path=path),
            }
    else:
        unverified_assumptions.append(
            'No negative control (broken_inputs) was run; assertion sensitivity to plausible bugs is unproven.')

    return _finalize(adapter, gates, counterexample, unverified_assumptions, baseline,
                     seed=seed, schedules=schedules, repeat_determinism=repeat_determinism,
                     require_hermetic=require_hermetic, has_negative_control=broken_inputs is not None)


def _finalize(adapter: str, gates: dict[str, Any], counterexample: dict | None,
              unverified_assumptions: list[str], baseline: dict, *,
              seed: int, schedules: int, repeat_determinism: int,
              require_hermetic: bool, has_negative_control: bool) -> dict[str, Any]:
    any_failed = any(g.get('status') == 'failed' for g in gates.values())
    if any_failed:
        verdict_str = 'FAILED'
    elif has_negative_control and gates['negative_control'].get('status') == 'passed' and gates['determinism'].get('status') == 'passed':
        verdict_str = 'CERTIFIED'
    else:
        verdict_str = 'PASS_UNCONTROLLED'

    prov = {
        **provenance(),
        'adapter': baseline.get('provenance', {}).get('adapter'),
        'configuration': {
            'adapter': adapter,
            'seed': seed,
            'schedules': schedules,
            'repeat_determinism': repeat_determinism,
            'require_hermetic': require_hermetic,
            'has_negative_control': has_negative_control,
        },
    }
    report = {
        'schema_version': SCHEMA_VERSION,
        'kind': 'verification',
        'verdict': verdict_str,
        'gates': gates,
        'counterexample': counterexample,
        'unverified_assumptions': unverified_assumptions,
        'provenance': prov,
    }
    report['verification_sha256'] = digest({
        'verdict': verdict_str,
        'gates': gates,
        'counterexample': counterexample,
        'unverified_assumptions': unverified_assumptions,
    })
    return report


def summarize_verification(report: dict[str, Any]) -> str:
    lines = [f"verdict: {report['verdict']}"]
    for name, gate in report['gates'].items():
        status = gate.get('status', 'unknown')
        extra = ''
        if name == 'determinism' and status == 'passed':
            extra = f" ({gate['repeats']} identical runs)"
        elif name == 'schedule_robustness':
            extra = f" ({gate.get('executed', 0)}/{gate.get('planned', 0)} schedules, {gate.get('unique_evidence_digests', 0)} unique digest(s))"
        elif name == 'negative_control' and status != 'not_run':
            extra = f" (outcome={gate.get('outcome')}, caught={gate.get('failed_checks')})"
        elif name == 'hermeticity' and status != 'not_run':
            extra = f" (hermetic={gate.get('hermetic')})"
        lines.append(f"  {name}: {status}{extra}")
    ce = report.get('counterexample')
    if ce:
        lines.append(f"counterexample ({ce['gate']}): outcome={ce['outcome']} seed={ce['seed']} schedule={ce['schedule']}")
        if ce.get('error'):
            lines.append(f"  error: {ce['error'][:400]}")
        for c in ce.get('failed_checks', [])[:3]:
            lines.append(f"  FAILED {c['name']}: expected={json.dumps(c['expected'])[:200]} actual={json.dumps(c['actual'])[:200]}")
        lines.append(f"  reproduce: {ce['reproduce_command']}")
    for assumption in report.get('unverified_assumptions', []):
        lines.append(f"limit: {assumption}")
    return '\n'.join(lines)
