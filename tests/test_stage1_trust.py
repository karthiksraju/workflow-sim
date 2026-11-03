"""Stage 1 (harness trust): each test pins one measured harness-failure cause.

Adapters are written into a temp project and run in a real child process.
Each test fails on the alpha-5 library and passes here; the cause it pins is in
its docstring.
"""
import importlib.util
import json
import socket
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from workflow_sim import run

CLI = [sys.executable, '-m', 'workflow_sim.cli']


def adapter(tmp_path, source, name='probe', **kwargs):
    (tmp_path / f'{name}.py').write_text(textwrap.dedent(source))
    return run(f'{name}:build', project_dir=tmp_path, **kwargs)


def test_tuples_become_lists_and_other_values_name_their_path(tmp_path):
    """9 runs failed on tuples/sets with a message that named no key."""
    ok = adapter(tmp_path, '''
        def build(ctx):
            rows = []
            ctx.at(1, "w", lambda: rows.append(("m1", 1)))
            ctx.expect("rows", lambda: rows, [["m1", 1]])
    ''')
    assert ok['outcome'] == 'PASS', ok
    bad = adapter(tmp_path, '''
        def build(ctx):
            seen = {"a": set()}
            ctx.at(1, "w", lambda: seen["a"].add("x"))
            ctx.expect("seen", lambda: seen, {"a": ["x"]})
    ''', name='probe2')
    assert bad['outcome'] == 'HARNESS_ERROR'
    # The evidence survives; the failure names the JSON path and type.
    failure = next(f for f in bad['evidence']['report']['callback_failures'] if f['kind'] == 'check')
    assert "expect['seen'].actual.a" in failure['error'] and 'set' in failure['error']


def test_path_option_and_dropped_pythonpath_hint(tmp_path):
    """9 runs: the worker drops PYTHONPATH and only puts --project-dir on sys.path."""
    extra = tmp_path / 'extra'
    extra.mkdir()
    (extra / 'appmod.py').write_text('VALUE = 42\n')
    src = '''
        def build(ctx):
            import appmod
            ctx.at(1, "noop", lambda: None)
            ctx.expect("value", lambda: appmod.VALUE, 42)
    '''
    missing = adapter(tmp_path, src)
    assert missing['outcome'] == 'HARNESS_ERROR'
    assert '--path' in missing['error']
    found = adapter(tmp_path, src, path=[extra])
    assert found['outcome'] == 'PASS', found


def test_cli_inline_inputs_and_summary(tmp_path):
    """3 runs passed inline JSON to --inputs; results flooded agent context."""
    (tmp_path / 'probe.py').write_text(textwrap.dedent('''
        def build(ctx):
            ctx.at(1, "noop", lambda: None)
            ctx.expect("mode", lambda: ctx.inputs.get("mode"), "x")
    '''))
    out = subprocess.run(CLI + ['probe:build', '--project-dir', str(tmp_path), '--inputs', '{"mode": "x"}',
                                '--summary'], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.startswith('outcome: PASS')


def test_failures_carry_application_tracebacks(tmp_path):
    """Agents wrote their own drivers because failures arrived as one line."""
    (tmp_path / 'appcode.py').write_text('def parse(x):\n    return x["missing"]\n')
    result = adapter(tmp_path, '''
        import appcode
        def build(ctx):
            ctx.at(1, "parse", lambda: appcode.parse({}))
            ctx.expect("x", lambda: 1, 1)
    ''')
    assert result['outcome'] == 'HARNESS_ERROR'
    failure = result['evidence']['report']['callback_failures'][0]
    assert 'appcode.py:2 in parse' in failure['traceback']
    assert '/workflow_sim/' not in failure['traceback']


def test_wall_timeout_names_phase_and_frame(tmp_path):
    """A wall-timeout INCOMPLETE said nothing about what was running."""
    (tmp_path / 'appcode.py').write_text(textwrap.dedent('''
        import time
        def spin():
            t = time.perf_counter()
            while time.perf_counter() - t < 60:
                pass
    '''))
    result = adapter(tmp_path, '''
        import appcode
        def build(ctx):
            ctx.at(5, "slow-callback", appcode.spin)
            ctx.expect("x", lambda: 1, 1)
    ''', wall_timeout=4)
    assert result['outcome'] == 'INCOMPLETE'
    assert "--wall-timeout 4s" in result['error']
    assert "'slow-callback'" in result['error']
    assert 'appcode.py' in result['error']
    assert result['provenance']['runner']['wall_timeout'] == 4


def test_find_library_does_not_trip_the_subprocess_guard(tmp_path):
    """python-magic's import-time find_library -> ldconfig made a run UNSUPPORTED."""
    result = adapter(tmp_path, '''
        import ctypes.util
        def build(ctx):
            found = {}
            ctx.at(1, "probe", lambda: found.update(c=ctypes.util.find_library("c")))
            ctx.expect("libc found", lambda: bool(found.get("c")), True)
    ''')
    assert result['outcome'] == 'PASS', result


@pytest.mark.skipif(importlib.util.find_spec('fakeredis') is None or importlib.util.find_spec('lupa') is not None,
                    reason='needs fakeredis installed without lupa')
def test_fakeredis_without_lua_is_not_a_pass(tmp_path):
    """E08 blind replay: Lua lock release failed silently; the run PASSed wrongly."""
    result = adapter(tmp_path, '''
        import fakeredis
        def build(ctx):
            r = fakeredis.FakeRedis()
            out = {}
            def work():
                try:
                    out["r"] = r.eval("return 1", 0)
                except Exception:
                    out["r"] = 0
            ctx.at(1, "work", work)
            ctx.expect("finished", lambda: "r" in out, True)
    ''')
    assert result['outcome'] == 'UNSUPPORTED'
    assert any('Lua engine' in u for u in result['evidence']['unsupported'])


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='socket audit reads /proc')
@pytest.mark.parametrize('declare', [False, True])
def test_c_level_sockets_are_audited(tmp_path, declare):
    """Saleor: psycopg connects from C, so a live Postgres never showed in evidence."""
    server = socket.socket()
    server.bind(('127.0.0.1', 0))
    server.listen(4)
    port = server.getsockname()[1]
    stop = threading.Event()
    conns = []

    def accept():
        server.settimeout(0.2)
        while not stop.is_set():
            try:
                conns.append(server.accept())
            except OSError:
                pass
    t = threading.Thread(target=accept, daemon=True)
    t.start()
    try:
        result = adapter(tmp_path, '''
            import ctypes, socket, struct, time
            def build(ctx):
                port = ctx.inputs["port"]
                if ctx.inputs["declare"]:
                    ctx.declare_boundary("local-db", host="127.0.0.1", port=port)
                libc = ctypes.CDLL(None, use_errno=True)
                state = {}
                def connect_in_c():
                    fd = libc.socket(socket.AF_INET, socket.SOCK_STREAM, 0)
                    addr = struct.pack("H", socket.AF_INET) + struct.pack("!H4s8x", port, socket.inet_aton("127.0.0.1"))
                    state["rc"] = libc.connect(fd, addr, len(addr))
                    time.sleep(0.5)
                ctx.at(1, "db", connect_in_c)
                ctx.expect("connected", lambda: state.get("rc"), 0)
        ''', inputs={'port': port, 'declare': declare})
    finally:
        stop.set()
        t.join(2)
        server.close()
    if declare:
        assert result['outcome'] == 'PASS', result
        assert any(e['event_id'] == 'declared_boundary' for e in result['evidence']['ledger'])
    else:
        assert result['outcome'] == 'UNSUPPORTED', result
        assert any(f'127.0.0.1:{port}' in u for u in result['evidence']['unsupported'])


def test_dist_shim_for_uninstalled_tree(tmp_path):
    """dj-stripe read its version and pretix discovered plugins via package metadata."""
    tree = tmp_path / 'tree'
    (tree / 'src' / 'demo_pkg').mkdir(parents=True)
    (tree / 'src' / 'demo_pkg' / '__init__.py').write_text('def plugin():\n    return "core"\n')
    (tree / 'pyproject.toml').write_text(textwrap.dedent('''
        [project]
        name = "demo-pkg"
        version = "1.2.3"
        [project.entry-points."demo.plugins"]
        core = "demo_pkg:plugin"
    '''))
    result = adapter(tmp_path, '''
        import importlib.metadata as md
        def build(ctx):
            ctx.at(1, "noop", lambda: None)
            ctx.expect("version", lambda: md.version("demo-pkg"), "1.2.3")
            ctx.expect("plugins", lambda: sorted(e.name for e in md.entry_points(group="demo.plugins")), ["core"])
            ctx.expect("explicit", lambda: md.version("other-pkg"), "9.9")
    ''', path=[tree / 'src'], dists=[{'name': 'other-pkg', 'version': '9.9'}])
    assert result['outcome'] == 'PASS', result


def test_cleanup_runs_after_checks(tmp_path):
    marker = tmp_path / 'cleaned'
    result = adapter(tmp_path, f'''
        from pathlib import Path
        def build(ctx):
            ctx.at(1, "noop", lambda: None)
            ctx.expect("not cleaned during checks", lambda: Path({str(marker)!r}).exists(), False)
            ctx.cleanup(lambda: Path({str(marker)!r}).write_text("x"))
    ''')
    assert result['outcome'] == 'PASS', result
    assert marker.exists()


def test_doctor_reports_fix_and_exit_code(tmp_path):
    (tmp_path / 'probe.py').write_text('import not_here_mod\ndef build(ctx):\n    pass\n')
    out = subprocess.run(CLI + ['doctor', 'probe:build', '--project-dir', str(tmp_path)],
                         capture_output=True, text=True)
    assert out.returncode == 1
    assert 'FIX:' in out.stdout and 'not_here_mod' in out.stdout


def test_a_raising_check_keeps_the_other_evidence(tmp_path):
    """saleor agent: one KeyError inside an expect wiped every check and the ledger."""
    result = adapter(tmp_path, '''
        def build(ctx):
            ctx.at(1, "noop", lambda: ctx.record("step", n=1))
            ctx.expect("fine", lambda: 1, 1)
            ctx.expect("broken", lambda: {}["order_pk"], 1)
    ''')
    assert result['outcome'] == 'HARNESS_ERROR'
    ev = result['evidence']
    assert [c['name'] for c in ev['checks']] == ['fine', 'broken']
    assert ev['checks'][1]['actual'] == {'check_raised': "KeyError: 'order_pk'"}
    assert any(f['kind'] == 'check' and 'order_pk' in f['traceback'] for f in ev['report']['callback_failures'])
    assert any(e['event_id'] == 'step' for e in ev['ledger'])


def test_path_trees_are_in_the_closure_hash(tmp_path):
    """saleor agent: hashes covered only the harness, so buggy and fixed runs looked alike."""
    hashes = []
    project = tmp_path / 'project'
    project.mkdir()
    for value in (1, 2):
        tree = tmp_path / f'tree{value}'
        tree.mkdir()
        (tree / 'appmod.py').write_text(f'VALUE = {value}\n')
        result = adapter(project, '''
            import appmod
            def build(ctx):
                ctx.at(1, "noop", lambda: None)
                ctx.expect("v", lambda: appmod.VALUE > 0, True)
        ''', path=[tree])
        files = result['provenance']['adapter']['closure_files']
        assert 'path[0]/appmod.py' in files
        hashes.append(result['provenance']['adapter']['closure_sha256'])
    assert hashes[0] != hashes[1]


def test_cleanup_runs_when_setup_fails_and_record_accepts_event_key(tmp_path):
    """saleor agent: clone databases leaked when a run failed; record(event=...) raised."""
    marker = tmp_path / 'cleaned'
    result = adapter(tmp_path, f'''
        from pathlib import Path
        def build(ctx):
            ctx.cleanup(lambda: Path({str(marker)!r}).write_text("x"))
            ctx.record("webhook", event="order_updated")
            raise RuntimeError("setup broke")
    ''')
    assert result['outcome'] == 'HARNESS_ERROR'
    assert 'setup broke' in result['error']
    assert marker.exists()
