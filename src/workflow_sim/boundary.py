"""Boundary honesty checks for the worker (Stage 1).

* ``declare(...)``: an adapter may name a live local service it deliberately
  uses (a disposable Postgres, say). Python-level connections to it pass the
  guard and it is recorded in the ledger. Runs that use one are not hermetic;
  the evidence says so instead of hiding it.
* ``SocketAudit``: C extensions (libpq, some Redis/gRPC clients) open sockets
  without Python's ``socket`` module, so the guard never sees them. On Linux a
  background sampler reads ``/proc/self/fd`` and ``/proc/net/{tcp,tcp6,unix}``
  and reports every connected socket that was not open before the adapter
  loaded and is not a declared boundary. Elsewhere the audit is a no-op.
* ``LuaWatch``: fakeredis silently drops scripting when ``lupa`` is missing, so
  EVAL-based locks fail and apps that swallow the error can PASS wrongly. Script
  calls on a fakeredis client without lupa are counted and reported.
"""
from __future__ import annotations

import importlib.util
import os
import socket
import sys
import threading
import time
from typing import Optional

_declared: list[dict] = []


def declare(name: str, *, host: Optional[str] = None, port: Optional[int] = None,
            path: Optional[str] = None) -> dict:
    if not name or not (path or (host and port)):
        raise ValueError('declare_boundary needs a name and host+port or a unix path')
    entry = {'name': name, 'host': host, 'port': int(port) if port else None, 'path': path,
             'addresses': _resolve(host) if host else []}
    _declared.append(entry)
    return entry


def declared() -> list[dict]:
    return list(_declared)


def _resolve(host: str) -> list[str]:
    if host in ('localhost',):
        return ['127.0.0.1', '::1']
    return [host]


def allows(address) -> bool:
    """Is a Python-level connect/DNS target a declared boundary?"""
    if isinstance(address, str):  # getaddrinfo host or unix path
        return any(address in (d['host'], d['path']) or address in d['addresses'] for d in _declared)
    if isinstance(address, tuple) and len(address) >= 2:
        host, port = address[0], address[1]
        return any(d['port'] == port and (host == d['host'] or host in d['addresses']) for d in _declared)
    return False


# -- socket audit ---------------------------------------------------------------
def _hexaddr(field: str) -> tuple[str, int]:
    addr, port = field.split(':')
    port = int(port, 16)
    if len(addr) == 8:
        ip = socket.inet_ntop(socket.AF_INET, bytes.fromhex(addr)[::-1])
    else:
        raw = bytes.fromhex(addr)
        ip = socket.inet_ntop(socket.AF_INET6, b''.join(raw[i:i + 4][::-1] for i in range(0, 16, 4)))
        if ip.startswith('::ffff:'):
            ip = ip[7:]
    return ip, port


def _socket_inodes() -> set[str]:
    out = set()
    try:
        for fd in os.listdir('/proc/self/fd'):
            try:
                link = os.readlink(f'/proc/self/fd/{fd}')
            except OSError:
                continue
            if link.startswith('socket:['):
                out.add(link[8:-1])
    except OSError:
        pass
    return out


def _peer_table() -> dict[str, str]:
    table = {}
    for name in ('tcp', 'tcp6'):
        try:
            rows = open(f'/proc/self/net/{name}').read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            parts = row.split()
            if len(parts) < 10 or parts[3] not in ('01', '02'):  # ESTABLISHED, SYN_SENT
                continue
            ip, port = _hexaddr(parts[2])
            table[parts[9]] = f'tcp {ip}:{port}'
    try:
        for row in open('/proc/self/net/unix').read().splitlines()[1:]:
            parts = row.split()
            if len(parts) >= 8 and parts[-1].startswith('/'):
                table[parts[6]] = f'unix {parts[-1]}'
    except OSError:
        pass
    return table


class SocketAudit:
    def __init__(self, interval: float = 0.2):
        self.enabled = (sys.platform.startswith('linux') and os.path.isdir('/proc/self/fd')
                        and os.environ.get('WORKFLOW_SIM_SOCKET_AUDIT', '1') != '0')
        self.baseline = _socket_inodes() if self.enabled else set()
        self.seen: dict[str, str] = {}
        self.interval = interval
        self._stop = threading.Event()
        self._thread = None

    def sample(self) -> None:
        if not self.enabled:
            return
        inodes = _socket_inodes() - self.baseline
        if not inodes:
            return
        peers = _peer_table()
        for inode in inodes:
            if inode in peers and inode not in self.seen:
                self.seen[inode] = peers[inode]

    def start(self) -> None:
        if not self.enabled:
            return
        def loop():
            while not self._stop.wait(self.interval):
                self.sample()
        self._thread = threading.Thread(target=loop, name='workflow-sim-socket-audit', daemon=True)
        self._thread.start()

    def findings(self) -> tuple[list[str], list[str]]:
        """(undeclared, declared) socket descriptions seen during the run."""
        self.sample()
        self._stop.set()
        undeclared, used = [], []
        for desc in sorted(set(self.seen.values())):
            kind, target = desc.split(' ', 1)
            if kind == 'tcp':
                host, port = target.rsplit(':', 1)
                hit = allows((host, int(port)))
            else:
                hit = allows(target)
            (used if hit else undeclared).append(desc)
        return undeclared, used


# -- fakeredis Lua --------------------------------------------------------------
class LuaWatch:
    METHODS = ('eval', 'evalsha', 'eval_ro', 'evalsha_ro', 'script_load', 'register_script')

    def __init__(self):
        self.calls = 0
        self.active = (importlib.util.find_spec('fakeredis') is not None
                       and importlib.util.find_spec('lupa') is None)
        if not self.active:
            return
        try:
            from redis.commands import core  # noqa: PLC0415
        except ImportError:
            self.active = False
            return
        for cls_name in ('ScriptCommands', 'AsyncScriptCommands'):
            cls = getattr(core, cls_name, None)
            if cls is None:
                continue
            for meth in self.METHODS:
                orig = cls.__dict__.get(meth)
                if orig is not None:
                    setattr(cls, meth, self._wrap(orig))

    def _wrap(self, orig):
        watch = self

        def wrapped(client, *a, **kw):
            if any(c.__module__.startswith('fakeredis') for c in type(client).__mro__):
                watch.calls += 1
            return orig(client, *a, **kw)
        wrapped.__wrapped__ = orig
        return wrapped

    def finding(self) -> Optional[str]:
        if self.active and self.calls:
            return (f'fakeredis has no Lua engine (lupa is not installed): {self.calls} script call(s) '
                    '(EVAL/EVALSHA/script_load/register_script) could not run, so Lua-based locks and '
                    'scripts were skipped or failed. Install lupa.')
        return None


# -- ctypes.util.find_library without subprocesses ---------------------------------
def patch_find_library() -> None:
    """ctypes.util.find_library shells out to ldconfig/gcc on Linux. Replace it with
    a read-only directory search so harmless library probes don't trip the
    subprocess guard."""
    if not sys.platform.startswith('linux'):
        return
    import ctypes.util as cu  # noqa: PLC0415
    import glob  # noqa: PLC0415
    import platform  # noqa: PLC0415
    arch = platform.machine()
    dirs = [d for d in os.environ.get('LD_LIBRARY_PATH', '').split(':') if d] + [
        '/lib', '/usr/lib', '/lib64', '/usr/lib64', '/usr/local/lib',
        f'/lib/{arch}-linux-gnu', f'/usr/lib/{arch}-linux-gnu']
    prefix = os.path.join(sys.prefix, 'lib')

    def find_library(name):
        for d in [prefix] + dirs:
            for pattern in (f'lib{name}.so', f'lib{name}.so.*', f'{name}.so'):
                hits = sorted(glob.glob(os.path.join(d, pattern)))
                if hits:
                    return os.path.basename(hits[0])
        return None
    cu.find_library = find_library


def pin_uuid_node(seed: int) -> None:
    """uuid1()/getnode() probe the MAC address by running ip/ifconfig/arp. Give
    them a deterministic, locally administered node instead (multicast bit set,
    as RFC 4122 asks for a random node)."""
    import random as _random  # noqa: PLC0415
    import uuid as _uuid  # noqa: PLC0415
    _uuid._node = _random.Random(f"node:{seed}").getrandbits(48) | (1 << 40)
