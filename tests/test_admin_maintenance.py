from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import stat
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, PropertyMock, patch

from admin_service.config import AdminSettings
from admin_service.services.backup_receipts import BackupInspectionReceiptStore
from admin_service.services.maintenance import (
    AdminMaintenanceService,
    MaintenanceOperationError,
    MaintenanceStopError,
)
from admin_service.services.runtime_control import (
    CONTAINER_CONTROL_RESPONSE_GRACE_SECONDS,
    DockerRuntimeError,
    DockerRuntimeService,
    RuntimeBusyError,
)
from app.models.domain import DebugBundleExportRequest, SystemBackupExportRequest


class FakeRuntimeService:
    """Scripted stand-in for DockerRuntimeService: which stops/starts fail is configurable."""

    def __init__(
        self,
        running: list[str],
        *,
        stop_failures: dict[str, str] | None = None,
        start_failures: dict[str, str] | None = None,
    ) -> None:
        self.running = list(running)
        self.stop_failures = dict(stop_failures or {})
        self.start_failures = dict(start_failures or {})
        self.calls: list[tuple[str, str]] = []
        self.status_calls = 0

    def running_container_keys(self, keys=None) -> list[str]:
        requested = set(self.running if keys is None else keys)
        return [key for key in self.running if key in requested]

    def require_restore_quiescence(self, stopped: list[str], *, confirm_unpaused: bool = False) -> None:
        if self.running:
            raise DockerRuntimeError("Writers are still running")

    def stop_container(self, key: str) -> None:
        self.calls.append(("stop", key))
        if key in self.stop_failures:
            raise DockerRuntimeError(self.stop_failures[key])
        self.running.remove(key)

    def start_container(self, key: str) -> None:
        self.calls.append(("start", key))
        if key in self.start_failures:
            raise DockerRuntimeError(self.start_failures[key])
        self.running.append(key)

    def status_payload(self) -> dict[str, Any]:
        self.status_calls += 1
        return {"available": True, "running": list(self.running)}


class FakeBackupService:
    def __init__(self, *, fail: Exception | None = None) -> None:
        self.fail = fail
        self.export_calls = 0
        self.import_calls = 0
        self.debug_calls: list[dict[str, Any]] = []

    def export_bundle(self, **kwargs: Any) -> str:
        self.export_calls += 1
        if self.fail:
            raise self.fail
        return "artifact"

    def export_bundle_to_file(self, **kwargs: Any) -> str:
        return self.export_bundle(**kwargs)

    def export_debug_bundle(self, **kwargs: Any) -> str:
        self.debug_calls.append(kwargs)
        if self.fail:
            raise self.fail
        return "debug-artifact"

    def export_debug_bundle_to_file(self, **kwargs: Any) -> str:
        return self.export_debug_bundle(**kwargs)

    def import_bundle(self, content: bytes, *, passphrase: str | None = None) -> dict[str, Any]:
        self.import_calls += 1
        if self.fail:
            raise self.fail
        return {"ok": True}


def build_service(runtime: FakeRuntimeService, backup: FakeBackupService) -> AdminMaintenanceService:
    return AdminMaintenanceService(backup, runtime, clean_backup_targets=("ui", "history"))


def quiesced_import(
    service: AdminMaintenanceService,
    content: bytes,
    *,
    stop_services: bool = False,
    restart_services: bool = True,
) -> tuple[Any, Any]:
    """Run the fake import inside the real quiesce/restart harness."""
    return service._run_with_quiesced_services(
        lambda _stopped: service.backup_service.import_bundle(content),
        stop_services=stop_services,
        restart_services=restart_services,
    )


# Without it a restore asks the default addresses of UI and History.
nothing_answers = patch("admin_service.services.runtime_control.port_answers", new=lambda *_: False)


class MaintenanceQuiesceTests(unittest.TestCase):
    def test_empty_target_list_still_serializes_maintenance(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []
        backup = FakeBackupService()

        def blocking_export(**_kwargs: Any) -> str:
            entered.set()
            if not release.wait(timeout=2):
                raise AssertionError("test did not release the first export")
            return "artifact"

        backup.export_bundle_to_file = blocking_export  # type: ignore[method-assign]
        service = AdminMaintenanceService(
            backup,
            FakeRuntimeService([]),
            clean_backup_targets=(),
        )

        def first_export() -> None:
            try:
                service.export_bundle(SystemBackupExportRequest())
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        worker = threading.Thread(target=first_export)
        worker.start()
        self.assertTrue(entered.wait(timeout=2))
        try:
            with self.assertRaises(RuntimeBusyError):
                service.export_bundle(SystemBackupExportRequest())
        finally:
            release.set()
            worker.join(timeout=2)

        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])

    def test_archive_snapshot_closes_descriptor_when_workspace_creation_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            archive_path = Path(temporary_directory) / "synthetic.archive"
            archive_path.write_bytes(b"synthetic")
            descriptors: list[int] = []
            real_open = os.open

            def capture_open(path: Path, flags: int) -> int:
                descriptor = real_open(path, flags)
                descriptors.append(descriptor)
                return descriptor

            with (
                patch(
                    "admin_service.services.maintenance.os.open",
                    side_effect=capture_open,
                ),
                patch(
                    "admin_service.services.maintenance.work_folders.make",
                    side_effect=OSError("synthetic workspace failure"),
                ),
            ):
                with self.assertRaisesRegex(OSError, "synthetic workspace failure"):
                    AdminMaintenanceService._stage_archive_snapshot(archive_path)

            self.assertEqual(len(descriptors), 1)
            with self.assertRaises(OSError):
                os.fstat(descriptors[0])

    def test_file_import_activates_the_exact_snapshot_that_preflight_parsed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            archive_path = Path(temporary_directory) / "synthetic.archive"
            archive_path.write_bytes(b"inspected-a")
            observed: dict[str, object] = {}
            runtime = FakeRuntimeService(["ui", "history"])
            original_stop = runtime.stop_container

            def stop_container(key: str) -> None:
                if key == "ui":
                    preflight_path = observed["preflight_path"]
                    assert isinstance(preflight_path, Path)
                    replacement = preflight_path.with_suffix(".replacement")
                    try:
                        replacement.write_bytes(b"uninspected-b")
                        replacement.replace(preflight_path)
                    except OSError:
                        observed["replacement_rejected"] = True
                        replacement.unlink(missing_ok=True)
                original_stop(key)

            def inspect(path: Path, **_kwargs: object) -> bytes:
                observed["preflight_path"] = Path(path)
                content = Path(path).read_bytes()
                observed["preflight"] = content
                return content

            runtime.stop_container = stop_container  # type: ignore[method-assign]
            backup = FakeBackupService()
            backup.inspect_bundle_file = inspect  # type: ignore[attr-defined]
            backup.import_bundle_from_file = lambda path, **_kwargs: (  # type: ignore[attr-defined]
                observed.setdefault("activated", Path(path).read_bytes()) or {"ok": True}
            )

            build_service(runtime, backup).import_bundle_from_file(
                archive_path,
                stop_services=True,
                restart_services=False,
            )

            self.assertEqual(observed["preflight"], b"inspected-a")
            self.assertEqual(observed["activated"], b"inspected-a")
            self.assertIs(observed.get("replacement_rejected"), True)

    def test_file_import_preflights_before_stopping_services(self) -> None:
        events: list[str] = []
        runtime = FakeRuntimeService(["ui", "history"])
        original_stop = runtime.stop_container

        def stop_container(key: str) -> None:
            events.append(f"stop:{key}")
            original_stop(key)

        runtime.stop_container = stop_container  # type: ignore[method-assign]
        backup = FakeBackupService()
        backup.inspect_bundle_file = lambda *_args, **_kwargs: events.append("preflight")  # type: ignore[attr-defined]
        backup.import_bundle_from_file = lambda *_args, **_kwargs: (  # type: ignore[attr-defined]
            events.append("import") or {"ok": True}
        )

        with tempfile.TemporaryDirectory() as temporary_directory:
            archive_path = Path(temporary_directory) / "synthetic.archive"
            archive_path.write_bytes(b"synthetic")
            build_service(runtime, backup).import_bundle_from_file(
                archive_path,
                stop_services=True,
            )

        self.assertLess(events.index("preflight"), events.index("stop:ui"))
        self.assertLess(events.index("stop:history"), events.index("import"))

    def test_file_import_cleanup_makes_the_staged_snapshot_writable_before_removing_it(self) -> None:
        observed: dict[str, bool] = {}
        real_rmtree = shutil.rmtree

        def rmtree(path: str | Path, *args: Any, **kwargs: Any) -> None:
            snapshot = Path(path) / "bundle.archive"
            observed["writable"] = bool(snapshot.stat().st_mode & stat.S_IWUSR)
            real_rmtree(path, *args, **kwargs)

        backup = FakeBackupService()
        backup.inspect_bundle_file = lambda *_args, **_kwargs: None  # type: ignore[attr-defined]
        backup.import_bundle_from_file = lambda *_args, **_kwargs: {"ok": True}  # type: ignore[attr-defined]

        with tempfile.TemporaryDirectory() as temporary_directory:
            archive_path = Path(temporary_directory) / "synthetic.archive"
            archive_path.write_bytes(b"synthetic")
            with patch("admin_service.services.maintenance.shutil.rmtree", side_effect=rmtree):
                build_service(FakeRuntimeService([]), backup).import_bundle_from_file(archive_path)

        self.assertIs(observed.get("writable"), True)

    @nothing_answers
    def test_restore_rechecks_inventory_after_stop_and_recovers_on_ambiguous_state(self):
        runtime = DockerRuntimeService(AdminSettings())
        ui = runtime.settings.container_ui_name
        backup = MagicMock()
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "bundle"
            archive.write_bytes(b"synthetic")
            for state in ("running", "restarting", None):
                running = {ui: {"State": "running"}}
                with (
                    self.subTest(state=state),
                    patch.object(DockerRuntimeService, "mode", new_callable=PropertyMock, return_value="docker"),
                    patch.object(runtime, "_docker_inventory", side_effect=[
                        running, {ui: {"State": state}}, {ui: {"State": "exited"}}, running,
                    ]),
                    patch.object(runtime, "stop_container"),
                    patch.object(runtime, "start_container") as start,
                ):
                    with self.assertRaisesRegex(DockerRuntimeError, "stopped"):
                        AdminMaintenanceService(backup, runtime, clean_backup_targets=("ui",)).import_bundle_from_file(
                            archive, stop_services=True,
                        )
                    backup.import_bundle_from_file.assert_not_called()
                    start.assert_called_once_with("ui")

    @nothing_answers
    def test_restore_without_docker_requires_confirmation_and_keeps_docker_strict(self):
        runtime = DockerRuntimeService(AdminSettings(docker_socket_path="/nonexistent/docker.sock"))
        ui = runtime.settings.container_ui_name
        backup = MagicMock()
        backup.preflight_import_bundle_file.return_value = "digest"
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "bundle"
            archive.write_bytes(b"synthetic")
            service = AdminMaintenanceService(backup, runtime, clean_backup_targets=("ui", "history"))
            for env in ({"ADMIN_RUNTIME": "kubernetes"}, {"ADMIN_RUNTIME": ""}):
                with self.subTest(env=env), patch.dict(os.environ, env, clear=False):
                    with self.assertRaisesRegex(DockerRuntimeError, "Confirm the unpaused restore"):
                        service.import_bundle_from_file(archive, stop_services=False, confirm_unpaused=False)
                    backup.import_bundle_from_file.assert_not_called()
                    service.import_bundle_from_file(archive, stop_services=False, confirm_unpaused=True)
                    backup.import_bundle_from_file.assert_called_once()
                    backup.import_bundle_from_file.reset_mock()
            sock_dir = Path(directory) / "docker.sock"
            sock_dir.mkdir()
            broken_runtime = DockerRuntimeService(AdminSettings(docker_socket_path=str(sock_dir)))
            broken_service = AdminMaintenanceService(backup, broken_runtime, clean_backup_targets=("ui", "history"))
            broken_cases = (
                ("folder_at_socket_path", None, None),
                ("permission_denied", PermissionError("permission denied"), None),
                ("unresponsive_socket", OSError("connection refused"), None),
                ("none_known", None, [{"Names": ["/unrelated"], "State": "running"}]),
            )
            for label, conn_error, inventory in broken_cases:
                with self.subTest(case=label), patch.dict(os.environ, {"ADMIN_RUNTIME": ""}, clear=False):
                    if conn_error is not None:
                        conn = MagicMock()
                        conn.request.side_effect = conn_error
                        ctx = patch("admin_service.services.runtime_control.UnixSocketHTTPConnection", return_value=conn)
                    elif inventory is not None:
                        ctx = patch.object(broken_runtime, "_request_json", return_value=inventory)
                    else:
                        ctx = patch.dict(os.environ, {}, clear=False)
                    with ctx:
                        with self.assertRaisesRegex(DockerRuntimeError, "Confirm the unpaused restore"):
                            broken_service.import_bundle_from_file(archive, stop_services=False, confirm_unpaused=False)
                        backup.import_bundle_from_file.assert_not_called()
                        broken_service.import_bundle_from_file(archive, stop_services=False, confirm_unpaused=True)
                        backup.import_bundle_from_file.assert_called_once()
                        backup.import_bundle_from_file.reset_mock()
            with (
                patch.object(DockerRuntimeService, "mode", new_callable=PropertyMock, return_value="docker"),
                patch.object(runtime, "_docker_inventory", return_value={ui: {"State": "running"}}),
            ):
                with self.assertRaisesRegex(DockerRuntimeError, "stopped"):
                    service.import_bundle_from_file(archive, stop_services=False, confirm_unpaused=True)
                backup.import_bundle_from_file.assert_not_called()

    @nothing_answers
    def test_restore_stops_restarting_ui_and_ignores_missing_ui_container(self):
        runtime = DockerRuntimeService(AdminSettings())
        ui = runtime.settings.container_ui_name
        history = runtime.settings.container_history_name
        admin_name = runtime.settings.container_admin_name
        backup = MagicMock()
        backup.preflight_import_bundle_file.return_value = "digest"
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "bundle"
            archive.write_bytes(b"synthetic")

            # Restart loop + custom clean_backup_targets=("history",) still stops both.
            state_map = {
                ui: {"Names": [f"/{ui}"], "State": "restarting"},
                history: {"Names": [f"/{history}"], "State": "running"},
                admin_name: {"Names": [f"/{admin_name}"], "State": "running"},
            }
            def stop_item(key: str) -> None:
                state_map[runtime.managed_containers[key]["name"]]["State"] = "exited"
            def start_item(key: str) -> None:
                state_map[runtime.managed_containers[key]["name"]]["State"] = "running"

            with (
                patch.object(DockerRuntimeService, "mode", new_callable=PropertyMock, return_value="docker"),
                patch.object(runtime, "_request_json", side_effect=lambda *_: list(state_map.values())),
                patch.object(runtime, "stop_container", side_effect=stop_item) as stop,
                patch.object(runtime, "start_container", side_effect=start_item) as start,
            ):
                _result, outcome = AdminMaintenanceService(
                    backup, runtime, clean_backup_targets=("history",)
                ).import_bundle_from_file(archive, stop_services=True, restart_services=True)
            self.assertEqual([call.args[0] for call in stop.call_args_list], ["ui", "history"])
            self.assertEqual([call.args[0] for call in start.call_args_list], ["ui", "history"])
            self.assertEqual(outcome.stopped_containers, ["ui", "history"])
            self.assertEqual(outcome.restarted_containers, ["ui", "history"])
            backup.import_bundle_from_file.assert_called_once()
            backup.import_bundle_from_file.reset_mock()

            # Failed stop on a restarting container must not report it as stopped.
            restarting_only = {
                ui: {"Names": [f"/{ui}"], "State": "restarting"},
                admin_name: {"Names": [f"/{admin_name}"], "State": "running"},
            }
            with (
                patch.object(DockerRuntimeService, "mode", new_callable=PropertyMock, return_value="docker"),
                patch.object(runtime, "_request_json", side_effect=lambda *_: list(restarting_only.values())),
                patch.object(runtime, "stop_container", side_effect=DockerRuntimeError("stop failed")),
                patch.object(runtime, "start_container"),
            ):
                with self.assertRaises(MaintenanceStopError) as raised:
                    AdminMaintenanceService(
                        backup, runtime, clean_backup_targets=("ui", "history")
                    ).import_bundle_from_file(archive, stop_services=True, restart_services=True)
            self.assertEqual(raised.exception.stopped_containers, [])
            backup.import_bundle_from_file.assert_not_called()

            # Missing main UI container does not block restore; starts only what ran before.
            missing_ui_map = {
                history: {"Names": [f"/{history}"], "State": "running"},
                admin_name: {"Names": [f"/{admin_name}"], "State": "running"},
            }
            def stop_missing(key: str) -> None:
                missing_ui_map[runtime.managed_containers[key]["name"]]["State"] = "exited"
            def start_missing(key: str) -> None:
                missing_ui_map[runtime.managed_containers[key]["name"]]["State"] = "running"

            with (
                patch.object(DockerRuntimeService, "mode", new_callable=PropertyMock, return_value="docker"),
                patch.object(runtime, "_request_json", side_effect=lambda *_: list(missing_ui_map.values())),
                patch.object(runtime, "stop_container", side_effect=stop_missing) as stop,
                patch.object(runtime, "start_container", side_effect=start_missing) as start,
            ):
                _result, outcome = AdminMaintenanceService(
                    backup, runtime, clean_backup_targets=("ui", "history")
                ).import_bundle_from_file(archive, stop_services=True, restart_services=True)
            self.assertEqual([call.args[0] for call in stop.call_args_list], ["history"])
            self.assertEqual([call.args[0] for call in start.call_args_list], ["history"])
            self.assertEqual(outcome.stopped_containers, ["history"])
            self.assertEqual(outcome.restarted_containers, ["history"])
            backup.import_bundle_from_file.assert_called_once()
            backup.import_bundle_from_file.reset_mock()

            # Missing both UI and History needs the extra confirmation, then starts nothing (#1861).
            admin_only = {admin_name: {"Names": [f"/{admin_name}"], "State": "running"}}
            with (
                patch.object(DockerRuntimeService, "mode", new_callable=PropertyMock, return_value="docker"),
                patch.object(runtime, "_request_json", side_effect=lambda *_: list(admin_only.values())),
                patch.object(runtime, "stop_container") as stop,
                patch.object(runtime, "start_container") as start,
                patch("admin_service.services.runtime_control.port_answers", return_value=False),
                patch("admin_service.services.runtime_control.with_history_problem", side_effect=lambda text, *_: text),
            ):
                service = AdminMaintenanceService(backup, runtime, clean_backup_targets=("ui", "history"))
                self.assertIs(runtime.status_payload()["can_pause_writers"], False)
                with self.assertRaisesRegex(DockerRuntimeError, "Confirm the unpaused restore"):
                    service.import_bundle_from_file(archive, stop_services=True, restart_services=True)
                backup.import_bundle_from_file.assert_not_called()
                _result, outcome = service.import_bundle_from_file(
                    archive, stop_services=True, restart_services=True, confirm_unpaused=True,
                )
            stop.assert_not_called()
            start.assert_not_called()
            self.assertEqual(outcome.stopped_containers, [])
            self.assertEqual(outcome.restarted_containers, [])
            backup.import_bundle_from_file.assert_called_once()

    def test_restore_is_refused_while_an_unknown_container_still_answers(self):
        """A renamed container is running, not missing (#1861)."""
        backup = MagicMock()
        with tempfile.TemporaryDirectory() as directory, socket.create_server(("127.0.0.1", 0)) as listener:
            # Accepts connections and never replies, like a hung History that still has its database open.
            busy = f"http://127.0.0.1:{listener.getsockname()[1]}/livez"
            with socket.create_server(("127.0.0.1", 0)) as unused:
                quiet = f"http://127.0.0.1:{unused.getsockname()[1]}/livez"
            archive = Path(directory) / "bundle"
            archive.write_bytes(b"synthetic")
            for key, other, variable in (
                ("history", "ui", "ADMIN_CONTAINER_HISTORY_NAME"), ("ui", "history", "ADMIN_CONTAINER_UI_NAME"),
            ):
                runtime = DockerRuntimeService(AdminSettings(**{
                    f"container_{key}_livez_url": busy, f"container_{other}_livez_url": quiet,
                }))
                known = runtime.managed_containers[other]["name"]
                service = AdminMaintenanceService(backup, runtime, clean_backup_targets=("ui", "history"))
                for state, confirm in (("exited", False), ("exited", True), (None, True)):
                    inventory = [{"Names": ["/renamed"], "State": "running"},
                                 {"Names": [f"/{runtime.managed_containers['admin']['name']}"], "State": "running"}]
                    if state:
                        inventory.append({"Names": [f"/{known}"], "State": state})
                    with (
                        self.subTest(key=key, state=state, confirm=confirm),
                        patch.object(DockerRuntimeService, "mode", new_callable=PropertyMock, return_value="docker"),
                        patch.object(runtime, "_request_json", return_value=inventory),
                        self.assertRaisesRegex(DockerRuntimeError, variable),
                    ):
                        service.import_bundle_from_file(archive, stop_services=True, confirm_unpaused=confirm)
            backup.import_bundle_from_file.assert_not_called()

    def test_refused_restore_keeps_the_receipt_and_a_started_one_uses_it_up(self):
        """Only a restore that began to change data uses up the inspection receipt (#1861)."""
        receipts = BackupInspectionReceiptStore(signing_key=b"s" * 32)
        content = b"synthetic"
        digest = hashlib.sha256(content).hexdigest()
        receipt = receipts.issue_digest(digest, observed_encryption_mode="plaintext")["receipt"]
        runtime = FakeRuntimeService(["ui"], stop_failures={"ui": "stop failed"})
        backup = MagicMock()

        def preflight(_path, *, identity_callback, **_kwargs):
            identity_callback(digest, "plaintext")
            return digest

        backup.preflight_import_bundle_file.side_effect = preflight
        service = build_service(runtime, backup)
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "bundle"
            archive.write_bytes(content)

            def restore() -> None:
                admission = receipts.begin_admission(receipt, expected_encryption_mode="plaintext")

                def use(check_only: bool = False) -> None:
                    receipts.consume_digest(
                        receipt, digest, expected_encryption_mode="plaintext",
                        admission=admission, check_only=check_only,
                    )

                try:
                    service.import_bundle_from_file(
                        archive, stop_services=True,
                        admission_callback=lambda *_: use(check_only=True), starting_callback=use,
                    )
                finally:
                    receipts.release_admission(admission)

            with self.assertRaisesRegex(DockerRuntimeError, "stop failed"):
                restore()
            backup.import_bundle_from_file.assert_not_called()
            runtime.stop_failures.clear()
            backup.import_bundle_from_file.side_effect = ValueError("synthetic failure while restoring")
            with self.assertRaisesRegex(ValueError, "while restoring"):
                restore()
            with self.assertRaisesRegex(ValueError, "already used"):
                restore()

    @nothing_answers
    def test_dead_or_removing_containers_count_as_stopped_for_a_restore(self):
        runtime = DockerRuntimeService(AdminSettings())
        backup = MagicMock()
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "bundle"
            archive.write_bytes(b"synthetic")
            for key, state in (("ui", "dead"), ("ui", "removing"), ("history", "dead"), ("history", "removing")):
                inventory = [{"Names": [f"/{runtime.managed_containers[key]['name']}"], "State": state}]
                with (
                    self.subTest(key=key, state=state),
                    patch.object(DockerRuntimeService, "mode", new_callable=PropertyMock, return_value="docker"),
                    patch.object(runtime, "_request_json", return_value=inventory),
                    patch.object(runtime, "stop_container") as stop,
                    patch.object(runtime, "start_container") as start,
                ):
                    AdminMaintenanceService(backup, runtime, clean_backup_targets=("ui", "history")).import_bundle_from_file(
                        archive, stop_services=True,
                    )
                    backup.import_bundle_from_file.assert_called_once()
                    backup.import_bundle_from_file.reset_mock()
                    stop.assert_not_called()
                    start.assert_not_called()

    def test_busy_history_answer_is_true_for_a_real_import_and_a_real_lock(self):
        import asyncio
        import sqlite3
        from contextlib import ExitStack, closing
        from fastapi import HTTPException
        from admin_service.services.backup_receipts import BackupInspectionReceiptStore
        from app.logging_config import JsonFormatter, SafeTextFormatter
        from history_service.migration_lock import history_write_lock
        from history_service.store import HistoryStore
        from history_service.system_backup import CONFIG_FILE_KEY, HISTORY_DB_KEY, _ImportActivationTransaction
        from tests.test_admin_service import AdminLifecycleOwnershipTests
        from tests.test_restore_refusal_cleanup import (
            RollbackSnapshotTimestampBoundTests, _history_database, _metric_rows,
        )

        before_import, late, imported = (f"2024-01-0{day}T00:00:00+00:00" for day in (1, 2, 3))
        rolled_back = "The restore was undone. Inspect the backup again."
        undone = "History was busy and the restore was undone. Readings saved while it ran can be missing. Try again."
        partial = "History was busy and the restore could not be fully undone."
        # (lock taken after the rollback copy, lock free again for the rollback, error after the swap, answer)
        cases = (
            (True, True, None, rolled_back),
            (True, False, None, rolled_back),
            (False, True, "database is locked", undone),
            (False, False, "database is locked", partial),
            (False, True, "disk I/O error", None),
            (False, False, "disk I/O error", None),
        )
        build = RollbackSnapshotTimestampBoundTests()._service
        for case in cases:
            hold_early, free_for_rollback, swap_error, answer = case
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory, ExitStack() as patches:
                root = Path(directory)
                services = {}
                for name, day in (("source", imported), ("target", before_import)):
                    (root / f"{name}-history").mkdir()
                    history = _history_database(root / f"{name}-history" / "history.sqlite3", [day])
                    services[name] = build(root / name, history)
                    Path(services[name].app_settings.config_file).write_text(f"default_system_id: {name}\n")
                artifact = services["source"].export_bundle_to_file(
                    packaging="tar.zst", encrypt=False, included_paths=[CONFIG_FILE_KEY, HISTORY_DB_KEY],
                )
                content = artifact.path.read_bytes()
                artifact.cleanup()
                target = services["target"]
                # Admin opens History without schema startup.
                target.store = HistoryStore(
                    str(target.store.file_path), recover_unreadable_database=False, initialize=False,
                )
                live, config = target.store.file_path, Path(target.app_settings.config_file)
                lock = patches.enter_context(ExitStack())
                snapshot, rollback = HistoryStore._create_rollback_snapshot, _ImportActivationTransaction.rollback
                during_rollback = []

                def snapshot_then_save(store, *args):
                    result = snapshot(store, *args)
                    self.assertIn("source", config.read_text(), "the settings are replaced before History")
                    if hold_early:
                        with closing(sqlite3.connect(live)) as writer, writer:
                            writer.execute("UPDATE metric_samples SET observed_at = ?", (late,))
                        lock.enter_context(history_write_lock(live, blocking=False))
                    return result

                def release_then_roll_back(transaction):
                    during_rollback.append(True)
                    if free_for_rollback:
                        lock.close()
                    elif not hold_early:
                        lock.enter_context(history_write_lock(live, blocking=False))
                    rollback(transaction)

                patches.enter_context(patch.object(HistoryStore, "_create_rollback_snapshot", snapshot_then_save))
                patches.enter_context(patch.object(_ImportActivationTransaction, "rollback", release_then_roll_back))
                if swap_error:
                    patches.enter_context(patch.object(
                        HistoryStore, "_ensure_table_count_triggers", side_effect=sqlite3.OperationalError(swap_error),
                    ))
                helper, runtime = AdminLifecycleOwnershipTests(), FakeRuntimeService([])
                receipts = BackupInspectionReceiptStore(signing_key=b"s" * 32)
                service = build_service(runtime, target)
                patches.enter_context(helper._patches(runtime, target, service, receipts))
                temporary = root / "tmp"
                temporary.mkdir()
                patches.enter_context(patch.object(tempfile, "tempdir", str(temporary)))
                undo_failed = not hold_early and not free_for_rollback
                expected = HTTPException if answer else RuntimeError if undo_failed else sqlite3.OperationalError
                logs = patches.enter_context(self.assertLogs("admin_service.routes", "ERROR")) if undo_failed else None
                with self.assertRaises(expected) as refused:
                    asyncio.run(helper._maintenance("import", receipts, stop=False, content=content))
                left = list(temporary.iterdir())
                if logs:
                    self.assertEqual(len(left), 1)
                    for formatter in (JsonFormatter(), SafeTextFormatter()):
                        self.assertIn(str(left[0]), formatter.format(logs.records[0]))
                self.assertEqual(during_rollback, [True])
                self.assertIn("target", config.read_text())
                if answer:
                    self.assertEqual(refused.exception.status_code, 409)
                if undo_failed:
                    if answer:
                        self.assertIn(partial, refused.exception.detail)
                        self.assertIn(str(left[0]), refused.exception.detail)
                    self.assertEqual(_metric_rows(live)[0][0], imported)
                else:
                    self.assertEqual(getattr(refused.exception, "detail", None), answer)
                    self.assertEqual(left, [])
                    self.assertEqual(_metric_rows(live)[0][0], late if hold_early else before_import)

    @nothing_answers
    def test_restore_requires_stopped_writers_even_without_automatic_pause(self):
        import asyncio
        from types import SimpleNamespace
        from fastapi import HTTPException
        from tests.test_admin_service import AdminLifecycleOwnershipTests

        helper = AdminLifecycleOwnershipTests()

        def download(artifact_id, handle, **kwargs):
            handle.write(b"synthetic lifecycle archive")
            return SimpleNamespace(status=200, payload={})

        with tempfile.TemporaryDirectory() as directory:
            runtime, backup, service, receipts = helper._fixture(directory)
            target = Path(directory) / "settings"
            target.write_bytes(b"original")
            backup.hook = lambda kind: target.write_bytes(b"restored")
            runtime.running.clear()
            docker = DockerRuntimeService(AdminSettings(docker_socket_path=directory))
            service.runtime_service = docker
            cases = (
                ("kubernetes", True, False, "exited", "Kubernetes"),
                ("kubernetes", False, False, "exited", "Confirm the unpaused restore"),
                ("kubernetes", False, True, "exited", None),
                ("docker", False, True, "running", "stopped"),
                ("docker", False, False, "exited", None),
            )
            with helper._patches(runtime, backup, service, receipts), patch(
                "admin_service.routes.get_backup_scheduler_client"
            ) as scheduler:
                scheduler.return_value.download_to = download
                for kind in ("import", "catalog"):
                    for mode, stop, confirm, state, expected in cases:
                        inventory = [{"Names": [docker.settings.container_ui_name], "State": state}]
                        with (
                            self.subTest(kind=kind, mode=mode, stop=stop, confirm=confirm, state=state),
                            patch.dict(os.environ, ADMIN_RUNTIME=mode),
                            patch.object(docker, "_request_json", return_value=inventory),
                        ):
                            target.write_bytes(b"original")
                            if expected is not None:
                                with self.assertRaises(HTTPException) as refused:
                                    asyncio.run(helper._maintenance(kind, receipts, stop=stop, confirm_unpaused=confirm))
                                self.assertEqual(refused.exception.status_code, 400)
                                self.assertIn(expected, refused.exception.detail)
                                self.assertEqual(target.read_bytes(), b"original")
                            else:
                                asyncio.run(helper._maintenance(kind, receipts, stop=stop, confirm_unpaused=confirm))
                                self.assertEqual(target.read_bytes(), b"restored")
                    # Denied Docker socket behaves like no Docker control on both routes.
                    with (
                        patch.dict(os.environ, ADMIN_RUNTIME=""),
                        patch.object(docker, "_docker_inventory", side_effect=DockerRuntimeError("Docker denied access to the socket. Check its permissions.")),
                    ):
                        target.write_bytes(b"original")
                        with self.assertRaises(HTTPException) as refused:
                            asyncio.run(helper._maintenance(kind, receipts, stop=False, confirm_unpaused=False))
                        self.assertEqual(refused.exception.status_code, 400)
                        self.assertIn("Confirm the unpaused restore", refused.exception.detail)
                        self.assertEqual(target.read_bytes(), b"original")
                        asyncio.run(helper._maintenance(kind, receipts, stop=False, confirm_unpaused=True))
                        self.assertEqual(target.read_bytes(), b"restored")

    def test_stop_error_after_effect_recovers_complete_initial_running_state(self) -> None:
        class EffectThenErrorRuntime(FakeRuntimeService):
            def stop_container(self, key: str) -> None:
                super().stop_container(key)
                if key == "ui":
                    raise DockerRuntimeError("response lost after stop")

        runtime = EffectThenErrorRuntime(["ui", "history"])
        backup = FakeBackupService()
        backup.inspect_bundle_file = lambda *_args, **_kwargs: {"ok": True}  # type: ignore[attr-defined]

        with tempfile.TemporaryDirectory() as temporary_directory:
            archive_path = Path(temporary_directory) / "synthetic.archive"
            archive_path.write_bytes(b"synthetic")
            with self.assertRaises(MaintenanceStopError) as raised:
                build_service(runtime, backup).import_bundle_from_file(
                    archive_path,
                    stop_services=True,
                )

        self.assertEqual(sorted(runtime.running), ["history", "ui"])
        self.assertEqual(raised.exception.stopped_containers, ["ui"])
        self.assertEqual(raised.exception.restarted_containers, ["ui"])
        self.assertEqual(raised.exception.restart_failures, {})

    def test_start_success_without_observed_running_state_is_not_restart_success(self) -> None:
        class UnobservedStartRuntime(FakeRuntimeService):
            def start_container(self, key: str) -> None:
                self.calls.append(("start", key))

        runtime = UnobservedStartRuntime(["ui", "history"])
        backup = FakeBackupService()

        _result, outcome = quiesced_import(build_service(runtime, backup),
            b"bundle",
            stop_services=True,
        )

        self.assertEqual(outcome.restarted_containers, [])
        self.assertEqual(set(outcome.restart_failures), {"ui", "history"})

    def test_start_error_after_effect_is_reconciled_as_observed_restart_success(self) -> None:
        class EffectThenErrorRuntime(FakeRuntimeService):
            def start_container(self, key: str) -> None:
                super().start_container(key)
                raise DockerRuntimeError("response lost after start")

        runtime = EffectThenErrorRuntime(["ui", "history"])
        backup = FakeBackupService()

        _result, outcome = quiesced_import(build_service(runtime, backup),
            b"bundle",
            stop_services=True,
        )

        self.assertEqual(outcome.restarted_containers, ["ui", "history"])
        self.assertEqual(outcome.restart_failures, {})
        self.assertEqual(sorted(runtime.running), ["history", "ui"])

    def test_stop_error_before_effect_after_observation_failure_reports_no_false_transitions(self) -> None:
        class AmbiguousRuntime(FakeRuntimeService):
            def __init__(self) -> None:
                super().__init__(["ui", "history"])
                self.observation_calls = 0

            def stop_container(self, key: str) -> None:
                self.calls.append(("stop", key))
                raise DockerRuntimeError("stop response unavailable")

            def running_container_keys(self, keys=None) -> list[str]:
                self.observation_calls += 1
                if self.observation_calls == 2:
                    raise DockerRuntimeError("observation unavailable")
                return super().running_container_keys(keys)

            def start_container(self, key: str) -> None:
                self.calls.append(("start", key))
                if key not in self.running:
                    self.running.append(key)

        runtime = AmbiguousRuntime()

        with self.assertRaises(MaintenanceStopError) as raised:
            quiesced_import(build_service(runtime, FakeBackupService()),
                b"bundle",
                stop_services=True,
            )

        self.assertEqual(raised.exception.stopped_containers, [])
        self.assertEqual(raised.exception.restarted_containers, [])
        self.assertEqual(raised.exception.restart_failures, {})
        self.assertEqual(raised.exception.final_running_containers, ["ui", "history"])
        self.assertEqual(runtime.calls, [("stop", "ui")])

    def test_partial_recovery_reports_only_confirmed_restart_and_final_state(self) -> None:
        runtime = FakeRuntimeService(
            ["ui", "history"],
            stop_failures={"history": "stop failed before effect"},
            start_failures={"ui": "start failed"},
        )

        with self.assertRaises(MaintenanceStopError) as raised:
            quiesced_import(build_service(runtime, FakeBackupService()),
                b"bundle",
                stop_services=True,
            )

        self.assertEqual(raised.exception.stopped_containers, ["ui"])
        self.assertEqual(raised.exception.restarted_containers, [])
        self.assertEqual(raised.exception.restart_failures, {"ui": "start failed"})
        self.assertEqual(raised.exception.final_running_containers, ["history"])

    def test_happy_path_stops_operates_and_restarts_every_target(self) -> None:
        runtime = FakeRuntimeService(["ui", "history", "admin"])
        backup = FakeBackupService()

        result, outcome = quiesced_import(build_service(runtime, backup), b"bundle", stop_services=True)

        self.assertEqual(result, {"ok": True})
        self.assertEqual(outcome.stopped_containers, ["ui", "history"])
        self.assertEqual(outcome.restarted_containers, ["ui", "history"])
        self.assertEqual(outcome.restart_failures, {})
        self.assertEqual(runtime.calls, [("stop", "ui"), ("stop", "history"), ("start", "ui"), ("start", "history")])
        self.assertEqual(sorted(runtime.running), ["admin", "history", "ui"])

    def test_stop_failure_fails_closed_and_restarts_what_was_already_stopped(self) -> None:
        runtime = FakeRuntimeService(["ui", "history"], stop_failures={"history": "HTTP 500: daemon busy"})
        backup = FakeBackupService()

        with self.assertRaises(MaintenanceStopError) as raised:
            quiesced_import(build_service(runtime, backup), b"bundle", stop_services=True)

        self.assertEqual(backup.import_calls, 0, "import must not run against a partially quiesced stack")
        self.assertIsInstance(raised.exception, DockerRuntimeError)
        self.assertEqual(raised.exception.failed_key, "history")
        self.assertEqual(raised.exception.stopped_containers, ["ui"])
        self.assertEqual(raised.exception.restarted_containers, ["ui"])
        self.assertEqual(raised.exception.restart_failures, {})
        self.assertIn("history", str(raised.exception))
        self.assertIn("Restarted: ui", str(raised.exception))
        self.assertEqual(runtime.calls, [("stop", "ui"), ("stop", "history"), ("start", "ui")])
        self.assertEqual(sorted(runtime.running), ["history", "ui"])

    def test_stop_failure_reports_containers_it_could_not_bring_back(self) -> None:
        runtime = FakeRuntimeService(
            ["ui", "history"],
            stop_failures={"history": "HTTP 500: daemon busy"},
            start_failures={"ui": "HTTP 404: no such container"},
        )
        backup = FakeBackupService()

        with self.assertRaises(MaintenanceStopError) as raised:
            build_service(runtime, backup).export_bundle(
                SystemBackupExportRequest(), stop_services=True, restart_services=True
            )

        self.assertEqual(raised.exception.restarted_containers, [])
        self.assertEqual(raised.exception.restart_failures, {"ui": "HTTP 404: no such container"})
        self.assertIn("Still stopped: ui", str(raised.exception))
        self.assertEqual(backup.export_calls, 0)

    def test_stop_failure_without_restart_leaves_stopped_containers_down_but_reports_them(self) -> None:
        runtime = FakeRuntimeService(["ui", "history"], stop_failures={"history": "boom"})

        with self.assertRaises(MaintenanceStopError) as raised:
            quiesced_import(build_service(runtime, FakeBackupService()),
                b"bundle", stop_services=True, restart_services=False
            )

        self.assertEqual(raised.exception.stopped_containers, ["ui"])
        self.assertEqual(raised.exception.restarted_containers, [])
        self.assertEqual(runtime.calls, [("stop", "ui"), ("stop", "history")])

    def test_restart_loop_keeps_going_past_a_failed_start_and_reports_it(self) -> None:
        runtime = FakeRuntimeService(["ui", "history"], start_failures={"ui": "HTTP 500: cannot start"})
        backup = FakeBackupService()

        result, outcome = quiesced_import(build_service(runtime, backup), b"bundle", stop_services=True)

        self.assertEqual(result, {"ok": True})
        self.assertEqual(outcome.stopped_containers, ["ui", "history"])
        self.assertEqual(outcome.restarted_containers, ["history"], "history must still be started after ui fails")
        self.assertEqual(outcome.restart_failures, {"ui": "HTTP 500: cannot start"})
        self.assertEqual(runtime.calls, [("stop", "ui"), ("stop", "history"), ("start", "ui"), ("start", "history")])
        self.assertEqual(runtime.running, ["history"])

    def test_operation_failure_still_restarts_every_stopped_container(self) -> None:
        runtime = FakeRuntimeService(["ui", "history"], start_failures={"ui": "HTTP 500: cannot start"})
        backup = FakeBackupService(fail=ValueError("Bundle manifest is invalid."))

        with self.assertRaises(MaintenanceOperationError) as raised:
            quiesced_import(build_service(runtime, backup), b"bundle", stop_services=True)

        self.assertEqual(runtime.calls, [("stop", "ui"), ("stop", "history"), ("start", "ui"), ("start", "history")])
        self.assertEqual(runtime.running, ["history"])
        self.assertIsInstance(raised.exception.operation_error, ValueError)
        self.assertEqual(raised.exception.stopped_containers, ["ui", "history"])
        self.assertEqual(raised.exception.restarted_containers, ["history"])
        self.assertEqual(raised.exception.restart_failures, {"ui": "HTTP 500: cannot start"})
        self.assertIn("Bundle manifest is invalid", str(raised.exception))
        self.assertIn("ui", str(raised.exception))

    def test_restart_services_false_leaves_targets_stopped(self) -> None:
        runtime = FakeRuntimeService(["ui", "history"])

        _, outcome = build_service(runtime, FakeBackupService()).export_bundle(
            SystemBackupExportRequest(), stop_services=True, restart_services=False
        )

        self.assertEqual(outcome.stopped_containers, ["ui", "history"])
        self.assertEqual(outcome.restarted_containers, [])
        self.assertEqual(outcome.restart_failures, {})
        self.assertEqual(runtime.running, [])

    def test_stop_services_false_never_touches_the_runtime(self) -> None:
        runtime = FakeRuntimeService(["ui", "history"])

        _, outcome = build_service(runtime, FakeBackupService()).export_bundle(SystemBackupExportRequest())

        self.assertEqual(outcome.stopped_containers, [])
        self.assertEqual(outcome.restarted_containers, [])
        self.assertEqual(runtime.calls, [])

    def test_debug_export_records_stopped_containers_and_runtime_snapshots(self) -> None:
        runtime = FakeRuntimeService(["ui", "history"])
        backup = FakeBackupService()

        _, outcome = build_service(runtime, backup).export_debug_bundle(DebugBundleExportRequest())

        self.assertEqual(outcome.stopped_containers, ["ui", "history"])
        self.assertEqual(outcome.restarted_containers, ["ui", "history"])
        self.assertEqual(len(backup.debug_calls), 1)
        maintenance_payload = backup.debug_calls[0]["maintenance_payload"]
        self.assertEqual(maintenance_payload["stopped_containers"], ["ui", "history"])
        runtime_payload = backup.debug_calls[0]["runtime_payload"]
        self.assertEqual(runtime_payload["before_stop"]["running"], ["ui", "history"])
        self.assertEqual(runtime_payload["after_stop"]["running"], [])
        self.assertEqual(runtime.status_calls, 2)

    def test_debug_export_keeps_reason_and_health_apart_and_asks_once(self) -> None:
        """Without runtime control nothing stops, so one health check is enough (#1856)."""
        runtime = MagicMock()
        runtime.status_payload.return_value = {
            "available": False, "mode": "docker", "detail": "Docker denied access to the socket. Check its permissions.",
            "containers": [{"key": "history", "label": "History", "status": "up", "status_text": "Health check passed."}],
        }
        backup = FakeBackupService()

        build_service(runtime, backup).export_debug_bundle(DebugBundleExportRequest(), stop_services=False)

        runtime.status_payload.assert_called_once_with()
        payload = backup.debug_calls[0]["runtime_payload"]
        self.assertEqual(payload["after_stop"], payload["before_stop"])
        self.assertIn("denied access", payload["before_stop"]["detail"])
        card = payload["before_stop"]["containers"][0]
        self.assertEqual((card["running"], card["status"]), (None, "unknown"))
        self.assertEqual((card["health_check"], card["health_check_detail"]), ("up", "Health check passed."))

    def test_debug_export_without_debug_state_skips_runtime_snapshots(self) -> None:
        runtime = FakeRuntimeService(["ui", "history"])
        backup = FakeBackupService()

        _, outcome = build_service(runtime, backup).export_debug_bundle(
            DebugBundleExportRequest(included_paths=["debug_readme"]),
            stop_services=False,
        )

        self.assertEqual(outcome.stopped_containers, [])
        self.assertEqual(runtime.status_calls, 0)
        self.assertEqual(runtime.calls, [])
        self.assertIsNone(backup.debug_calls[0]["runtime_payload"])
        self.assertIsNone(backup.debug_calls[0]["maintenance_payload"])

    def test_cached_admin_backup_service_reloads_settings_for_debug_bundle(self) -> None:
        import zipfile
        import admin_service.route_support as route_support
        from app.config import get_settings
        from history_service.config import get_history_settings

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = root / "config.yaml"
            cfg.write_text(
                "default_system_id: sys-old\nsystems:\n  - id: sys-old\n    label: Old\n    truenas:\n      platform: core\n      host: https://old.example.test\n",
                encoding="utf-8",
            )
            env = {
                "APP_CONFIG_PATH": str(cfg),
                "HISTORY_SQLITE_PATH": str(root / "history.db"),
                "APP_MAPPING_FILE": str(root / "mappings.yaml"),
                "APP_PROFILE_FILE": str(root / "profiles.yaml"),
                "APP_RUNTIME_OVERRIDES_FILE": str(root / "runtime.yaml"),
                "APP_SAS_FABRIC_ALIAS_FILE": str(root / "aliases.yaml"),
                "APP_SLOT_DETAIL_CACHE_FILE": str(root / "slot_detail.json"),
            }
            with patch.dict(os.environ, env, clear=False):
                for cached in (get_settings, get_history_settings, route_support.get_history_store, route_support.get_backup_service):
                    cached.cache_clear()
                self.addCleanup(route_support.get_backup_service.cache_clear)
                self.addCleanup(route_support.get_history_store.cache_clear)
                self.addCleanup(get_history_settings.cache_clear)
                self.addCleanup(get_settings.cache_clear)
                backup_service = route_support.get_backup_service()
                cfg.write_text(
                    "default_system_id: sys-old\nsystems:\n  - id: sys-old\n    label: Old\n    truenas:\n      platform: core\n      host: https://old.example.test\n"
                    "  - id: sys-new\n    label: New\n    truenas:\n      platform: core\n      host: https://new.example.test\n",
                    encoding="utf-8",
                )
                artifact = backup_service.export_debug_bundle_to_file(
                    packaging="zip", scrub_secrets=False, scrub_disk_identifiers=False,
                )
                try:
                    with zipfile.ZipFile(artifact.path) as archive:
                        manifest = json.loads(archive.read("manifest.json"))
                        state = json.loads(archive.read("debug/state.json"))
                finally:
                    artifact.cleanup()
        self.assertEqual([item["id"] for item in manifest["systems"]], ["sys-old", "sys-new"])
        self.assertEqual([item["id"] for item in state["systems"]], ["sys-old", "sys-new"])


class DockerControlTimeoutTests(unittest.TestCase):
    def _service(self, grace: int) -> DockerRuntimeService:
        settings = AdminSettings(container_control_timeout_seconds=grace, docker_socket_path="/nonexistent.sock")
        return DockerRuntimeService(settings)

    def test_stop_and_restart_wait_longer_than_the_stop_grace_period(self) -> None:
        service = self._service(30)
        seen: list[tuple[str, str, int | None]] = []

        def fake_request(method: str, path: str, body: bytes | None = None, *, timeout: int | None = None) -> bytes:
            seen.append((method, path, timeout))
            return b""

        with patch.object(service, "_request", fake_request):
            service.stop_container("ui")
            service.restart_container("history")
            service.start_container("ui")

        stop_method, stop_path, stop_timeout = seen[0]
        self.assertEqual(stop_method, "POST")
        self.assertIn("/stop?t=30", stop_path)
        self.assertEqual(stop_timeout, 30 + CONTAINER_CONTROL_RESPONSE_GRACE_SECONDS)

        restart_method, restart_path, restart_timeout = seen[1]
        self.assertIn("/restart?t=30", restart_path)
        self.assertEqual(restart_timeout, 30 + CONTAINER_CONTROL_RESPONSE_GRACE_SECONDS)

        start_method, start_path, start_timeout = seen[2]
        self.assertTrue(start_path.endswith("/start"))
        self.assertIsNone(start_timeout, "start has no grace period and keeps the default control timeout")

    def test_request_uses_explicit_timeout_for_the_socket_connection(self) -> None:
        service = self._service(30)
        created: list[int] = []

        class FakeConnection:
            def __init__(self, socket_path: str, timeout: int = 5) -> None:
                created.append(timeout)

            def request(self, *args: Any, **kwargs: Any) -> None:
                raise OSError("no daemon")

            def close(self) -> None:
                return None

        with patch("admin_service.services.runtime_control.Path.exists", return_value=True):
            with patch("admin_service.services.runtime_control.UnixSocketHTTPConnection", FakeConnection):
                with self.assertRaises(DockerRuntimeError):
                    service._request("POST", "/containers/x/stop?t=30", timeout=45)
                with self.assertRaises(DockerRuntimeError):
                    service._request("GET", "/containers/json?all=1")

        self.assertEqual(created, [45, 30])

    def test_start_container_keeps_restart_required_when_docker_returns_304(self) -> None:
        service = self._service(30)
        service.mark_restart_required(("ui",))

        class FakeResponse:
            status = 304

            def read(self) -> bytes:
                return b""

        class FakeConnection:
            def __init__(self, socket_path: str, timeout: int = 5) -> None:
                pass

            def request(self, *args: Any, **kwargs: Any) -> None:
                pass

            def getresponse(self) -> FakeResponse:
                return FakeResponse()

            def close(self) -> None:
                pass

        with (
            patch("admin_service.services.runtime_control.Path.exists", return_value=True),
            patch(
                "admin_service.services.runtime_control.UnixSocketHTTPConnection",
                FakeConnection,
            ),
            self.assertRaises(DockerRuntimeError),
        ):
            service.start_container("ui")

        self.assertEqual(service.pending_restart_keys, {"ui"})

    def test_start_and_restart_preserve_concurrent_restart_marks(self) -> None:
        import threading

        for action in ("start_container", "restart_container"):
            with self.subTest(action=action):
                service = self._service(30)
                service.mark_restart_required(("ui", "history"))
                entered, release = threading.Event(), threading.Event()

                def hold(*_args: Any, **_kwargs: Any) -> bytes:
                    entered.set()
                    release.wait(2)
                    return b""

                with patch.object(service, "_request", side_effect=hold):
                    worker = threading.Thread(target=getattr(service, action), args=("ui",))
                    worker.start()
                    self.assertTrue(entered.wait(2))
                    service.mark_restart_required(("ui",))
                    release.set()
                    worker.join(2)

                self.assertEqual(service.pending_restart_keys, {"ui", "history"})
                with patch.object(service, "_request", return_value=b""):
                    getattr(service, action)("ui")
                self.assertEqual(service.pending_restart_keys, {"history"})

    def test_request_normalizes_http_client_exceptions(self) -> None:
        service = self._service(30)
        errors = (
            http.client.BadStatusLine("malformed status"),
            http.client.IncompleteRead(b"partial", 8),
        )

        for error in errors:
            with self.subTest(error=type(error).__name__):
                connection = MagicMock()
                if isinstance(error, http.client.IncompleteRead):
                    response = MagicMock()
                    response.status = 200
                    response.read.side_effect = error
                    connection.getresponse.return_value = response
                else:
                    connection.getresponse.side_effect = error

                with (
                    patch(
                        "admin_service.services.runtime_control.Path.exists",
                        return_value=True,
                    ),
                    patch(
                        "admin_service.services.runtime_control.UnixSocketHTTPConnection",
                        return_value=connection,
                    ),
                    self.assertRaises(DockerRuntimeError) as raised,
                ):
                    service._request("GET", "/containers/json?all=1")

                self.assertIn("Unable to talk to the Docker runtime", str(raised.exception))
                self.assertIs(raised.exception.__cause__, error)

    def test_empty_maintenance_targets_do_not_select_running_containers(self) -> None:
        service = self._service(30)
        inventory = {meta["name"]: {"State": "running"} for meta in service.managed_containers.values()}
        with patch.object(service, "_docker_inventory", return_value=inventory):
            self.assertIn("admin", service.running_container_keys())
            self.assertEqual(service.running_container_keys(()), [])

    def test_running_container_keys_fails_when_runtime_status_is_unavailable(self) -> None:
        service = self._service(30)

        with self.assertRaisesRegex(DockerRuntimeError, "not mounted"):
            service.running_container_keys(("ui", "history"))

    def test_probe_running_version_normalizes_http_and_json_errors(self) -> None:
        service = self._service(30)
        secret_query = "token=query-leak-marker"
        url = f"http://enclosure-ui:8000/livez?{secret_query}"
        secret_banner = "INTERNAL-BANNER-SECRET-LINE"

        for label, side_effect, expected_message in (
            (
                "bad_status_line",
                http.client.BadStatusLine(secret_banner),
                "Live version check failed (invalid HTTP response).",
            ),
            (
                "incomplete_read",
                http.client.IncompleteRead(b'{"version":', 4),
                "Live version check failed (invalid HTTP response).",
            ),
            (
                "http_error",
                urllib.error.HTTPError(url, 502, "Bad Gateway", None, None),
                "Live version check failed (HTTP 502).",
            ),
            (
                "unreachable",
                OSError(f"connection failed to {url}"),
                "Live version check failed (unreachable).",
            ),
        ):
            with self.subTest(case=label):
                with (
                    patch(
                        "admin_service.services.runtime_control.urllib.request.urlopen",
                        side_effect=side_effect,
                    ),
                    self.assertRaises(DockerRuntimeError) as raised,
                ):
                    service._probe_running_version(url)
                message = str(raised.exception)
                self.assertEqual(message, expected_message)
                self.assertNotIn(secret_query, message)
                self.assertNotIn(secret_banner, message)
                self.assertIs(raised.exception.__cause__, side_effect)

        for label, body, expected_cause in (
            ("non_json_html", b"<html>502 Bad Gateway</html>", json.JSONDecodeError),
            ("invalid_utf8", b"\x80\x81", UnicodeDecodeError),
        ):
            with self.subTest(case=label):
                response = MagicMock()
                response.__enter__.return_value = io.BytesIO(body)
                with (
                    patch(
                        "admin_service.services.runtime_control.urllib.request.urlopen",
                        return_value=response,
                    ),
                    self.assertRaises(DockerRuntimeError) as raised,
                ):
                    service._probe_running_version(url)
                message = str(raised.exception)
                self.assertEqual(message, "Live version check failed (invalid JSON response).")
                self.assertNotIn(secret_query, message)
                self.assertIsInstance(raised.exception.__cause__, expected_cause)

        for label, body, expected_message in (
            ("non_dict_json", b'["not-an-object"]', "Live version check failed (invalid JSON response)."),
            ("missing_version", b'{"status": "ok"}', "Live version check returned no version."),
        ):
            with self.subTest(case=label):
                response = MagicMock()
                response.__enter__.return_value = io.BytesIO(body)
                with (
                    patch(
                        "admin_service.services.runtime_control.urllib.request.urlopen",
                        return_value=response,
                    ),
                    self.assertRaises(DockerRuntimeError) as raised,
                ):
                    service._probe_running_version(url)
                message = str(raised.exception)
                self.assertEqual(message, expected_message)
                self.assertNotIn(secret_query, message)

        with self.subTest(case="malformed_url"):
            with self.assertRaises(DockerRuntimeError) as raised:
                service._probe_running_version(f"not-a-valid-url?{secret_query}")
            message = str(raised.exception)
            self.assertEqual(message, "Live version check failed (invalid endpoint URL).")
            self.assertNotIn(secret_query, message)
            self.assertIsInstance(raised.exception.__cause__, ValueError)

        with self.subTest(case="setup_value_error_not_misclassified"):
            with (
                patch(
                    "admin_service.services.runtime_control.request_id_headers",
                    side_effect=ValueError("setup failure"),
                ),
                self.assertRaisesRegex(ValueError, "setup failure"),
            ):
                service._probe_running_version(url)

    def test_status_payload_degrades_cleanly_on_non_json_or_malformed_livez(self) -> None:
        service = self._service(30)
        secret_query = "token=status-query-leak"
        secret_banner = "BAD-STATUS-LINE-SECRET-TEXT"
        service.managed_containers["ui"]["livez_url"] = f"http://enclosure-ui:8000/livez?{secret_query}"
        running_ui = [
            {
                "Names": [f"/{service.settings.container_ui_name}"],
                "State": "running",
                "Status": "Up 5 minutes (healthy)",
            }
        ]
        def make_non_json_response(*_args: Any, **_kwargs: Any) -> MagicMock:
            response = MagicMock()
            response.__enter__.return_value = io.BytesIO(b"service starting")
            return response

        for label, urlopen_kwargs, expected_error in (
            (
                "non_json",
                {"side_effect": make_non_json_response},
                "Live version check failed (invalid JSON response).",
            ),
            (
                "http_exception",
                {"side_effect": http.client.BadStatusLine(secret_banner)},
                "Live version check failed (invalid HTTP response).",
            ),
        ):
            with self.subTest(case=label):
                with (
                    patch("admin_service.services.runtime_control.Path.exists", return_value=True),
                    patch.object(service, "_request_json", return_value=running_ui),
                    patch(
                        "admin_service.services.runtime_control.urllib.request.urlopen",
                        **urlopen_kwargs,
                    ),
                    patch("admin_service.services.runtime_control.with_history_problem", side_effect=lambda text, *_: text),
                ):
                    payload = service.status_payload()
                    keys = service.running_container_keys(("ui",))

                self.assertTrue(payload["available"])
                self.assertEqual(payload["version_state"], "partial")
                ui_entry = next(item for item in payload["containers"] if item["key"] == "ui")
                self.assertIsNone(ui_entry["running_version"])
                self.assertEqual(ui_entry["version_probe_error"], expected_error)
                self.assertNotIn(secret_query, ui_entry["version_probe_error"])
                self.assertNotIn(secret_banner, ui_entry["version_probe_error"])
                self.assertEqual(keys, ["ui"])


if __name__ == "__main__":
    unittest.main()
