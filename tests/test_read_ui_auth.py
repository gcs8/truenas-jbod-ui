from __future__ import annotations

import asyncio
import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Literal
from unittest.mock import ANY, patch

import yaml
from pydantic import SecretStr
from starlette.requests import Request

from app.read_ui_auth_config import ReadUiAuthSettings
from app import main as app_main
from app import route_support as app_route_support
from app import routes as app_routes
from app.config import AppConfig, Settings
from app.models.domain import (
    EnclosureOption,
    EnclosureProfileView,
    InventorySnapshot,
    StorageViewRuntimePayload,
)


class ReadUiAuthIsolationTests(unittest.TestCase):
    def create_ui(self):
        with (
            patch.object(app_main, "get_settings", return_value=Settings()),
            patch.object(app_main, "configure_logging"),
        ):
            return app_main.create_app()

    def test_loader_preserves_shared_values_and_file_precedence_without_mkdir(self):
        from app.read_ui_auth_config import ReadUiAuthSettings, load_read_ui_auth_settings
        from admin_service.config import get_admin_settings

        self.assertEqual(set(ReadUiAuthSettings.model_fields), {
            "auth_mode", "auth_username", "auth_password", "public_origin", "allowed_hosts", "ui_read_only",
        })
        with tempfile.TemporaryDirectory() as temporary:
            password_file = Path(temporary) / "password"
            password_file.write_text("  synthetic-file-password  \n", encoding="utf-8")
            password_file.chmod(0o600)
            environment = {
                "ADMIN_AUTH_MODE": "basic",
                "ADMIN_AUTH_USERNAME": "  1234  ",
                "UI_READ_ONLY": "true",
                "ADMIN_AUTH_PASSWORD": "synthetic-direct-password",
                "ADMIN_AUTH_PASSWORD_FILE": str(password_file),
                "ADMIN_PUBLIC_ORIGIN": "https://admin.example.test",
                "ADMIN_HOST_PREP_TEMP_DIR": str(Path(temporary) / "host-prep"),
            }
            with patch.dict(os.environ, environment, clear=True):
                with patch.object(Path, "mkdir", side_effect=AssertionError("loader wrote directories")):
                    shared = load_read_ui_auth_settings()
                get_admin_settings.cache_clear()
                self.addCleanup(get_admin_settings.cache_clear)
                admin = get_admin_settings()
                for field in set(ReadUiAuthSettings.model_fields) - {"ui_read_only"}:
                    self.assertEqual(getattr(shared, field), getattr(admin, field))
                self.assertTrue(shared.ui_read_only)
                self.assertEqual(shared.auth_username, "1234")
                assert shared.auth_password is not None
                self.assertEqual(shared.auth_password.get_secret_value(), "  synthetic-file-password  ")
                self.assertTrue(Path(admin.host_prep_temp_dir).is_dir())

    def test_each_service_reads_only_its_own_switch_and_blank_means_the_default(self):
        """As ``env_file`` passes .env on: both services get both lines, with no Compose default in between."""
        from admin_service import main as admin_main
        from admin_service.config import get_admin_settings

        self.addCleanup(get_admin_settings.cache_clear)

        def start_ui():
            return self.create_ui().state.operator_auth_settings.ui_read_only

        def start_admin():
            get_admin_settings.cache_clear()
            admin_main.create_app()
            return get_admin_settings().config_managed

        # Setting, value, what the main UI and Admin then use. None: that service refuses to start.
        cases = (
            *(("UI_READ_ONLY", value, False, False) for value in ("", "  ", "false", "0")),
            *(("UI_READ_ONLY", value, True, False) for value in ("true", "TRUE", "1", " yes ", '"true"')),
            *(("UI_READ_ONLY", value, None, False) for value in ("maybe", "2")),
            *(("ADMIN_CONFIG_SOURCE", value, False, False) for value in ("", "  ", "admin")),
            ("ADMIN_CONFIG_SOURCE", "managed", False, True),
            ("ADMIN_CONFIG_SOURCE", "git", False, None),
        )
        with tempfile.TemporaryDirectory() as temporary:
            for name, value, *expected in cases:
                environment = {
                    name: value,
                    "ADMIN_HOST_PREP_TEMP_DIR": temporary,
                    "ADMIN_PUBLIC_ORIGIN": "https://admin.example.test",
                }
                for service, start, result in zip(("ui", "admin"), (start_ui, start_admin), expected):
                    with self.subTest(service=service, setting=name, value=value), \
                            patch.dict(os.environ, environment, clear=True):
                        if result is None:
                            with self.assertRaisesRegex(ValueError, f"{name} in .env must be"):
                                start()
                        else:
                            self.assertIs(start(), result)

    def test_invalid_shared_auth_still_rejects_ui(self):
        cases = (
            {"ADMIN_AUTH_MODE": "invalid"},
            {"ADMIN_AUTH_MODE": ""},
            {"ADMIN_AUTH_MODE": "basic"},
            {"ADMIN_AUTH_MODE": "basic", "ADMIN_AUTH_USERNAME": " ", "ADMIN_AUTH_PASSWORD": "synthetic"},
            {"ADMIN_AUTH_MODE": "basic", "ADMIN_AUTH_USERNAME": "operator", "ADMIN_AUTH_PASSWORD": ""},
            {"ADMIN_AUTH_PASSWORD": "synthetic", "ADMIN_AUTH_PASSWORD_FILE": ""},
        )
        for environment in cases:
            with self.subTest(keys=sorted(environment)), patch.dict(os.environ, environment, clear=True):
                with self.assertRaises(ValueError):
                    self.create_ui()

    def test_blank_password_file_never_falls_back_to_direct_password(self):
        from app.read_ui_auth_config import load_read_ui_auth_settings

        with tempfile.TemporaryDirectory() as temporary:
            password_file = Path(temporary) / "password"
            password_file.write_text("\n", encoding="utf-8")
            password_file.chmod(0o600)
            with patch.dict(os.environ, {
                "ADMIN_AUTH_MODE": "basic",
                "ADMIN_AUTH_USERNAME": "operator",
                "ADMIN_AUTH_PASSWORD": "synthetic-direct-password",
                "ADMIN_AUTH_PASSWORD_FILE": str(password_file),
            }, clear=True):
                with self.assertRaises(ValueError):
                    load_read_ui_auth_settings()

    def test_invalid_admin_integer_does_not_break_ui_but_admin_rejects(self):
        from admin_service.config import get_admin_settings

        for value in ("3600.0", "1e3", "true", "abc", ""):
            with self.subTest(value=value), patch.dict(os.environ, {
                "ADMIN_AUTO_STOP_SECONDS": value,
            }, clear=True):
                get_admin_settings.cache_clear()
                self.addCleanup(get_admin_settings.cache_clear)
                self.assertEqual(self.create_ui().state.operator_auth_settings.auth_mode, "network")
                with self.assertRaises(ValueError):
                    get_admin_settings()

    def test_unwritable_admin_directory_does_not_break_ui_but_admin_rejects(self):
        from admin_service.config import get_admin_settings

        with tempfile.TemporaryDirectory() as temporary:
            blocked = Path(temporary) / "not-a-directory"
            blocked.write_text("synthetic fixture", encoding="utf-8")
            with patch.dict(os.environ, {
                "ADMIN_HOST_PREP_TEMP_DIR": str(blocked / "host-prep"),
            }, clear=True):
                get_admin_settings.cache_clear()
                self.addCleanup(get_admin_settings.cache_clear)
                self.assertEqual(self.create_ui().state.operator_auth_settings.auth_mode, "network")
                with self.assertRaises(OSError):
                    get_admin_settings()


MUTATION_ROUTES = (
    ("POST", "/api/sas-fabric/aliases"),
    ("POST", "/api/slots/0/led"),
    ("POST", "/api/systems/system-a/disk-inventory-sync"),
    ("POST", "/api/system-locator"),
    ("POST", "/api/slots/0/mapping"),
    ("DELETE", "/api/slots/0/mapping"),
    ("POST", "/api/mappings/import"),
    ("POST", "/api/upgrade-notice/dismiss"),
)
MUTATION_ROUTE_TEMPLATES = {
    ("POST", "/api/sas-fabric/aliases"),
    ("POST", "/api/slots/{slot}/led"),
    ("POST", "/api/systems/{system_id}/disk-inventory-sync"),
    ("POST", "/api/system-locator"),
    ("POST", "/api/slots/{slot}/mapping"),
    ("DELETE", "/api/slots/{slot}/mapping"),
    ("POST", "/api/mappings/import"),
    ("POST", "/api/history/refresh"),
    ("POST", "/api/upgrade-notice/dismiss"),
}
READ_ONLY_NON_GET_ROUTES = {
    ("POST", "/api/mappings/import/preview"),
    ("POST", "/api/slots/smart-batch"),
    ("POST", "/api/storage-views/{view_id}/slots/smart-batch"),
    ("POST", "/api/export/enclosure-snapshot"),
    ("POST", "/api/history/scopes/bundle"),
    ("POST", "/api/export/enclosure-snapshot/estimate"),
}


def basic_header(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


async def invoke_asgi(
    app,
    target: str,
    *,
    method: str = "GET",
    authorization: str | None = None,
    origin: str | None = None,
    additional_origins: tuple[str, ...] = (),
    referer: str | None = None,
    body: bytes = b"{}",
    host_header: str = "ui.example.test",
) -> tuple[int, dict[str, str], bytes]:
    messages: list[dict[str, Any]] = []
    request_sent = False
    path, separator, query = target.partition("?")

    async def receive() -> dict[str, Any]:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    headers = [
        (b"host", host_header.encode("latin-1")),
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if authorization is not None:
        headers.append((b"authorization", authorization.encode("ascii")))
    if origin is not None:
        headers.append((b"origin", origin.encode("ascii")))
    for additional_origin in additional_origins:
        headers.append((b"origin", additional_origin.encode("ascii")))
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
        "query_string": query.encode("ascii") if separator else b"",
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("ui.example.test", 8080),
    }
    await app(scope, receive, send)
    start = next(message for message in messages if message["type"] == "http.response.start")
    response_body = b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )
    response_headers = {
        key.decode("latin-1").lower(): value.decode("latin-1")
        for key, value in start.get("headers", [])
    }
    return int(start["status"]), response_headers, response_body


def build_app(
    *,
    auth_mode: Literal["network", "basic"],
    public_origin: str | None = None,
    # invoke_asgi's Host is a name, which writes must list without a public origin (#779).
    allowed_hosts: str = "ui.example.test",
):
    settings = Settings(app=AppConfig(public_origin=public_origin))
    auth_settings = ReadUiAuthSettings(
        auth_mode=auth_mode,
        auth_username="operator" if auth_mode == "basic" else None,
        auth_password=SecretStr("synthetic-passphrase") if auth_mode == "basic" else None,
        allowed_hosts=allowed_hosts,
    )
    with patch.object(app_main, "get_settings", return_value=settings):
        with patch.object(
            app_main,
            "load_read_ui_auth_settings",
            return_value=auth_settings,
            create=True,
        ):
            return app_main.create_app()


def index_request(app) -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "root_path": "",
            "headers": [],
            "client": ("127.0.0.1", 12345),
            "server": ("ui.example.test", 8080),
            "app": app,
        }
    )


class ReadUIAuthorizationTests(unittest.TestCase):
    def setUp(self) -> None:
        # The upgrade-notice dismiss route writes a version record; keep it out of the checkout.
        data_dir = tempfile.TemporaryDirectory()
        self.addCleanup(data_dir.cleanup)
        patcher = patch.object(app_routes, "upgrade_notice_data_dir", return_value=Path(data_dir.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_app(
        self,
        *,
        auth_mode: Literal["network", "basic"],
        public_origin: str | None = None,
        allowed_hosts: str = "ui.example.test",
    ):
        return build_app(auth_mode=auth_mode, public_origin=public_origin, allowed_hosts=allowed_hosts)

    def test_read_only_refuses_mutations_even_with_valid_credentials_but_keeps_reads(self) -> None:
        from unittest.mock import AsyncMock

        backend = patch.object(app_routes, "get_history_backend")
        backend.start().return_value.refresh = AsyncMock(return_value={})
        self.addCleanup(backend.stop)
        for mode in ("network", "basic"):
            app = self.make_app(auth_mode=mode, public_origin="http://ui.example.test")
            app.state.operator_auth_settings = app.state.operator_auth_settings.model_copy(update={"ui_read_only": True})
            for method, path in (*MUTATION_ROUTES, ("POST", "/api/history/refresh")):
                with self.subTest(mode=mode, path=path, method=method):
                    status, _, body = asyncio.run(invoke_asgi(
                        app, path, method=method, origin="http://ui.example.test",
                        authorization=basic_header("operator", "synthetic-passphrase"),
                    ))
                    self.assertEqual(status, 403)
                    self.assertIn("read-only", json.loads(body)["detail"])
                    self.assertIn("Ask the person who runs it", json.loads(body)["detail"])
            self.assertEqual(asyncio.run(invoke_asgi(app, "/api/mappings/import/preview", method="POST"))[0], 200)

    def test_read_only_answers_only_after_sign_in_and_origin(self) -> None:
        home, foreign = "http://ui.example.test", "https://other.example.test"
        signed_in = basic_header("operator", "synthetic-passphrase")
        for mode, origin, authorization, host, expected in (
            ("basic", home, None, "ui.example.test", 401),
            ("basic", foreign, None, "ui.example.test", 401),
            ("basic", foreign, signed_in, "ui.example.test", 403),
            ("network", foreign, None, "ui.example.test", 403),
            ("network", None, None, "unlisted.example.test", 403),
        ):
            app = self.make_app(auth_mode=mode, public_origin=home if mode == "basic" else None)
            for method, path in MUTATION_ROUTES:
                with self.subTest(mode=mode, origin=origin, host=host, path=path, method=method):
                    answers = []
                    for read_only in (False, True):
                        app.state.operator_auth_settings.ui_read_only = read_only
                        answers.append(asyncio.run(invoke_asgi(
                            app, path, method=method, origin=origin, authorization=authorization, host_header=host,
                        )))
                    usual, display = ((status, headers.get("www-authenticate"), json.loads(body)["detail"])
                                      for status, headers, body in answers)
                    self.assertEqual(display[0], expected)
                    self.assertEqual(display, usual)

    def test_only_a_read_only_display_is_marked_on_both_pages(self) -> None:
        from unittest.mock import AsyncMock, MagicMock
        from app.config import SystemConfig
        from app.models.domain import SasFabricSnapshot

        service = MagicMock(system=SystemConfig(id="example", label="Example"))
        service.get_snapshot = AsyncMock(return_value=InventorySnapshot(slots=[], refresh_interval_seconds=30))
        service.get_storage_view_runtime = AsyncMock(return_value=StorageViewRuntimePayload(system_id="example"))
        service.get_sas_fabric_snapshot = AsyncMock(return_value=SasFabricSnapshot())
        with patch.object(app_routes, "get_inventory_registry") as registry, tempfile.TemporaryDirectory() as root, \
                patch.object(app_routes, "upgrade_notice_data_dir", return_value=Path(root)):
            registry.return_value.get_service.return_value = service
            for read_only in (False, True):
                app = self.make_app(auth_mode="network")
                app.state.operator_auth_settings.ui_read_only = read_only
                for path in ("/", "/sas-fabric"):
                    with self.subTest(path=path, read_only=read_only):
                        status, _, body = asyncio.run(invoke_asgi(app, path))
                        self.assertEqual(status, 200)
                        self.assertEqual(b'<body class="read-only-display">' in body, read_only)
                        self.assertEqual(b"<body>" in body, not read_only)

    def test_read_only_history_keeps_recording_after_startup(self) -> None:
        from unittest.mock import AsyncMock, MagicMock
        from app.config import SystemConfig
        from app.models.domain import SlotView
        from history_service.collector import HistoryCollector
        from history_service.config import HistorySettings
        from history_service.store import HistoryStore

        app = self.make_app(auth_mode="network")
        app.state.operator_auth_settings.ui_read_only = True
        service = MagicMock(system=SystemConfig(id="example", label="Example"))
        service.get_snapshot = AsyncMock(return_value=InventorySnapshot(
            selected_system_id="example", selected_enclosure_id="shelf", refresh_interval_seconds=30,
            slots=[SlotView(slot=0, slot_label="01", row_index=0, column_index=0, state="empty")],
        ))
        service.get_storage_view_runtime = AsyncMock(return_value=StorageViewRuntimePayload(system_id="example"))

        async def read_ui(path, *, params, **kwargs):
            from urllib.parse import urlencode
            query = urlencode({k: v for k, v in params.items() if v is not None})
            status, _, body = await invoke_asgi(app, f"{path}?{query}")
            self.assertEqual(status, 200, (path, query))
            return json.loads(body)

        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(app_routes, "get_inventory_registry") as registry,
            patch.object(app_routes, "runtime_warnings_for", return_value=[]),
        ):
            registry.return_value.get_service.return_value = service
            settings = HistorySettings(
                sqlite_path=str(Path(root) / "history.db"), backup_dir=root,
                long_term_backup_dir=None, backup_interval_seconds=0,
            )
            collector = HistoryCollector(settings, HistoryStore(settings.sqlite_path))
            with patch.object(collector, "_fetch_json", read_ui):
                asyncio.run(collector.run_once(
                    collection_kind="background", force_fast=True, include_due_intervals=False, cached_root_only=True,
                ))
                self.assertIsNone(collector.last_slow_metrics_at)
                asyncio.run(collector.run_once(collection_kind="background"))
                self.assertTrue(collector.last_collection_inventory_forced)
                self.assertIsNotNone(collector.last_slow_metrics_at)
                asyncio.run(collector.run_once(collection_kind="background"))
                self.assertFalse(collector.last_collection_inventory_forced)

    def test_network_mode_keeps_reads_and_mutations_available_without_auth(self) -> None:
        app = self.make_app(auth_mode="network")
        unlisted = self.make_app(auth_mode="network", allowed_hosts="")
        self.assertEqual(
            asyncio.run(invoke_asgi(unlisted, "/api/system-locator", method="POST"))[0],
            403,
        )

        read_status, _headers, _body = asyncio.run(invoke_asgi(app, "/missing"))
        read_only_post, _headers, _body = asyncio.run(
            invoke_asgi(app, "/api/mappings/import/preview", method="POST")
        )
        mutation_statuses = [
            asyncio.run(invoke_asgi(app, path, method=method))[0]
            for method, path in MUTATION_ROUTES
        ]
        same_origin_mutation, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/api/system-locator",
                method="POST",
                origin="http://ui.example.test",
            )
        )
        cross_site_mutation, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/api/system-locator",
                method="POST",
                origin="https://attacker.example",
            )
        )

        self.assertEqual(read_status, 404)
        self.assertEqual(read_only_post, 200)
        self.assertTrue(
            all(status not in {401, 403} for status in mutation_statuses),
            mutation_statuses,
        )
        self.assertNotIn(same_origin_mutation, {401, 403})
        self.assertEqual(cross_site_mutation, 403)

    def test_network_mode_without_public_origin_refuses_writes_to_unlisted_host_names(self) -> None:
        # #779: a DNS-rebinding name presents a matching Host and Origin.
        app = self.make_app(auth_mode="network", allowed_hosts="bays.example.test")

        def write(host: str, *, origin: str | None = None) -> tuple[int, bytes]:
            status, _headers, body = asyncio.run(
                invoke_asgi(app, "/api/system-locator", method="POST", host_header=host, origin=origin)
            )
            return status, body

        status, body = write("rebind.example.test:8080", origin="http://rebind.example.test:8080")
        self.assertEqual(status, 403)
        detail = json.loads(body)["detail"]
        self.assertIn("rebind.example.test", detail)
        self.assertIn("ADMIN_ALLOWED_HOSTS", detail)
        self.assertIn("APP_PUBLIC_ORIGIN", detail)
        self.assertEqual(write("rebind.example.test:8080")[0], 403)
        self.assertEqual(write("[::1")[0], 403)
        for host in ("192.0.2.10:8080", "localhost:8080", "[::1]:8080", "[2001:db8::10]", "Bays.Example.Test.:8080"):
            with self.subTest(accepted=host):
                self.assertNotIn(write(host, origin=f"http://{host}")[0], {401, 403})
        self.assertEqual(write("192.0.2.10:8080", origin="https://attacker.example")[0], 403)

        reads = asyncio.run(invoke_asgi(app, "/missing", host_header="rebind.example.test:8080"))[0]
        read_only_post = asyncio.run(
            invoke_asgi(app, "/api/mappings/import/preview", method="POST", host_header="rebind.example.test:8080")
        )[0]
        self.assertEqual(reads, 404)
        self.assertEqual(read_only_post, 200)

        proxied = self.make_app(auth_mode="network", public_origin="https://bays.example.test")
        status = asyncio.run(
            invoke_asgi(
                proxied,
                "/api/system-locator",
                method="POST",
                host_header="enclosure-ui:8000",
                origin="https://bays.example.test",
            )
        )[0]
        self.assertNotIn(status, {401, 403})

    def test_basic_mode_keeps_reads_anonymous_and_requires_same_origin_for_mutations(self) -> None:
        app = self.make_app(
            auth_mode="basic",
            public_origin="http://ui.example.test:8080",
        )
        authorization = basic_header("operator", "synthetic-passphrase")

        anonymous_read, read_headers, _body = asyncio.run(invoke_asgi(app, "/missing"))
        anonymous_read_only_post, _headers, _body = asyncio.run(
            invoke_asgi(app, "/api/mappings/import/preview", method="POST")
        )
        health, _headers, _body = asyncio.run(invoke_asgi(app, "/healthz"))
        metrics, _headers, _body = asyncio.run(invoke_asgi(app, "/metrics"))
        unauthenticated_mutation, mutation_headers, _body = asyncio.run(
            invoke_asgi(app, "/api/system-locator", method="POST")
        )
        cross_origin_mutation, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/api/system-locator",
                method="POST",
                authorization=authorization,
                origin="https://attacker.example",
            )
        )
        same_origin_mutation, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/api/system-locator",
                method="POST",
                authorization=authorization,
                origin="http://ui.example.test:8080",
            )
        )
        conflicting_referer_mutation, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/api/system-locator",
                method="POST",
                authorization=authorization,
                origin="http://ui.example.test:8080",
                referer="https://attacker.example/form",
            )
        )
        duplicate_origin_mutation, _headers, _body = asyncio.run(
            invoke_asgi(
                app,
                "/api/system-locator",
                method="POST",
                authorization=authorization,
                origin="http://ui.example.test:8080",
                additional_origins=("https://attacker.example",),
            )
        )

        self.assertEqual(anonymous_read, 404)
        self.assertNotIn("www-authenticate", read_headers)
        self.assertEqual(anonymous_read_only_post, 200)
        self.assertEqual(health, 200)
        self.assertEqual(metrics, 200)
        self.assertEqual(unauthenticated_mutation, 401)
        self.assertEqual(
            mutation_headers.get("www-authenticate"),
            'Basic realm="truenas-jbod-ui"',
        )
        self.assertEqual(cross_origin_mutation, 403)
        self.assertEqual(same_origin_mutation, 422)
        self.assertEqual(conflicting_referer_mutation, 403)
        self.assertEqual(duplicate_origin_mutation, 403)

    def test_basic_mode_exposes_a_non_mutating_credential_verification_endpoint(self) -> None:
        basic_app = self.make_app(
            auth_mode="basic",
            public_origin="http://ui.example.test:8080",
        )
        network_app = self.make_app(auth_mode="network")

        anonymous_status, anonymous_headers, anonymous_body = asyncio.run(
            invoke_asgi(basic_app, "/api/read-ui/auth/verify")
        )
        invalid_status, _invalid_headers, invalid_body = asyncio.run(
            invoke_asgi(
                basic_app,
                "/api/read-ui/auth/verify",
                authorization=basic_header("operator", "wrong-passphrase"),
            )
        )
        valid_status, valid_headers, valid_body = asyncio.run(
            invoke_asgi(
                basic_app,
                "/api/read-ui/auth/verify",
                authorization=basic_header("operator", "synthetic-passphrase"),
            )
        )
        unavailable_status, _unavailable_headers, unavailable_body = asyncio.run(
            invoke_asgi(network_app, "/api/read-ui/auth/verify")
        )

        self.assertEqual(anonymous_status, 401)
        self.assertEqual(
            anonymous_headers.get("www-authenticate"),
            'Basic realm="truenas-jbod-ui"',
        )
        self.assertEqual(json.loads(anonymous_body), {"ok": False, "detail": "Main UI authentication required.", "request_id": ANY})
        self.assertEqual(invalid_status, 401)
        self.assertEqual(json.loads(invalid_body), {"ok": False, "detail": "Main UI authentication required.", "request_id": ANY})
        self.assertEqual(valid_status, 200)
        self.assertEqual(json.loads(valid_body), {"ok": True})
        self.assertEqual(valid_headers.get("cache-control"), "no-store")
        self.assertEqual(unavailable_status, 403)
        self.assertEqual(
            json.loads(unavailable_body),
            {"ok": False, "detail": "Sign-in is not enabled on this server.", "request_id": ANY},
        )

    def test_basic_mode_requires_explicit_main_ui_public_origin(self) -> None:
        for public_origin in (
            None,
            "not-an-origin",
            "ftp://ui.example.test",
            "https://user@ui.example.test",
            "https://ui.example.test/path",
            "https://ui.example.test?query=1",
            "https://ui.example.test#fragment",
            "https://ui.example.test?",
            "https://ui.example.test#",
        ):
            with self.subTest(public_origin=public_origin):
                with self.assertRaisesRegex(ValueError, "APP_PUBLIC_ORIGIN"):
                    self.make_app(auth_mode="basic", public_origin=public_origin)

    def test_every_non_get_route_is_protected_or_explicitly_read_only(self) -> None:
        app = self.make_app(auth_mode="network")
        seen_mutations: set[tuple[str, str]] = set()
        seen_read_only: set[tuple[str, str]] = set()

        for route in app.routes:
            path = getattr(route, "path", "")
            methods = getattr(route, "methods", set()) or set()
            dependency_names = {
                getattr(dependency.dependency, "__name__", "")
                for dependency in getattr(route, "dependencies", [])
            }
            for method in methods & {"POST", "PUT", "PATCH", "DELETE"}:
                key = (method, path)
                if key in READ_ONLY_NON_GET_ROUTES:
                    seen_read_only.add(key)
                    self.assertNotIn("require_read_ui_mutation_authorization", dependency_names)
                    continue
                seen_mutations.add(key)
                self.assertIn("require_read_ui_mutation_authorization", dependency_names, key)

        self.assertEqual(seen_mutations, MUTATION_ROUTE_TEMPLATES)
        self.assertEqual(seen_read_only, READ_ONLY_NON_GET_ROUTES)

    def test_public_origin_and_shared_operator_auth_reach_main_container(self) -> None:
        app_config = AppConfig(public_origin="https://ui.example.test")
        self.assertEqual(getattr(app_config, "public_origin", None), "https://ui.example.test")

        root = Path(__file__).resolve().parents[1]
        for compose_name in ("docker-compose.yml", "docker-compose.dev.yml"):
            compose = yaml.safe_load((root / compose_name).read_text(encoding="utf-8"))
            environment = compose["services"]["enclosure-ui"]["environment"]
            for key in (
                "APP_PUBLIC_ORIGIN",
                "ADMIN_AUTH_MODE",
                "ADMIN_AUTH_USERNAME",
                "ADMIN_AUTH_PASSWORD",
            ):
                self.assertIn(key, environment, (compose_name, key))

        secrets_compose = yaml.safe_load(
            (root / "docker-compose.secrets.yml").read_text(encoding="utf-8")
        )
        ui_service = secrets_compose["services"]["enclosure-ui"]
        self.assertEqual(
            ui_service["environment"]["ADMIN_AUTH_PASSWORD_FILE"],
            "/run/secrets/admin_auth_password",
        )
        self.assertIn("admin_auth_password", ui_service["secrets"])
        env_example = (root / ".env.example").read_text(encoding="utf-8")
        self.assertIn("APP_PUBLIC_ORIGIN=", env_example)
        self.assertIn("no authentication", env_example)
        self.assertIn("main UI reads and writes are available", env_example)
        self.assertNotIn("protects the full main UI", env_example)


class ReadUIWritePolicyBootstrapTests(unittest.TestCase):
    """The main UI bootstrap must carry the effective write policy (#273).

    Network mode is the no-auth default, so its controls stay enabled. Basic mode
    starts signed out and enables writes only after an in-page sign-in.
    """

    def _context(self, *, auth_mode: Literal["network", "basic"]) -> dict[str, object]:
        app = build_app(
            auth_mode=auth_mode,
            public_origin="http://ui.example.test:8080" if auth_mode == "basic" else None,
        )
        snapshot = InventorySnapshot(
            slots=[],
            refresh_interval_seconds=30,
            selected_system_id="system-a",
            selected_system_label="System A",
            selected_enclosure_id="enc-a",
            selected_enclosure_label="Shelf A",
            selected_profile=EnclosureProfileView(
                id="profile-a",
                label="Profile A",
                panel_title="Profile A",
                rows=1,
                columns=1,
                slot_layout=[[0]],
            ),
            enclosures=[EnclosureOption(id="enc-a", label="Shelf A", raw_label="Shelf A")],
        )
        return app_route_support.build_index_context(
            request=index_request(app),
            snapshot=snapshot,
            storage_view_runtime=StorageViewRuntimePayload(system_id="system-a", views=[]),
            settings=Settings(),
            history_configured=False,
        )

    def test_network_mode_context_enables_writes_without_sign_in(self) -> None:
        context = self._context(auth_mode="network")

        policy = context["write_policy"]
        self.assertEqual(policy["enabled"], True)
        self.assertEqual(policy["mode"], "network")
        self.assertEqual(policy["reason"], "")
        self.assertEqual(json.loads(context["write_policy_json"]), policy)

        html = app_route_support.templates.get_template("index.html").render(context)
        self.assertIn(f"writePolicy: {context['write_policy_json']}", html)

    def test_basic_mode_context_requires_in_page_sign_in_before_enabling_writes(self) -> None:
        context = self._context(auth_mode="basic")

        policy = context["write_policy"]
        self.assertEqual(policy["enabled"], False)
        self.assertEqual(policy["mode"], "basic")
        self.assertEqual(policy["reason"], "Sign in to make changes.")
        self.assertEqual(json.loads(context["write_policy_json"]), policy)

    def test_snapshot_export_context_without_policy_renders_null(self) -> None:
        # Offline snapshot exports build their own template context and never carry a
        # write policy; the client treats a missing policy as "enabled" so the existing
        # snapshot-mode affordances stay in charge.
        context = self._context(auth_mode="network")
        context.pop("write_policy")
        context.pop("write_policy_json")
        context["snapshot_mode"] = True

        html = app_route_support.templates.get_template("index.html").render(context)
        self.assertIn("writePolicy: null,", html)

    def test_operator_docs_explain_in_page_sign_in_and_credential_lifetime(self) -> None:
        root = Path(__file__).resolve().parents[1]
        documents = (
            root / "docs" / "ADMIN_TRUST_BOUNDARY.md",
            root / "wiki" / "Advanced-Configuration.md",
            root / "wiki" / "Docker-and-GHCR-Deployment.md",
        )

        for document in documents:
            text = document.read_text(encoding="utf-8")
            normalized = " ".join(text.split())
            with self.subTest(document=document.name):
                self.assertIn("in-page sign-in", normalized)
                self.assertIn("page memory", normalized)
                self.assertIn("reload or sign-out", normalized)


if __name__ == "__main__":
    unittest.main()
