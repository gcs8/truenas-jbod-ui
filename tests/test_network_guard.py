"""The guard itself: other machines are out of reach, this one is not."""

import contextlib
import os
import re
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import tests

# Every way to dial outside a test's own run, each next to an innocent test.
LATE = '''
import asyncio, socket, threading, unittest

def dial(name):
    try:
        socket.getaddrinfo(name + ".example.test", 22)
    except OSError:
        pass

go, done = threading.Event(), threading.Event()

class A(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dial("set-up-class")
    @classmethod
    def tearDownClass(cls):
        dial("tear-down-class")
    def test_starts_a_thread(self):
        threading.Thread(target=lambda: (go.wait(9), dial("late-thread"), done.set())).start()

class B(unittest.TestCase):
    def test_innocent(self):
        go.set()
        self.assertTrue(done.wait(9))

class C(unittest.IsolatedAsyncioTestCase):
    async def test_leaves_a_task(self):
        async def linger():
            try:
                await asyncio.sleep(99)
            finally:
                dial("lingering-task")
        self.task = asyncio.create_task(linger())
        await asyncio.sleep(0)
'''


def _outcome(body) -> unittest.TestResult:
    result = unittest.TestResult()
    type("Inner", (unittest.TestCase,), {"runTest": lambda self: body()})().run(result)
    return result


class NetworkGuardTests(unittest.TestCase):
    def test_a_swallowed_attempt_still_fails_its_test_and_names_the_target(self) -> None:
        def dial():
            with socket.socket() as client:
                client.settimeout(1)
                client.connect_ex(("192.0.2.1", 22))

        def send():
            with socket.socket(type=socket.SOCK_DGRAM) as client:
                client.sendto(b"x", ("198.51.100.1", 9))

        for body, target in (
            (dial, "192.0.2.1 port 22"),
            (lambda: socket.create_connection(("2001:db8::1", 22), 1), "2001:db8::1 port 22"),
            (send, "198.51.100.1 port 9"),
            (lambda: socket.getaddrinfo("nas.example.test", 22), "lookup of nas.example.test"),
            (lambda: socket.gethostbyname_ex("nas.example.test"), "lookup of nas.example.test"),
            (lambda: socket.getfqdn("192.0.2.1"), "lookup of 192.0.2.1"),
            (lambda: socket.getnameinfo(("192.0.2.1", 22), 0), "lookup of 192.0.2.1"),
        ):
            def swallowing(body=body):
                try:
                    body()
                except OSError:
                    pass

            with self.subTest(target=target):
                result = _outcome(swallowing)
                self.assertEqual(len(result.failures), 1, result.errors)
                self.assertRegex(result.failures[0][1], re.escape(target) + r" at tests.test_network_guard\.py:\d+")
        self.assertEqual(tests.attempts, [])

    def test_loopback_and_unix_sockets_work(self) -> None:
        def local():
            with socket.create_server(("127.0.0.1", 0)) as server:
                socket.create_connection(("127.0.0.1", server.getsockname()[1]), 5).close()
            for name in ("localhost", "LocalHost."):
                # The guard must let the lookup through; whether a machine without DNS knows the name is its own affair.
                with contextlib.suppress(socket.gaierror):
                    socket.getaddrinfo(name, None)
            for end in socket.socketpair():
                end.close()

        self.assertTrue(_outcome(local).wasSuccessful())

    def test_an_attempt_that_no_test_reported_fails_the_run_and_no_innocent_test(self) -> None:
        shard = (
            "import sys; from pathlib import Path; from scripts.run_test_shard import run_shard; "
            "sys.exit(run_shard('1', shards={'1': ('test_late',)}, tests_dir=Path(sys.argv[1])))"
        )
        with tempfile.TemporaryDirectory() as folder:
            environment = os.environ | {"PYTHONPATH": os.pathsep.join((str(tests.ROOT), folder))}
            for name, command, source in (
                ("unittest", ("-m", "unittest", "test_late"), "import tests\n" + LATE),
                ("shard", ("-c", shard, folder), LATE),
            ):
                with self.subTest(runner=name):
                    (Path(folder) / "test_late.py").write_text(source, encoding="utf-8")
                    run = subprocess.run((sys.executable, "-B", *command), cwd=tests.ROOT, env=environment,
                                         capture_output=True, text=True, timeout=60, check=False)
                    self.assertEqual(run.returncode, 1, run.stderr)
                    self.assertRegex(run.stderr, r"Ran 3 tests in .*\n\nOK\n")
                    for target, owner in (("set-up-class", "before the first test"), ("tear-down-class", "after "),
                                          ("late-thread", "test_late.A.test_starts_a_thread"), ("lingering-task", "after ")):
                        self.assertRegex(run.stderr, rf"lookup of {target}\.example\.test at .*test_late\.py:\d+ \({owner}")
