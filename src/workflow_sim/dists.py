"""Minimal dist-info shims for uninstalled source trees (Stage 1)."""
from __future__ import annotations

import configparser
import importlib.metadata as md
import os
import re
from pathlib import Path


def discover(root: str) -> list[dict]:
    """Name, version and entry points from pyproject.toml / setup.cfg at ``root``
    (or its parent, when --path points at a src/ dir). Dynamic versions become
    0+workflow.sim. setup.py-only projects need an explicit --dist."""
    for base in (Path(root), Path(root).parent):
        spec = _from_pyproject(base / 'pyproject.toml') or _from_setup_cfg(base / 'setup.cfg')
        if spec:
            return [spec]
    return []


def _from_pyproject(path: Path):
    if not path.is_file():
        return None
    import tomllib
    data = tomllib.loads(path.read_text())
    proj = data.get('project') or {}
    name = proj.get('name') or (data.get('tool', {}).get('poetry', {}) or {}).get('name')
    if not name:
        return None
    eps = {group: dict(items) for group, items in (proj.get('entry-points') or {}).items()}
    if proj.get('scripts'):
        eps['console_scripts'] = dict(proj['scripts'])
    return {'name': name, 'version': proj.get('version') or '0+workflow.sim', 'entry_points': eps}


def _from_setup_cfg(path: Path):
    if not path.is_file():
        return None
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(path)
    if not cfg.has_option('metadata', 'name'):
        return None
    version = cfg.get('metadata', 'version', fallback='')
    if not re.fullmatch(r'[0-9][0-9A-Za-z.+-]*', version or ''):
        version = '0+workflow.sim'
    eps = {}
    if cfg.has_section('options.entry_points'):
        for group, raw in cfg.items('options.entry_points'):
            items = {}
            for line in raw.strip().splitlines():
                if '=' in line:
                    k, v = line.split('=', 1)
                    items[k.strip()] = v.strip()
            if items:
                eps[group] = items
    return {'name': cfg.get('metadata', 'name'), 'version': version, 'entry_points': eps}


def write_shims(target: str, specs: list[dict]) -> int:
    made = 0
    for spec in specs:
        name, version = spec['name'], str(spec.get('version') or '0+workflow.sim')
        try:
            md.distribution(name)
            continue  # really installed: keep the real metadata
        except md.PackageNotFoundError:
            pass
        d = Path(target) / f"{re.sub(r'[-.]+', '_', name)}-{version}.dist-info"
        d.mkdir(parents=True, exist_ok=True)
        (d / 'METADATA').write_text(f'Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n')
        eps = spec.get('entry_points') or {}
        if eps:
            (d / 'entry_points.txt').write_text(''.join(
                f'[{g}]\n' + ''.join(f'{k} = {v}\n' for k, v in items.items()) + '\n'
                for g, items in eps.items()))
        made += 1
    return made
