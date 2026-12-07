"""Adapter authoring API. Instances are owned by one worker process."""
from __future__ import annotations

import inspect
import json
import math
from datetime import timedelta
from pathlib import Path
from .contracts import encode, json_value, jsonable
from . import runtime


class Context:
    def __init__(self, engine, inputs: dict, project_dir: Path, scratch_dir: Path):
        self.engine = engine
        self.inputs = inputs
        self.project_dir = project_dir
        self.scratch_dir = scratch_dir
        self._checks = []
        self._labels = set()
        self._cleanups = []

    def at(self, seconds: float, label: str, callback):
        """Schedule a sync or async callback at seconds since the scenario start."""
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
            raise ValueError('event time must be finite nonnegative seconds')
        if not isinstance(label, str) or not label or label in self._labels:
            raise ValueError('event labels must be nonempty and unique')
        if not callable(callback):
            raise ValueError('callback must be callable')
        self._labels.add(label)
        def invoke():
            result = callback()
            if inspect.isawaitable(result):
                return runtime.run_coro_sync(result)
            return result
        self.engine.at(self.engine.start + timedelta(seconds=seconds), 'scenario', label, invoke)

    def expect(self, name: str, actual, expected):
        """Register an exact JSON assertion evaluated after the run horizon."""
        if not isinstance(name, str) or not name or any(c[0] == name for c in self._checks):
            raise ValueError('check names must be nonempty and unique')
        if not callable(actual):
            raise ValueError('actual must be a callable reading final observable state')
        expected = jsonable(expected, f'expect[{name!r}].expected')
        self._checks.append((name, actual, json.loads(encode(expected))))

    def record(self, event: str, /, **data):
        """Add a causally attributed event; only JSON data is accepted."""
        if not isinstance(event, str) or not event:
            raise ValueError('event must be a nonempty string')
        data = jsonable(data, f'record[{event!r}]')
        self.engine.ledger.add('application', event, data=data)

    def cleanup(self, fn):
        """Run ``fn()`` after checks are evaluated (outside the evidence)."""
        if not callable(fn):
            raise ValueError('cleanup needs a callable')
        self._cleanups.append(fn)

    def _run_cleanups(self):
        errors = []
        for fn in reversed(self._cleanups):
            try:
                fn()
            except Exception as exc:  # noqa: BLE001 - reported, never changes the verdict
                errors.append(f'{type(exc).__name__}: {exc}')
        return errors

    def declare_boundary(self, name: str, *, host=None, port=None, path=None):
        """Allow and record a live local service this run deliberately uses (for
        example a disposable Postgres). The run is then not hermetic: the ledger
        says which service, and undeclared live sockets are reported UNSUPPORTED."""
        from . import boundary  # noqa: PLC0415
        entry = boundary.declare(name, host=host, port=port, path=path)
        self.engine.ledger.add('boundary', 'declared_boundary',
                               data={k: entry[k] for k in ('name', 'host', 'port', 'path')})
        return entry

    def _evaluate(self):
        checks = []
        from . import diagnostics  # noqa: PLC0415
        for name, actual, expected in self._checks:
            try:
                value = jsonable(actual(), f'expect[{name!r}].actual')
            except Exception as exc:  # noqa: BLE001
                # A check that raises keeps the rest of the evidence: the run is
                # HARNESS_ERROR (a check is adapter code) with every other check,
                # the ledger and this traceback.
                self.engine._async_failures.append({
                    'kind': 'check', 'label': name, 'error': f'{type(exc).__name__}: {exc}',
                    'traceback': diagnostics.trim(exc)})
                value = {'check_raised': f'{type(exc).__name__}: {exc}'}
            checks.append({'name': name, 'actual': json.loads(encode(value)), 'expected': expected})
        return checks
