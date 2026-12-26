"""No test may reach another machine.

A stubbed client is not enough: one changed line can make a test dial the
address in its fixture for real. Loopback and Unix sockets work as usual. Any
other connect, datagram or name lookup is stopped, and the test fails even if
the code under test handles the error. An attempt that no test reported, such
as one from ``setUpClass`` or a late thread, fails the whole run at its end.

Importing the package installs this: ``python -m unittest tests.test_x`` does so
by itself, ``scripts/run_test_shard.py`` for the CI shards. Child processes, and
a discovery of one file that never imports ``tests``, are not covered.
"""

from __future__ import annotations

import atexit
import errno
import ipaddress
import os
import socket
import sys
import threading
import traceback
import unittest
from pathlib import Path

INTERNET = (socket.AF_INET, socket.AF_INET6)
ROOT = Path(__file__).resolve().parents[1]
OURS = tuple(str(ROOT / name) + os.sep for name in ("tests", "app", "admin_service", "history_service"))
ADVICE = "Stub the connection or use a server on 127.0.0.1."
attempts: list[tuple[str, str]] = []  # Whose it was, and what with the line it came from.


def _owner() -> str:
    """The test that runs in this thread, or that ran when the thread was started."""
    return getattr(threading.current_thread(), "network_guard_owner", "before the first test")


def _record(what: str) -> None:
    stack = ((frame.f_code.co_filename, line) for frame, line in traceback.walk_stack(sys._getframe()))
    places = [f"{file}:{line}" for file, line in stack if file != __file__]
    place = next((place for place in places if place.startswith(OURS)), places[0])
    attempts.append((_owner(), f"{what} at {place.removeprefix(str(ROOT) + os.sep)}"))


def _address(host: object) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(str(host).split("%")[0])
    except ValueError:
        return None


def _is_local(host: object) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host in (None, "") or str(host).lower().removesuffix(".") == "localhost":
        return True
    address = _address(host)
    address = getattr(address, "ipv4_mapped", None) or address
    return address is not None and (address.is_loopback or address.is_unspecified)


def _guard_socket(name: str, address_of) -> None:
    original = getattr(socket.socket, name, None)
    if original is None:  # sendmsg on Windows
        return

    def guarded(self, *args):
        address = address_of(args)
        if self.family in INTERNET and address is not None and not _is_local(address[0]):
            _record(f"{name} to {address[0]} port {address[1]}")
            raise OSError(errno.ENETUNREACH, "Blocked by tests/__init__.py")
        return original(self, *args)

    setattr(socket.socket, name, guarded)


def _guard_lookup(name: str, *, by_address: bool) -> None:
    original = getattr(socket, name)

    def guarded(host, *args, **kwargs):
        target = host[0] if isinstance(host, tuple) else host  # getnameinfo
        if not _is_local(target) and (by_address or _address(target) is None):
            _record(f"lookup of {target}")
            raise socket.gaierror(socket.EAI_NONAME, "Blocked by tests/__init__.py")
        return original(host, *args, **kwargs)

    setattr(socket, name, guarded)


def _report() -> None:
    mine = [attempt for attempt in attempts if attempt[0] == _owner()]
    for attempt in mine:
        attempts.remove(attempt)
    if mine:
        blocked = ", ".join(sorted({what for _, what in mine}))
        raise AssertionError(f"This test tried to reach another machine: {blocked}. {ADVICE}")


def _fail_run() -> None:
    """Python runs this last, after it waited for the threads. Both runners end here."""
    if attempts:
        print("FAILED: code outside a running test tried to reach another machine.", ADVICE, file=sys.stderr)
        for owner, what in attempts:
            print(f"  {what} ({owner})", file=sys.stderr)
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(1)  # The exit status can't be changed in another way here.


def _install() -> None:
    if getattr(unittest.TestCase.run, "guards_network", False):
        return
    for name in ("connect", "connect_ex"):
        _guard_socket(name, lambda args: args[0])
    _guard_socket("sendto", lambda args: args[-1])
    _guard_socket("sendmsg", lambda args: args[3] if len(args) > 3 else None)
    for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex"):
        _guard_lookup(name, by_address=False)
    for name in ("gethostbyaddr", "getnameinfo"):
        _guard_lookup(name, by_address=True)
    run, start = unittest.TestCase.run, threading.Thread.start

    def guarded_run(self, result=None):
        thread, outer = threading.current_thread(), _owner()
        thread.network_guard_owner = self.id()
        # Registered first, so it runs last, after the test's own cleanups.
        self.addCleanup(_report)
        try:
            return run(self, result)
        finally:
            nested = not outer.startswith(("after ", "before "))
            thread.network_guard_owner = outer if nested else f"after {self.id()}"

    def guarded_start(self):
        self.network_guard_owner = _owner()
        return start(self)

    guarded_run.guards_network = True
    unittest.TestCase.run, threading.Thread.start = guarded_run, guarded_start
    atexit.register(_fail_run)


_install()
