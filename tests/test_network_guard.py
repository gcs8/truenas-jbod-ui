"""The guard itself: other machines are out of reach, this one is not."""

import socket
import unittest

import tests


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
        ):
            def swallowing(body=body):
                try:
                    body()
                except OSError:
                    pass

            with self.subTest(target=target):
                result = _outcome(swallowing)
                self.assertEqual(len(result.failures), 1, result.errors)
                self.assertIn(target, result.failures[0][1])
        self.assertEqual(tests.attempts, [])

    def test_loopback_and_unix_sockets_work(self) -> None:
        def local():
            with socket.create_server(("127.0.0.1", 0)) as server:
                socket.create_connection(("localhost", server.getsockname()[1]), 5).close()
            for end in socket.socketpair():
                end.close()

        self.assertTrue(_outcome(local).wasSuccessful())
