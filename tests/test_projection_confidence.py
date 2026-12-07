"""Regression tests and negative controls for projection confidence guarantees.

Covers virtualized monotonic/perf_counter clocks, virtual time.sleep(), UTC
timezone pinning, subprocess/exec guards, Celery headers/serializer/lineage and
virtual AsyncResult, multi-schedule tie-breaking and race detection, and the
verify() certification gate + CLI.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time

import pytest

from workflow_sim import run, verify

CLI = [sys.executable, '-m', 'workflow_sim.cli']


def adapter(tmp_path, source, name='probe', **kwargs):
    (tmp_path / f'{name}.py').write_text(textwrap.dedent(source))
    return run(f'{name}:build', project_dir=tmp_path, **kwargs)


# ---------------------------------------------------------------------------
# 1. Monotonic / perf_counter virtualization
# ---------------------------------------------------------------------------

def test_monotonic_and_perf_counter_advance_with_virtual_time(tmp_path):
    """Monotonic and perf_counter clocks must track virtual time so leases,
    TTLs, rate limiters and retry deadlines behave identically to real time."""
    wall_start = time.perf_counter()
    res = adapter(tmp_path, '''
        import asyncio, time
        def build(ctx):
            seen = {}
            seen["setup_m"] = time.monotonic()

            async def work():
                m0, m0_ns = time.monotonic(), time.monotonic_ns()
                p0, p0_ns = time.perf_counter(), time.perf_counter_ns()
                await asyncio.sleep(300)
                seen["dm"] = round(time.monotonic() - m0, 6)
                seen["dm_ns"] = time.monotonic_ns() - m0_ns
                seen["dp"] = round(time.perf_counter() - p0, 6)
                seen["dp_ns"] = time.perf_counter_ns() - p0_ns

            ctx.at(0, "work", work)
            ctx.expect("monotonic delta", lambda: seen["dm"], 300.0)
            ctx.expect("monotonic_ns delta", lambda: seen["dm_ns"], 300_000_000_000)
            ctx.expect("perf_counter delta", lambda: seen["dp"], 300.0)
            ctx.expect("perf_counter_ns delta", lambda: seen["dp_ns"], 300_000_000_000)
            ctx.expect("check monotonic elapsed", lambda: round(time.monotonic() - seen["setup_m"], 6), 360.0)
    ''', duration=360)
    assert res['outcome'] == 'PASS', res
    assert time.perf_counter() - wall_start < 10.0


def test_monotonic_lease_expiry_catches_overrun_bug(tmp_path):
    """Negative control: a lease checked via time.monotonic() must expire when
    virtual work exceeds its TTL (previously monotonic stayed frozen on wall time)."""
    (tmp_path / 'lease_mod.py').write_text(textwrap.dedent('''
        import asyncio, time
        def build(ctx):
            commits = []
            broken = bool(ctx.inputs.get("broken"))

            async def worker():
                lease_until = time.monotonic() + 60.0
                await asyncio.sleep(90.0)
                if broken or time.monotonic() < lease_until:
                    commits.append("committed")

            ctx.at(0, "worker", worker)
            ctx.expect("expired lease blocked commit", lambda: commits, [])
    '''))
    good = run('lease_mod:build', project_dir=tmp_path, duration=120)
    bad = run('lease_mod:build', project_dir=tmp_path, duration=120, inputs={'broken': True})
    assert good['outcome'] == 'PASS', good
    assert bad['outcome'] == 'ASSERTION_FAILED', bad


# ---------------------------------------------------------------------------
# 2. Virtual time.sleep()
# ---------------------------------------------------------------------------

def test_sync_time_sleep_advances_virtual_time_and_interleaves(tmp_path):
    """Synchronous time.sleep() inside owned callbacks must advance virtual time
    and allow concurrent callbacks to interleave at exact virtual instants."""
    wall_start = time.perf_counter()
    res = adapter(tmp_path, '''
        import time
        from workflow_sim import time as wtime

        def build(ctx):
            events = []

            def sync_worker():
                events.append(["a-start", round(wtime.monotonic(), 3)])
                time.sleep(10)
                events.append(["a-mid", round(wtime.monotonic(), 3)])
                time.sleep(5)
                events.append(["a-end", round(wtime.monotonic(), 3)])

            def middle_observer():
                events.append(["b", round(wtime.monotonic(), 3)])

            ctx.at(0, "sync-worker", sync_worker)
            ctx.at(3, "observer-3s", middle_observer)
            ctx.at(12, "observer-12s", lambda: events.append(["c", round(wtime.monotonic(), 3)]))
            ctx.expect("interleaved timeline", lambda: events, [
                ["a-start", 0.0],
                ["b", 3.0],
                ["a-mid", 10.0],
                ["c", 12.0],
                ["a-end", 15.0],
            ])
    ''', duration=20)
    assert res['outcome'] == 'PASS', res
    assert time.perf_counter() - wall_start < 10.0


def test_sync_time_sleep_past_horizon_is_incomplete(tmp_path):
    """A sync callback sleeping past the scenario horizon must stay in_flight
    and return INCOMPLETE rather than burning wall time or silently dropping."""
    res = adapter(tmp_path, '''
        import time
        def build(ctx):
            done = []
            def sleeper():
                time.sleep(100)
                done.append("late")
            ctx.at(0, "long-sleep", sleeper)
            ctx.expect("not done", lambda: done, [])
    ''', duration=10, wall_timeout=10)
    assert res['outcome'] == 'INCOMPLETE', res
    assert [w['label'] for w in res['evidence']['report']['in_flight']] == ['long-sleep']


def test_blocking_time_sleep_inside_async_coroutine_is_unsupported(tmp_path):
    """Calling blocking time.sleep() directly inside an async coroutine on its
    own private loop must be rejected as UNSUPPORTED (never deadlock)."""
    res = adapter(tmp_path, '''
        import time
        def build(ctx):
            async def bad():
                try:
                    time.sleep(2)
                except Exception:
                    pass
            ctx.at(0, "bad-async", bad)
            ctx.expect("ok", lambda: 1, 1)
    ''', duration=10)
    assert res['outcome'] == 'UNSUPPORTED', res
    assert any('blocking time.sleep()' in u for u in res['evidence']['unsupported'])


def test_stdlib_internal_sleep_is_not_hijacked_by_virtual_sleep(tmp_path):
    """CPython stdlib internal polling (e.g. subprocess.Popen._wait) calling
    time.sleep() inside an in-process Engine must wait on the real OS clock
    rather than advancing virtual time or raising UNSUPPORTED."""
    import asyncio
    import subprocess
    from datetime import datetime, timedelta, timezone
    from workflow_sim.engine import Engine
    from workflow_sim import runtime as bridge

    t0 = datetime(2099, 1, 1, tzinfo=timezone.utc)
    seen = {}
    engine = Engine(start=t0)
    with engine:
        async def run_subproc():
            proc = subprocess.run([sys.executable, '-c', 'import time; time.sleep(0.05); print("ok")'],
                                  capture_output=True, text=True, timeout=10, check=True)
            seen['stdout'] = proc.stdout.strip()
            seen['elapsed'] = engine.clock.elapsed().total_seconds()
        engine.at(t0, 'scenario', 'subproc', lambda: bridge.run_coro_sync(run_subproc()))
        rep = engine.run_until(t0 + timedelta(seconds=10))
    assert rep.stop_reason == 'horizon'
    assert not engine.unsupported, engine.unsupported
    assert not rep.callback_failures, rep.callback_failures
    assert seen == {'stdout': 'ok', 'elapsed': 0.0}


# ---------------------------------------------------------------------------
# 3. Timezone pinning & subprocess/exec guards
# ---------------------------------------------------------------------------

def test_worker_pins_utc_timezone_regardless_of_host_tz(tmp_path, monkeypatch):
    """Ambient host TZ must not alter naive datetime/localtime/strftime output."""
    (tmp_path / 'tz_probe.py').write_text(textwrap.dedent('''
        import time
        from datetime import datetime
        def build(ctx):
            seen = {}
            def capture():
                seen["naive"] = datetime.now().isoformat()
                seen["tzname"] = list(time.tzname)
                seen["offset"] = time.timezone
            ctx.at(0, "capture", capture)
            ctx.expect("naive is utc", lambda: seen["naive"], "2026-01-15T10:00:00")
            ctx.expect("offset is zero", lambda: seen["offset"], 0)
    '''))
    monkeypatch.setenv('TZ', 'Asia/Kolkata')
    res_ist = run('tz_probe:build', project_dir=tmp_path, start_at='2026-01-15T10:00:00Z', duration=5)
    monkeypatch.setenv('TZ', 'America/New_York')
    res_est = run('tz_probe:build', project_dir=tmp_path, start_at='2026-01-15T10:00:00Z', duration=5)
    assert res_ist['outcome'] == 'PASS', res_ist
    assert res_est['outcome'] == 'PASS', res_est
    assert res_ist['evidence_sha256'] == res_est['evidence_sha256']


def test_exec_and_popen_are_blocked_by_subprocess_guard(tmp_path):
    """os.popen and os.execv must trigger the subprocess violation even when caught."""
    res = adapter(tmp_path, '''
        import os
        def build(ctx):
            def try_escape():
                for fn in (lambda: os.popen("echo hi"), lambda: os.execv("/bin/true", ["true"])):
                    try:
                        fn()
                    except RuntimeError:
                        pass
            ctx.at(0, "escape", try_escape)
            ctx.expect("ok", lambda: 1, 1)
    ''', duration=5)
    assert res['outcome'] == 'UNSUPPORTED', res
    assert res['evidence']['violations'].count('subprocess') == 2


# ---------------------------------------------------------------------------
# 4. Celery headers, serializer, lineage, and virtual AsyncResult
# ---------------------------------------------------------------------------

def test_celery_headers_preserved_across_retries_and_isolated_from_mutation(tmp_path):
    """Headers passed to apply_async must reach task.request.headers, survive
    retries unmodified even if mutated in-task, and propagate parent/root IDs."""
    res = adapter(tmp_path, '''
        import copy
        from celery import Celery
        app = Celery("hdr-test", broker="memory://", backend="cache+memory://")
        seen = []
        child_lineage = []

        @app.task(bind=True, name="hdr.child")
        def child(self):
            child_lineage.append({
                "parent_id": self.request.parent_id,
                "root_id": self.request.root_id,
                "headers": copy.deepcopy(self.request.headers),
            })
            return "child-ok"

        @app.task(bind=True, name="hdr.parent", max_retries=2)
        def parent(self):
            seen.append({
                "attempt": self.request.retries,
                "headers": copy.deepcopy(self.request.headers),
            })
            # Mutate local headers before retry: retry must still see original!
            self.request.headers["tags"].append("tampered")
            if self.request.retries == 0:
                raise self.retry(countdown=5)
            child.apply_async(headers={"child": True})
            return "parent-ok"

        def build(ctx):
            hdrs = {"trace_id": "tr-9", "tags": ["orig"]}
            def start():
                parent.apply_async(headers=hdrs, task_id="root-task-1")
                hdrs["tags"].append("caller-mutated")
            ctx.at(0, "enqueue", start)
            ctx.expect("headers immutable across retry", lambda: seen, [
                {"attempt": 0, "headers": {"trace_id": "tr-9", "tags": ["orig"]}},
                {"attempt": 1, "headers": {"trace_id": "tr-9", "tags": ["orig"]}},
            ])
            ctx.expect("child lineage", lambda: child_lineage, [{
                "parent_id": "root-task-1",
                "root_id": "root-task-1",
                "headers": {"child": True},
            }])
    ''', duration=20)
    assert res['outcome'] == 'PASS', res


def test_celery_virtual_async_result_tracks_state_and_blocks_pending_get(tmp_path):
    """Virtual AsyncResult reflects PENDING -> SUCCESS/FAILURE without a live
    backend, returns completed results, and marks blocking .get() UNSUPPORTED."""
    ok = adapter(tmp_path, '''
        from celery import Celery
        app = Celery("res-test", broker="memory://")

        @app.task(name="res.add")
        def add(x, y):
            return x + y

        def build(ctx):
            obs = {}
            holder = {}
            def enqueue():
                r = add.apply_async((2, 3), countdown=5)
                holder["r"] = r
                obs["before_ready"] = r.ready()
                obs["before_state"] = r.state
            def inspect_after():
                r = holder["r"]
                obs["after_ready"] = r.ready()
                obs["after_success"] = r.successful()
                obs["after_state"] = r.state
                obs["after_get"] = r.get()
            ctx.at(0, "enqueue", enqueue)
            ctx.at(10, "inspect", inspect_after)
            ctx.expect("result lifecycle", lambda: obs, {
                "before_ready": False,
                "before_state": "PENDING",
                "after_ready": True,
                "after_success": True,
                "after_state": "SUCCESS",
                "after_get": 5,
            })
    ''', duration=15, name='res_ok')
    assert ok['outcome'] == 'PASS', ok

    blocked = adapter(tmp_path, '''
        from celery import Celery
        app = Celery("res-block", broker="memory://")

        @app.task(name="res.slow")
        def slow():
            return 1

        def build(ctx):
            def enqueue_and_block():
                r = slow.apply_async(countdown=5)
                try:
                    r.get()
                except Exception:
                    pass
            ctx.at(0, "block", enqueue_and_block)
            ctx.expect("ok", lambda: 1, 1)
    ''', duration=10, name='res_block')
    assert blocked['outcome'] == 'UNSUPPORTED', blocked
    assert any('AsyncResult.get()' in u for u in blocked['evidence']['unsupported'])


# ---------------------------------------------------------------------------
# 5. Multi-schedule tie-breaking & race condition detection
# ---------------------------------------------------------------------------

def test_schedule_policies_explore_equal_timestamp_order(tmp_path):
    """fifo, reverse, and seeded random policies explore distinct tie-break
    orders deterministically."""
    (tmp_path / 'order_probe.py').write_text(textwrap.dedent('''
        def build(ctx):
            order = []
            ctx.at(0, "first", lambda: order.append("A"))
            ctx.at(0, "second", lambda: order.append("B"))
            ctx.at(0, "third", lambda: order.append("C"))
            ctx.expect("order", lambda: order, ["A", "B", "C"])
    '''))
    r_fifo = run('order_probe:build', project_dir=tmp_path, duration=1, schedule='fifo')
    r_rev = run('order_probe:build', project_dir=tmp_path, duration=1, schedule='reverse')
    r_rand1 = run('order_probe:build', project_dir=tmp_path, duration=1, seed=7, schedule='random')
    r_rand2 = run('order_probe:build', project_dir=tmp_path, duration=1, seed=7, schedule='random')

    assert r_fifo['outcome'] == 'PASS'
    assert r_rev['outcome'] == 'ASSERTION_FAILED'
    assert r_rev['evidence']['checks'][0]['actual'] == ['C', 'B', 'A']
    assert r_rand1['evidence_sha256'] == r_rand2['evidence_sha256']
    assert r_rev['provenance']['configuration']['schedule'] == 'reverse'
    assert 'schedule' not in r_fifo['provenance']['configuration']


def test_schedule_exploration_catches_hidden_race_inside_asyncio_gather(tmp_path):
    """A race inside asyncio.gather that passes under canonical FIFO order must
    be caught by reverse/random schedule exploration and verify()."""
    (tmp_path / 'gather_race.py').write_text(textwrap.dedent('''
        import asyncio
        def build(ctx):
            state = {"value": None}

            async def writer(tag):
                await asyncio.sleep(1.0)
                state["value"] = tag

            async def main():
                await asyncio.gather(writer("first"), writer("second"))

            ctx.at(0, "race", main)
            # Buggy assumption: second always overwrites first!
            ctx.expect("final writer", lambda: state["value"], "second")
    '''))
    fifo = run('gather_race:build', project_dir=tmp_path, duration=5, schedule='fifo')
    rev = run('gather_race:build', project_dir=tmp_path, duration=5, schedule='reverse')
    report = verify('gather_race:build', project_dir=tmp_path, duration=5, schedules=4)

    assert fifo['outcome'] == 'PASS', fifo
    assert rev['outcome'] == 'ASSERTION_FAILED', rev
    assert rev['evidence']['checks'][0]['actual'] == 'first'
    assert report['verdict'] == 'FAILED'
    assert report['gates']['baseline']['status'] == 'passed'
    assert report['gates']['schedule_robustness']['status'] == 'failed'
    assert report['counterexample']['schedule'] == 'reverse'
    assert '--schedule reverse' in report['counterexample']['reproduce_command']


def test_invalid_schedule_raises_value_error(tmp_path):
    (tmp_path / 'noop.py').write_text('def build(ctx): ctx.expect("ok", lambda: 1, 1)\n')
    with pytest.raises(ValueError, match='schedule'):
        run('noop:build', project_dir=tmp_path, schedule='bogus')


# ---------------------------------------------------------------------------
# 6. verify() certification gate & CLI
# ---------------------------------------------------------------------------

def test_verify_certifies_good_adapter_with_negative_control():
    report = verify(
        'workflow_sim.examples.retry:build',
        broken_inputs={'broken': True},
        expected_broken_checks=['one durable delivery'],
        duration=10,
        schedules=4,
        repeat_determinism=2,
    )
    assert report['verdict'] == 'CERTIFIED', report
    for gate in ('baseline', 'hermeticity', 'determinism', 'schedule_robustness', 'negative_control'):
        assert report['gates'][gate]['status'] == 'passed', (gate, report['gates'][gate])
    assert report['counterexample'] is None


def test_verify_marks_pass_uncontrolled_without_negative_control():
    report = verify('workflow_sim.examples.retry:build', duration=10, schedules=3)
    assert report['verdict'] == 'PASS_UNCONTROLLED', report
    assert report['gates']['negative_control']['status'] == 'not_run'
    assert any('negative control' in a.lower() for a in report['unverified_assumptions'])


def test_verify_fails_on_tautological_assertions(tmp_path):
    """If broken_inputs still PASSes, verify() must fail the negative_control gate."""
    (tmp_path / 'weak.py').write_text(textwrap.dedent('''
        def build(ctx):
            ctx.at(0, "noop", lambda: None)
            ctx.expect("tautology", lambda: True, True)
    '''))
    report = verify('weak:build', project_dir=tmp_path, broken_inputs={'broken': True}, duration=5, schedules=2)
    assert report['verdict'] == 'FAILED', report
    assert report['gates']['negative_control']['status'] == 'failed'
    assert report['counterexample']['gate'] == 'negative_control'


def test_verify_catches_non_determinism(tmp_path):
    """Hidden ambient randomness (secrets.token_hex) passes a single run() but
    must fail verify()'s determinism gate."""
    (tmp_path / 'nondet.py').write_text(textwrap.dedent('''
        import secrets
        def build(ctx):
            def emit():
                ctx.record("token", value=secrets.token_hex(8))
            ctx.at(0, "emit", emit)
            ctx.expect("ok", lambda: True, True)
    '''))
    single = run('nondet:build', project_dir=tmp_path, duration=5)
    assert single['outcome'] == 'PASS'

    report = verify('nondet:build', project_dir=tmp_path, duration=5, schedules=2, repeat_determinism=2)
    assert report['verdict'] == 'FAILED', report
    assert report['gates']['determinism']['status'] == 'failed'
    assert 'ledger' in report['gates']['determinism']['divergence']['diverging_sections']
    assert report['counterexample']['gate'] == 'determinism'


def test_verify_enforces_hermeticity_on_declared_boundary(tmp_path):
    """A run declaring a live external boundary fails verify(require_hermetic=True)
    and succeeds visibly as non-hermetic when explicitly allowed."""
    (tmp_path / 'live_bound.py').write_text(textwrap.dedent('''
        def build(ctx):
            ctx.declare_boundary("local-postgres", host="127.0.0.1", port=5432)
            ctx.at(0, "noop", lambda: None)
            ctx.expect("ok", lambda: 1, 1)
    '''))
    strict = verify('live_bound:build', project_dir=tmp_path, duration=5, schedules=2, require_hermetic=True)
    assert strict['verdict'] == 'FAILED', strict
    assert strict['gates']['hermeticity']['status'] == 'failed'
    assert strict['gates']['hermeticity']['hermetic'] is False
    assert strict['counterexample']['gate'] == 'hermeticity'

    allowed = verify('live_bound:build', project_dir=tmp_path, duration=5, schedules=2, require_hermetic=False)
    assert allowed['verdict'] == 'PASS_UNCONTROLLED', allowed
    assert allowed['gates']['hermeticity']['status'] == 'passed'
    assert allowed['gates']['hermeticity']['hermetic'] is False
    assert any('local-postgres' in a for a in allowed['unverified_assumptions'])


def test_verify_cli_summary_exit_codes_and_output_invalidation(tmp_path):
    out_file = tmp_path / 'verify.json'
    certified = subprocess.run(
        CLI + ['verify', 'workflow_sim.examples.retry:build', '--duration', '10',
               '--broken-inputs', '{"broken": true}', '--schedules', '3',
               '--summary', '--output', str(out_file)],
        capture_output=True, text=True,
    )
    assert certified.returncode == 0, certified.stderr
    assert certified.stdout.startswith('verdict: CERTIFIED')
    saved = json.loads(out_file.read_text())
    assert saved['verdict'] == 'CERTIFIED'

    # --require-negative-control must exit 1 when no broken inputs are provided.
    uncontrolled = subprocess.run(
        CLI + ['verify', 'workflow_sim.examples.retry:build', '--duration', '10',
               '--schedules', '2', '--require-negative-control', '--summary'],
        capture_output=True, text=True,
    )
    assert uncontrolled.returncode == 1
    assert uncontrolled.stdout.startswith('verdict: PASS_UNCONTROLLED')

    # Invalid CLI arguments must invalidate the prior verified output file and exit 4.
    bad = subprocess.run(
        CLI + ['verify', 'workflow_sim.examples.retry:build', '--schedules', 'not-an-int',
               '--output', str(out_file)],
        capture_output=True, text=True,
    )
    assert bad.returncode == 4
    assert not out_file.exists()
