"""One setting means the same in the main UI, Admin, History and both backup jobs (#2021)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

import tests.admin_test_env  # noqa: F401 - Admin needs an origin before it is imported
from admin_service.config import ENV_OVERRIDES as ADMIN_ENV
from admin_service.config import get_admin_settings
from app import env_values
from app.config import ENV_OVERRIDES as UI_ENV
from app.config import AdminSurfaceConfig, AppConfig, Settings, load_settings, runtime_behavior_settings_payload
from app.config_errors import ConfigurationError
from app.read_ui_auth_config import AUTH_ENV_OVERRIDES, load_read_ui_auth_settings
from app.services.config_change_journal import config_backups_enabled
from history_service.backup_archive.policy import ENV_POLICY_OVERRIDES, load_backup_policy
from history_service.config import ENV_OVERRIDES as HISTORY_ENV
from history_service.config import get_history_settings, load_scheduled_backup_settings
from history_service.scheduled_backup import ScheduledBackupSettings

ROOT = Path(__file__).resolve().parents[1]
LEVELS = "NOTSET, TRACE, DEBUG, INFO, WARN, WARNING, ERROR, FATAL, CRITICAL"


class EnvSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for cached in (get_admin_settings, get_history_settings):
            cached.cache_clear()
            self.addCleanup(cached.cache_clear)
        env_values._warned.clear()

    def env(self, **values: str):
        return patch.dict(os.environ, {
            "APP_CONFIG_PATH": str(self.root / "config" / "config.yaml"),
            "HISTORY_SQLITE_PATH": str(self.root / "history" / "history.db"),
            "TMPDIR": str(self.root), "APP_GID": "10001", **values,
        }, clear=True)

    @staticmethod
    def read(reader):
        """The value, or the message a person sees."""
        get_admin_settings.cache_clear()
        get_history_settings.cache_clear()
        try:
            return reader()
        except ConfigurationError as exc:
            return str(exc)

    def start(self, module: str, level: str) -> tuple[int, str]:
        """Start a service the way its container does: a new process that loads the module."""
        environment = {
            "PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1",
            "TMPDIR": str(self.root), "APP_CONFIG_PATH": str(self.root / "config" / "config.yaml"),
            "HISTORY_SQLITE_PATH": str(self.root / "history" / "history.db"), "APP_LOG_LEVEL": level,
        }
        code = f"import {module} as m, sys; sys.exit(m.main() if hasattr(m, 'main') else 0)"
        done = subprocess.run([sys.executable, "-c", code], env=environment, cwd=self.root,
                              capture_output=True, text=True, timeout=60)
        return done.returncode, done.stderr

    def test_every_service_starts_with_a_blank_log_level_and_explains_a_wrong_one(self) -> None:
        modules = ("app.main", "admin_service.main", "history_service.main", "history_service.scheduled_backup_main")
        for module in modules:
            # uvicorn registers TRACE in the services it starts; the backup jobs are on their own.
            level = " trace " if module.endswith("backup_main") else ""
            with self.subTest(module=module, level=level):
                code, log = self.start(module, level)
                self.assertEqual(code, 0, log[-600:])
            with self.subTest(module=module, level="wrong"):
                code, log = self.start(module, "VERBOSE")
                self.assertNotEqual(code, 0)
                self.assertTrue(log.strip().endswith(f"APP_LOG_LEVEL in .env must be one of {LEVELS}."), log[-600:])
        with self.env(APP_LOG_LEVEL="VERBOSE"):
            self.assertEqual(
                self.read(env_values.env_log_level), self.read(lambda: load_settings(create_directories=False))
            )

    def test_services_that_share_a_setting_read_it_the_same(self) -> None:
        def ui(name: str):
            if name in AUTH_ENV_OVERRIDES:
                return lambda: getattr(load_read_ui_auth_settings(), AUTH_ENV_OVERRIDES[name])
            section, field = UI_ENV[name]
            return lambda: getattr(getattr(load_settings(create_directories=False), section), field)

        pairs = {name: lambda name=name: getattr(get_history_settings(), HISTORY_ENV[name])
                 for name in HISTORY_ENV if name in UI_ENV}
        pairs |= {name: lambda name=name: getattr(get_admin_settings(), ADMIN_ENV[name]) for name in AUTH_ENV_OVERRIDES}
        self.assertGreaterEqual(len(pairs), 9)
        values = ("", "  ", "true", " yes ", "off", "nope", "0", " 60 ", '"60"', "60.0", "2.5", "1e3", "-1", "null",
                  "basic", '"basic"', " NETWORK ", '"https://nas.example.test"', "nas.example.test")
        for name, other in pairs.items():
            for value in values:
                with self.subTest(setting=name, value=value), self.env(**{name: value}):
                    self.assertEqual(self.read(ui(name)), self.read(other))

    def test_changes_are_recorded_whenever_the_scheduler_waits_for_them(self) -> None:
        for word in ("1", "true", "T", "yes", " y ", "on", "0", "false", "f", "no", "n", "off", "", "  "):
            with self.subTest(word=word), self.env(BACKUP_CONFIG_ENABLED=word):
                self.assertIs(config_backups_enabled(), load_backup_policy().config.enabled)

    def test_both_backup_jobs_read_the_archive_format_the_same(self) -> None:
        for value in ("", "  ", " TAR.ZST ", "7Z", "zip"):
            with self.subTest(value=value), self.env(BACKUP_FULL_ARCHIVE_FORMAT=value):
                self.assertEqual(
                    self.read(lambda: load_backup_policy().full.archive_format),
                    self.read(lambda: load_scheduled_backup_settings(ScheduledBackupSettings).archive_format),
                )

    def test_spaces_never_turn_a_remote_age_limit_back_on(self) -> None:
        config = self.root / "config" / "config.yaml"
        config.parent.mkdir()
        config.write_text("backups: {full: {remote_max_age_days: 90, local_keep: 5}}\n", encoding="utf-8")
        with self.env(BACKUP_FULL_REMOTE_MAX_AGE_DAYS="  ", BACKUP_FULL_LOCAL_KEEP="  "):
            full = load_backup_policy().full
        self.assertIsNone(full.remote_max_age_days)
        self.assertEqual(full.local_keep, 5)

    def test_a_backup_job_that_makes_no_backup_names_the_setting(self) -> None:
        from history_service import scheduled_backup_main

        for values, message in (
            ({"SCHEDULED_BACKUP_ENABLED": "true"}, "SCHEDULED_BACKUP_DIR in .env must be set"),
            ({"SCHEDULED_BACKUP_ENABLED": "ture"}, "SCHEDULED_BACKUP_ENABLED in .env must be true or false"),
            ({"SCHEDULED_BACKUP_INCLUDED_GROUPS_JSON": "[1]"}, "SCHEDULED_BACKUP_INCLUDED_GROUPS_JSON in .env must"),
        ):
            with self.subTest(values=values), self.env(**values), self.assertLogs(level="WARNING") as logs:
                scheduled_backup_main.main()
            self.assertIn(message, "\n".join(logs.output))

    def test_the_scheduler_watches_and_saves_a_bay_assignment_file_that_env_moved(self) -> None:
        from history_service.backup_scheduler import service
        from history_service.backup_scheduler.main import build_scheduler

        moved = self.root / "elsewhere" / "bays.json"
        moved.parent.mkdir()
        moved.write_text("{}", encoding="utf-8")
        seen: dict = {}
        with self.env(PATH_MAPPING_FILE=str(moved)), patch.object(
            service, "BackupScheduler", side_effect=lambda _policy, backup, _paths, **options: seen.update(
                backup=backup, **options)
        ):
            build_scheduler(load_backup_policy())
            snapshot = seen["snapshot_config"]()
            artifact = seen["backup"].with_captured_config_files(snapshot.files).export_scheduled_bundle_to_file(
                passphrase="synthetic-passphrase", included_paths=["mapping_file"], archive_format="tar.zst")
            self.addCleanup(artifact.cleanup)
        self.assertEqual(snapshot.files[moved], b"{}")
        present = {group["key"]: group["present"] for group in artifact.manifest["groups"]}
        self.assertTrue(present["mapping_file"])

    def test_blank_values_that_are_not_the_default(self) -> None:
        with self.env(HISTORY_LONG_TERM_BACKUP_DIR="", HISTORY_SOURCE_BASE_URL=""):
            settings = get_history_settings()
        self.assertEqual(settings.long_term_backup_dir, "")
        self.assertEqual(settings.source_base_url, "http://enclosure-ui:8000")
        with self.env(ADMIN_DOCKER_SOCKET_PATH="   "):
            self.assertEqual(get_admin_settings().docker_socket_path, "")
        for reader, name in (
            (get_history_settings, "HISTORY_PUBLISHED_BIND_ADDRESS"), (get_history_settings, "HISTORY_REFRESH_AUTH_MODE"),
            (get_admin_settings, "ADMIN_AUTO_STOP_SECONDS"), (get_admin_settings, "ADMIN_AUTH_MODE"),
        ):
            with self.subTest(name=name), self.env(**{name: " "}):
                self.assertIn("Configuration error: ", self.read(reader))

    def test_blank_admin_text_settings_use_defaults(self) -> None:
        get_admin_settings.cache_clear()
        with self.env():
            defaults = get_admin_settings()
        text_settings = (
            "ADMIN_APP_NAME", "ADMIN_HOST",
            "ADMIN_CONTAINER_UI_NAME", "ADMIN_CONTAINER_HISTORY_NAME", "ADMIN_CONTAINER_ADMIN_NAME",
            "ADMIN_CONTAINER_UI_LIVEZ_URL", "ADMIN_CONTAINER_HISTORY_LIVEZ_URL", "ADMIN_CONTAINER_ADMIN_LIVEZ_URL",
        )
        for value in ("", "   "):
            get_admin_settings.cache_clear()
            with self.subTest(value=value), self.env(**dict.fromkeys(text_settings, value)):
                loaded = get_admin_settings()
                for name in text_settings:
                    field = ADMIN_ENV[name]
                    self.assertEqual(getattr(loaded, field), getattr(defaults, field), name)

    def test_blank_app_gid_uses_default_and_invalid_values_stay_refused(self) -> None:
        from history_service.backup_scheduler import main as scheduler_main

        for value in (None, "", "   "):
            env = {k: v for k, v in {
                "APP_CONFIG_PATH": str(self.root / "config" / "config.yaml"),
                "HISTORY_SQLITE_PATH": str(self.root / "history" / "history.db"),
                "TMPDIR": str(self.root),
            }.items()}
            if value is not None:
                env["APP_GID"] = value
            with self.subTest(value=value), patch.dict(os.environ, env, clear=True):
                self.assertEqual(scheduler_main._app_gid(), 10001)
                self.assertEqual(load_scheduled_backup_settings(ScheduledBackupSettings).app_gid, 10001)
        for bad in ("0", "-1", "abc"):
            with self.subTest(bad=bad), self.env(APP_GID=bad):
                self.assertIn("APP_GID in .env", self.read(scheduler_main._app_gid))
                enabled_env = {
                    "SCHEDULED_BACKUP_ENABLED": "true",
                    "SCHEDULED_BACKUP_DIR": str(self.root / "dest"),
                    "SCHEDULED_BACKUP_STATUS_FILE": str(self.root / "status.json"),
                    "SCHEDULED_BACKUP_RETENTION_COUNT": "3",
                    "SCHEDULED_BACKUP_INCLUDED_GROUPS_JSON": '["config_file"]',
                    "SCHEDULED_BACKUP_PASSPHRASE_FILE": str(self.root / "pass"),
                    "APP_GID": bad,
                }
                with self.env(**enabled_env):
                    self.assertIn(
                        "APP_GID in .env",
                        self.read(lambda: load_scheduled_backup_settings(ScheduledBackupSettings)),
                    )

    def test_whitespace_only_paths_fall_back_to_defaults(self) -> None:
        with self.env():
            from history_service import main as history_main
            from history_service import system_backup
            from history_service.backup_scheduler import service as scheduler_service
            from history_service.backup_scheduler.main import build_scheduler

        with patch.dict(os.environ, {}, clear=True), patch.object(
            system_backup, "load_settings", side_effect=RuntimeError("boom")
        ):
            expected_folders = system_backup.restore_configuration_folders()
            expected_history_dir = history_main._configured_history_directory()
        for value in ("", "   "):
            with self.subTest(value=value), patch.dict(
                os.environ, {"APP_CONFIG_PATH": value, "HISTORY_SQLITE_PATH": value}, clear=True
            ), patch.object(system_backup, "load_settings", side_effect=RuntimeError("boom")):
                self.assertEqual(system_backup.restore_configuration_folders(), expected_folders)
                self.assertEqual(history_main._configured_history_directory(), expected_history_dir)

        fallback_pass = self.root / "fallback-passphrase"
        seen: dict = {}
        with self.env(
            BACKUP_ARCHIVE_PASSPHRASE_FILE="   ",
            SCHEDULED_BACKUP_PASSPHRASE_FILE=str(fallback_pass),
        ), patch.object(
            scheduler_service, "BackupScheduler",
            side_effect=lambda _policy, _backup, paths, **options: seen.update(paths=paths, **options),
        ):
            build_scheduler(load_backup_policy())
        self.assertEqual(seen["paths"].passphrase_file, fallback_pass)

    def test_error_reply_omits_body_for_bodyless_status_codes(self) -> None:
        from fastapi import FastAPI, HTTPException

        from admin_service.route_support import admin_error_response
        from app.error_replies import error_reply, install_error_replies

        for status_code in (204, 304):
            for helper in (error_reply, admin_error_response):
                with self.subTest(helper=helper.__name__, status_code=status_code):
                    reply = helper("unused", status_code, headers={"ETag": '"v1"'})
                    headers = {key.lower(): val for key, val in reply.headers.items()}
                    self.assertEqual(reply.status_code, status_code)
                    self.assertEqual(reply.body, b"")
                    self.assertNotIn("content-type", headers)
                    self.assertNotIn("content-length", headers)
                    self.assertEqual(headers["etag"], '"v1"')
                    self.assertTrue(headers.get("x-request-id"))

        probe = FastAPI()
        install_error_replies(probe)

        @probe.get("/status/{code}")
        async def _status(code: int) -> None:
            raise HTTPException(status_code=code, detail="unused", headers={"ETag": '"v2"'})

        async def call(path: str) -> tuple[int, dict[str, str], bytes]:
            sent: list[dict] = []

            async def receive() -> dict:
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message: dict) -> None:
                sent.append(message)

            await probe({
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
                "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
                "root_path": "", "headers": [(b"host", b"localhost")], "client": ("127.0.0.1", 1),
                "server": ("localhost", 80), "state": {},
            }, receive, send)
            headers = {key.decode().lower(): val.decode() for key, val in sent[0]["headers"]}
            return sent[0]["status"], headers, b"".join(item.get("body", b"") for item in sent[1:])

        for status_code in (204, 304):
            with self.subTest(asgi_status=status_code):
                status, headers, body = asyncio.run(call(f"/status/{status_code}"))
                self.assertEqual(status, status_code)
                self.assertEqual(body, b"")
                self.assertNotIn("content-type", headers)
                self.assertEqual(headers["etag"], '"v2"')
                self.assertTrue(headers.get("x-request-id"))

    def test_copying_the_whole_example_changes_no_timing_and_locks_nothing(self) -> None:
        text = (ROOT / ".env.example").read_text(encoding="utf-8")
        example = dict(re.findall(r"(?m)^([A-Z][A-Z0-9_]+)=(.*)$", text))
        example.pop("APP_CONFIG_PATH")
        with self.env(**{name: value for name, value in example.items() if not name.startswith("PATH_")}):
            settings = load_settings(create_directories=False)
            fields = runtime_behavior_settings_payload(settings)["fields"]
        self.assertEqual(settings.app.model_dump(), AppConfig().model_dump())
        self.assertEqual([field["key"] for field in fields if not field["writable"]], [])

    def test_saved_admin_addresses_can_be_corrected_in_admin(self) -> None:
        from app.config import get_settings, save_runtime_behavior_overrides, validate_settings_document

        self.addCleanup(get_settings.cache_clear)
        path = self.root / "config" / "config.yaml"
        path.parent.mkdir()
        saved = {"admin": {"service_url": "ftp://files.example.test", "public_url": "https://user@admin.example.test"}}
        path.write_text(yaml.safe_dump(saved), encoding="utf-8")
        with self.env():
            with self.assertLogs("app.env_values", level="WARNING") as logs:
                restored = validate_settings_document(saved, source="backup config.yaml")
            self.assertNotIn("user@", str(logs.output))
            self.assertFalse(restored.admin.service_url)
            self.assertFalse(restored.admin.public_url)
            settings = load_settings(create_directories=False)
            self.assertEqual(len(settings.admin.address_warnings), 2)
            self.assertNotIn("user@", str(settings.admin.address_warnings))
            values = {"admin.service_url": "http://enclosure-admin:8002", "admin.public_url": "https://[2001:db8::1]/setup/"}
            for bad in ("https:///setup", "http://host:bad", "https://@example.test", "file:///setup"):
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "Admin browser address"):
                    save_runtime_behavior_overrides(settings, {"admin.public_url": bad})
            fields = save_runtime_behavior_overrides(settings, values)["fields"]
            self.assertEqual({f["key"]: f["value"] for f in fields if f["key"] in values}, values)
            self.assertEqual({f["source"] for f in fields if f["key"] in values}, {"runtime-overrides.yaml"})
            loaded = load_settings(create_directories=False)
            self.assertFalse(loaded.admin.address_warnings)
            self.assertEqual(loaded.admin.public_url, values["admin.public_url"])
        with self.env(ADMIN_SERVICE_URL="not-an-address"):
            self.assertIn(".env", load_settings(create_directories=False).admin.address_warnings[0]["message"])
        with self.env(ADMIN_SERVICE_URL="http://192.0.2.10:8002"):
            settings = load_settings(create_directories=False)
            self.assertEqual(settings.admin.service_url, "http://192.0.2.10:8002")
            with self.assertRaises(ValueError):
                save_runtime_behavior_overrides(settings, values)

    def test_system_setup_opens_admin_at_its_public_address(self) -> None:
        from app import route_support

        def link(opened: str, public_url: str | None = None, admin_origin: str = "https://admin.example.test") -> str:
            settings = Settings(
                app=AppConfig(public_origin="https://ui.example.test"),
                admin=AdminSurfaceConfig(service_url="http://enclosure-admin:8002", public_url=public_url),
            )
            request = SimpleNamespace(
                url=SimpleNamespace(hostname=opened, scheme="http"),
                app=SimpleNamespace(state=SimpleNamespace(
                    operator_auth_settings=SimpleNamespace(public_origin=admin_origin))),
            )
            with patch.object(route_support, "admin_service_reachable", return_value=True):
                return route_support.resolve_admin_launch_url(request, settings).url

        self.assertEqual(link("ui.example.test"), "https://admin.example.test")
        self.assertEqual(link("192.0.2.10"), "http://192.0.2.10:8082")
        self.assertEqual(link("ui.example.test", "https://nas.example.test/admin"), "https://nas.example.test/admin")
        self.assertEqual(link("ui.example.test", admin_origin="nas/admin"), "http://ui.example.test:8082")

    def test_every_service_answers_an_error_in_the_same_shape(self) -> None:
        from admin_service.main import app as admin
        from app.main import app as ui
        from history_service.main import app as history

        async def call(app, method: str, path: str, query: str) -> tuple[int, dict, dict]:
            sent: list[dict] = []

            async def receive() -> dict:
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message: dict) -> None:
                sent.append(message)

            await app({
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
                "path": path, "raw_path": path.encode(), "query_string": query.encode(), "root_path": "",
                "headers": [(b"host", b"localhost")], "client": ("127.0.0.1", 1), "server": ("localhost", 80),
                "state": {},
            }, receive, send)
            headers = {key.decode(): value.decode() for key, value in sent[0]["headers"]}
            return sent[0]["status"], headers, json.loads(b"".join(item.get("body", b"") for item in sent[1:]))

        cases = [(app, "GET", "/api/nothing-here", "", 404) for app in (ui, admin, history)]
        cases += [(app, "DELETE", "/livez", "", 405) for app in (ui, admin, history)]
        cases += [(ui, "GET", "/api/slots/x/history", "", 422), (history, "GET", "/api/history/slots/x/events", "", 422)]
        for app, method, path, query, expected in cases:
            with self.subTest(service=app.title, path=path):
                status, headers, body = asyncio.run(call(app, method, path, query))
                self.assertEqual(status, expected)
                self.assertEqual(set(body), {"ok", "detail", "request_id"})
                self.assertIs(body["ok"], False)
                self.assertEqual(body["request_id"], headers["x-request-id"])

    def test_compose_gives_both_backup_jobs_and_admin_the_settings_they_share(self) -> None:
        moved = ("PATH_MAPPING_FILE", "PATH_SAS_FABRIC_ALIAS_FILE", "PATH_SLOT_DETAIL_CACHE_FILE", "PATH_PROFILE_FILE")
        for name in ("docker-compose.yml", "docker-compose.dev.yml"):
            services = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))["services"]
            scheduler = services["enclosure-backup-scheduler"]["environment"]
            # Admin must know that the main UI's own environment decides this address.
            self.assertEqual(*(services[service]["environment"]["ADMIN_SERVICE_URL"] for service in ("enclosure-ui", "enclosure-admin")))
            for service in ("enclosure-backup", "enclosure-backup-scheduler"):
                environment = services[service]["environment"]
                self.assertEqual(environment["APP_CONFIG_PATH"], "${APP_CONFIG_PATH:-/app/config/config.yaml}")
                self.assertEqual([environment[key] for key in moved], [f"${{{key}:-}}" for key in moved])
            for key in (*ENV_POLICY_OVERRIDES, "BACKUP_TARGETS_JSON"):
                self.assertEqual(services["enclosure-admin"]["environment"][key], scheduler[key], (name, key))


if __name__ == "__main__":
    unittest.main()
