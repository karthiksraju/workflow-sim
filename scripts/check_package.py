"""Check the distribution boundary and run the installed package outside the checkout."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile
import tarfile

wheel, = Path('dist').glob('*.whl')
with zipfile.ZipFile(wheel) as archive:
    names = archive.namelist()
    assert any(n.endswith('workflow_sim/py.typed') for n in names)
    assert any(n.endswith('workflow_sim/examples/retry.py') for n in names)
    assert all(n.startswith(('workflow_sim/', 'workflow_sim-')) for n in names), names
    assert not any('/tests/' in n or '.env' in n or '__pycache__' in n for n in names)
source, = Path('dist').glob('*.tar.gz')
with tarfile.open(source) as archive:
    names = archive.getnames()
    assert any(n.endswith('/docs/architecture.md') for n in names), 'source distribution must include architecture docs'
    assert any(n.endswith('/CONTRIBUTING.md') for n in names)
    for filename in ('uv.lock', '.python-version'):
        member, = (n for n in names if n.endswith('/' + filename))
        assert archive.extractfile(member).read() == Path(filename).read_bytes(), f'source archive {filename} must match the tested checkout'
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    subprocess.run(['uv', 'venv', '--python', sys.executable, str(root / 'env')], check=True)
    python = root / 'env/bin/python'
    subprocess.run(['uv', 'pip', 'install', '--python', str(python), str(wheel.resolve())], check=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith('PYTHON')}
    # Minimal install without [celery] extra: all asyncio/plain examples and verify() must pass.
    for adapter in ('retry', 'billing', 'fulfillment', 'ingestion', 'documents', 'monitoring', 'meetings'):
        p = subprocess.run([str(python), '-m', 'workflow_sim.cli', f'workflow_sim.examples.{adapter}:build', '--duration', '12'], cwd=root, env=env, check=True, capture_output=True, text=True)
        result = json.loads(p.stdout)
        assert result['outcome'] == 'PASS', result
        assert all(c['actual'] == c['expected'] for c in result['evidence']['checks'])
    (root / 'broken.json').write_text('{"broken":true}')
    p = subprocess.run([str(python), '-m', 'workflow_sim.cli', 'workflow_sim.examples.retry:build', '--duration', '10', '--inputs', 'broken.json'], cwd=root, env=env, capture_output=True, text=True)
    assert p.returncode == 1 and json.loads(p.stdout)['outcome'] == 'ASSERTION_FAILED'
    v = subprocess.run([str(python), '-m', 'workflow_sim.cli', 'verify', 'workflow_sim.examples.retry:build', '--duration', '10', '--broken-inputs', 'broken.json', '--schedules', '3'], cwd=root, env=env, check=True, capture_output=True, text=True)
    assert json.loads(v.stdout)['verdict'] == 'CERTIFIED', v.stdout
    subprocess.run([str(python), '-c', "import importlib.util, importlib.metadata, workflow_sim; assert workflow_sim.__version__ == importlib.metadata.version('workflow-sim'); assert importlib.util.find_spec('jobs') is None; assert importlib.util.find_spec('pytest') is None; assert importlib.util.find_spec('celery') is None"], cwd=root, env=env, check=True)
    # Install the optional [celery] extra and verify the Celery example passes and catches its broken control.
    subprocess.run(['uv', 'pip', 'install', '--python', str(python), f'{wheel.resolve()}[celery]'], check=True)
    p = subprocess.run([str(python), '-m', 'workflow_sim.cli', 'workflow_sim.examples.celery_retry:build', '--duration', '12'], cwd=root, env=env, check=True, capture_output=True, text=True)
    result = json.loads(p.stdout)
    assert result['outcome'] == 'PASS', result
    assert all(c['actual'] == c['expected'] for c in result['evidence']['checks'])
    p_bad = subprocess.run([str(python), '-m', 'workflow_sim.cli', 'workflow_sim.examples.celery_retry:build', '--duration', '12', '--inputs', 'broken.json'], cwd=root, env=env, capture_output=True, text=True)
    assert p_bad.returncode == 1 and json.loads(p_bad.stdout)['outcome'] == 'ASSERTION_FAILED'
print('Clean wheel: minimal no-Celery examples + verify() CERTIFIED; [celery] extra example PASS + broken rejected; no application/test dependencies')
