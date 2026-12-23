"""No test may reach another machine.

A stubbed client is not enough: one changed line can make a test dial the
address in its fixture for real. Loopback and Unix sockets work as usual. Any
other connect, datagram or name lookup is stopped, and the test fails even if
the code under test handles the error.

Importing the package installs this: ``python -m unittest tests.test_x`` does so
by itself, ``scripts/run_test_shard.py`` for the CI shards. Child processes, and
a discovery of one file that never imports ``tests``, are not covered.
"""

from __future__ import annotations

import errno
import ipaddress
import socket
import unittest

INTERNET = (socket.AF_INET, socket.AF_INET6)
attempts: list[str] = []


def _is_local(host: object) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host in (None, "", "localhost"):
        return True
    try:
        address = ipaddress.ip_address(str(host).split("%")[0])
    except ValueError:
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    return address.is_loopback or address.is_unspecified


def _is_address(host: object) -> bool:
    try:
        ipaddress.ip_address(str(host).split("%")[0])
    except ValueError:
        return False
    return True


def _guard_socket(name: str, address_of) -> None:
    original = getattr(socket.socket, name, None)
    if original is None:  # sendmsg on Windows
        return

    def guarded(self, *args):
        address = address_of(args)
        if self.family in INTERNET and address is not None and not _is_local(address[0]):
            attempts.append(f"{name} to {address[0]} port {address[1]}")
            raise OSError(errno.ENETUNREACH, "Blocked by tests/__init__.py")
        return original(self, *args)

    setattr(socket.socket, name, guarded)


def _guard_lookup(name: str) -> None:
    original = getattr(socket, name)

    def guarded(host, *args, **kwargs):
        if not _is_local(host) and not _is_address(host):
            attempts.append(f"lookup of {host}")
            raise socket.gaierror(socket.EAI_NONAME, "Blocked by tests/__init__.py")
        return original(host, *args, **kwargs)

    setattr(socket, name, guarded)


def _report() -> None:
    if attempts:
        blocked = ", ".join(sorted(set(attempts)))
        attempts.clear()
        raise AssertionError(
            f"This test tried to reach another machine: {blocked}. Stub the connection or use a server on 127.0.0.1."
        )


def _install() -> None:
    if getattr(unittest.TestCase.run, "guards_network", False):
        return
    for name in ("connect", "connect_ex"):
        _guard_socket(name, lambda args: args[0])
    _guard_socket("sendto", lambda args: args[-1])
    _guard_socket("sendmsg", lambda args: args[3] if len(args) > 3 else None)
    for name in ("getaddrinfo", "gethostbyname"):
        _guard_lookup(name)
    run = unittest.TestCase.run

    def guarded_run(self, result=None):
        # Registered first, so it runs last, after the test's own cleanups.
        self.addCleanup(_report)
        return run(self, result)

    guarded_run.guards_network = True
    unittest.TestCase.run = guarded_run


_install()
