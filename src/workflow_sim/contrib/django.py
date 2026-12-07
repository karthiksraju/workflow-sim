"""Fresh Django databases per run (Stage 1).

``sqlite_database(ctx)``: each run gets its own copy of a migrated template,
keyed by the hash of every installed app's migration files. Build the template
once outside the sim (``python -m workflow_sim.contrib.django build-template
--settings mod``). SQLite serializes writers, so it cannot show races between
concurrent requests or tasks; use ``postgres_clone`` for those.

``postgres_clone(ctx, template=..., host=..., port=...)``: for Postgres-only
apps. Declares the server as a boundary (the run is not hermetic, and the
evidence says so), creates ``CREATE DATABASE <fresh> TEMPLATE <template>`` and
points Django at it. Each run starts from the same migrated state, and the copy is
dropped when the run finishes. Migrate the template once yourself.

Call either from ``build(ctx)`` before importing models that query at import.
"""
from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path


def _settings(settings_module):
    if settings_module:
        os.environ['DJANGO_SETTINGS_MODULE'] = settings_module
    from django.conf import settings  # noqa: PLC0415
    return settings


def _migrations_hash() -> str:
    from django.apps import apps  # noqa: PLC0415
    h = hashlib.sha256()
    for cfg in sorted(apps.get_app_configs(), key=lambda c: c.label):
        mig = Path(cfg.path) / 'migrations'
        for f in sorted(mig.glob('*.py')) if mig.is_dir() else []:
            h.update(f'{cfg.label}/{f.name}'.encode())
            h.update(f.read_bytes())
    return h.hexdigest()[:20]


def sqlite_database(ctx, *, settings_module=None, aliases=('default',), cache_dir=None,
                    migrate_in_run=False) -> str:
    """SQLite serializes writers: it cannot show races between concurrent
    requests or tasks (a racing scenario may PASS on buggy code). Use
    postgres_clone for those."""
    import django  # noqa: PLC0415
    settings = _settings(settings_module)
    db = Path(ctx.scratch_dir) / 'db.sqlite3'
    for alias in aliases:
        settings.DATABASES[alias] = {**settings.DATABASES.get(alias, {}),
                                     'ENGINE': 'django.db.backends.sqlite3', 'NAME': str(db),
                                     'TEST': {'NAME': str(db)}}
        for key in ('HOST', 'PORT', 'USER', 'PASSWORD', 'OPTIONS'):
            settings.DATABASES[alias].pop(key, None)
    django.setup()
    cache = Path(cache_dir or Path.home() / '.cache' / 'workflow-sim' / 'django')
    cache.mkdir(parents=True, exist_ok=True)
    template = cache / f"{settings.SETTINGS_MODULE.replace('.', '_')}-{_migrations_hash()}.sqlite3"
    from django.db import connections  # noqa: PLC0415
    if not template.exists():
        if not migrate_in_run:
            raise RuntimeError(
                f'no migrated template {template.name} in {cache}. Build it once outside the sim '
                f'(migrations can take minutes and would count against --wall-timeout):\n'
                f'  python -m workflow_sim.contrib.django build-template --settings {settings.SETTINGS_MODULE}'
                f' --cache-dir {cache} [--path DIR]\n'
                'or pass migrate_in_run=True.')
        _migrate_into(template, db)
    connections.close_all()
    shutil.copyfile(template, db)
    return str(db)


def _migrate_into(template: Path, db: Path) -> None:
    from django.core.management import call_command  # noqa: PLC0415
    from django.db import connections  # noqa: PLC0415
    call_command('migrate', interactive=False, verbosity=0, run_syncdb=True)
    connections.close_all()
    tmp = template.with_suffix('.tmp')
    shutil.copyfile(db, tmp)
    os.replace(tmp, template)


def postgres_clone(ctx, *, template: str, host='127.0.0.1', port=5432, user='postgres',
                   password='', settings_module=None, aliases=('default',), maintenance_db='postgres') -> str:
    import django  # noqa: PLC0415
    import psycopg  # noqa: PLC0415  (psycopg 3)
    ctx.declare_boundary('postgres', host=host, port=int(port))
    name = f"wsim_{ctx.engine.seed}_{os.getpid()}"
    dsn = dict(host=host, port=int(port), user=user, password=password, dbname=maintenance_db,
               autocommit=True)
    with psycopg.connect(**dsn) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}" TEMPLATE "{template}"')
    settings = _settings(settings_module)
    for alias in aliases:
        current = settings.DATABASES.get(alias, {})
        # Keep a project's own Postgres-family backend (custom engines wrap it).
        engine = current.get('ENGINE') if 'postgres' in str(current.get('ENGINE', '')) or \
            str(current.get('ENGINE', '')).endswith(('.postgresql', '.postgis')) else 'django.db.backends.postgresql'
        settings.DATABASES[alias] = {**current, 'ENGINE': engine, 'NAME': name, 'HOST': host,
                                     'PORT': int(port), 'USER': user, 'PASSWORD': password}
    django.setup()

    def drop():
        from django.db import connections  # noqa: PLC0415
        connections.close_all()
        with psycopg.connect(**dsn) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    ctx.cleanup(drop)
    # The clone's name carries the pid; keep it out of the evidence so repeat
    # runs hash alike.
    ctx.record('postgres_clone', template=template)
    return name


def _cli(argv=None) -> int:
    """python -m workflow_sim.contrib.django build-template --settings mod [--cache-dir D] [--path P]"""
    import argparse  # noqa: PLC0415
    import sys  # noqa: PLC0415
    import tempfile  # noqa: PLC0415
    ap = argparse.ArgumentParser(prog='python -m workflow_sim.contrib.django')
    ap.add_argument('command', choices=['build-template'])
    ap.add_argument('--settings', required=True)
    ap.add_argument('--cache-dir')
    ap.add_argument('--path', action='append', default=[])
    a = ap.parse_args(argv)
    for extra in reversed(a.path):
        sys.path.insert(0, extra)
    sys.path.insert(0, os.getcwd())

    class _Ctx:
        scratch_dir = tempfile.mkdtemp(prefix='wsim-django-')
    import django  # noqa: PLC0415
    settings = _settings(a.settings)
    db = Path(_Ctx.scratch_dir) / 'db.sqlite3'
    settings.DATABASES['default'] = {'ENGINE': 'django.db.backends.sqlite3', 'NAME': str(db), 'TEST': {'NAME': str(db)}}
    django.setup()
    cache = Path(a.cache_dir or Path.home() / '.cache' / 'workflow-sim' / 'django')
    cache.mkdir(parents=True, exist_ok=True)
    template = cache / f"{settings.SETTINGS_MODULE.replace('.', '_')}-{_migrations_hash()}.sqlite3"
    _migrate_into(template, db)
    print(template)
    return 0


if __name__ == '__main__':
    raise SystemExit(_cli())
