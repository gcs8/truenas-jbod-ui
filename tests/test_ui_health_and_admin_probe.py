from __future__ import annotations

import asyncio
import errno
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.routing import APIRoute

# Must precede admin_service.main, which builds its app at import time.
import tests.admin_test_env  # noqa: F401  (must precede admin_service.main)
from app import main as app_main
from app import route_support as app_route_support
from app import routes as app_routes
from app.config import PathConfig, Settings, SSHConfig, SystemConfig
from app.models.domain import (
    InventorySnapshot,
    SourceStatus,
    StorageViewRuntimePayload,
    SystemOption,
)
from app.services.storage_writability import KnownHostsFile, check_known_hosts_files, probe_writable_directories
from tests.wait_bounds import HANG_TIMEOUT_SECONDS

REVISION = "a" * 64
CHOWN_SENTENCE = (
    "Cannot write to /app/data (owned by uid 0, running as uid 10001). "
    "On the Docker host run: sudo chown -R 10001:10001 ./data"
)


def _route(path: str, method: str = "GET") -> APIRoute:
    return next(
        route
        for route in app_main.app.routes
        if isinstance(route, APIRoute)
        and getattr(route, "path", None) == path
        and method in (getattr(route, "methods", None) or set())
    )


def _request(path: str = "/", *, host: str | None = None, scheme: str = "http") -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": scheme,
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": [(b"host", host.encode("ascii"))] if host is not None else [],
            "client": ("testclient", 123),
            "server": ("testserver", 80),
            "root_path": "",
            "app": app_main.app,
        }
    )


def _snapshot(*, api_ok: bool = True, api_message: str | None = None) -> InventorySnapshot:
    return InventorySnapshot(
        slots=[],
        systems=[SystemOption(id="system-a", label="System A", platform="core")],
        selected_system_id="system-a",
        selected_system_label="System A",
        selected_system_platform="core",
        layout_slot_count=60,
        refresh_interval_seconds=30,
        warnings=["SES data is partial"],
        sources={
            "api": SourceStatus(enabled=True, ok=api_ok, message=api_message),
            "ssh": SourceStatus(enabled=False, ok=False, message=None),
        },
    )


def _service(**overrides: object) -> Mock:
    service = Mock()
    service.system = SimpleNamespace(id="system-a", truenas=SimpleNamespace(platform="core"))
    service.get_snapshot = AsyncMock(return_value=_snapshot())
    service.get_storage_view_runtime = AsyncMock(
        return_value=StorageViewRuntimePayload(system_id="system-a", views=[])
    )
    for name, value in overrides.items():
        setattr(service, name, value)
    return service


def _registry(service: Mock, *, others: dict[str, Mock | None] | None = None) -> Mock:
    registry = Mock()
    registry.get_service.return_value = service
    default = SimpleNamespace(id="system-a", label="System A")
    extra = {system_id: SimpleNamespace(id=system_id, label=system_id.title()) for system_id in (others or {})}
    registry.settings = SimpleNamespace(systems=[default, *extra.values()])
    registry.get_system.return_value = default
    services = {"system-a": service, **(others or {})}
    registry.peek_service.side_effect = lambda system_id: services.get(system_id)
    return registry


def _denied(path: str = "/app/data/mappings.json") -> PermissionError:
    return PermissionError(errno.EACCES, "Permission denied", path)


class StartupProbeTests(unittest.TestCase):
    def test_writable_directory_reports_nothing_and_leaves_no_probe_behind(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            self.assertEqual(probe_writable_directories([temp_dir, None, "", temp_dir]), [])
            self.assertEqual(list(Path(temp_dir).iterdir()), [])

    def test_missing_directory_is_created(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "data"
            self.assertEqual(probe_writable_directories([target]), [])
            self.assertTrue(target.is_dir())

    def test_permission_refusal_names_the_directory_and_the_repair(self) -> None:
        denied = PermissionError(errno.EACCES, "Permission denied")
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch("app.services.storage_writability.os.open", side_effect=denied),
        ):
            problems = probe_writable_directories([temp_dir])
        self.assertEqual(len(problems), 1)
        self.assertIn(f"Cannot write to {temp_dir}", problems[0])
        self.assertIn("On the Docker host", problems[0])

    def test_non_permission_errors_are_not_reported_as_unwritable(self) -> None:
        full = OSError(errno.EIO, "I/O error")
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch("app.services.storage_writability.os.open", side_effect=full),
        ):
            self.assertEqual(probe_writable_directories([temp_dir]), [])

    def test_capacity_probe_reaches_startup_and_periodic_consumers_without_permission_advice(self) -> None:
        for number in (errno.ENOSPC, errno.EDQUOT, errno.EACCES, errno.EROFS):
            with self.subTest(errno=number), tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                directories = (str(root / "data"), str(root / "logs"))
                for directory in directories:
                    Path(directory).mkdir()
                settings = Settings(ssh=SSHConfig(known_hosts_path=str(root / "data/known_hosts")), paths=PathConfig(
                    mapping_file=str(root / "data/mappings.json"),
                    sas_fabric_alias_file=str(root / "data/aliases.json"),
                    slot_detail_cache_file=str(root / "data/cache.json"),
                    log_file=str(root / "logs/app.log"),
                ))
                request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
                    writable_directories=directories, startup_problems=(),
                    storage_checked_at_monotonic=0.0,
                )))
                with patch("app.services.storage_writability.os.open", side_effect=OSError(number, "synthetic")):
                    startup = app_route_support.startup_storage_problems(settings)
                    with self.assertLogs(app_route_support.logger, level="ERROR") as logs:
                        periodic = app_route_support.refresh_storage_problems(request)
                self.assertEqual(len(startup), 2)
                self.assertEqual(periodic, startup)
                self.assertEqual(request.app.state.startup_problems, tuple(startup))
                self.assertEqual([r.getMessage() for r in logs.records], startup)
                for directory, line in zip(directories, startup):
                    self.assertIn(directory, line)
                    if number in (errno.ENOSPC, errno.EDQUOT):
                        self.assertIn("free space or inodes", line)
                        self.assertNotIn("chown", line)
                        self.assertNotIn("restart the history", line)
                    else:
                        self.assertNotIn("free space or inodes", line)
                self.assertEqual(list((root / "data").iterdir()), [])
                with patch.object(app_route_support.time, "monotonic", return_value=float("inf")):
                    self.assertEqual(app_route_support.refresh_storage_problems(request), [])
                self.assertEqual(request.app.state.startup_problems, ())

    def test_ui_directories_cover_data_logs_and_known_hosts_but_not_config(self) -> None:
        settings = Settings(
            paths=PathConfig(
                mapping_file="/app/data/slot_mappings.json",
                sas_fabric_alias_file="/app/data/sas_fabric_aliases.json",
                slot_detail_cache_file="/app/data/slot_detail_cache.json",
                log_file="/app/logs/app.log",
                profile_file="/app/config/profiles.yaml",
            ),
        )
        directories = app_main.ui_writable_directories(settings)
        self.assertIn("/app/data", directories)
        self.assertIn("/app/logs", directories)
        self.assertNotIn("/app/config", directories)


class ConfiguredKnownHostsStartupTests(unittest.TestCase):
    def settings_with_known_hosts(self, temp_root: Path, known_hosts_path: str) -> Settings:
        data = temp_root / "data"
        data.mkdir(exist_ok=True)
        ssh = SSHConfig(enabled=True, key_path="", known_hosts_path=known_hosts_path)
        return Settings(
            config_file=str(temp_root / "config" / "config.yaml"),
            paths=PathConfig(
                mapping_file=str(data / "slot_mappings.json"),
                sas_fabric_alias_file=str(data / "sas_fabric_aliases.json"),
                slot_detail_cache_file=str(data / "slot_detail_cache.json"),
                log_file=str(temp_root / "logs" / "app.log"),
            ),
            ssh=ssh,
            systems=[SystemConfig(id="primary", ssh=ssh)],
        )

    def test_derived_known_hosts_is_probed_with_the_data_folder(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pins = root / "data" / "known_hosts"
            settings = self.settings_with_known_hosts(root, str(pins))
            self.assertIn(str(pins.parent), app_main.ui_writable_directories(settings))
            writer = settings.systems[0].ssh.model_copy(update={"strict_host_key_checking": False})
            settings.systems[0] = settings.systems[0].model_copy(update={"ssh": writer})
            pins.parent.rmdir()  # First run creates the folder, not the pin file.
            service = _service()
            service.peek_cached_snapshot.return_value = _snapshot()
            with (
                patch.object(app_main, "get_settings", return_value=settings),
                patch.object(app_main, "configure_logging"),
                patch.object(app_routes, "get_inventory_registry", return_value=_registry(service)),
            ):
                application = app_main.create_app()
                request = _request("/healthz")
                request.scope["app"] = application
                self.assertEqual(app_route_support.runtime_warnings_for(request), [])
                self.assertFalse(pins.exists())
                pins.touch()
                with patch(
                    "app.services.storage_writability.os.access",
                    side_effect=lambda p, mode: p != pins or mode != os.W_OK,
                ):
                    application.state.storage_checked_at_monotonic = 0.0
                    response = asyncio.run(_route("/healthz").endpoint(request))
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(json.loads(response.body)["status"], "degraded")
                    warnings = app_route_support.runtime_warnings_for(request)
                    self.assertEqual(len(warnings), 1)
                    self.assertIn(str(pins), warnings[0])
                application.state.storage_checked_at_monotonic = 0.0
                self.assertEqual(app_route_support.runtime_warnings_for(request), [])
                self.assertEqual(pins.stat().st_size, 0)

    def test_missing_configured_folder_is_reported_not_created(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            missing = root / "host-trust"
            settings = self.settings_with_known_hosts(root, str(missing / "known_hosts"))
            problems = app_route_support.startup_storage_problems(settings)
            self.assertEqual(len(problems), 1)
            self.assertIn("ssh.known_hosts_path", problems[0])
            self.assertIn("does not exist", problems[0])
            self.assertFalse(missing.exists(), "a configured folder must not be created in the container")
            self.assertNotIn(str(missing), app_main.ui_writable_directories(settings))

    def test_configured_writable_folder_reports_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "host-trust").mkdir()
            settings = self.settings_with_known_hosts(root, str(root / "host-trust" / "known_hosts"))
            self.assertEqual(app_route_support.startup_storage_problems(settings), [])

    def test_unwritable_configured_folder_is_reported_with_the_chown_line(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "host-trust").mkdir()
            settings = self.settings_with_known_hosts(root, str(root / "host-trust" / "known_hosts"))
            with patch("app.services.storage_writability.os.access", return_value=False):
                problems = app_route_support.startup_storage_problems(settings)
            self.assertEqual(len(problems), 1)
            self.assertIn(f"Cannot write to {root / 'host-trust'}", problems[0])

    def test_directory_at_pin_path_is_down_in_both_modes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for auto_pin in (False, True):
                with self.subTest(auto_pin=auto_pin):
                    problems, warnings = check_known_hosts_files([KnownHostsFile(directory, auto_pin=auto_pin)])
                    body = app_route_support.build_health_payload(_snapshot(), startup_problems=problems)
                    self.assertEqual(body["status"], "down")
                    self.assertIn("not a regular file", problems[0])
                    self.assertEqual(warnings, [])

    @unittest.skipUnless(os.name == "posix", "POSIX symlink and FIFO semantics")
    def test_derived_strict_pins_require_a_regular_file_when_present(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pins = root / "data" / "known_hosts"
            settings = self.settings_with_known_hosts(root, str(pins))
            target = root / "trust"
            pins.symlink_to(target)
            with self.subTest(kind="dangling link"):
                self.assertIn("not a regular file", app_route_support.startup_storage_problems(settings)[0])
            target.touch()
            with self.subTest(kind="readable link"):
                self.assertEqual(app_route_support.startup_storage_problems(settings), [])
            pins.unlink()
            if hasattr(os, "mkfifo"):
                with self.subTest(kind="FIFO"):
                    os.mkfifo(pins)
                    self.assertIn("not a regular file", app_route_support.startup_storage_problems(settings)[0])

    def test_only_enabled_writers_count_across_shared_path_spellings(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pins = root / "trust" / "known_hosts"
            pins.parent.mkdir()
            pins.touch()
            alias = pins.parent / ".." / "trust" / pins.name
            settings = self.settings_with_known_hosts(root, str(pins))
            writer = SSHConfig(enabled=True, strict_host_key_checking=False, known_hosts_path=str(alias))
            settings.systems.insert(0, SystemConfig(id="writer", ssh=writer))
            _, configured = app_main.split_known_hosts_paths(settings)
            self.assertEqual([file.auto_pin for file in configured], [True])
            with patch("app.services.storage_writability.os.access", side_effect=lambda p, mode: mode != os.W_OK):
                reader = KnownHostsFile(str(pins), auto_pin=False)
                problems, warnings = check_known_hosts_files([
                    KnownHostsFile("", auto_pin=True), reader, *configured, *configured, reader,
                ])
                self.assertEqual(problems, [])
                self.assertEqual(len(warnings), 1)
                settings.systems[0] = SystemConfig(id="writer", ssh=writer.model_copy(update={"enabled": False}))
                self.assertEqual(app_route_support.startup_known_hosts_warnings(settings), [])

    def test_strict_read_only_pins_stay_healthy_until_a_system_needs_to_auto_pin(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            shared = root / "shared"
            separate = root / "separate"
            shared.touch()
            separate.touch()
            settings = self.settings_with_known_hosts(root, str(shared))
            settings.systems.append(
                SystemConfig(id="secondary", ssh=settings.ssh.model_copy(update={"known_hosts_path": str(separate)}))
            )
            # A top-level default is not an extra client when every system is strict.
            settings.ssh = settings.ssh.model_copy(update={"strict_host_key_checking": False})
            service = _service()
            service.peek_cached_snapshot.return_value = _snapshot()
            with (
                patch.object(app_main, "get_settings", return_value=settings),
                patch.object(app_main, "configure_logging"),
                patch.object(app_routes, "get_inventory_registry", return_value=_registry(service)),
                patch("app.services.storage_writability.os.access", side_effect=lambda p, mode: mode != os.W_OK),
                patch("app.services.storage_writability.is_read_only_mount", return_value=True),
            ):
                application = app_main.create_app()
                request = _request("/healthz")
                request.scope["app"] = application

                def health() -> dict:
                    response = asyncio.run(_route("/healthz").endpoint(request))
                    self.assertEqual(response.status_code, 200)
                    return json.loads(response.body)

                self.assertEqual(health()["status"], "ok")
                self.assertEqual(app_route_support.runtime_warnings_for(request), [])
                mixed = settings.model_copy(deep=True)
                mixed.systems[1].ssh.strict_host_key_checking = False
                for path in (separate, shared):
                    with self.subTest(path=path):
                        mixed.systems[1].ssh.known_hosts_path = str(path)  # Secondary may share the primary file.
                        app_route_support.after_config_reload(application, settings, mixed)
                        warnings = app_route_support.known_hosts_warnings_for(request)
                        self.assertEqual(len(warnings), 1)
                        self.assertIn(str(path), warnings[0])
                        self.assertIn("Trust this host key", warnings[0])
                        body = health()  # Re-probe after reload.
                        self.assertEqual(body["status"], "degraded")
                        self.assertEqual(body["problems"], warnings)
                app_route_support.after_config_reload(application, mixed, settings)
                self.assertEqual(health()["status"], "ok")
                self.assertEqual(app_route_support.runtime_warnings_for(request), [])

    def test_read_only_configured_file_is_a_warning_not_a_down_problem(self) -> None:
        # Compose mounts /run/ssh read-only; a file pinned there still verifies hosts.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "host-trust").mkdir()
            known_hosts = root / "host-trust" / "known_hosts"
            known_hosts.write_text("", encoding="utf-8")
            settings = self.settings_with_known_hosts(root, str(known_hosts))
            settings.systems[0].ssh.strict_host_key_checking = False
            with patch("app.services.storage_writability.os.access", side_effect=lambda p, mode: mode != os.W_OK):
                problems = app_route_support.startup_storage_problems(settings)
                warnings = app_route_support.startup_known_hosts_warnings(settings)
            self.assertEqual(problems, [])
            self.assertEqual(len(warnings), 1)
            self.assertIn("new host keys cannot be saved", warnings[0])

    def test_read_only_mount_is_named_instead_of_an_ownership_problem(self) -> None:
        # #1066: /run/ssh is a read-only bind; uid 0 owning a file the app,
        # running as uid 0, cannot write is a mount, not an ownership fault.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "host-trust").mkdir()
            known_hosts = root / "host-trust" / "known_hosts"
            known_hosts.write_text("", encoding="utf-8")
            settings = self.settings_with_known_hosts(root, str(known_hosts))
            settings.systems[0].ssh.strict_host_key_checking = False
            read_only = SimpleNamespace(f_flag=os.ST_RDONLY)
            with (
                patch("app.services.storage_writability.os.access", side_effect=lambda p, mode: mode != os.W_OK),
                patch("app.services.storage_writability.os.statvfs", return_value=read_only),
            ):
                problems = app_route_support.startup_storage_problems(settings)
                warnings = app_route_support.startup_known_hosts_warnings(settings)
            self.assertEqual(problems, [])
            self.assertEqual(len(warnings), 1)
            self.assertIn("read-only mount", warnings[0])
            self.assertIn("new host keys cannot be saved", warnings[0])
            self.assertIn("still checked against the keys already in it", warnings[0])
            self.assertIn(f"Mount {known_hosts.parent} read-write", warnings[0])
            self.assertNotIn("owned by uid", warnings[0])
            self.assertNotIn("chown", warnings[0])

    def test_writable_mount_keeps_the_ownership_text(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "host-trust").mkdir()
            known_hosts = root / "host-trust" / "known_hosts"
            known_hosts.write_text("", encoding="utf-8")
            settings = self.settings_with_known_hosts(root, str(known_hosts))
            settings.systems[0].ssh.strict_host_key_checking = False
            with (
                patch("app.services.storage_writability.os.access", side_effect=lambda p, mode: mode != os.W_OK),
                patch("app.services.storage_writability.os.statvfs", return_value=SimpleNamespace(f_flag=0)),
            ):
                warnings = app_route_support.startup_known_hosts_warnings(settings)
            self.assertEqual(len(warnings), 1)
            self.assertNotIn("read-only mount", warnings[0])
            self.assertIn("owned by uid", warnings[0])
            self.assertIn("Trust this host key", warnings[0])
            self.assertNotIn(f"Cannot write to {known_hosts.parent}", warnings[0])

    def test_read_only_folder_without_a_file_names_the_mount(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "host-trust").mkdir()
            settings = self.settings_with_known_hosts(root, str(root / "host-trust" / "known_hosts"))
            with (
                patch("app.services.storage_writability.os.access", return_value=False),
                patch("app.services.storage_writability.os.statvfs", return_value=SimpleNamespace(f_flag=os.ST_RDONLY)),
            ):
                problems = app_route_support.startup_storage_problems(settings)
            self.assertEqual(len(problems), 1)
            self.assertIn("read-only mount", problems[0])
            self.assertNotIn("owned by uid", problems[0])
            self.assertIn("trust a host in Admin", problems[0])
            self.assertNotIn("read-write", problems[0])

    def test_unknown_mount_state_keeps_the_ownership_text(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "host-trust").mkdir()
            known_hosts = root / "host-trust" / "known_hosts"
            known_hosts.write_text("", encoding="utf-8")
            settings = self.settings_with_known_hosts(root, str(known_hosts))
            settings.systems[0].ssh.strict_host_key_checking = False
            with (
                patch("app.services.storage_writability.os.access", side_effect=lambda p, mode: mode != os.W_OK),
                patch("app.services.storage_writability.os.statvfs", side_effect=OSError(5, "I/O error")),
            ):
                warnings = app_route_support.startup_known_hosts_warnings(settings)
            self.assertEqual(len(warnings), 1)
            self.assertIn("owned by uid", warnings[0])

    def test_unreadable_configured_file_is_a_down_problem(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "host-trust").mkdir()
            known_hosts = root / "host-trust" / "known_hosts"
            known_hosts.write_text("", encoding="utf-8")
            settings = self.settings_with_known_hosts(root, str(known_hosts))
            with patch("app.services.storage_writability.os.access", side_effect=lambda p, mode: mode != os.R_OK):
                problems = app_route_support.startup_storage_problems(settings)
                warnings = app_route_support.startup_known_hosts_warnings(settings)
            self.assertEqual(len(problems), 1)
            self.assertIn("not readable by the app", problems[0])
            # The remedy names the file itself, not a folder write fix.
            self.assertNotIn("Cannot write to", problems[0])
            self.assertIn(f"chown {os.geteuid()}:{os.getegid()} {known_hosts}", problems[0])
            self.assertEqual(warnings, [])

    def test_untraversable_folder_is_a_problem_not_an_exception(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            locked = root / "locked"
            settings = self.settings_with_known_hosts(root, str(locked / "known_hosts"))
            real_is_dir = Path.is_dir

            def is_dir(self: Path) -> bool:
                if self == locked:
                    raise PermissionError(13, "denied")
                return real_is_dir(self)

            with patch("app.services.storage_writability.Path.is_dir", is_dir):
                problems = app_route_support.startup_storage_problems(settings)
            self.assertEqual(len(problems), 1)
            self.assertIn(f"Cannot open the known-hosts folder {locked}", problems[0])

    def test_unwritable_folder_without_a_file_is_still_a_down_problem(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "host-trust").mkdir()
            settings = self.settings_with_known_hosts(root, str(root / "host-trust" / "known_hosts"))
            with patch("app.services.storage_writability.os.access", return_value=False):
                self.assertEqual(len(app_route_support.startup_storage_problems(settings)), 1)
                self.assertEqual(app_route_support.startup_known_hosts_warnings(settings), [])

    def test_per_system_configured_path_is_checked(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            settings = self.settings_with_known_hosts(root, str(root / "data" / "known_hosts"))
            settings.systems = [
                SystemConfig(id="secondary", ssh=SSHConfig(known_hosts_path=str(root / "absent" / "known_hosts")))
            ]
            problems = app_route_support.startup_storage_problems(settings)
            self.assertEqual(len(problems), 1)
            self.assertIn(str(root / "absent"), problems[0])


class HealthzTests(unittest.TestCase):
    def call_healthz(
        self,
        snapshot: InventorySnapshot | None,
        problems: tuple[str, ...] = (),
        known_hosts_warnings: tuple[str, ...] = (),
        others: dict[str, InventorySnapshot | None | str] | None = None,
    ) -> tuple[int, dict]:
        service = Mock()
        service.peek_cached_snapshot.return_value = snapshot
        other_services: dict[str, Mock | None] = {}
        for system_id, other_snapshot in (others or {}).items():
            if other_snapshot == "no-service":
                other_services[system_id] = None
                continue
            other_service = Mock()
            other_service.peek_cached_snapshot.return_value = other_snapshot
            other_services[system_id] = other_service
        request = SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    startup_problems=problems,
                    known_hosts_warnings=known_hosts_warnings,
                )
            )
        )
        route = _route("/healthz")
        registry = _registry(service, others=other_services)
        with patch.object(app_routes, "get_inventory_registry", return_value=registry):
            response = asyncio.run(route.endpoint(request))
        registry.get_service.assert_called_once_with(None)
        return response.status_code, json.loads(response.body)

    def test_missing_backup_status_degrades_only_when_expected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = str(Path(temp) / "missing.json")
            for config in (
                {"BACKUP_SCHEDULER_SOCKET": "scheduler.sock"},
                {"SCHEDULED_BACKUP_STATUS_FILE": path},
                {"BACKUP_ARCHIVE_STATUS_FILE": path},
            ):
                with (
                    self.subTest(config=config),
                    patch.dict(os.environ, config, clear=True),
                    patch("app.services.backup_health.DEFAULT_STATUS_FILE", str(Path(temp) / "default.json")),
                ):
                    status, body = self.call_healthz(None)
                    self.assertEqual(status, 200)
                    self.assertEqual(body["status"], "degraded")
                    expected = (
                        "Scheduled full backup report"
                        if "SCHEDULED_BACKUP_STATUS_FILE" in config
                        else "Backup archive report"
                    )
                    self.assertEqual(len(body["problems"]), 1)
                    self.assertIn(expected, body["problems"][0])
                    self.assertIn("first backup may still be due", body["problems"][0])
                    self.assertNotIn(temp, body["problems"][0])

    def test_default_archive_path_alone_does_not_enable_backups(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = str(Path(temp) / "archive.json")
            config = {"BACKUP_ARCHIVE_STATUS_FILE": path, "SCHEDULED_BACKUP_STATUS_FILE": " "}
            with (
                patch.dict(os.environ, config, clear=True),
                patch("app.services.backup_health.DEFAULT_STATUS_FILE", path),
            ):
                self.assertEqual(self.call_healthz(None)[1]["status"], "ok")

                for flag in ("BACKUP_CONFIG_ENABLED", "BACKUP_FULL_ENABLED"):
                    with self.subTest(flag=flag), patch.dict(os.environ, {flag: "true"}):
                        self.assertEqual(self.call_healthz(None)[1]["status"], "ok")

    def test_archive_status_requires_records(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "archive.json"
            for fields in (
                {"enabled": True, "success_count": 1},
                {"classes": {"full": "failure"}, "targets": {}},
                {"classes": {}, "targets": {"copy": False}},
            ):
                with (
                    self.subTest(fields=fields),
                    patch.dict(os.environ, {"BACKUP_ARCHIVE_STATUS_FILE": str(path)}, clear=True),
                ):
                    path.write_text(json.dumps({"schema_version": 1, **fields}), encoding="utf-8")
                    path.chmod(0o600)
                    status, body = self.call_healthz(None)
                    self.assertEqual(status, 200)
                    self.assertEqual(len(body["problems"]), 1)
                    self.assertIn("Backup archive report", body["problems"][0])

    def test_missing_full_status_preserves_archive_failures(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / "archive.json"
            archive.write_text(json.dumps({"schema_version": 1, "classes": {"full": {"ok": False}}}))
            archive.chmod(0o600)
            config = {
                "BACKUP_ARCHIVE_STATUS_FILE": str(archive),
                "SCHEDULED_BACKUP_STATUS_FILE": str(Path(temp) / "missing.json"),
            }
            with patch.dict(os.environ, config, clear=True):
                status, body = self.call_healthz(None)
                self.assertEqual(status, 200)
                self.assertEqual(len(body["problems"]), 2)
                self.assertIn("Scheduled full backup report", body["problems"][0])
                self.assertEqual(body["problems"][1], "Full backup failed: no details recorded")

    def test_empty_cache_is_waiting_not_a_problem(self) -> None:
        status, body = self.call_healthz(None)
        self.assertEqual(status, 200)
        self.assertEqual(
            body,
            {
                "status": "ok",
                "summary": "Waiting for the first inventory",
                "problems": [],
                "dependency_status": "unknown",
                "last_updated": None,
                "sources": {},
                "warnings": [],
                "cache_state": "empty",
                "scope": "default_system",
                "systems": [
                    {
                        "id": "system-a",
                        "label": "System A",
                        "default": True,
                        "status": "unknown",
                        "summary": "Waiting for the first inventory",
                        "last_updated": None,
                    }
                ],
            },
        )

    def test_other_system_failure_is_listed_without_changing_status_or_code(self) -> None:
        failing = _snapshot(api_ok=False, api_message="connection refused")
        status, body = self.call_healthz(
            _snapshot(), others={"system-b": failing, "system-c": None, "system-d": "no-service"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["summary"], "All sources OK")
        self.assertEqual(body["problems"], [])
        self.assertEqual(body["scope"], "default_system")
        by_id = {entry["id"]: entry for entry in body["systems"]}
        self.assertEqual([entry["id"] for entry in body["systems"]], ["system-a", "system-b", "system-c", "system-d"])
        self.assertEqual(by_id["system-a"]["status"], "ok")
        self.assertTrue(by_id["system-a"]["default"])
        self.assertEqual(by_id["system-b"]["status"], "degraded")
        self.assertEqual(by_id["system-b"]["summary"], "TrueNAS API degraded: connection refused")
        self.assertFalse(by_id["system-b"]["default"])
        self.assertIsNotNone(by_id["system-b"]["last_updated"])
        for idle in ("system-c", "system-d"):
            self.assertEqual(by_id[idle]["status"], "unknown")
            self.assertEqual(by_id[idle]["summary"], "Waiting for the first inventory")
            self.assertIsNone(by_id[idle]["last_updated"])

    def test_local_down_still_wins_with_other_systems_listed(self) -> None:
        status, body = self.call_healthz(
            _snapshot(), problems=(CHOWN_SENTENCE,), others={"system-b": _snapshot()}
        )
        self.assertEqual(status, 503)
        self.assertEqual(body["status"], "down")
        self.assertEqual([entry["status"] for entry in body["systems"]], ["ok", "ok"])

    def test_per_system_entries_omit_source_dumps(self) -> None:
        _status, body = self.call_healthz(_snapshot(), others={"system-b": _snapshot()})
        for entry in body["systems"]:
            self.assertEqual(set(entry), {"id", "label", "default", "status", "summary", "last_updated"})

    def test_healthy_snapshot_says_all_sources_ok_with_per_source_dump(self) -> None:
        status, body = self.call_healthz(_snapshot())
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["summary"], "All sources OK")
        self.assertEqual(body["problems"], [])
        self.assertEqual(body["dependency_status"], "ok")
        self.assertEqual(
            body["sources"],
            {
                "api": {"enabled": True, "ok": True, "message": None},
                "ssh": {"enabled": False, "ok": False, "message": None},
            },
        )
        self.assertEqual(body["warnings"], ["SES data is partial"])
        self.assertEqual(body["cache_state"], "cached")

    def test_unreachable_api_stays_200_but_names_the_reason(self) -> None:
        status, body = self.call_healthz(_snapshot(api_ok=False, api_message="connection refused"))
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "degraded")
        self.assertEqual(body["dependency_status"], "degraded")
        self.assertEqual(body["summary"], "TrueNAS API degraded: connection refused")
        self.assertEqual(body["problems"], ["TrueNAS API degraded: connection refused"])

    def test_reachable_api_with_degraded_enclosure_data_is_not_called_unreachable(self) -> None:
        message = "TrueNAS API reachable with degraded enclosure data."
        status, body = self.call_healthz(_snapshot(api_ok=False, api_message=message))
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "degraded")
        self.assertEqual(body["problems"], [f"TrueNAS API degraded: {message}"])
        self.assertNotIn("unreachable", body["summary"])

    def test_unwritable_data_folder_is_down_even_before_the_first_inventory(self) -> None:
        status, body = self.call_healthz(None, problems=(CHOWN_SENTENCE,))
        self.assertEqual(status, 503)
        self.assertEqual(body["status"], "down")
        self.assertEqual(body["dependency_status"], "unknown")
        self.assertEqual(body["summary"], f"Data folder not writable: {CHOWN_SENTENCE}")
        self.assertEqual(body["problems"], [CHOWN_SENTENCE])

    def test_unwritable_folder_and_unreachable_api_are_both_listed(self) -> None:
        status, body = self.call_healthz(_snapshot(api_ok=False, api_message=None), problems=(CHOWN_SENTENCE,))
        self.assertEqual(status, 503)
        self.assertEqual(body["status"], "down")
        self.assertEqual(body["summary"], f"Data folder not writable: {CHOWN_SENTENCE}")
        self.assertEqual(
            body["problems"],
            [CHOWN_SENTENCE, "TrueNAS API degraded: no details recorded"],
        )

    def test_ssh_and_bmc_failures_are_degraded_not_down(self) -> None:
        snapshot = _snapshot()
        snapshot.sources["ssh"] = SourceStatus(enabled=True, ok=False, message="Authentication failed.")
        snapshot.sources["bmc"] = SourceStatus(enabled=True, ok=False, message=None)
        status, body = self.call_healthz(snapshot)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "degraded")
        self.assertEqual(body["dependency_status"], "ok")
        self.assertEqual(
            body["problems"],
            ["SSH degraded: Authentication failed.", "BMC/IPMI degraded: no details recorded"],
        )
        self.assertEqual(body["summary"], "SSH degraded: Authentication failed. (and 1 more)")

    def test_disabled_ssh_is_not_a_problem(self) -> None:
        # _snapshot() carries ssh enabled=False ok=False: turned off, not failing.
        status, body = self.call_healthz(_snapshot())
        self.assertEqual((status, body["status"], body["problems"]), (200, "ok", []))

    def test_history_profile_off_is_informational_but_a_missing_selected_service_degrades(self) -> None:
        settings = Settings()
        settings.history.service_url = "http://enclosure-history:8001"
        for profiles, state in (("admin", "ok"), ("history,admin", "degraded"), ("*", "degraded")):
            with self.subTest(profiles=profiles), patch.dict(os.environ, {"COMPOSE_PROFILES": profiles}), patch.dict(
                app_route_support.HISTORY_PROBE_CACHE, clear=True
            ), patch.object(app_routes, "get_settings", return_value=settings), patch(
                "urllib.request.urlopen", side_effect=urllib.error.URLError(socket.gaierror(socket.EAI_NONAME, "missing"))
            ):
                code, body = self.call_healthz(_snapshot())
                self.assertEqual((code, body["status"]), (200, state))
                if state == "ok":
                    self.assertEqual(body.get("history"), "History is off (not listed in COMPOSE_PROFILES).")
                    self.assertEqual(body["problems"], [])
                else:
                    self.assertIn("host name does not resolve", body["summary"])

    def test_unavailable_history_service_is_degraded_not_down(self) -> None:
        problem = "History service unavailable: connection refused."
        with patch.object(app_routes, "history_service_problem", return_value=problem):
            status, body = self.call_healthz(_snapshot())
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "degraded")
        self.assertEqual(body["summary"], problem)
        self.assertEqual(body["problems"], [problem])

    def test_read_only_pinned_known_hosts_is_degraded_not_down(self) -> None:
        warning = "The known-hosts file /run/ssh/known_hosts is not writable by the app, so new host keys cannot be saved."
        status, body = self.call_healthz(_snapshot(), known_hosts_warnings=(warning,))
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "degraded")
        self.assertEqual(body["problems"], [warning])

    def test_every_remote_failure_together_is_still_200(self) -> None:
        snapshot = _snapshot(api_ok=False, api_message="connection refused")
        snapshot.sources["ssh"] = SourceStatus(enabled=True, ok=False, message="timed out")
        with patch.object(app_routes, "history_service_problem", return_value="History service unavailable: x"):
            status, body = self.call_healthz(snapshot)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "degraded")
        self.assertEqual(len(body["problems"]), 3)

    def test_api_problem_names_the_platform_api(self) -> None:
        # #1066: a QuantaStor or ESXi failure is not called a TrueNAS API failure.
        for platform, label in (("core", "TrueNAS API"), ("scale", "TrueNAS API"), ("quantastor", "QuantaStor API")):
            with self.subTest(platform=platform):
                snapshot = _snapshot(api_ok=False, api_message="connection refused")
                snapshot.selected_system_platform = platform
                _status, body = self.call_healthz(snapshot)
                self.assertEqual(body["problems"], [f"{label} degraded: connection refused"])

    def test_unused_api_is_never_a_problem(self) -> None:
        snapshot = _snapshot()
        snapshot.selected_system_platform = "linux"
        snapshot.sources["api"] = SourceStatus(enabled=False, ok=True, message="not used")
        _status, body = self.call_healthz(snapshot)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["dependency_status"], "ok")

    def test_livez_is_unchanged(self) -> None:
        response = asyncio.run(_route("/livez").endpoint())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.body)["status"], "ok")


class StorageReprobeTests(unittest.TestCase):
    def _request(self, directories: tuple[str, ...], problems: tuple[str, ...], checked_at: float) -> SimpleNamespace:
        state = SimpleNamespace(
            startup_problems=problems,
            writable_directories=directories,
            storage_checked_at_monotonic=checked_at,
        )
        return SimpleNamespace(app=SimpleNamespace(state=state))

    def test_recent_probe_is_reused(self) -> None:
        request = self._request(("/app/data",), (CHOWN_SENTENCE,), checked_at=1000.0)
        with (
            patch.object(app_main.time, "monotonic", return_value=1010.0),
            patch.object(app_route_support, "probe_writable_directories") as probe,
        ):
            self.assertEqual(app_route_support.refresh_storage_problems(request), [CHOWN_SENTENCE])
        probe.assert_not_called()

    def test_a_fixed_folder_clears_the_down_state_without_a_restart(self) -> None:
        request = self._request(("/app/data",), (CHOWN_SENTENCE,), checked_at=1000.0)
        with (
            patch.object(app_main.time, "monotonic", return_value=1031.0),
            patch.object(app_route_support, "probe_writable_directories", return_value=[]) as probe,
        ):
            self.assertEqual(app_route_support.refresh_storage_problems(request), [])
        probe.assert_called_once_with(("/app/data",))
        self.assertEqual(request.app.state.startup_problems, ())
        self.assertEqual(request.app.state.storage_checked_at_monotonic, 1031.0)

    def test_a_folder_that_turns_read_only_is_noticed_and_logged_once(self) -> None:
        request = self._request(("/app/data",), (), checked_at=1000.0)
        with (
            patch.object(app_main.time, "monotonic", return_value=1031.0),
            patch.object(app_route_support, "probe_writable_directories", return_value=[CHOWN_SENTENCE]),
            self.assertLogs(app_main.logger, level="ERROR") as logs,
        ):
            self.assertEqual(app_route_support.refresh_storage_problems(request), [CHOWN_SENTENCE])
        self.assertEqual(len(logs.records), 1)

    def test_real_probe_round_trip_on_a_writable_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            request = self._request((temp_dir,), (CHOWN_SENTENCE,), checked_at=0.0)
            self.assertEqual(app_route_support.refresh_storage_problems(request), [])
            self.assertEqual(list(Path(temp_dir).iterdir()), [])

    def test_create_app_records_the_probe_directories(self) -> None:
        application = app_main.create_app()
        self.assertTrue(application.state.writable_directories)
        self.assertIsInstance(application.state.storage_checked_at_monotonic, float)
        self.assertIsInstance(application.state.known_hosts_warnings, tuple)

    def test_reprobe_sets_logs_once_and_clears_known_hosts_warnings(self) -> None:
        warning = "The known-hosts file /run/ssh/known_hosts is not writable by the app."
        request = self._request(("/app/data",), (), checked_at=0.0)
        request.app.state.known_hosts_files = (KnownHostsFile("/run/ssh/known_hosts", auto_pin=True),)
        request.app.state.known_hosts_warnings = ()
        with (
            patch.object(app_route_support, "probe_writable_directories", return_value=[]),
            patch.object(app_route_support, "check_known_hosts_files", return_value=([], [warning])),
            self.assertLogs(app_main.logger, level="WARNING") as logs,
        ):
            self.assertEqual(app_route_support.refresh_storage_problems(request), [])
            request.app.state.storage_checked_at_monotonic = 0.0
            self.assertEqual(app_route_support.refresh_storage_problems(request), [])
        self.assertEqual([r.getMessage() for r in logs.records], [warning])
        self.assertEqual(request.app.state.known_hosts_warnings, (warning,))
        request.app.state.storage_checked_at_monotonic = 0.0
        with (
            patch.object(app_route_support, "probe_writable_directories", return_value=[]),
            patch.object(app_route_support, "check_known_hosts_files", return_value=([], [])),
            self.assertLogs(app_main.logger, level="INFO") as logs,
        ):
            app_route_support.refresh_storage_problems(request)
        self.assertEqual(request.app.state.known_hosts_warnings, ())
        self.assertIn("Pinned known-hosts files are writable again.", [r.getMessage() for r in logs.records])

    def test_folder_fixed_but_file_read_only_does_not_claim_all_writable(self) -> None:
        warning = "The known-hosts file /run/ssh/known_hosts is not writable by the app."
        request = self._request(("/app/data",), (CHOWN_SENTENCE,), checked_at=0.0)
        request.app.state.known_hosts_files = (KnownHostsFile("/run/ssh/known_hosts", auto_pin=True),)
        request.app.state.known_hosts_warnings = ()
        with (
            patch.object(app_route_support, "probe_writable_directories", return_value=[]),
            patch.object(app_route_support, "check_known_hosts_files", return_value=([], [warning])),
            self.assertLogs(app_main.logger, level="INFO") as logs,
        ):
            app_route_support.refresh_storage_problems(request)
        self.assertNotIn(
            "Data, log and known-hosts folders are writable again.",
            [r.getMessage() for r in logs.records],
        )

    def test_config_reload_recomputes_known_hosts_warnings_for_the_new_paths(self) -> None:
        state = SimpleNamespace(known_hosts_warnings=("stale warning",))
        application = SimpleNamespace(state=state)
        settings = Settings()
        with patch.object(app_route_support, "startup_known_hosts_warnings", return_value=[]) as recompute:
            app_route_support.after_config_reload(application, settings, settings)
        recompute.assert_called_once_with(settings)
        self.assertEqual(state.known_hosts_warnings, ())


class _FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self, _limit: int = -1) -> bytes:
        return self._body


class HistoryProbeTests(unittest.TestCase):
    URL = "http://history.example.test:8001"

    def setUp(self) -> None:
        app_route_support.HISTORY_PROBE_CACHE.clear()
        self.addCleanup(app_route_support.HISTORY_PROBE_CACHE.clear)

    def _probe(self, **urlopen: object) -> str | None:
        with patch.object(app_route_support.urllib.request, "urlopen", **urlopen):
            return app_route_support._probe_history_service(self.URL, 2.0)

    def test_healthy_history_is_not_a_problem(self) -> None:
        self.assertIsNone(self._probe(return_value=_FakeResponse(b'{"status": "ok"}')))

    def test_degraded_history_carries_its_detail(self) -> None:
        body = b'{"status": "degraded", "detail": "The last background collection failed."}'
        self.assertEqual(
            self._probe(return_value=_FakeResponse(body)),
            "History service degraded: The last background collection failed.",
        )

    def test_history_storage_fault_is_named(self) -> None:
        error = urllib.error.HTTPError(f"{self.URL}/healthz", 503, "down", {}, io.BytesIO(b"{}"))
        self.assertIn("local storage fault", self._probe(side_effect=error) or "")

    def test_refused_connection_is_named(self) -> None:
        error = urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        self.assertEqual(self._probe(side_effect=error), "History service unavailable: connection refused.")

    def test_timeout_is_named(self) -> None:
        self.assertEqual(
            self._probe(side_effect=TimeoutError()),
            "History service unavailable: no answer within 2 seconds.",
        )

    def test_unresolvable_default_compose_host_means_not_deployed(self) -> None:
        error = urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))
        with patch.object(app_route_support.urllib.request, "urlopen", side_effect=error):
            self.assertIsNone(app_route_support._probe_history_service("http://enclosure-history:8001", 2.0))

    def test_unresolvable_custom_host_is_a_problem(self) -> None:
        error = urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))
        self.assertEqual(
            self._probe(side_effect=error),
            "History service unavailable: its host name does not resolve.",
        )

    def test_unreadable_answer_is_named(self) -> None:
        self.assertIn("unreadable", self._probe(return_value=_FakeResponse(b"not json")) or "")

    def test_unconfigured_history_is_not_probed(self) -> None:
        with patch.object(app_route_support, "_probe_history_service") as probe:
            self.assertIsNone(app_route_support.history_service_problem(Settings()))
        probe.assert_not_called()

    def test_answers_are_cached_and_the_timeout_is_capped(self) -> None:
        settings = Settings()
        settings.history.service_url = self.URL
        settings.history.timeout_seconds = 10
        clock = [1000.0]
        with (
            patch.object(app_route_support, "_probe_history_service", return_value="History service unavailable: x") as probe,
            patch.object(app_main.time, "monotonic", side_effect=lambda: clock[0]),
        ):
            app_route_support.history_service_problem(settings)
            clock[0] += 9.0
            app_route_support.history_service_problem(settings)
            self.assertEqual(probe.call_count, 1)
            clock[0] += 2.0
            app_route_support.history_service_problem(settings)
            self.assertEqual(probe.call_count, 2)
        probe.assert_called_with(self.URL, app_route_support.HISTORY_PROBE_MAX_TIMEOUT_SECONDS)


class AdminProbeCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        app_route_support.ADMIN_PROBE_CACHE.clear()
        self.addCleanup(app_route_support.ADMIN_PROBE_CACHE.clear)
        # Run the background refresh inline so each TTL test can count probes.
        inline = patch.object(app_route_support, "_start_admin_probe_refresh", side_effect=app_route_support._refresh_admin_probe)
        inline.start()
        self.addCleanup(inline.stop)

    def test_failed_probe_is_remembered_for_ten_seconds(self) -> None:
        clock = [1000.0]
        with (
            patch.object(app_route_support, "_probe_admin_service", return_value=False) as probe,
            patch.object(app_main.time, "monotonic", side_effect=lambda: clock[0]),
        ):
            self.assertFalse(app_route_support.admin_service_reachable("http://admin.example.test:8002", 0.75))
            clock[0] += 9.0
            self.assertFalse(app_route_support.admin_service_reachable("http://admin.example.test:8002", 0.75))
            self.assertEqual(probe.call_count, 1)
            clock[0] += 2.0
            self.assertFalse(app_route_support.admin_service_reachable("http://admin.example.test:8002", 0.75))
            self.assertEqual(probe.call_count, 2)

    def test_successful_probe_is_remembered_for_thirty_seconds(self) -> None:
        clock = [1000.0]
        with (
            patch.object(app_route_support, "_probe_admin_service", return_value=True) as probe,
            patch.object(app_main.time, "monotonic", side_effect=lambda: clock[0]),
        ):
            self.assertTrue(app_route_support.admin_service_reachable("http://admin.example.test:8002", 0.75))
            clock[0] += 29.0
            self.assertTrue(app_route_support.admin_service_reachable("http://admin.example.test:8002", 0.75))
            self.assertEqual(probe.call_count, 1)
            clock[0] += 2.0
            self.assertTrue(app_route_support.admin_service_reachable("http://admin.example.test:8002", 0.75))
            self.assertEqual(probe.call_count, 2)

    def test_cache_is_per_service_url(self) -> None:
        with patch.object(app_route_support, "_probe_admin_service", side_effect=[False, True]) as probe:
            self.assertFalse(app_route_support.admin_service_reachable("http://admin-a.example.test:8002", 0.75))
            self.assertTrue(app_route_support.admin_service_reachable("http://admin-b.example.test:8002", 0.75))
        self.assertEqual(probe.call_count, 2)

    def test_launch_state_reports_stopped_when_configured_but_unreachable(self) -> None:
        settings = Settings()
        settings.admin.service_url = "http://enclosure-admin:8002"
        with patch.object(app_route_support, "_probe_admin_service", return_value=False):
            state = app_route_support.resolve_admin_launch_url(_request(), settings)
        self.assertEqual(state, app_route_support.AdminLaunchState(url=None, stopped=True))

    def test_launch_state_carries_the_url_when_admin_answers(self) -> None:
        settings = Settings()
        settings.admin.service_url = "http://enclosure-admin:8002"
        settings.admin.port = 8082
        with patch.object(app_route_support, "_probe_admin_service", return_value=True):
            state = app_route_support.resolve_admin_launch_url(_request(), settings)
        self.assertEqual(state, app_route_support.AdminLaunchState(url="http://testserver:8082", stopped=False))

    def test_launch_state_is_none_when_admin_is_not_configured(self) -> None:
        with patch.object(app_route_support, "_probe_admin_service") as probe:
            self.assertIsNone(app_route_support.resolve_admin_launch_url(_request(), Settings()))
        probe.assert_not_called()


class AdminLaunchURLTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = Settings()
        self.settings.admin.service_url = "http://admin.example.test:8002"

    def test_ipv6_derived_authority_has_brackets_and_the_admin_port(self) -> None:
        for host in ("[2001:db8::1]", "[2001:db8::1]:8080"):
            for scheme in ("http", "https"):
                for port in (8082, 9443):
                    with self.subTest(host=host, scheme=scheme, port=port):
                        request = _request("/ignored-path", host=host, scheme=scheme)
                        self.assertEqual(request.url.hostname, "2001:db8::1")
                        self.settings.admin.port = port
                        with patch.object(app_route_support, "admin_service_reachable", return_value=True) as probe:
                            state = app_route_support.resolve_admin_launch_url(request, self.settings)
                        probe.assert_called_once_with(
                            self.settings.admin.service_url, self.settings.admin.timeout_seconds,
                        )
                        self.assertEqual(
                            state,
                            app_route_support.AdminLaunchState(url=f"{scheme}://[2001:db8::1]:{port}", stopped=False),
                        )
                        assert state is not None
                        parsed = urlsplit(state.url)
                        self.assertEqual((parsed.scheme, parsed.hostname, parsed.port), (scheme, "2001:db8::1", port))
                        self.assertEqual((parsed.path, parsed.query, parsed.fragment), ("", "", ""))

    def test_dns_and_ipv4_derived_authorities_keep_existing_behavior(self) -> None:
        for hostname in ("ui.example.test", "192.0.2.1"):
            for suffix in ("", ":8080"):
                for scheme in ("http", "https"):
                    with self.subTest(hostname=hostname, suffix=suffix, scheme=scheme):
                        self.settings.admin.port = 9443
                        with patch.object(app_route_support, "admin_service_reachable", return_value=True):
                            state = app_route_support.resolve_admin_launch_url(
                                _request(host=hostname + suffix, scheme=scheme), self.settings,
                            )
                        self.assertEqual(
                            state,
                            app_route_support.AdminLaunchState(url=f"{scheme}://{hostname}:9443", stopped=False),
                        )
                        assert state is not None
                        parsed = urlsplit(state.url)
                        self.assertEqual((parsed.hostname, parsed.port), (hostname, 9443))

    def test_explicit_public_url_overrides_request_scheme_host_and_admin_port(self) -> None:
        for public_url in ("https://[2001:db8::2]:9443/setup", "https://admin.example.test/setup"):
            with self.subTest(public_url=public_url):
                self.settings.admin.public_url = f" {public_url}/ "
                with patch.object(app_route_support, "admin_service_reachable", return_value=True) as probe:
                    state = app_route_support.resolve_admin_launch_url(
                        _request(host="[2001:db8::1]:8080"), self.settings,
                    )
                probe.assert_called_once_with(
                    self.settings.admin.service_url, self.settings.admin.timeout_seconds,
                )
                self.assertEqual(state, app_route_support.AdminLaunchState(url=public_url, stopped=False))

    def test_stopped_admin_does_not_expose_derived_or_explicit_ipv6_url(self) -> None:
        for public_url in (None, "https://[2001:db8::2]:9443/setup"):
            with self.subTest(public_url=public_url):
                self.settings.admin.public_url = public_url
                with patch.object(app_route_support, "admin_service_reachable", return_value=False) as probe:
                    state = app_route_support.resolve_admin_launch_url(
                        _request(host="[2001:db8::1]", scheme="https"), self.settings,
                    )
                probe.assert_called_once_with(
                    self.settings.admin.service_url, self.settings.admin.timeout_seconds,
                )
                self.assertEqual(state, app_route_support.AdminLaunchState(url=None, stopped=True))

    def test_missing_service_does_not_probe_or_expose_an_ipv6_url(self) -> None:
        self.settings.admin.service_url = ""
        for public_url in (None, "https://[2001:db8::2]:9443/setup"):
            with self.subTest(public_url=public_url):
                self.settings.admin.public_url = public_url
                with patch.object(app_route_support, "admin_service_reachable") as probe:
                    self.assertIsNone(app_route_support.resolve_admin_launch_url(
                        _request(host="[2001:db8::1]"), self.settings,
                    ))
                probe.assert_not_called()

    def test_index_renders_the_real_derived_ipv6_system_setup_link(self) -> None:
        self.settings.systems = [SystemConfig(id="system-a", label="System A")]
        self.settings.default_system_id = "system-a"
        self.settings.admin.port = 9443
        release_service = Mock()
        release_service.snapshot.return_value = {}
        with (
            patch.object(app_routes, "get_settings", return_value=self.settings),
            patch.object(app_routes, "get_inventory_registry", return_value=_registry(_service())),
            patch.object(app_routes, "get_release_status_service", return_value=release_service),
            patch.object(app_route_support, "admin_service_reachable", return_value=True) as probe,
        ):
            response = asyncio.run(_route("/").endpoint(
                request=_request(host="[2001:db8::1]:8080", scheme="https"),
                system_id=None, enclosure_id=None,
            ))
        probe.assert_called_once_with(self.settings.admin.service_url, self.settings.admin.timeout_seconds)
        self.assertEqual(response.status_code, 200)
        page = response.body.decode("utf-8")
        self.assertIn('href="https://[2001:db8::1]:9443"', page)
        self.assertIn(">System Setup</a>", page)
        self.assertNotIn('id="admin-launch-stopped"', page)


class AdminProbeHotPathTests(unittest.TestCase):
    """A page load never waits for an admin probe once there is an answer (#453)."""

    URL = "http://admin.example.test:8002"

    def setUp(self) -> None:
        app_route_support.ADMIN_PROBE_CACHE.clear()
        self.addCleanup(app_route_support.ADMIN_PROBE_CACHE.clear)
        app_route_support._ADMIN_PROBE_REFRESHING.clear()
        self.addCleanup(app_route_support._ADMIN_PROBE_REFRESHING.clear)

    def _expire(self) -> None:
        for entry in app_route_support.ADMIN_PROBE_CACHE.values():
            entry.expires_at_monotonic = 0.0

    def _wait_for_background_refresh(self) -> None:
        # The refresh runs on its own thread; wait for it, failing only on a hang.
        deadline = time.monotonic() + HANG_TIMEOUT_SECONDS
        while self.URL in app_route_support._ADMIN_PROBE_REFRESHING:
            if time.monotonic() > deadline:
                self.fail("the background admin probe refresh did not finish")
            time.sleep(0.005)

    def test_expired_answer_is_served_at_once_and_refreshed_in_the_background(self) -> None:
        release = threading.Event()
        started = threading.Event()
        answers = iter([False, True])

        def probe(_url: str, _timeout: float) -> bool:
            answer = next(answers)
            if answer:
                started.set()
                release.wait(5)
            return answer

        with patch.object(app_route_support, "_probe_admin_service", side_effect=probe) as mocked:
            self.assertFalse(app_route_support.admin_service_reachable(self.URL, 0.75))
            self._expire()
            begun = time.perf_counter()
            # The slow probe is still blocked, yet the lookup answers with the last state.
            self.assertFalse(app_route_support.admin_service_reachable(self.URL, 0.75))
            self.assertLess(time.perf_counter() - begun, 0.5)
            self.assertTrue(started.wait(5))
            # A second expired lookup while that probe runs starts no other probe.
            self.assertFalse(app_route_support.admin_service_reachable(self.URL, 0.75))
            release.set()
            self._wait_for_background_refresh()
            self.assertEqual(mocked.call_count, 2)
        self.assertTrue(app_route_support.admin_service_reachable(self.URL, 0.75))

    def test_failed_background_refresh_keeps_serving_and_retries(self) -> None:
        with patch.object(app_route_support, "_probe_admin_service", return_value=True):
            self.assertTrue(app_route_support.admin_service_reachable(self.URL, 0.75))
        self._expire()
        with (
            patch.object(app_route_support, "_probe_admin_service", side_effect=RuntimeError("synthetic")),
            patch.object(app_route_support, "_start_admin_probe_refresh",
                         side_effect=lambda url, timeout: self.assertRaises(
                             RuntimeError, app_route_support._refresh_admin_probe, url, timeout)),
        ):
            self.assertTrue(app_route_support.admin_service_reachable(self.URL, 0.75))
        # The refresh marker is cleared, so the next lookup can try again.
        self.assertNotIn(self.URL, app_route_support._ADMIN_PROBE_REFRESHING)

    def test_refresh_landing_before_the_lock_is_not_repeated(self) -> None:
        """A caller that read the expired entry re-checks the cache under the lock."""

        with patch.object(app_route_support, "_probe_admin_service", return_value=False):
            self.assertFalse(app_route_support.admin_service_reachable(self.URL, 0.75))
        self._expire()
        url = self.URL
        real_lock = app_route_support._ADMIN_PROBE_LOCK

        class RefreshLandsFirst:
            """Lets another caller's refresh finish between the unlocked read and the lock."""

            landed = False

            def __enter__(self):
                if not RefreshLandsFirst.landed:
                    RefreshLandsFirst.landed = True
                    app_route_support.ADMIN_PROBE_CACHE[url] = app_route_support.AdminProbeCacheEntry(
                        reachable=True, expires_at_monotonic=time.monotonic() + 30,
                    )
                return real_lock.__enter__()

            def __exit__(self, *exc):
                return real_lock.__exit__(*exc)

        with (
            patch.object(app_route_support, "_ADMIN_PROBE_LOCK", RefreshLandsFirst()),
            patch.object(app_route_support, "_probe_admin_service") as probe,
            patch.object(app_route_support, "_start_admin_probe_refresh") as start,
        ):
            # The fresh answer wins over the stale pre-lock read; no second probe.
            self.assertTrue(app_route_support.admin_service_reachable(self.URL, 0.75))
        probe.assert_not_called()
        start.assert_not_called()
        self.assertNotIn(self.URL, app_route_support._ADMIN_PROBE_REFRESHING)

    def test_concurrent_expired_lookups_start_one_refresh(self) -> None:
        with patch.object(app_route_support, "_probe_admin_service", return_value=False):
            self.assertFalse(app_route_support.admin_service_reachable(self.URL, 0.75))
        self._expire()
        gate = threading.Barrier(16)
        results: list[bool] = []
        results_lock = threading.Lock()

        def page_load() -> None:
            gate.wait(5)
            answer = app_route_support.admin_service_reachable(self.URL, 0.75)
            with results_lock:
                results.append(answer)

        with patch.object(app_route_support, "_probe_admin_service", return_value=True) as probe:
            for _round in range(20):
                threads = [threading.Thread(target=page_load) for _ in range(16)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(5)
                gate.reset()
                self._wait_for_background_refresh()
                # Every round after the first sees a fresh answer: no more probes.
                self.assertEqual(probe.call_count, 1)
        self.assertEqual(len(results), 16 * 20)
        self.assertTrue(app_route_support.admin_service_reachable(self.URL, 0.75))

    def test_startup_warm_fills_the_cache_before_the_first_page(self) -> None:
        settings = Settings()
        settings.admin.service_url = self.URL
        with (
            patch.object(app_route_support, "_probe_admin_service", return_value=False) as probe,
        ):
            app_main.warm_admin_probe(settings, Mock(wait=Mock(return_value=False)))
            self.assertIn(self.URL, app_route_support.ADMIN_PROBE_CACHE)
            probe.reset_mock()
            app_route_support.resolve_admin_launch_url(_request(), settings)
        probe.assert_not_called()

    def test_startup_warm_asks_again_while_admin_is_still_starting(self) -> None:
        """Compose starts both together; the first page must not say Admin is down (#2051)."""
        settings = Settings()
        settings.admin.service_url = self.URL
        with (
            patch.object(app_route_support, "_probe_admin_service", side_effect=[False, False, True]) as probe,
        ):
            app_main.warm_admin_probe(settings, Mock(wait=Mock(return_value=False)))
            state = app_route_support.resolve_admin_launch_url(_request(), settings)
        self.assertEqual(probe.call_count, 3)
        self.assertFalse(state.stopped)

    def test_startup_warm_ends_when_the_app_stops(self) -> None:
        with (
            patch.dict("os.environ", {"ADMIN_SERVICE_URL": self.URL}),
            patch.object(app_main, "warm_admin_probe") as warm,
        ):
            app = app_main.create_app()

            async def run() -> threading.Event:
                async with app.router.lifespan_context(app):
                    stopping = warm.call_args.args[1]
                    self.assertFalse(stopping.is_set())
                return stopping

            stopping = asyncio.run(run())
        self.assertTrue(stopping.is_set())
        settings = Settings()
        settings.admin.service_url = self.URL
        with patch.object(app_route_support, "_probe_admin_service", return_value=False) as probe:
            app_route_support.warm_admin_probe(settings, stopping)
        self.assertEqual(probe.call_count, 1)

    def test_startup_warm_skips_an_unconfigured_admin(self) -> None:
        with patch.object(app_route_support, "_probe_admin_service") as probe:
            app_main.warm_admin_probe(Settings(), threading.Event())
        probe.assert_not_called()


class IndexPageTests(unittest.TestCase):
    def render_index(self, admin_state, *, startup_problems: tuple[str, ...] = (), admin_service_url: str = "") -> str:
        settings = Settings(
            systems=[SystemConfig(id="system-a", label="System A")],
            default_system_id="system-a",
        )
        settings.admin.service_url = admin_service_url
        release_service = Mock()
        release_service.snapshot.return_value = {}
        route = _route("/")
        previous_problems = getattr(app_main.app.state, "startup_problems", ())
        previous_checked_at = getattr(app_main.app.state, "storage_checked_at_monotonic", None)
        app_main.app.state.startup_problems = startup_problems
        app_main.app.state.storage_checked_at_monotonic = time.monotonic()
        try:
            with (
                patch.object(app_routes, "get_settings", return_value=settings),
                patch.object(app_routes, "get_inventory_registry", return_value=_registry(_service())),
                patch.object(app_routes, "get_release_status_service", return_value=release_service),
                patch.object(app_routes, "resolve_admin_launch_url", return_value=admin_state),
            ):
                response = asyncio.run(route.endpoint(request=_request(), system_id=None, enclosure_id=None))
        finally:
            app_main.app.state.startup_problems = previous_problems
            app_main.app.state.storage_checked_at_monotonic = previous_checked_at
        self.assertEqual(response.status_code, 200)
        return response.body.decode("utf-8")

    def test_stopped_admin_renders_a_disabled_button_with_the_restart_command(self) -> None:
        page = self.render_index(app_route_support.AdminLaunchState(url=None, stopped=True))
        self.assertIn('id="admin-launch-stopped"', page)
        self.assertIn(">System Setup</button>", page)
        self.assertIn("disabled", page.split('id="admin-launch-stopped"', 1)[1].split("</button>", 1)[0])
        self.assertIn("Admin is not answering. It stops on its own only if ADMIN_AUTO_STOP_SECONDS is set.", page)
        self.assertIn("docker compose up -d enclosure-admin", page)
        self.assertNotIn('href="http://testserver:8082"', page)

    def test_running_admin_keeps_the_link(self) -> None:
        page = self.render_index(app_route_support.AdminLaunchState(url="http://testserver:8082", stopped=False))
        self.assertIn('href="http://testserver:8082"', page)
        self.assertNotIn("Admin is not answering", page)

    def test_admin_profile_hint_never_hides_a_reachable_service(self) -> None:
        stopped = app_route_support.AdminLaunchState(url=None, stopped=True)
        running = app_route_support.AdminLaunchState(url="http://testserver:8082", stopped=False)
        url = "http://enclosure-admin:8002"
        with patch.dict(os.environ, {"COMPOSE_PROFILES": "history"}):
            self.assertIn("not listed in COMPOSE_PROFILES", self.render_index(stopped, admin_service_url=url))
            self.assertIn('href="http://testserver:8082"', self.render_index(running, admin_service_url=url))
            self.assertNotIn("not listed in COMPOSE_PROFILES", self.render_index(stopped, admin_service_url="http://admin.example.test"))
        with patch.dict(os.environ, {"COMPOSE_PROFILES": "history,admin"}):
            self.assertNotIn("not listed in COMPOSE_PROFILES", self.render_index(stopped, admin_service_url=url))

    def test_unconfigured_admin_hides_the_button(self) -> None:
        page = self.render_index(None)
        self.assertNotIn("System Setup", page)

    def test_startup_problems_appear_in_the_warnings_panel_and_bootstrap(self) -> None:
        page = self.render_index(None, startup_problems=(CHOWN_SENTENCE,))
        self.assertIn(f'<div class="warning-item">{CHOWN_SENTENCE}</div>', page)
        self.assertIn("SES data is partial", page)
        self.assertLess(page.index(CHOWN_SENTENCE), page.index("SES data is partial"))


class InventoryRefreshWarningTests(unittest.TestCase):
    KNOWN_HOSTS_WARNING = "The known-hosts file /run/ssh/known_hosts is not writable by the app."

    def fetch_inventory(self, *, checked_at: float, probe_lines: list[str]) -> dict:
        state = app_main.app.state
        names = ("startup_problems", "known_hosts_warnings", "storage_checked_at_monotonic", "writable_directories")
        previous = {name: getattr(state, name, None) for name in names}
        state.startup_problems = (CHOWN_SENTENCE,)
        state.known_hosts_warnings = (self.KNOWN_HOSTS_WARNING,)
        state.storage_checked_at_monotonic = checked_at
        state.writable_directories = ("/app/data",)
        try:
            with (
                patch.object(app_routes, "get_inventory_registry", return_value=_registry(_service())),
                patch.object(app_route_support, "probe_writable_directories", return_value=probe_lines),
                patch.object(
                    app_route_support,
                    "check_known_hosts_files",
                    return_value=([], [self.KNOWN_HOSTS_WARNING]),
                ),
            ):
                response = asyncio.run(
                    _route("/api/inventory").endpoint(
                        request=_request("/api/inventory"),
                        force=False,
                        system_id=None,
                        enclosure_id=None,
                    )
                )
        finally:
            for name, value in previous.items():
                setattr(state, name, value)
        self.assertEqual(response.status_code, 200)
        return json.loads(response.body)

    def test_refresh_keeps_the_startup_and_known_hosts_warnings_the_page_shows(self) -> None:
        payload = self.fetch_inventory(checked_at=time.monotonic(), probe_lines=[])
        self.assertEqual(
            payload["warnings"],
            [CHOWN_SENTENCE, self.KNOWN_HOSTS_WARNING, "SES data is partial"],
        )

    def test_refresh_reprobes_a_stale_storage_check(self) -> None:
        payload = self.fetch_inventory(checked_at=0.0, probe_lines=[])
        self.assertEqual(payload["warnings"], [self.KNOWN_HOSTS_WARNING, "SES data is partial"])

    def test_concurrent_refreshes_after_expiry_run_the_probe_once(self) -> None:
        state = SimpleNamespace(
            writable_directories=("/app/data",),
            startup_problems=(),
            storage_checked_at_monotonic=0.0,
        )
        request = SimpleNamespace(app=SimpleNamespace(state=state))
        calls: list[int] = []

        def slow_probe(directories):
            calls.append(1)
            time.sleep(0.2)
            return [CHOWN_SENTENCE]

        start = threading.Barrier(2)
        results: list[list[str]] = []

        def refresh() -> None:
            start.wait()
            results.append(app_route_support.refresh_storage_problems(request))

        with (
            patch.object(app_route_support, "probe_writable_directories", side_effect=slow_probe),
            patch.object(app_route_support, "check_known_hosts_files", return_value=([], [])),
        ):
            threads = [threading.Thread(target=refresh) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
        self.assertEqual(len(calls), 1)
        self.assertEqual(results, [[CHOWN_SENTENCE], [CHOWN_SENTENCE]])


class BackupHealthTruthTests(unittest.TestCase):
    def test_schedule_lateness_exemptions_dst_and_legacy_status_files(self) -> None:
        from datetime import datetime, timedelta, timezone

        from history_service.backup_health import (
            MISSING_SCHEDULED_REPORT,
            NO_USABLE_HISTORY_MESSAGE,
            archive_status_valid,
            evaluate_backup_health,
            status_file_summary,
            late_full_backup,
            one_shot_age_notice,
        )

        # Daily 03:00 UTC: one missed run + 4h margin = 52h.
        t0 = datetime(2026, 12, 10, 3, 0, tzinfo=timezone.utc)
        daily = {"enabled": True, "schedule": "0 3 * * *", "tz": "UTC", "started_at": t0.isoformat(), "last_ok_at": t0.isoformat()}
        self.assertFalse(late_full_backup(daily, t0 + timedelta(hours=51, minutes=59))[0])
        is_late, since, had_ok = late_full_backup(daily, t0 + timedelta(hours=52, minutes=1))
        self.assertEqual((is_late, since, had_ok), (True, t0, True))
        # Hourly (2h + 10m) and weekly (14d + 6h) scale from the plan.
        hourly = {**daily, "schedule": "0 * * * *"}
        self.assertFalse(late_full_backup(hourly, t0 + timedelta(hours=2, minutes=9))[0])
        self.assertTrue(late_full_backup(hourly, t0 + timedelta(hours=2, minutes=11))[0])
        weekly = {**daily, "schedule": "0 3 * * 4"}  # 2026-12-10 is Thursday
        self.assertFalse(late_full_backup(weekly, t0 + timedelta(days=14, hours=5, minutes=59))[0])
        self.assertTrue(late_full_backup(weekly, t0 + timedelta(days=14, hours=6, minutes=1))[0])

        # A backup by hand half an hour before the nightly run stands for that run.
        by_hand = {**daily, "last_ok_at": (t0 - timedelta(minutes=30)).isoformat()}
        self.assertFalse(late_full_backup(by_hand, t0 + timedelta(hours=51))[0])
        self.assertTrue(late_full_backup(by_hand, t0 + timedelta(hours=53))[0])
        # Uneven plan: the 1st and 2nd of each month. Both next runs count, not twice the gap between them.
        uneven = {**daily, "schedule": "0 3 1,2 * *", "last_ok_at": datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc).isoformat()}
        for day, late in ((datetime(2026, 12, 31, tzinfo=timezone.utc), False), (datetime(2027, 1, 2, tzinfo=timezone.utc), True)):
            self.assertEqual(late_full_backup(uneven, day)[0], late)

        # Never an alarm on: new install before first run, switched-off class, restore pause, asleep-then-caught-up.
        new_install = {"enabled": True, "schedule": "0 3 * * *", "tz": "UTC", "started_at": t0.isoformat(), "last_ok_at": None}
        self.assertFalse(late_full_backup(new_install, t0 + timedelta(hours=30))[0])
        self.assertTrue(late_full_backup(new_install, t0 + timedelta(hours=53))[0])
        self.assertEqual(
            evaluate_backup_health(
                archive={"schema_version": 1, "config_enabled": False, "full_schedule": {**daily, "enabled": False}, "classes": {"full": {"ok": False}}, "targets": {}},
                scheduled=None, archive_expected=True, scheduled_expected=False, now=t0 + timedelta(days=10),
            ),
            [],
        )
        self.assertEqual(
            evaluate_backup_health(
                archive={"schema_version": 1, "full_schedule": daily, "no_usable_history": True, "classes": {}, "targets": {}},
                scheduled=None, archive_expected=True, scheduled_expected=False, now=t0 + timedelta(days=10), restore_paused=True,
            ),
            [],
        )
        # Host asleep for one night (Dec 11 skipped) and catches up Dec 12 03:00.
        self.assertFalse(late_full_backup(daily, datetime(2026, 12, 12, 2, 59, tzinfo=timezone.utc))[0])
        caught_up = {**daily, "last_ok_at": datetime(2026, 12, 12, 3, 0, tzinfo=timezone.utc).isoformat()}
        self.assertFalse(late_full_backup(caught_up, datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc))[0])

        # DST spring-forward (2026-03-08, 02:30 skipped in America/New_York) and fall-back (2026-11-01, 25h day).
        spring_sat = datetime(2026, 3, 7, 7, 30, tzinfo=timezone.utc)  # 02:30 EST
        spring_plan = {"enabled": True, "schedule": "30 2 * * *", "tz": "America/New_York", "started_at": spring_sat.isoformat(), "last_ok_at": spring_sat.isoformat()}
        self.assertFalse(late_full_backup(spring_plan, datetime(2026, 3, 9, 6, 30, tzinfo=timezone.utc))[0])
        fall_sat = datetime(2026, 10, 31, 7, 0, tzinfo=timezone.utc)  # 03:00 EDT
        fall_plan = {"enabled": True, "schedule": "0 3 * * *", "tz": "America/New_York", "started_at": fall_sat.isoformat(), "last_ok_at": fall_sat.isoformat()}
        self.assertFalse(late_full_backup(fall_plan, datetime(2026, 11, 2, 11, 59, tzinfo=timezone.utc))[0])

        # Upgrade from v0.24.8 / v0.24.9 status files (no full_schedule / config_enabled / no_usable_history): no false yellow.
        for legacy in (
            {"schema_version": 1, "updated_at": "2026-11-01T03:00:00+00:00", "classes": {"full": {"at": "2026-11-01T03:00:00+00:00", "ok": True}}, "targets": {}},
            {"schema_version": 1, "updated_at": "2026-12-01T03:00:00+00:00", "classes": {}, "targets": {}, "grooming": {"at": "2026-12-01T03:00:00+00:00", "ok": True, "deleted": 0}},
        ):
            self.assertEqual(
                evaluate_backup_health(archive=legacy, scheduled=None, archive_expected=True, scheduled_expected=False, now=t0 + timedelta(days=30)),
                [],
            )

        # Strict validation (#2108): non-bool ok or non-dict grooming counts as unreadable.
        self.assertFalse(archive_status_valid({"schema_version": 1, "classes": {"full": {}}, "targets": {}}))
        self.assertFalse(archive_status_valid({"schema_version": 1, "classes": {}, "targets": {}, "grooming": "ok"}))
        self.assertFalse(archive_status_valid({"schema_version": 1, "classes": {}, "targets": {}, "grooming": {"ok": "true"}}))

        # One-shot age is neutral (never late), while recorded failure counts and clears on success (#1908).
        one_shot = {"last_success_at": (t0 - timedelta(days=21)).isoformat(), "last_error_code": None}
        self.assertEqual(evaluate_backup_health(archive=None, scheduled=one_shot, archive_expected=False, scheduled_expected=True, now=t0), [])
        self.assertIn("21 days ago", one_shot_age_notice(one_shot, now=t0) or "")
        failed = evaluate_backup_health(archive=None, scheduled={**one_shot, "last_error_code": "RuntimeError"}, archive_expected=False, scheduled_expected=True, now=t0)
        # Both jobs share the file. Only the scheduler's own failure ends when its full class is off.
        off = {"classes": {"full": {"at": t0.isoformat(), "ok": False}}, "full_schedule": {"enabled": False}}
        for minutes, codes in ((0, []), (90, ["scheduled_failed"])):
            error = {**one_shot, "last_error_code": "RuntimeError", "last_failure_at": (t0 + timedelta(minutes=minutes)).isoformat()}
            found = evaluate_backup_health(archive=off, scheduled=error, archive_expected=False, scheduled_expected=True, now=t0)
            self.assertEqual([finding.code for finding in found], codes)
            with patch("history_service.scheduled_backup.read_scheduled_backup_status", return_value=error):
                _, problems, _ = status_file_summary(
                    archive_path=None, scheduled_path="status.json", restore_paused=False,
                    scheduler_full={"enabled": False, "last_run": off["classes"]["full"]},
                )
            self.assertEqual(len(problems), len(codes), "the Backups page agrees with /healthz")
        worked = {"classes": {"full": {"at": t0.isoformat(), "ok": True}}, "full_schedule": {"enabled": False}}
        error = {**one_shot, "last_error_code": "RuntimeError", "last_failure_at": (t0 + timedelta(minutes=1)).isoformat()}
        found = evaluate_backup_health(archive=worked, scheduled=error, archive_expected=False, scheduled_expected=True, now=t0)
        self.assertEqual([finding.code for finding in found], ["scheduled_failed"])
        healthy = {"enabled": True, "last_run": {"at": t0.isoformat(), "ok": True}}
        for path, expected in ((None, []), ("/missing/scheduled-backup.json", [MISSING_SCHEDULED_REPORT])):
            warnings, _, _ = status_file_summary(archive_path=None, scheduled_path=path, scheduler_full=healthy, restore_paused=False)
            self.assertEqual(warnings, expected)
        self.assertEqual([(f.code, f.tone, f.message) for f in failed], [("scheduled_failed", "error", "Scheduled full backup failed: RuntimeError")])

        # No usable backup with History said once, suppressed when lost_history already reports (#2075).
        unusable = evaluate_backup_health(
            archive={"schema_version": 1, "no_usable_history": True, "classes": {}, "targets": {}},
            scheduled=None, archive_expected=True, scheduled_expected=False, now=t0,
        )
        self.assertEqual([f.message for f in unusable], [NO_USABLE_HISTORY_MESSAGE])
        with_loss = evaluate_backup_health(
            archive={"schema_version": 1, "no_usable_history": True, "lost_history": {"backup_at": None, "copy_at": None}, "classes": {}, "targets": {}},
            scheduled=None, archive_expected=True, scheduled_expected=False, now=t0,
        )
        self.assertEqual([f.code for f in with_loss], ["lost_history"])

        # A damaged recent FULL is a yellow warning unless suppressed by a red finding or restore pause (#2076).
        one_bad = evaluate_backup_health(
            archive={"schema_version": 1, "damaged_recent_full": 1, "classes": {}, "targets": {}},
            scheduled=None, archive_expected=True, scheduled_expected=False, now=t0,
        )
        self.assertEqual([(f.code, f.tone) for f in one_bad], [("damaged_recent_full", "warning")])
        self.assertIn("Verify", one_bad[0].message)
        two_bad = evaluate_backup_health(
            archive={"schema_version": 1, "damaged_recent_full": 2, "classes": {}, "targets": {}},
            scheduled=None, archive_expected=True, scheduled_expected=False, now=t0,
        )
        self.assertIn("2 recent full backups", two_bad[0].message)
        self.assertEqual(
            evaluate_backup_health(
                archive={"schema_version": 1, "damaged_recent_full": True, "classes": {}, "targets": {}},
                scheduled=None, archive_expected=True, scheduled_expected=False, now=t0,
            ),
            [],
        )
        self.assertEqual(
            evaluate_backup_health(
                archive={"schema_version": 1, "damaged_recent_full": 1, "classes": {}, "targets": {}},
                scheduled=None, archive_expected=True, scheduled_expected=False, now=t0, restore_paused=True,
            ),
            [],
        )


if __name__ == "__main__":
    unittest.main()
