from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import socket
import threading
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from pydantic import SecretStr

# Must precede admin_service.main, which builds its app at import time.
from tests.admin_test_env import ADMIN_TEST_PUBLIC_ORIGIN
from admin_service.config import AdminSettings, get_admin_settings
from admin_service.main import create_app
from admin_service.route_support import annotate_runtime_versions, build_offline_recovery_state, project_runtime_observation
from admin_service.services import runtime_health
from admin_service.services.runtime_control import DockerRuntimeError, DockerRuntimeService


async def invoke_asgi(
    app,
    path: str,
    *,
    authorization: str | None = None,
    origin: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    messages: list[dict[str, Any]] = []
    request_sent = False

    async def receive() -> dict[str, Any]:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    headers = [(b"host", b"admin.example.test")]
    if authorization is not None:
        headers.append((b"authorization", authorization.encode("ascii")))
    if origin is not None:
        headers.append((b"origin", origin.encode("ascii")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("admin.example.test", 8082),
    }
    await app(scope, receive, send)
    start = next(message for message in messages if message["type"] == "http.response.start")
    body = b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )
    response_headers = {
        key.decode("latin-1").lower(): value.decode("latin-1")
        for key, value in start.get("headers", [])
    }
    return int(start["status"]), response_headers, body


def basic_header(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    return f"Basic {token}"


class RuntimeHealthTests(unittest.TestCase):
    def _runtime(self, **settings):
        return DockerRuntimeService(AdminSettings(docker_socket_path="/nonexistent.sock", **settings))

    def test_missing_or_unreachable_socket_does_not_mean_stopped(self) -> None:
        with patch.dict(os.environ, {}, clear=True), patch("socket.create_connection", side_effect=TimeoutError):
            service = self._runtime()
            for mounted in (False, True):
                with self.subTest(mounted=mounted), patch("pathlib.Path.exists", return_value=mounted), patch.object(
                    service, "_request_json", side_effect=DockerRuntimeError("private path")
                ):
                    payload = annotate_runtime_versions(service.status_payload(), {})
                    self.assertFalse(payload["available"])
                    self.assertEqual([c["lifecycle_label"] for c in payload["containers"]], ["Unknown"] * 3 + ["Not running or not reachable"])
                    self.assertEqual({c["lifecycle_state"] for c in payload["containers"]}, {"unknown"})
                    self.assertNotIn("stopped", json.dumps(payload).lower())
                    self.assertNotIn("private path", json.dumps(payload))

    def test_kubernetes_defaults_overrides_and_control_boundary(self) -> None:
        env = {"KUBERNETES_SERVICE_HOST": "cluster.example.test", "POD_NAME": "sample-0", "NODE_NAME": " "}
        with (patch.dict(os.environ, env, clear=True), patch("pathlib.Path.exists", return_value=True),
              patch("socket.create_connection", side_effect=TimeoutError) as dial):
            service = self._runtime()
            with patch.object(service, "_request_json", side_effect=DockerRuntimeError("unreachable")) as docker:
                payload = project_runtime_observation(annotate_runtime_versions(service.status_payload(), {}))
                docker.assert_not_called()
            self.assertEqual(payload["mode"], "kubernetes")
            self.assertEqual(payload["pod"], {"name": "sample-0"})
            self.assertCountEqual([c.args[0] for c in dial.call_args_list], [("127.0.0.1", p) for p in (8000, 8001, 8002)])
            os.environ["ADMIN_RUNTIME"] = "docker"
            self.assertTrue(service.available)
            os.environ["ADMIN_RUNTIME"] = "kubernetes"
            del os.environ["KUBERNETES_SERVICE_HOST"]
            with patch("socket.socket") as sock, self.assertRaisesRegex(DockerRuntimeError, "Kubernetes manages"):
                service.restart_container("ui")
            sock.assert_not_called()

    def test_real_settings_resolve_shipped_blank_and_custom_urls(self) -> None:
        env = {"KUBERNETES_SERVICE_HOST": "cluster.example.test", "ADMIN_DOCKER_SOCKET_PATH": " ", "ADMIN_PORT": "8082"}
        shipped = {
            "ADMIN_CONTAINER_UI_LIVEZ_URL": "http://enclosure-ui:8000/livez",
            "ADMIN_CONTAINER_HISTORY_LIVEZ_URL": " ",
            "ADMIN_CONTAINER_ADMIN_LIVEZ_URL": "http://127.0.0.1:8002/livez",
        }
        with (
            patch.dict(os.environ, env, clear=True), patch("admin_service.config.Path.mkdir"),
            patch("socket.create_connection", side_effect=TimeoutError) as dial,
        ):
            self.addCleanup(get_admin_settings.cache_clear)
            for urls, ui in [
                ({}, ("127.0.0.1", 8000)), (shipped, ("127.0.0.1", 8000)),
                ({"ADMIN_CONTAINER_UI_LIVEZ_URL": "http://ui.example.test:9000/livez"}, ("ui.example.test", 9000)),
            ]:
                with self.subTest(urls=urls), patch.dict(os.environ, urls):
                    get_admin_settings.cache_clear()
                    service = DockerRuntimeService(get_admin_settings())
                    dial.reset_mock()
                    self.assertEqual(service.status_payload()["mode"], "kubernetes")
                    self.assertCountEqual([c.args[0] for c in dial.call_args_list],
                                          [ui, ("127.0.0.1", 8001), ("127.0.0.1", 8002)])
            os.environ["KUBERNETES_SERVICE_HOST"] = " "
            self.assertEqual(service.mode, "unknown")
            self.assertEqual(self._runtime().mode, "unknown")

    def test_docker_inventory_is_separate_from_health_and_preserves_unknown(self) -> None:
        service = self._runtime()
        with (patch.dict(os.environ, {}, clear=True), patch("pathlib.Path.exists", return_value=True),
              patch.object(service, "_request_json") as inventory, patch("socket.create_connection", side_effect=TimeoutError) as dial):
            inventory.side_effect = DockerRuntimeError("private path")
            with self.assertRaisesRegex(DockerRuntimeError, "Docker"):
                service.running_container_keys()
            dial.assert_not_called()
            failed = project_runtime_observation(annotate_runtime_versions(service.status_payload(), {}))
            self.assertEqual(failed["mode"], "docker")
            self.assertIn("Docker", failed["detail"])
            self.assertNotIn("private path", json.dumps(failed))
            self.assertEqual(project_runtime_observation({"mode": "other"})["detail"],
                             "Docker runtime control is unavailable.")
            inventory.side_effect = None
            inventory.return_value = [{"Names": ["/unrelated"], "State": "running"}]
            dial.reset_mock()
            self.assertFalse(service.status_payload()["available"])
            self.assertEqual(dial.call_count, 3)
            inventory.return_value = [{"Names": ["/" + service.settings.container_ui_name], "State": "exited"}]
            cards = annotate_runtime_versions(service.status_payload(), {})["containers"]
            self.assertEqual([c["lifecycle_label"] for c in cards], ["Down", "Unknown", "Unknown"])
            self.assertNotIn("stopped", json.dumps(cards[1:]).lower())
            inventory.return_value[0]["State"] = "running"
            with patch.object(service, "_probe_running_version", side_effect=AssertionError):
                self.assertEqual(service.running_container_keys(), ["ui"])

    def test_docker_inventory_reports_denials_and_http_errors_without_echoing_the_response(self) -> None:
        service = self._runtime()
        for status in (None, 401, 403, 500):
            with (
                self.subTest(status=status), patch.dict(os.environ, {}, clear=True),
                patch("pathlib.Path.exists", return_value=True),
                patch("admin_service.services.runtime_control.UnixSocketHTTPConnection") as connection,
                patch("socket.create_connection", side_effect=TimeoutError),
            ):
                if status is None:
                    connection.return_value.request.side_effect = PermissionError("private marker")
                else:
                    response = connection.return_value.getresponse.return_value
                    response.status = status
                    response.read.return_value = b"private marker"
                with self.assertLogs("admin_service.services.runtime_control", level="WARNING") as logs:
                    payload = project_runtime_observation(service.status_payload())
                if status == 500:
                    self.assertEqual(payload["detail"], "Docker returned an error.")
                else:
                    self.assertIn("denied access", payload["detail"])
                self.assertNotIn("private marker", json.dumps(payload))
                self.assertIn(str(status or "PermissionError"), logs.output[0])
                self.assertNotIn("private marker", "".join(logs.output))

    def test_busy_workers_are_isolated_and_do_not_delay_refresh_or_shutdown(self) -> None:
        service = self._runtime(container_version_probe_timeout_seconds=0.5)
        release = threading.Event()
        workers = []

        def block(url, timeout):
            if "history" in url:
                workers.append(threading.current_thread())
                release.wait(3)
            return {"status": "up"}

        with patch.dict(os.environ, {}, clear=True), patch.object(runtime_health, "_probe", side_effect=block):
            try:
                for _ in range(3):
                    started = time.monotonic()
                    cards = service.status_payload()["containers"]
                    self.assertLess(time.monotonic() - started, 0.8)
                    self.assertEqual([c["status"] for c in cards], ["up", "unknown", "up", "unknown"])
                self.assertEqual(len(workers), 2)
                self.assertTrue(all(t.daemon for t in workers))
                self.assertIn("progress", cards[1]["status_text"])
            finally:
                release.set()
                for worker in workers:
                    if worker.daemon:
                        worker.join(1)

    def test_the_history_card_says_why_history_is_degraded(self) -> None:
        """/livez only says that History runs; what it says about its own work is in /healthz (#1914)."""
        reason = "No recent FULL backup of history_db verified."
        bodies = {
            "/livez": {"status": "ok", "version": "1.2.3"},
            "/healthz": {"status": "degraded", "detail": reason, "padding": "x" * 20_000},
        }

        def probe(url, timeout, max_body=runtime_health._MAX_BODY, explain=False):
            answers.append(url)
            with patch("socket.create_connection") as dial:
                body = json.dumps(bodies[url[url.rindex("/"):]]).encode()
                dial.return_value.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\n\r\n" + body)
                return real_probe(url, timeout, max_body, explain)

        real_probe = runtime_health._probe
        running = [{"Names": [f"/{name}"], "State": "running", "Status": "Up 2 hours (healthy)"}
                   for name in ("truenas-jbod-ui", "truenas-jbod-history", "truenas-jbod-admin")]
        for docker in (False, True):
            for degraded in (True, False):
                answers: list[str] = []
                bodies["/healthz"]["status"] = "degraded" if degraded else "ok"
                service = self._runtime()
                for container, meta in zip(running, service.managed_containers.values(), strict=True):
                    container["Names"] = [f"/{meta['name']}"]
                with (
                    self.subTest(docker=docker, degraded=degraded), patch.dict(os.environ, {}, clear=True),
                    patch("pathlib.Path.exists", return_value=docker),
                    patch.object(service, "_request_json", return_value=running),
                    patch.object(service, "_probe_running_version", return_value="1.2.3"),
                    patch.object(runtime_health, "_probe", side_effect=probe),
                    # One worker at a time: every probe patches the same socket function.
                    patch.object(runtime_health.threading, "Thread", side_effect=self._inline_thread),
                ):
                    cards = project_runtime_observation(service.status_payload())["containers"]
                    texts = {card["key"]: card["status_text"] for card in cards}
                    lead = "Up 2 hours (healthy)" if docker else "Health check passed."
                    self.assertEqual(
                        texts["history"], f"{lead.rstrip('.')}. History reports a problem: {reason}" if degraded else lead,
                    )
                    self.assertEqual(texts["ui"], lead)
                    self.assertEqual([url for url in answers if url.endswith("/healthz")], ["http://enclosure-history:8001/healthz"])

    def test_the_history_card_reports_503_unreadable_healthz_and_renamed_container(self) -> None:
        """Without Docker control, 503 or unreadable /healthz must not say passed (#1914)."""
        real_probe = runtime_health._probe
        livez_raw = b'HTTP/1.1 200 OK\r\n\r\n{"status":"ok","version":"1.2.3"}'

        def run_socketless(health_raw: bytes | Exception):
            reads: list[int] = []

            def probe(url, timeout, max_body=runtime_health._MAX_BODY, explain=False):
                if url.endswith("/healthz") and isinstance(health_raw, Exception):
                    with patch("socket.create_connection", side_effect=health_raw):
                        return real_probe(url, timeout, max_body, explain)
                raw = livez_raw if url.endswith("/livez") else health_raw
                stream = io.BytesIO(raw)
                stream.close = MagicMock()
                sock = MagicMock()
                sock.makefile.return_value = stream
                with patch("socket.create_connection", return_value=sock):
                    res = real_probe(url, timeout, max_body, explain)
                if url.endswith("/healthz"):
                    reads.append(stream.tell())
                return res

            service = self._runtime()
            service.managed_containers = {"history": service.managed_containers["history"]}
            with (
                patch.dict(os.environ, {}, clear=True),
                patch.object(runtime_health, "_probe", side_effect=probe),
                patch.object(runtime_health.threading, "Thread", side_effect=self._inline_thread),
            ):
                cards = project_runtime_observation(service.status_payload())["containers"]
            return next(card for card in cards if card["key"] == "history"), reads

        reason = "History storage is unavailable; see the service logs."
        body = json.dumps({"status": "down", "detail": f"  {reason}  ", "reason": "startup"}).encode()
        card, _ = run_socketless(b"HTTP/1.1 503 Service Unavailable\r\n\r\n" + body)
        self.assertEqual((card["status"], card["lifecycle_label"]), ("down", "Down"))
        self.assertEqual(card["status_text"], f"History reports a problem: {reason}")
        self.assertNotIn("passed", card["status_text"].lower())

        # Bounded 503 body: an oversized or empty/incomplete 503 never says passed and never reads past the cap.
        oversized = b'HTTP/1.1 503 Service Unavailable\r\n\r\n{"status":"down","detail":"' + b"x" * 300_000 + b'"}'
        card, reads = run_socketless(oversized)
        self.assertEqual(card["status"], "down")
        self.assertNotIn("passed", card["status_text"].lower())
        self.assertLessEqual(reads[0], runtime_health._MAX_HISTORY_BODY + 3 * io.DEFAULT_BUFFER_SIZE)

        for raw in (
            b"HTTP/1.1 503 Service Unavailable\r\n\r\n",
            b'HTTP/1.1 503 Service Unavailable\r\nContent-Length: 500000\r\n\r\n{"detail":"ignored"}',
            b'HTTP/1.1 503 Service Unavailable\r\nContent-Length: 100\r\n\r\n{"status":"down","detail":"cut"}',
            b'HTTP/1.1 503 Service Unavailable\r\nTransfer-Encoding: chunked\r\n\r\n40\r\n{"status":"down","detail":"cut',
            b'HTTP/1.1 503 Service Unavailable\r\n\r\n{"detail":"from a gateway, http://gw.example.test/?token=dummy"}',
            b'HTTP/1.1 503 Service Unavailable\r\n\r\n{"status":"down","detail":"   "}',
        ):
            with self.subTest(raw=raw[:50]):
                card, _ = run_socketless(raw)
                self.assertEqual(card["status"], "down")
                self.assertEqual(card["status_text"], "Health check failed (HTTP 503).")

        # Unreadable /healthz or degraded without a reason never says passed for History as a whole.
        for bad in (
            OSError("refused"),
            b"HTTP/1.1 504 Gateway Timeout\r\n\r\n",
            b"HTTP/1.1 404 Not Found\r\n\r\n",
            b'HTTP/1.1 200 OK\r\n\r\n{"status":"degraded","detail":" "}',
            b"HTTP/1.1 200 OK\r\n\r\nnot json",
        ):
            with self.subTest(bad=bad):
                card, _ = run_socketless(bad)
                self.assertEqual(card["status"], "up")
                self.assertEqual(card["status_text"], "History responded, but did not confirm it is healthy.")

        # Docker mode: when History runs under another container name, still report its own problem.
        service = self._runtime()
        ui_only = [{"Names": [f"/{service.settings.container_ui_name}"], "State": "running", "Status": "Up 1 hour (healthy)"}]
        for response, expected in (
            (b"HTTP/1.1 503 Service Unavailable\r\n\r\n" + body, f"Docker did not find this container. History reports a problem: {reason}"),
            (OSError("refused"), "Docker did not find this container."),
        ):
            with (
                self.subTest(renamed=isinstance(response, bytes)),
                patch.dict(os.environ, {}, clear=True),
                patch("pathlib.Path.exists", return_value=True),
                patch.object(service, "_request_json", return_value=ui_only),
                patch.object(service, "_probe_running_version", return_value="1.2.3"),
                patch("socket.create_connection", side_effect=response if isinstance(response, Exception) else None) as dial,
            ):
                if isinstance(response, bytes):
                    dial.return_value.makefile.return_value = io.BytesIO(response)
                cards = project_runtime_observation(service.status_payload())["containers"]
                history_card = next(item for item in cards if item["key"] == "history")
                self.assertEqual(history_card["status_text"], expected)

    @staticmethod
    def _inline_thread(target, args, daemon):
        thread = MagicMock()
        thread.start.side_effect = lambda: target(*args)
        thread.is_alive.return_value = False
        return thread

    def test_a_slow_history_healthz_does_not_hide_that_history_is_up(self) -> None:
        release = threading.Event()
        workers = []

        def finish() -> None:  # The next test needs the probe slot of this worker.
            release.set()
            for worker in workers:
                worker.join(5)

        self.addCleanup(finish)

        def probe(url, timeout, max_body=0, explain=False):
            if url.endswith("/healthz"):
                workers.append(threading.current_thread())
                release.wait(3)
            return {"status": "up", "status_text": "Health check passed."}

        service = self._runtime(container_version_probe_timeout_seconds=0.3)
        with patch.dict(os.environ, {}, clear=True), patch.object(runtime_health, "_probe", side_effect=probe):
            card = next(card for card in service.status_payload()["containers"] if card["key"] == "history")
            finish()
        self.assertEqual(len(workers), 1)
        self.assertEqual((card["status"], card["status_text"]), ("up", "History responded, but its health check timed out."))

    def test_a_503_counts_at_once_when_its_body_never_arrives(self) -> None:
        service = self._runtime(container_version_probe_timeout_seconds=1.0)
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def answer() -> None:
            peer = server.accept()[0]
            self.addCleanup(peer.close)  # Open until the test ends.
            peer.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 120\r\n\r\n")

        threading.Thread(target=answer, daemon=True).start()
        url = f"http://127.0.0.1:{server.getsockname()[1]}/livez"
        service.managed_containers = {"ui": {**service.managed_containers["ui"], "livez_url": url}}
        with patch.dict(os.environ, {}, clear=True):
            card = next(card for card in service.status_payload()["containers"] if card["key"] == "ui")
        self.assertEqual((card["status"], card["status_text"]), ("down", "Health check failed (HTTP 503)."))

    def test_all_slots_busy_skips_new_connections(self) -> None:
        service = self._runtime(container_version_probe_timeout_seconds=0.1)
        with patch("socket.create_connection") as dial:
            for slot in runtime_health._slots.values():
                for _ in range(2):
                    self.assertTrue(slot.acquire(blocking=False))
                    self.addCleanup(slot.release)
            self.assertEqual([c["status"] for c in service.status_payload()["containers"]], ["unknown"] * 4)
            dial.assert_not_called()

    def test_rejects_unsafe_urls_and_untrustworthy_responses(self) -> None:
        with patch("socket.create_connection", side_effect=OSError) as dial:
            for url in ("file://host.example.test/livez", "http://user@host.example.test/livez"):
                self.assertNotEqual(runtime_health._probe(url, 1).get("status"), "up")
            dial.assert_not_called()
        valid = b'{"status":"ok"}'
        for length, body, expected in [(100, valid, "unknown"), (65536, valid, "unknown"),
                                       (None, b'{"status":"degraded"}', "unknown"),
                                       (None, b'{"status":"ok","version":"<script>"}', "up")]:
            header = f"Content-Length: {length}\r\n" if length else ""
            with self.subTest(length=length, body=body), patch("socket.create_connection") as dial:
                dial.return_value.makefile.return_value = io.BytesIO(f"HTTP/1.1 200 OK\r\n{header}\r\n".encode() + body)
                result = runtime_health._probe("http://ui.example.test/livez", 1)
                self.assertEqual(result.get("status", "unknown"), expected)
                self.assertIsNone(result.get("running_version"))
                self.assertTrue(result.get("status_text"))
                if length:
                    self.assertIn("too large" if length > 16384 else "incomplete", result["status_text"])

    def test_trickling_chunked_response_uses_one_deadline(self) -> None:
        with patch.object(runtime_health, "time") as clock, patch("socket.create_connection") as dial:
            clock.monotonic.return_value = 0.0

            class Trickle(io.BytesIO):
                def readinto1(self, buf):
                    clock.monotonic.return_value += 0.1
                    return super().readinto1(memoryview(buf)[:8])

            dial.return_value.makefile.return_value = Trickle(
                b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nf\r\n{"status":"ok"}\r\n0\r\n\r\n'
            )
            result = runtime_health._probe("http://ui.example.test/livez", 0.7)
            self.assertIn("timed out", result.get("status_text", ""))
            self.assertLess(clock.monotonic(), 0.9)

    def test_kubernetes_auto_stop_recovery(self) -> None:
        now = datetime.now(timezone.utc)
        state = build_offline_recovery_state(expires_at=now, now=now, kubernetes=True)
        self.assertIn("Kubernetes normally restarts", state["next_step"])
        self.assertNotIn("docker", state["next_step"].lower())

    def test_socketless_probes_are_bounded_gets_and_do_not_follow_redirects(self) -> None:
        valid = b'{"status":"ok","version":"1.2.3"}'
        for status, body, expected in (
            (200, valid, "Up"), (503, b"", "Down"), (302, b"", "Unknown"),
            (200, b"not JSON", "Unknown"), (200, valid + b" " * 65536, "Unknown"),
        ):
            response = io.BytesIO(f"HTTP/1.1 {status} Test\r\nLocation: http://other.example.test/\r\n\r\n".encode() + body)
            sock = MagicMock()
            sock.makefile.return_value = response
            response.close = MagicMock()  # Inspect the read position after the HTTPResponse closes.
            with self.subTest(status=status, length=len(body)), patch.dict(os.environ, {}, clear=True), patch(
                "socket.create_connection", return_value=sock
            ) as dial:
                service = self._runtime()
                service.managed_containers = {"ui": service.managed_containers["ui"]}
                runtime = project_runtime_observation(annotate_runtime_versions(service.status_payload(), {}))
                card, scheduler = runtime["containers"]
                self.assertEqual(scheduler["key"], "backup-scheduler")
                self.assertEqual(card["lifecycle_label"], expected)
                self.assertEqual(card["running_version"], "1.2.3" if expected == "Up" else None)
                self.assertGreaterEqual(card["response_ms"], 0)
                self.assertFalse(card["can_restart"])
                self.assertEqual([c.args[0] for c in dial.call_args_list], [("enclosure-ui", 8000)])
                self.assertTrue(sock.sendall.call_args.args[0].startswith(b"GET /livez HTTP/"))
                if status == 200:
                    # Allow a buffered read ahead, but never consume the large body.
                    self.assertLessEqual(response.tell(), 3 * io.DEFAULT_BUFFER_SIZE)


class AdminRuntimeRouteTests(unittest.TestCase):
    def _runtime_service(self) -> MagicMock:
        service = MagicMock()
        service.status_payload.return_value = {
            "available": True,
            "detail": "Docker socket /private/runtime/docker.sock is unavailable.",
            "private_runtime_field": "/private/runtime/config.yaml",
            "containers": [
                {
                    "key": "ui",
                    "name": "truenas-jbod-ui",
                    "label": "Main UI",
                    "description": "Primary read-mostly enclosure UI.",
                    "status": "running",
                    "status_text": "Up (healthy)",
                    "running": True,
                    "health": "healthy",
                    "restart_required": False,
                    "lifecycle_state": "normal",
                    "lifecycle_label": "Normal",
                    "can_stop": True,
                    "can_start": False,
                    "can_restart": True,
                    "running_version": "0.22.0",
                    "version_probe_error": "Version probe failed for http://private-runtime.internal/livez.",
                    "private_container_field": "/private/container/config",
                }
            ],
        }
        return service

    def test_runtime_get_route_returns_a_narrow_fresh_runtime_payload(self) -> None:
        settings = AdminSettings(
            auth_mode="network",
            public_origin=ADMIN_TEST_PUBLIC_ORIGIN,
            auto_stop_seconds=0,
        )
        runtime_service = self._runtime_service()
        release_service = SimpleNamespace(
            snapshot=lambda: {"latest_tag": "v0.22.0", "latest_version": "0.22.0"}
        )
        with (
            patch("admin_service.main.get_admin_settings", return_value=settings),
            patch("admin_service.route_support.get_runtime_service", return_value=runtime_service),
            patch("admin_service.route_support.get_release_status_service", return_value=release_service),
        ):
            app = create_app()
            status, _headers, body = asyncio.run(invoke_asgi(app, "/api/admin/runtime"))

        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(set(payload), {"ok", "runtime"})
        self.assertTrue(payload["ok"])
        runtime = payload["runtime"]
        self.assertEqual(
            set(runtime),
            {"available", "detail", "version_state", "version_detail", "containers"},
        )
        self.assertTrue(runtime["available"])
        container = runtime["containers"][0]
        self.assertEqual(
            set(container),
            {
                "key",
                "name",
                "label",
                "description",
                "status",
                "status_text",
                "running",
                "health",
                "restart_required",
                "lifecycle_state",
                "lifecycle_label",
                "can_stop",
                "can_start",
                "can_restart",
                "running_version",
                "latest_version",
                "release_status",
                "version_sync_state",
                "version_sync_summary",
            },
        )
        self.assertTrue(container["running"])
        serialized = json.dumps(payload)
        self.assertNotIn("/private/", serialized)
        self.assertNotIn("private-runtime.internal", serialized)
        self.assertNotIn("version_probe_error", serialized)
        runtime_service.status_payload.assert_called_once_with()

    def test_runtime_get_route_keeps_basic_auth_and_read_only_origin_boundaries(self) -> None:
        settings = AdminSettings(
            auth_mode="basic",
            auth_username="operator",
            auth_password=SecretStr("runtime-passphrase"),
            public_origin=ADMIN_TEST_PUBLIC_ORIGIN,
            auto_stop_seconds=0,
        )
        runtime_service = self._runtime_service()
        release_service = SimpleNamespace(snapshot=lambda: {})
        with (
            patch("admin_service.main.get_admin_settings", return_value=settings),
            patch("admin_service.route_support.get_runtime_service", return_value=runtime_service),
            patch("admin_service.route_support.get_release_status_service", return_value=release_service),
        ):
            app = create_app()
            unauthenticated, headers, _body = asyncio.run(
                invoke_asgi(app, "/api/admin/runtime")
            )
            authenticated, _headers, _body = asyncio.run(
                invoke_asgi(
                    app,
                    "/api/admin/runtime",
                    authorization=basic_header("operator", "runtime-passphrase"),
                    origin="https://status-reader.example",
                )
            )

        self.assertEqual(unauthenticated, 401)
        self.assertEqual(headers.get("www-authenticate"), 'Basic realm="truenas-jbod-admin"')
        self.assertEqual(authenticated, 200, "GET remains read-only and does not use mutation-origin rejection")
        runtime_service.status_payload.assert_called_once_with()

    def test_runtime_get_route_replaces_unavailable_runtime_detail(self) -> None:
        settings = AdminSettings(
            auth_mode="network",
            public_origin=ADMIN_TEST_PUBLIC_ORIGIN,
            auto_stop_seconds=0,
        )
        runtime_service = MagicMock()
        runtime_service.status_payload.return_value = {
            "available": False,
            "detail": "Docker socket /private/runtime/docker.sock is not mounted.",
            "containers": [],
        }
        release_service = SimpleNamespace(snapshot=lambda: {})
        with (
            patch("admin_service.main.get_admin_settings", return_value=settings),
            patch("admin_service.route_support.get_runtime_service", return_value=runtime_service),
            patch("admin_service.route_support.get_release_status_service", return_value=release_service),
        ):
            app = create_app()
            status, _headers, body = asyncio.run(invoke_asgi(app, "/api/admin/runtime"))

        self.assertEqual(status, 200)
        runtime = json.loads(body)["runtime"]
        self.assertFalse(runtime["available"])
        self.assertEqual(runtime["detail"], "Docker runtime control is unavailable.")
        self.assertNotIn("/private/", json.dumps(runtime))


if __name__ == "__main__":
    unittest.main()
