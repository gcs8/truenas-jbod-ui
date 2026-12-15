from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from pydantic import SecretStr

# Must precede admin_service.main, which builds its app at import time.
from tests.admin_test_env import ADMIN_TEST_PUBLIC_ORIGIN
from admin_service.config import AdminSettings
from admin_service.main import create_app
from admin_service.route_support import annotate_runtime_versions, project_runtime_observation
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
                    self.assertEqual([c["lifecycle_label"] for c in payload["containers"]], ["Unknown"] * 3)
                    self.assertNotIn("stopped", json.dumps(payload).lower())
                    self.assertNotIn("private path", json.dumps(payload))

    def test_kubernetes_defaults_overrides_and_control_boundary(self) -> None:
        env = {"KUBERNETES_SERVICE_HOST": "cluster.example.test", "POD_NAME": "sample-0", "NODE_NAME": " "}
        with patch.dict(os.environ, env, clear=True), patch("socket.create_connection", side_effect=TimeoutError) as dial:
            service = self._runtime()
            payload = project_runtime_observation(annotate_runtime_versions(service.status_payload(), {}))
            self.assertEqual(payload["mode"], "kubernetes")
            self.assertEqual(payload["pod"], {"name": "sample-0"})
            self.assertCountEqual([c.args[0] for c in dial.call_args_list], [("127.0.0.1", p) for p in (8000, 8001, 8002)])
            with patch("pathlib.Path.exists", return_value=True):
                self.assertTrue(service.available)
                os.environ["ADMIN_RUNTIME"] = "kubernetes"
                del os.environ["KUBERNETES_SERVICE_HOST"]
                service = self._runtime(container_history_livez_url="http://history.example.test:9001/livez")
                self.assertFalse(service.available)
                with self.assertRaises(DockerRuntimeError):
                    service.restart_container("ui")
                service.status_payload()
                self.assertIn(("history.example.test", 9001), [c.args[0] for c in dial.call_args_list])

    def test_socketless_probes_are_bounded_gets_and_do_not_follow_redirects(self) -> None:
        valid = b'{"status":"ok","version":"1.2.3"}'
        for status, body, expected in (
            (200, valid, "Up"), (503, b"", "Down"), (302, b"", "Unknown"),
            (200, b"not JSON", "Unknown"), (200, valid + b" " * 65536, "Unknown"),
        ):
            response = io.BytesIO(f"HTTP/1.1 {status} Test\r\nLocation: http://other.example.test/\r\n\r\n".encode() + body)
            sock = MagicMock()
            sock.makefile.return_value = response
            response.read = MagicMock(wraps=response.read)
            with self.subTest(status=status, length=len(body)), patch.dict(os.environ, {}, clear=True), patch(
                "socket.create_connection", return_value=sock
            ) as dial:
                service = self._runtime()
                service.managed_containers = {"ui": service.managed_containers["ui"]}
                runtime = project_runtime_observation(annotate_runtime_versions(service.status_payload(), {}))
                card, = runtime["containers"]
                self.assertEqual(card["lifecycle_label"], expected)
                self.assertEqual(card["running_version"], "1.2.3" if expected == "Up" else None)
                self.assertGreaterEqual(card["response_ms"], 0)
                self.assertFalse(card["can_restart"])
                self.assertEqual([c.args[0] for c in dial.call_args_list], [("enclosure-ui", 8000)])
                self.assertTrue(sock.sendall.call_args.args[0].startswith(b"GET /livez HTTP/"))
                if status == 200:
                    self.assertLessEqual(sum(c.args[0] for c in response.read.call_args_list), 16385)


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
