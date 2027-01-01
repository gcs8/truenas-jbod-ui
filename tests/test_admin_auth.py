from __future__ import annotations

import asyncio
import base64
import errno
import json
import os
import re
import tempfile
import unittest
from contextlib import nullcontext, suppress
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml
from pydantic import SecretStr, ValidationError
from fastapi import HTTPException
from fastapi.routing import APIRoute
from starlette.background import BackgroundTask
from starlette.datastructures import Headers
from starlette.responses import Response, StreamingResponse

# Must precede admin_service.main, which builds its app at import time.
from tests.admin_test_env import ADMIN_TEST_PUBLIC_ORIGIN
from admin_service.config import AdminSettings, get_admin_settings
from admin_service.main import create_app
from admin_service.route_support import (
    _basic_auth_matches,
    validate_admin_export_policy,
)
from app import config as app_config
from app.models.domain import DebugBundleExportRequest, SystemBackupExportRequest


MARKER_ALPHA = "correct horse"
MARKER_BRAVO = "wrong"
MARKER_CHARLIE = "sensitive-value"


async def invoke_asgi(
    app,
    path: str,
    *,
    authorization: str | None = None,
    method: str = "GET",
    request_body: bytes = b"",
    origin: str | None = None,
    referer: str | None = None,
    host_header: str = "admin.example.test",
) -> tuple[int, dict[str, str], bytes]:
    messages: list[dict[str, Any]] = []
    request_sent = False

    async def receive() -> dict[str, Any]:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": request_body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    headers = [(b"host", host_header.encode("latin-1"))]
    if request_body:
        headers.append((b"content-type", b"application/json"))
    if authorization is not None:
        headers.append((b"authorization", authorization.encode("ascii")))
    if origin is not None:
        headers.append((b"origin", origin.encode("ascii")))
    if referer is not None:
        headers.append((b"referer", referer.encode("ascii")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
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


def cross_origin_body(opened_at: str, accepted: str) -> bytes:
    detail = (
        f"This page was opened at {opened_at}, but the admin service only accepts changes "
        f"from {accepted}. Open the admin UI at {accepted}, or set ADMIN_PUBLIC_ORIGIN in "
        f".env to {opened_at} and recreate the admin container."
    )
    return json.dumps({"detail": detail}, separators=(",", ":")).encode("utf-8")


def basic_header(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def assert_cross_origin_rejection_body(test_case, body: bytes, opened_at: str, accepted: str) -> None:
    """The rejection detail naming both origins (#434), plus the request correlation id (#418)."""
    payload = json.loads(body)
    test_case.assertIs(payload["ok"], False)
    test_case.assertEqual(payload["detail"], json.loads(cross_origin_body(opened_at, accepted))["detail"])
    test_case.assertRegex(payload["request_id"], r"^[0-9a-f]{32}$")
    test_case.assertEqual(set(payload), {"ok", "detail", "request_id"})


class AdminManagedConfigTests(unittest.TestCase):
    """Settings that Admin does not own, or cannot save (#1863)."""

    WRITERS = (
        "POST system-setup", "DELETE system-setup/example", "POST system-setup/demo",
        "POST profiles", "DELETE profiles/example", "POST runtime-behavior", "PUT backups/policy",
        "POST ssh-keys/generate", "POST tls/import", "POST tls/trust-remote",
        "POST backup/import", "POST backups/example/restore/import",
        "POST runtime/containers/ui/start", "POST runtime/containers/ui/stop", "POST runtime/containers/ui/restart",
    )
    KEPT = (
        "GET backups", "POST tls/inspect", "POST system-setup/preflight", "POST system-setup/bootstrap",
        "POST ssh-keys/trust-host", "POST ssh-keys/check-login", "POST backups/run", "POST backup/inspect", "POST history/purge-orphaned",
        "POST backup/export", "POST debug/export",
    )

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = Path(folder.name) / "config"
        self.config.mkdir()
        self.data = Path(folder.name) / "data"
        self.data.mkdir()
        environment = patch.dict(os.environ, {
            "APP_CONFIG_PATH": str(self.config / "config.yaml"),
            "PATH_LOG_FILE": str(Path(folder.name) / "app.log"),
        })
        environment.start()
        self.addCleanup(environment.stop)
        # The page asks UI and History for their health.
        health = patch("admin_service.services.runtime_health._probe", return_value={"status_text": "Not reachable."})
        health.start()
        self.addCleanup(health.stop)
        self.addCleanup(app_config.get_settings.cache_clear)

    def make_app(self, **settings: Any):
        with patch("admin_service.main.get_admin_settings", return_value=AdminSettings(
            public_origin=ADMIN_TEST_PUBLIC_ORIGIN, **settings,
        )):
            return create_app()

    @staticmethod
    def send(app, action: str, body: bytes = b"", query: bytes = b"", **headers: Any):
        method, path = action.split()

        async def with_query(scope, receive, send):
            await app({**scope, "query_string": query}, receive, send)

        headers.setdefault("origin", ADMIN_TEST_PUBLIC_ORIGIN)
        status, _, answer = asyncio.run(invoke_asgi(
            with_query, f"/api/admin/{path}", method=method, request_body=body, **headers,
        ))
        return status, answer

    def test_managed_settings_refuse_every_writer_and_keep_the_rest(self) -> None:
        for declared in (False, True):
            app = self.make_app(**({"config_source": "managed"} if declared else {}))
            # No real handler may run, even on a regression: every route answers 204.
            for route in app.routes:
                if isinstance(route, APIRoute):
                    route.app = Response(status_code=204)
            pausing = [(action, b"stop_services=" + value) for action in ("POST backup/export", "POST debug/export")
                       for value in (b"true", b"1", b"ON", b"false&stop_services=yes")]
            for action, query in [*((action, b"") for action in self.WRITERS), *pausing]:
                with self.subTest(declared=declared, action=action, query=query):
                    status, answer = self.send(app, action, query=query)
                    if not declared:
                        self.assertEqual(status, 204)
                        continue
                    self.assertEqual(status, 409)
                    payload = json.loads(answer)
                    self.assertEqual(payload["code"], "config_managed")
                    self.assertIn("managed outside Admin", payload["detail"])
                    self.assertRegex(payload["detail"], "Make the change where it is managed|Export without pausing")
            for action in self.KEPT:
                with self.subTest(declared=declared, action=action):
                    self.assertEqual(self.send(app, action, query=b"stop_services=false")[0], 204)

    def test_origin_and_sign_in_are_checked_before_the_managed_refusal(self) -> None:
        app = self.make_app(
            config_source="managed", auth_mode="basic", auth_username="operator", auth_password=SecretStr(MARKER_ALPHA),
        )
        self.assertEqual(self.send(app, "POST profiles")[0], 401)
        signed_in = {"authorization": basic_header("operator", MARKER_ALPHA)}
        self.assertEqual(self.send(app, "POST profiles", origin="https://other.example.test", **signed_in)[0], 403)
        self.assertEqual(self.send(app, "POST profiles", **signed_in)[0], 409)

    @unittest.skipIf(os.name != "posix" or os.geteuid() == 0, "needs a folder that refuses this user")
    def test_a_folder_that_refuses_writes_is_named_and_other_saves_still_work(self) -> None:
        app = self.make_app()
        layout = json.dumps({"label": "Box", "rows": 1, "columns": 4}).encode()
        key = json.dumps({"name": "id_example"}).encode()
        self.config.chmod(0o555)
        self.addCleanup(self.config.chmod, 0o755)
        for action, body in (("POST profiles", layout), ("POST ssh-keys/generate", key)):
            with self.subTest(action=action):
                status, answer = self.send(app, action, body)
                payload = json.loads(answer)
                self.assertEqual((status, payload.get("code")), (409, "config_managed"))
                self.assertIn(f"Admin cannot write to {self.config}, so this was not saved.", payload["detail"])
                self.assertIn("Make that folder writable", payload["detail"])
        # Nothing was turned on: a save whose own folder is writable must go on working.
        with patch.dict(os.environ, {"PATH_PROFILE_FILE": str(self.data / "profiles.yaml")}):
            self.assertEqual(self.send(app, "POST profiles", layout)[0], 200)

    def test_other_file_errors_reach_the_log_and_the_client_as_without_this_feature(self) -> None:
        def fail(error: OSError) -> None:
            raise error

        def broken_download(error: OSError) -> StreamingResponse:
            def chunks():
                yield b"first part"
                raise error
            return StreamingResponse(chunks())

        denied = PermissionError(errno.EACCES, "denied", str(self.config / "config.yaml"))
        dropped = ConnectionResetError("client went away")

        async def broken_file(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            fail(dropped)

        async def raise_before(scope, receive, send):
            fail(denied)

        async def disk_full(scope, receive, send):
            raise OSError(errno.ENOSPC, "full", str(self.config / "config.yaml"))

        cases = {
            "file breaks off": (
                "GET backups/example/download", lambda: broken_file, ("ConnectionResetError", 200)),
            "stream breaks off": (
                "GET backups/example/download", lambda: broken_download(dropped), ("ConnectionResetError", 200)),
            "stream breaks off in a settings action": (
                "POST profiles", lambda: broken_download(denied), ("PermissionError", 200)),
            "cleanup after the answer": (
                "POST profiles", lambda: Response(b"done", background=BackgroundTask(fail, denied)),
                ("PermissionError", 200)),
            "disk full": ("POST profiles", lambda: disk_full, ("NoneType", 500)),
            "refused, but not a settings action": ("POST backups/run", lambda: raise_before, ("NoneType", 500)),
        }

        def outcome(action: str, answer, unchanged: bool):
            with patch("admin_service.main.install_managed_config") if unchanged else nullcontext():
                app = self.make_app()
            for route in app.routes:
                if isinstance(route, APIRoute):
                    route.app = answer()
            method, path = action.split()
            sent: list[dict[str, Any]] = []

            asked = False

            async def receive():
                nonlocal asked
                if asked:  # The client says nothing more.
                    await asyncio.Event().wait()
                asked = True
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                sent.append(message)

            scope = {
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
                "path": f"/api/admin/{path}", "raw_path": b"", "query_string": b"", "client": ("127.0.0.1", 1),
                "server": ("admin.example.test", 8082),
                "headers": [(b"host", b"admin.example.test"), (b"origin", ADMIN_TEST_PUBLIC_ORIGIN.encode())],
            }
            raised = None
            with self.assertLogs(level="WARNING") as logs:
                try:
                    asyncio.run(app(scope, receive, send))
                except Exception as exc:
                    raised = exc
            lines = [(line.name, line.levelname, re.sub(r"[0-9a-f]{32}", "ID", line.getMessage()),
                      line.exc_info[0] if line.exc_info else None) for line in logs.records]
            body = b"".join(message.get("body", b"") for message in sent)
            return type(raised), str(raised), lines, [m.get("status") for m in sent], re.sub(rb"[0-9a-f]{32}", b"ID", body)

        with patch("admin_service.managed_config._folder_refuses_writes", return_value=True):
            for name, (action, answer, expected) in cases.items():
                with self.subTest(name):
                    usual = outcome(action, answer, unchanged=True)
                    self.assertEqual((usual[0].__name__, usual[3][0]), expected)
                    self.assertEqual(outcome(action, answer, unchanged=False), usual)
            # The same refusal before the answer, from a settings action, is the one that is explained.
            self.assertEqual(outcome("POST profiles", lambda: raise_before, unchanged=False)[3][0], 409)

    def test_the_page_says_why_and_offers_no_change(self) -> None:
        def page(app) -> str:
            _, _, answer = asyncio.run(invoke_asgi(app, "/"))
            return answer.decode()

        usual = page(self.make_app())
        self.assertNotIn("managed-config-notice", usual)
        self.assertIn("press Save", usual)
        self.assertIn("<body>", usual)
        with patch("admin_service.managed_config.os.access", return_value=False):
            blocked = page(self.make_app())
        self.assertIn(f"cannot write to <code>{self.config}</code>", blocked)
        self.assertIn("<body>", blocked)
        managed = page(self.make_app(config_source="managed"))
        self.assertIn("managed outside Admin", managed)
        self.assertIn('<body class="settings-managed">', managed)
        self.assertNotIn("press Save", managed)
        # Only these installs can give the main UI a credential that Admin does not see.
        with patch.dict("os.environ", ADMIN_RUNTIME="kubernetes"):
            cluster = page(self.make_app())
        for name, shown, expected in (("compose", usual, False), ("managed", managed, True), ("kubernetes", cluster, True)):
            with self.subTest(name):
                self.assertEqual("are not visible to Admin" in shown, expected)
        # A renamed button must not come back as one that only ever refuses.
        stylesheet = (Path(__file__).parents[1] / "admin_service/static/admin.css").read_text(encoding="utf-8")
        rule = stylesheet.split(".settings-managed :is(", 1)[1].split("{", 1)[0]
        hidden = re.findall(r"#([a-z-]+)", rule)
        self.assertGreater(len(hidden), 10)
        for control in hidden:
            self.assertIn(f'id="{control}"', managed)


class AdminAuthenticationTests(unittest.TestCase):
    def test_validation_errors_keep_guidance_without_credentials(self) -> None:
        settings = AdminSettings(public_origin=ADMIN_TEST_PUBLIC_ORIGIN)
        with patch("admin_service.main.get_admin_settings", return_value=settings):
            app = create_app()

        bootstrap = {
            "platform": "scale", "host": "192.0.2.10", "bootstrap_user": "root",
            "bootstrap_password": MARKER_ALPHA, "bootstrap_sudo_password": MARKER_CHARLIE,
        }
        cases = (
            ("system-setup/bootstrap", bootstrap, ["body"], "Select or provide the SSH key"),
            ("system-setup", {"api_key": [MARKER_ALPHA], "ssh_password": MARKER_CHARLIE},
             ["body", "api_key"], "valid string"),
            ("system-setup/quantastor-nodes", {"api_password": MARKER_ALPHA, "ssh_password": MARKER_CHARLIE},
             ["body", "truenas_host"], "Field required"),
            ("esxi-host-prep/install", {"password": MARKER_ALPHA, "upload_token": MARKER_CHARLIE},
             ["body", "host"], "Field required"),
        )
        for route, payload, location, message in cases:
            with self.subTest(route=route), self.assertLogs(level="DEBUG") as logs:
                status, _, body = asyncio.run(invoke_asgi(
                    app, f"/api/admin/{route}", method="POST", origin=ADMIN_TEST_PUBLIC_ORIGIN,
                    request_body=json.dumps(payload).encode(),
                ))
                self.assertEqual(status, 422)
                errors = json.loads(body)["detail"]
                self.assertTrue(any(e["loc"] == location and message in e["msg"] for e in errors))
                for marker in (MARKER_ALPHA, MARKER_CHARLIE):
                    self.assertNotIn(marker.encode(), body)
                    self.assertNotIn(marker, "\n".join(logs.output))
                for error in errors:
                    self.assertEqual(set(error), {"loc", "msg", "type"})

    def test_network_mode_needs_no_configured_origin_but_rejects_cross_site_browser_mutations(self) -> None:
        settings = AdminSettings()

        self.assertEqual(settings.auth_mode, "network")
        self.assertIsNone(settings.auth_username)
        self.assertIsNone(settings.auth_password)
        self.assertIsNone(settings.public_origin)

        with patch("admin_service.main.get_admin_settings", return_value=settings):
            app = create_app()

        # Reached by IP, which needs no setting (#779).
        host = "192.0.2.10:8082"
        get_status, _headers, _body = asyncio.run(invoke_asgi(app, "/missing", host_header=host))
        headerless_post_status, _headers, _body = asyncio.run(
            invoke_asgi(app, "/missing", method="POST", host_header=host)
        )
        same_origin_post_status, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/missing",
                method="POST",
                origin=f"http://{host}",
                host_header=host,
            )
        )
        cross_site_post_status, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/missing",
                method="POST",
                origin="https://unrelated.example",
                host_header=host,
            )
        )
        self.assertEqual(get_status, 404)
        self.assertEqual(headerless_post_status, 404)
        self.assertEqual(same_origin_post_status, 404)
        self.assertEqual(cross_site_post_status, 403)

    @patch("admin_service.services.runtime_health._probe", return_value={"status_text": "Not reachable."})
    def test_every_kind_of_answer_asks_not_to_be_framed(self, _: Any) -> None:
        settings = AdminSettings(
            auth_mode="basic", public_origin=ADMIN_TEST_PUBLIC_ORIGIN, auth_username="admin", auth_password=MARKER_ALPHA)
        with patch("admin_service.main.get_admin_settings", return_value=settings):
            app = create_app()

        @app.get("/api/admin/broken")
        def broken() -> None:
            raise RuntimeError("synthetic")

        @app.get("/api/admin/own-policy")
        def own_policy() -> Response:
            return Response(headers={"Content-Security-Policy": "default-src 'self'"})

        async def answer(path: str, authorization: str | None, method: str = "GET") -> tuple[int, Headers]:
            sent: list[dict[str, Any]] = []

            async def send(message: dict[str, Any]) -> None:
                sent.append(message)

            async def receive() -> dict[str, Any]:
                return {"type": "http.request", "body": b"", "more_body": False}

            headers = [(b"host", b"admin.example.test")]
            if authorization:
                headers.append((b"authorization", authorization.encode("ascii")))
            scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
                     "path": path, "raw_path": path.encode(), "query_string": b"", "headers": headers, "root_path": "",
                     "client": ("192.0.2.7", 1234), "server": ("admin.example.test", 80)}
            with suppress(RuntimeError):  # Starlette raises again once the 500 is sent.
                await app(scope, receive, send)
            return sent[0]["status"], Headers(raw=sent[0]["headers"])

        signed_in = basic_header("admin", MARKER_ALPHA)
        for name, path, authorization, method, status in (
            ("page", "/", signed_in, "GET", 200),
            ("static file", "/static/admin.js", signed_in, "GET", 200),
            ("API", "/api/admin/ssh-keys", signed_in, "GET", 200),
            ("health", "/livez", None, "GET", 200),
            ("sign-in", "/", None, "GET", 401),
            ("not found", "/api/admin/none", signed_in, "GET", 404),
            ("wrong method", "/", signed_in, "PUT", 405),
            ("server error", "/api/admin/broken", signed_in, "GET", 500),
        ):
            with self.subTest(name):
                got, headers = asyncio.run(answer(path, authorization, method))
                self.assertEqual(got, status)
                self.assertEqual(headers.getlist("content-security-policy"), ["frame-ancestors 'none'"])
                self.assertEqual(headers.getlist("x-frame-options"), ["DENY"])
        _, headers = asyncio.run(answer("/api/admin/own-policy", signed_in))
        self.assertEqual(headers.getlist("content-security-policy"), ["default-src 'self', frame-ancestors 'none'"])

    @patch("admin_service.services.runtime_health._probe", return_value={"status_text": "Not reachable."})
    def test_page_loads_scripts_and_styles_of_its_own_version(self, _: Any) -> None:
        # Otherwise a browser can combine the page with script files from before an update (#2192).
        # A full http:// address is blocked on a page that a proxy serves over HTTPS (#1972).
        from app import __version__
        from scripts.build_ui_crawl_fixture import render_admin

        with patch("admin_service.main.get_admin_settings", return_value=AdminSettings()):
            app = create_app()
        status, _headers, page = asyncio.run(invoke_asgi(app, "/"))
        self.assertEqual(status, 200)
        for name, html in (("app", page.decode()), ("crawl fixture", render_admin())):
            assets = re.findall(r'(?:<script src|rel="stylesheet" href)="([^"]+)"', html)
            self.assertEqual(len(assets), 10, name)
            for address in assets:
                with self.subTest(name, address=address):
                    self.assertRegex(address, rf"^/static/[\w.]+\?v={re.escape(__version__)}$")

    def test_clean_backup_targets_rejects_empty_list(self) -> None:
        with self.assertRaisesRegex(ValidationError, "clean_backup_targets"):
            AdminSettings(clean_backup_targets=[])

    def test_clean_backup_targets_rejects_admin_sidecar(self) -> None:
        with self.assertRaisesRegex(ValidationError, "clean_backup_targets"):
            AdminSettings(clean_backup_targets=["ui", "admin"])

    def test_basic_auth_mode_requires_both_credentials(self) -> None:
        with self.assertRaises(ValidationError):
            AdminSettings(auth_mode="basic")
        with self.assertRaises(ValidationError):
            AdminSettings(auth_mode="basic", auth_username="operator")

    def test_auth_validation_errors_do_not_echo_supplied_secret(self) -> None:
        with self.assertRaises(ValidationError) as raised:
            AdminSettings.model_validate(
                {
                    "auth_mode": "basic",
                    "auth_username": "",
                    "auth_password": MARKER_CHARLIE,
                }
            )

        self.assertNotIn(MARKER_CHARLIE, str(raised.exception))

    def test_auth_credentials_remain_exact_strings_when_loaded_from_environment(self) -> None:
        get_admin_settings.cache_clear()
        try:
            with patch.dict(
                "os.environ",
                {
                    "ADMIN_AUTH_MODE": "basic",
                    "ADMIN_AUTH_USERNAME": "123",
                    "ADMIN_AUTH_PASSWORD": "true",
                },
                clear=True,
            ):
                settings = get_admin_settings()
            self.assertEqual(settings.auth_username, "123")
            assert settings.auth_password is not None
            self.assertEqual(settings.auth_password.get_secret_value(), "true")
        finally:
            get_admin_settings.cache_clear()

    def test_auth_password_file_overrides_direct_environment_value(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            password_path = temp_path / "admin-password"
            password_path.write_bytes(b" file-pass \r\n")
            password_path.chmod(0o600)
            environment = {
                "ADMIN_AUTH_MODE": "basic",
                "ADMIN_AUTH_USERNAME": "direct-user",
                "ADMIN_AUTH_PASSWORD": "direct-password-must-not-win",
                "ADMIN_AUTH_PASSWORD_FILE": str(password_path),
            }
            get_admin_settings.cache_clear()
            try:
                with patch.dict("os.environ", environment, clear=True):
                    settings = get_admin_settings()
                self.assertEqual(settings.auth_username, "direct-user")
                assert settings.auth_password is not None
                self.assertEqual(settings.auth_password.get_secret_value(), " file-pass ")
            finally:
                get_admin_settings.cache_clear()

    def test_basic_auth_comparison_accepts_only_exact_credentials(self) -> None:
        settings = AdminSettings(
            auth_mode="basic",
            auth_username="operator",
            auth_password=SecretStr(MARKER_ALPHA),
        )

        self.assertTrue(
            _basic_auth_matches(
                basic_header("operator", MARKER_ALPHA),
                settings,
            )
        )
        self.assertFalse(_basic_auth_matches(None, settings))
        self.assertFalse(_basic_auth_matches("Bearer wrong", settings))
        self.assertFalse(
            _basic_auth_matches(
                basic_header("operator", MARKER_BRAVO),
                settings,
            )
        )

    def test_basic_auth_accepts_exact_utf8_credentials_without_server_error(self) -> None:
        settings = AdminSettings(
            auth_mode="basic",
            auth_username="opérator",
            auth_password=SecretStr("pässphrase"),
        )

        self.assertTrue(
            _basic_auth_matches(
                basic_header("opérator", "pässphrase"),
                settings,
            )
        )

    def test_basic_auth_protects_admin_routes_but_not_health_or_metrics(self) -> None:
        settings = AdminSettings(
            auth_mode="basic",
            auth_username="operator",
            auth_password=SecretStr(MARKER_ALPHA),
            public_origin=ADMIN_TEST_PUBLIC_ORIGIN,
            auto_stop_seconds=0,
        )
        with patch("admin_service.main.get_admin_settings", return_value=settings):
            app = create_app()

        status, headers, _body = asyncio.run(invoke_asgi(app, "/missing"))
        self.assertEqual(status, 401)
        self.assertEqual(headers.get("www-authenticate"), 'Basic realm="truenas-jbod-admin"')

        status, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/missing",
                authorization=basic_header("operator", MARKER_ALPHA),
            )
        )
        self.assertEqual(status, 404)

        health_status, _headers, _body = asyncio.run(invoke_asgi(app, "/livez"))
        metrics_status, _headers, _body = asyncio.run(invoke_asgi(app, "/metrics"))
        self.assertEqual(health_status, 200)
        self.assertEqual(metrics_status, 200)

    def test_basic_auth_wraps_every_privileged_admin_router_endpoint(self) -> None:
        settings = AdminSettings(
            auth_mode="basic",
            auth_username="operator",
            auth_password=SecretStr(MARKER_ALPHA),
            public_origin=ADMIN_TEST_PUBLIC_ORIGIN,
            auto_stop_seconds=0,
        )
        with patch("admin_service.main.get_admin_settings", return_value=settings):
            app = create_app()

        public_paths = {"/healthz", "/livez", "/metrics"}
        privileged_routes = [
            route
            for route in app.routes
            if isinstance(route, APIRoute) and route.path not in public_paths
        ]
        self.assertGreater(len(privileged_routes), 30)
        for route in privileged_routes:
            method = sorted((route.methods or {"GET"}) - {"HEAD", "OPTIONS"})[0]
            path = re.sub(r"\{[^}]+\}", "synthetic", route.path)
            with self.subTest(method=method, path=route.path):
                status, headers, _body = asyncio.run(
                    invoke_asgi(app, path, method=method)
                )
                self.assertEqual(status, 401)
                self.assertEqual(
                    headers.get("www-authenticate"),
                    'Basic realm="truenas-jbod-admin"',
                )

        static_status, _headers, _body = asyncio.run(
            invoke_asgi(app, "/static/missing.css")
        )
        self.assertEqual(static_status, 401)

    def test_basic_mode_origin_gate_wraps_every_admin_router_mutation(self) -> None:
        settings = AdminSettings(
            auth_mode="basic",
            auth_username="operator",
            auth_password=SecretStr(MARKER_ALPHA),
            public_origin=ADMIN_TEST_PUBLIC_ORIGIN,
            auto_stop_seconds=0,
        )
        with patch("admin_service.main.get_admin_settings", return_value=settings):
            app = create_app()

        mutation_methods = {"POST", "PUT", "PATCH", "DELETE"}
        mutation_routes = [
            (route, method)
            for route in app.routes
            if isinstance(route, APIRoute)
            for method in sorted((route.methods or set()) & mutation_methods)
        ]
        self.assertGreater(len(mutation_routes), 20)
        for route, method in mutation_routes:
            path = re.sub(r"\{[^}]+\}", "synthetic", route.path)
            with self.subTest(method=method, path=route.path):
                status, _headers, body = asyncio.run(
                    invoke_asgi(
                        app,
                        path,
                        method=method,
                        authorization=basic_header("operator", MARKER_ALPHA),
                        origin="https://attacker.example",
                    )
                )
                self.assertEqual(status, 403)
                assert_cross_origin_rejection_body(self, body, "https://attacker.example", ADMIN_TEST_PUBLIC_ORIGIN)

    def test_network_boundary_mode_preserves_remote_unauthenticated_contract(self) -> None:
        settings = AdminSettings(
            auth_mode="network",
            auto_stop_seconds=0,
        )
        with patch("admin_service.main.get_admin_settings", return_value=settings):
            app = create_app()

        host = "192.0.2.10:8082"
        status, _headers, _body = asyncio.run(invoke_asgi(app, "/missing", host_header=host))
        write_status, _headers, _body = asyncio.run(
            invoke_asgi(app, "/missing", method="POST", host_header=host)
        )
        cross_site_write_status, _headers, cross_site_body = asyncio.run(
            invoke_asgi(
                app,
                "/missing",
                method="POST",
                origin="https://unrelated.example",
                host_header=host,
            )
        )
        self.assertEqual(status, 404)
        self.assertEqual(write_status, 404)
        self.assertEqual(cross_site_write_status, 403)
        assert_cross_origin_rejection_body(self, cross_site_body, "https://unrelated.example", f"http://{host}")

    def test_default_admin_app_starts_without_an_origin_or_authentication(self) -> None:
        inherited = dict(os.environ)
        try:
            with patch.dict("os.environ", {}, clear=True):
                get_admin_settings.cache_clear()
                settings = get_admin_settings()
                app = create_app()
            self.assertEqual(settings.auth_mode, "network")
            self.assertIsNone(settings.public_origin)
            status, _headers, _body = asyncio.run(invoke_asgi(app, "/missing"))
            self.assertEqual(status, 404)
        finally:
            os.environ.clear()
            os.environ.update(inherited)
            get_admin_settings.cache_clear()

    def test_basic_mode_refuses_to_start_without_a_valid_public_origin(self) -> None:
        for public_origin in (
            None,
            "",
            "   ",
            "not-an-origin",
            "ftp://admin.example.test",
            "https://user@admin.example.test",
            "https://admin.example.test/path",
            "https://admin.example.test?query=1",
            "https://admin.example.test#fragment",
        ):
            with self.subTest(public_origin=public_origin):
                settings = AdminSettings(
                    auth_mode="basic",
                    auth_username="operator",
                    auth_password=SecretStr(MARKER_ALPHA),
                    public_origin=public_origin,
                    auto_stop_seconds=0,
                )
                with patch("admin_service.main.get_admin_settings", return_value=settings):
                    with self.assertRaisesRegex(ValueError, "ADMIN_PUBLIC_ORIGIN"):
                        create_app()

    def test_configured_public_origin_gates_browser_mutations_on_a_real_route(self) -> None:
        settings = AdminSettings(
            auth_mode="basic",
            auth_username="operator",
            auth_password=SecretStr(MARKER_ALPHA),
            public_origin=ADMIN_TEST_PUBLIC_ORIGIN,
            auto_stop_seconds=0,
        )
        with patch("admin_service.main.get_admin_settings", return_value=settings):
            app = create_app()

        same_origin_status, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/api/admin/system-setup/sudoers-preview",
                method="POST",
                authorization=basic_header("operator", MARKER_ALPHA),
                origin="http://admin.example.test",
            )
        )
        foreign_origin_status, _headers, foreign_body = asyncio.run(
            invoke_asgi(
                app,
                "/api/admin/system-setup/sudoers-preview",
                method="POST",
                authorization=basic_header("operator", MARKER_ALPHA),
                origin="http://admin.example.test:8082",
            )
        )

        # The empty request body reaches the handler and fails validation instead of the origin gate.
        self.assertEqual(same_origin_status, 422)
        self.assertEqual(foreign_origin_status, 403)
        assert_cross_origin_rejection_body(self, foreign_body, "http://admin.example.test:8082", ADMIN_TEST_PUBLIC_ORIGIN)

    def test_cross_origin_rejection_names_both_addresses_without_leaking_the_referer_path(self) -> None:
        settings = AdminSettings(auth_mode="network", allowed_hosts="admin.example.test", auto_stop_seconds=0)
        with patch("admin_service.main.get_admin_settings", return_value=settings):
            app = create_app()

        status, _headers, body = asyncio.run(
            invoke_asgi(
                app,
                "/missing",
                method="POST",
                referer="http://192.0.2.10:8082/admin/?view=builder",
            )
        )
        same_origin_status, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/missing",
                method="POST",
                referer="http://admin.example.test/?view=builder",
            )
        )

        self.assertEqual(status, 403)
        assert_cross_origin_rejection_body(self, body, "http://192.0.2.10:8082", "http://admin.example.test")
        self.assertNotIn(b"view=builder", body)
        self.assertEqual(same_origin_status, 404)

    def test_network_mode_without_public_origin_accepts_writes_only_for_known_hosts(self) -> None:
        # #779: with no ADMIN_PUBLIC_ORIGIN, a DNS-rebinding name can present a
        # matching Host and Origin. Writes need an IP address, localhost or a
        # name listed in ADMIN_ALLOWED_HOSTS.
        settings = AdminSettings(
            auth_mode="network",
            allowed_hosts=" NAS.Example.Test. ,jbod-admin.example.test",
            auto_stop_seconds=0,
        )
        with patch("admin_service.main.get_admin_settings", return_value=settings):
            app = create_app()

        def write(host: str, *, origin: str | None = None) -> tuple[int, bytes]:
            status, _headers, body = asyncio.run(
                invoke_asgi(app, "/missing", method="POST", host_header=host, origin=origin)
            )
            return status, body

        status, body = write("rebind.example.test:8082", origin="http://rebind.example.test:8082")
        self.assertEqual(status, 403)
        detail = json.loads(body)["detail"]
        self.assertIn("rebind.example.test", detail)
        self.assertIn("ADMIN_ALLOWED_HOSTS", detail)
        self.assertIn("ADMIN_PUBLIC_ORIGIN", detail)
        self.assertIn("only accepts changes from", detail)  # admin.js keeps the draft on this text
        self.assertEqual(write("rebind.example.test:8082")[0], 403)  # headerless too

        for host in (
            "192.0.2.10:8082",
            "192.0.2.10",
            "localhost:8082",
            "LOCALHOST.",
            "127.0.0.1:8082",
            "[::1]:8082",
            "[2001:db8::10]:8082",
            "nas.example.test:8082",
            "NAS.EXAMPLE.TEST.:8082",
            "jbod-admin.example.test",
        ):
            with self.subTest(accepted=host):
                self.assertEqual(write(host, origin=f"http://{host}")[0], 404)
                self.assertEqual(write(host)[0], 404)

        for host in (
            "",
            "[::1",
            "[v1.x]",
            "[192.0.2.10]",
            "nas.example.test:abc",
            "nas.example.test:99999",
            "bad host",
            "user@nas.example.test",
            "nas.example.test/x",
            "2001:db8::10",
            "nas.example.test.evil.example",
        ):
            with self.subTest(rejected=host):
                self.assertEqual(write(host)[0], 403)

        # Reads are unchanged, and a mismatched Origin is still refused on a known host.
        read_status, _headers, _body = asyncio.run(
            invoke_asgi(app, "/missing", host_header="rebind.example.test:8082")
        )
        self.assertEqual(read_status, 404)
        self.assertEqual(write("192.0.2.10:8082", origin="https://unrelated.example")[0], 403)

    def test_configured_public_origin_keeps_its_meaning_for_any_host(self) -> None:
        settings = AdminSettings(
            auth_mode="network",
            public_origin="https://jbod-admin.example.test",
            auto_stop_seconds=0,
        )
        with patch("admin_service.main.get_admin_settings", return_value=settings):
            app = create_app()

        proxied, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/missing",
                method="POST",
                host_header="enclosure-admin:8002",
                origin="https://jbod-admin.example.test",
            )
        )
        rebound, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/missing",
                method="POST",
                host_header="rebind.example.test:8082",
                origin="http://rebind.example.test:8082",
            )
        )
        self.assertEqual(proxied, 404)
        self.assertEqual(rebound, 403)

    def test_allowed_hosts_setting_is_normalized_and_rejects_non_host_entries(self) -> None:
        settings = AdminSettings(allowed_hosts=" NAS.Example.Test. , 192.0.2.10,[2001:DB8::1],,nas.example.test ")
        self.assertEqual(
            settings.allowed_host_names,
            frozenset({"nas.example.test", "192.0.2.10", "2001:db8::1"}),
        )
        self.assertEqual(AdminSettings().allowed_host_names, frozenset())
        for entry in ("http://nas.example.test", "nas.example.test:8082", "nas.example.test/ui", "bad host", "*.example.test"):
            with self.subTest(entry=entry):
                with self.assertRaisesRegex(ValidationError, "host name or IP address"):
                    AdminSettings(allowed_hosts=entry)

    def test_allowed_hosts_environment_value_reaches_admin_and_main_ui_settings(self) -> None:
        from app.read_ui_auth_config import load_read_ui_auth_settings

        with tempfile.TemporaryDirectory() as temporary:
            environment = {
                "ADMIN_ALLOWED_HOSTS": "Nas.Example.Test.,123",
                "ADMIN_HOST_PREP_TEMP_DIR": str(Path(temporary) / "host-prep"),
            }
            with patch.dict(os.environ, environment, clear=True):
                get_admin_settings.cache_clear()
                self.addCleanup(get_admin_settings.cache_clear)
                admin = get_admin_settings()
                shared = load_read_ui_auth_settings()
            expected = frozenset({"nas.example.test", "123"})
            self.assertEqual(admin.allowed_host_names, expected)
            self.assertEqual(shared.allowed_host_names, expected)
            with patch.dict(os.environ, {**environment, "ADMIN_ALLOWED_HOSTS": "nas.example.test:8082"}, clear=True):
                get_admin_settings.cache_clear()
                with self.assertRaisesRegex(ValueError, "ADMIN_ALLOWED_HOSTS"):
                    get_admin_settings()
                with self.assertRaisesRegex(ValueError, "ADMIN_ALLOWED_HOSTS"):
                    load_read_ui_auth_settings()

    def test_basic_mode_browser_mutations_require_same_origin(self) -> None:
        settings = AdminSettings(
            auth_mode="basic",
            auth_username="operator",
            auth_password=SecretStr(MARKER_ALPHA),
            public_origin=ADMIN_TEST_PUBLIC_ORIGIN,
            auto_stop_seconds=0,
        )
        authorization = basic_header("operator", MARKER_ALPHA)
        with patch("admin_service.main.get_admin_settings", return_value=settings):
            app = create_app()
        cross_origin_status, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/missing",
                method="POST",
                authorization=authorization,
                origin="https://attacker.example",
            )
        )
        same_origin_status, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/missing",
                method="POST",
                authorization=authorization,
                origin="http://admin.example.test",
            )
        )
        cross_referer_status, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/missing",
                method="POST",
                authorization=authorization,
                referer="https://attacker.example/form",
            )
        )
        cli_status, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/missing",
                method="POST",
                authorization=authorization,
            )
        )
        self.assertEqual(cross_origin_status, 403)
        self.assertEqual(cross_referer_status, 403)
        self.assertEqual(same_origin_status, 404)
        self.assertEqual(cli_status, 404)

    def test_browser_mutations_do_not_trust_a_host_derived_origin(self) -> None:
        # The configured origin differs from the request's Host header; an Origin that
        # merely matches Host must still be rejected.
        settings = AdminSettings(
            auth_mode="basic",
            auth_username="operator",
            auth_password=SecretStr(MARKER_ALPHA),
            public_origin="https://admin.example.test:9443",
            auto_stop_seconds=0,
        )
        with patch("admin_service.main.get_admin_settings", return_value=settings):
            app = create_app()

        status, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/missing",
                method="POST",
                authorization=basic_header("operator", MARKER_ALPHA),
                origin="http://admin.example.test",
            )
        )

        self.assertEqual(status, 403)

    def test_configured_public_origin_is_accepted_behind_reverse_proxy(self) -> None:
        settings = AdminSettings(
            auth_mode="basic",
            auth_username="operator",
            auth_password=SecretStr(MARKER_ALPHA),
            public_origin="https://admin.example.test",
            auto_stop_seconds=0,
        )
        with patch("admin_service.main.get_admin_settings", return_value=settings):
            app = create_app()

        status, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/missing",
                method="POST",
                authorization=basic_header("operator", MARKER_ALPHA),
                origin="https://admin.example.test",
            )
        )
        self.assertEqual(status, 404)

    def test_metrics_path_cannot_overlap_privileged_admin_routes(self) -> None:
        settings = AdminSettings(
            auth_mode="basic",
            auth_username="operator",
            auth_password=SecretStr(MARKER_ALPHA),
            public_origin=ADMIN_TEST_PUBLIC_ORIGIN,
            auto_stop_seconds=0,
        )
        with (
            patch("admin_service.main.get_admin_settings", return_value=settings),
            patch.dict("os.environ", {"METRICS_PATH": "/api/admin/backup/export"}),
        ):
            with self.assertRaisesRegex(ValueError, "METRICS_PATH"):
                create_app()

    def test_custom_non_privileged_metrics_path_remains_anonymous(self) -> None:
        settings = AdminSettings(
            auth_mode="basic",
            auth_username="operator",
            auth_password=SecretStr(MARKER_ALPHA),
            public_origin=ADMIN_TEST_PUBLIC_ORIGIN,
            auto_stop_seconds=0,
        )
        with (
            patch("admin_service.main.get_admin_settings", return_value=settings),
            patch.dict("os.environ", {"METRICS_PATH": "/observability/metrics"}),
        ):
            app = create_app()

        status, _headers, _body = asyncio.run(
            invoke_asgi(app, "/observability/metrics")
        )
        self.assertEqual(status, 200)

    def test_plaintext_credential_export_requires_explicit_opt_in(self) -> None:
        settings = AdminSettings()

        with self.assertRaisesRegex(ValueError, "(?i)plaintext backup export"):
            validate_admin_export_policy(
                settings,
                encrypt=False,
                scrub_secrets=False,
            )

        validate_admin_export_policy(settings, encrypt=True, scrub_secrets=False)
        validate_admin_export_policy(settings, encrypt=False, scrub_secrets=True)
        validate_admin_export_policy(
            AdminSettings(allow_plaintext_backup_export=True),
            encrypt=False,
            scrub_secrets=False,
        )

    def test_export_routes_enforce_plaintext_policy_before_maintenance(self) -> None:
        settings = AdminSettings(auto_stop_seconds=0, public_origin=ADMIN_TEST_PUBLIC_ORIGIN)
        with patch("admin_service.main.get_admin_settings", return_value=settings):
            app = create_app()
        backup_route = next(
            route
            for route in app.routes
            if getattr(route, "path", None) == "/api/admin/backup/export"
        )
        debug_route = next(
            route
            for route in app.routes
            if getattr(route, "path", None) == "/api/admin/debug/export"
        )

        with self.assertRaises(HTTPException) as backup_error:
            asyncio.run(
                getattr(backup_route, "endpoint")(
                    SystemBackupExportRequest(),
                    stop_services=False,
                    restart_services=True,
                )
            )
        self.assertEqual(backup_error.exception.status_code, 400)

        with self.assertRaises(HTTPException) as debug_error:
            asyncio.run(
                getattr(debug_route, "endpoint")(
                    DebugBundleExportRequest(
                        scrub_secrets=False,
                        scrub_disk_identifiers=False,
                    ),
                    stop_services=False,
                    restart_services=True,
                )
            )
        self.assertEqual(debug_error.exception.status_code, 400)

    def test_public_configuration_documents_trust_and_auth_options(self) -> None:
        root = Path(__file__).resolve().parents[1]
        env_example = (root / ".env.example").read_text(encoding="utf-8")
        readme = (root / "README.md").read_text(encoding="utf-8")
        advanced = (root / "wiki" / "Advanced-Configuration.md").read_text(encoding="utf-8")
        advanced_prose = " ".join(advanced.split())
        security_doc = (root / "docs" / "ADMIN_TRUST_BOUNDARY.md").read_text(encoding="utf-8")
        compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
        admin_template = (root / "admin_service" / "templates" / "index.html").read_text(encoding="utf-8")

        for marker in (
            "ADMIN_AUTH_MODE",
            "ADMIN_AUTH_USERNAME",
            "ADMIN_AUTH_PASSWORD",
            "ADMIN_ALLOW_PLAINTEXT_BACKUP_EXPORT",
        ):
            self.assertIn(marker, env_example)
            self.assertIn(marker, compose)
        self.assertIn("The default setup has no login", readme)
        self.assertIn("Browser mutations must come from the same origin automatically", readme)
        self.assertIn("explicit public-origin settings are optional", readme)
        self.assertIn("ADMIN_AUTH_MODE=basic", advanced)
        self.assertIn("ADMIN_PUBLIC_ORIGIN", advanced)
        self.assertIn("APP_PUBLIC_ORIGIN", advanced)
        self.assertIn("needs no extra setting", advanced_prose)
        # #779: one shared allow-list, like the other ADMIN_* operator settings.
        self.assertIn("ADMIN_ALLOWED_HOSTS=", env_example)
        self.assertIn("ADMIN_ALLOWED_HOSTS", advanced)
        self.assertIn("ADMIN_ALLOWED_HOSTS", security_doc)
        for compose_name in ("docker-compose.yml", "docker-compose.dev.yml"):
            services = yaml.safe_load((root / compose_name).read_text(encoding="utf-8"))["services"]
            for service in ("enclosure-ui", "enclosure-admin"):
                with self.subTest(compose=compose_name, service=service):
                    self.assertEqual(
                        services[service]["environment"]["ADMIN_ALLOWED_HOSTS"],
                        "${ADMIN_ALLOWED_HOSTS:-}",
                    )
        self.assertIn("Anyone who can reach", security_doc)
        self.assertIn("request's own scheme, host, and port", security_doc)
        self.assertIn("firewall", security_doc.lower())
        self.assertIn("VPN", security_doc)
        self.assertIn("Basic authentication", security_doc)
        self.assertIn('id="backup-encrypt-toggle" type="checkbox" checked', admin_template)


if __name__ == "__main__":
    unittest.main()
