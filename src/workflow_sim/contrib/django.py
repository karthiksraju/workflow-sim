"""Fresh Django databases per run (Stage 1).

``sqlite_database(ctx)``: migrate once into a template keyed by the hash of
every installed app's migration files, then give each run its own copy. Later
runs skip migrations entirely. Use for apps that run on SQLite.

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


def sqlite_database(ctx, *, settings_module=None, aliases=('default',), cache_dir=None) -> str:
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
        from django.core.management import call_command  # noqa: PLC0415
        call_command('migrate', interactive=False, verbosity=0, run_syncdb=True)
        connections.close_all()
        tmp = template.with_suffix('.tmp')
        shutil.copyfile(db, tmp)
        os.replace(tmp, template)
        ctx.record('django_template_built', template=template.name)
    else:
        connections.close_all()
        shutil.copyfile(template, db)
        ctx.record('django_template_copied', template=template.name)
    return str(db)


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
        settings.DATABASES[alias] = {**settings.DATABASES.get(alias, {}), 'ENGINE': 'django.db.backends.postgresql',
                                     'NAME': name, 'HOST': host, 'PORT': int(port), 'USER': user,
                                     'PASSWORD': password}
    django.setup()

    def drop():
        from django.db import connections  # noqa: PLC0415
        connections.close_all()
        with psycopg.connect(**dsn) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    ctx.cleanup(drop)
    ctx.record('postgres_clone', database=name, template=template)
    return name
