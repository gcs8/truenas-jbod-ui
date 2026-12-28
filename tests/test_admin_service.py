from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import os
import re
import runpy
import secrets
import shlex
import stat
import tempfile
import threading
import urllib.error
import unittest
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, call, patch

from fastapi import HTTPException
from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse

from app import __version__
# Must precede admin_service.main, which builds its app at import time.
from tests.admin_test_env import ADMIN_TEST_PUBLIC_ORIGIN
from tests.wait_bounds import HANG_TIMEOUT_SECONDS, wait_until
from admin_service.config import AdminSettings
from admin_service.services.backup_receipts import BackupInspectionReceiptStore
from admin_service.services.account_bootstrap import ServiceAccountBootstrapService
from admin_service.services.esxi_host_prep import (
    ESXiHostPrepService,
    HostPrepStagingQuotaError,
    MAX_UPLOAD_BYTES,
)
from admin_service.services.runtime_control import DockerRuntimeService
from admin_service.main import app as admin_app
from admin_service.route_support import annotate_runtime_versions
from admin_service.route_support import build_admin_state_payload
from admin_service.main import create_app
from admin_service.route_support import decode_optional_secret_header
from admin_service.route_support import enrich_quantastor_nodes_from_ssh
from admin_service.main import get_esxi_host_prep_service
from admin_service.route_support import get_history_store
from admin_service.route_support import observe_backup_route
from admin_service.route_support import resolve_public_origin
from admin_service.route_support import serialize_profiles
from admin_service.route_support import stream_limited_request_body_to_file
from admin_service.route_support import templates as admin_templates
from app.config import (
    AdminSurfaceConfig,
    BMCConfig,
    EnclosureProfileConfig,
    PathConfig,
    SSHConfig,
    Settings,
    SystemConfig,
    TrueNASConfig,
)
from app.main import app as main_app
from app.route_support import ADMIN_PROBE_CACHE
from app.route_support import AdminLaunchState
from app.route_support import resolve_admin_launch_url
from app.main import EXCEPTION_RESPONSES, mapped_exception_handler
from app.route_support import SNAPSHOT_EXPORT_SOURCE_CACHE
from app.models.domain import ESXiHostPrepInstallRequest
from app.models.domain import EnclosureOption
from app.models.domain import EnclosureProfileRequest
from app.models.domain import HistoryAdoptRequest
from app.models.domain import InventorySnapshot
from app.models.domain import SourceStatus
from app.models.domain import QuantastorNodeDiscoveryRequest
from app.models.domain import SnapshotExportRequest
from app.models.domain import SystemSetupBootstrapRequest
from app.models.domain import SystemSetupRequest
from app.models.domain import SystemSetupSudoPreviewRequest
from app.models.domain import SystemBackupExportRequest
from app.request_context import request_context
from app.services.profile_registry import UNIFI_UNVR_FRONT_4_PROFILE_ID
from app.services.profile_registry import (
    ESXI_AOC_SLG4_2H8M2_PROFILE_ID,
    SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID,
    SUPERMICRO_FATTWIN_REAR_2_PROFILE_ID,
)
from app.services.ssh_probe import SSHCommandResult
from app.services.snapshot_export import PackagedSnapshotExport, SnapshotExportBusyError
from app.services.system_setup import PRESERVE_SECRET_SENTINEL
from history_service.config import HistorySettings
from history_service.store import HistoryStore
from history_service.system_backup import FileBackupArtifact
from app.services.truenas_ws import TrueNASRawData


MARKER_ALPHA = "marker-alpha"
MARKER_BRAVO = "marker-bravo"
MARKER_CHARLIE = "marker-charlie"
MARKER_DELTA = "marker-delta"
MARKER_ECHO = "marker-echo"


def make_request(host: str = "localhost", port: int = 8082) -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": [(b"host", f"{host}:{port}".encode("ascii"))],
            "client": ("127.0.0.1", 12345),
            "server": (host, port),
        }
    )


def make_streaming_request(
    chunks: list[bytes],
    *,
    content_length: int | None = None,
) -> tuple[Request, MagicMock]:
    receive_probe = MagicMock()
    pending = list(chunks)

    async def receive() -> dict[str, object]:
        receive_probe()
        if pending:
            body = pending.pop(0)
            return {"type": "http.request", "body": body, "more_body": bool(pending)}
        return {"type": "http.request", "body": b"", "more_body": False}

    headers = [(b"host", b"admin.example.test")]
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode("ascii")))
    request = Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/admin/backup/import",
            "raw_path": b"/api/admin/backup/import",
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("admin.example.test", 80),
        },
        receive,
    )
    return request, receive_probe


class AdminLifecycleOwnershipTests(unittest.TestCase):
    """Real public handlers and maintenance, with bounded, socket-free workers."""

    @staticmethod
    def _endpoint(path):
        return next(route.endpoint for route in admin_app.routes if route.path == path)

    async def _turn(self):
        turn = asyncio.Event()
        asyncio.get_running_loop().call_soon(turn.set)
        await turn.wait()

    def _fixture(self, directory):
        from admin_service.services.maintenance import AdminMaintenanceService
        from tests.test_admin_maintenance import FakeRuntimeService

        case = self

        class Runtime(FakeRuntimeService):
            def __init__(self):
                super().__init__(["ui", "history"])
                self.samples = []
                self.managed_containers = {"ui": {}, "history": {}}
                self.hook = lambda phase, key: None

            def running_container_keys(self, keys=None):
                self.hook("sample", None)
                result = super().running_container_keys(keys)
                self.samples.append(list(result))
                return result

            def start_container(self, key):
                self.hook("start", key)
                if key not in self.running or key in self.start_failures:
                    super().start_container(key)

            def stop_container(self, key):
                self.hook("stop", key)
                if key in self.running or key in self.stop_failures:
                    super().stop_container(key)

            def restart_container(self, key):
                self.hook("restart", key)
                self.calls.append(("restart", key))
                if key not in self.running:
                    self.running.append(key)

            def clear_restart_required(self, keys):
                pass

            def mark_restart_required(self, keys):
                pass

        runtime = Runtime()

        class Backup:
            def __init__(self):
                self.operations = []
                self.hook = lambda kind: None
                self.artifacts = []

            def inspect_bundle_file(self, path, **kwargs):
                case.assertEqual(path.read_bytes(), b"synthetic lifecycle archive")
                callback = kwargs.get("identity_callback")
                if callback:
                    callback(hashlib.sha256(path.read_bytes()).hexdigest(), "plaintext")
                return {"ok": True, "encrypted": False}

            preflight_import_bundle_file = inspect_bundle_file

            def _operation(self, kind):
                self.operations.append((kind, list(runtime.running)))
                self.hook(kind)
                case.assertEqual(runtime.running, [], "runtime started during owned operation")

            def export_bundle_to_file(self, **kwargs):
                self._operation("export")
                workspace = Path(tempfile.mkdtemp(dir=directory))
                path = workspace / "bundle.archive"
                path.write_bytes(b"synthetic lifecycle archive")
                artifact = FileBackupArtifact(
                    filename="bundle.archive", path=path, manifest={},
                    media_type="application/octet-stream", cleanup_root=workspace,
                )
                self.artifacts.append(artifact)
                return artifact

            def export_debug_bundle_to_file(self, **kwargs):
                return self.export_bundle_to_file(**kwargs)

            def import_bundle_from_file(self, path, **kwargs):
                self._operation("import")
                return {"ok": True}

        backup = Backup()
        service = AdminMaintenanceService(backup, runtime, clean_backup_targets=("ui", "history"))
        receipts = BackupInspectionReceiptStore(signing_key=b"s" * 32)
        return runtime, backup, service, receipts

    def _patches(self, runtime, backup, service, receipts):
        from contextlib import ExitStack
        stack = ExitStack()
        for name, value in (
            ("get_runtime_service", runtime), ("get_backup_service", backup),
            ("get_maintenance_service", service), ("get_backup_receipt_store", receipts),
            ("reload_app_settings", Settings()),
        ):
            stack.enter_context(patch(f"admin_service.routes.{name}", return_value=value))
        stack.enter_context(patch("admin_service.routes.record_config_change"))
        stack.enter_context(patch("admin_service.routes.build_runtime_payload", new=AsyncMock(return_value={})))
        return stack

    async def _maintenance(self, kind, receipts, *, stop=True, confirm_unpaused=False, content=b"synthetic lifecycle archive"):
        if kind in ("export", "debug"):
            from app.models.domain import DebugBundleExportRequest
            payload = (DebugBundleExportRequest() if kind == "debug" else
                       SystemBackupExportRequest(encrypt=True, passphrase="synthetic-passphrase"))
            path = "/api/admin/debug/export" if kind == "debug" else "/api/admin/backup/export"
            return await self._endpoint(path)(payload, stop_services=stop, restart_services=True)
        request, _ = make_streaming_request([content])
        issued = receipts.issue_digest(
            hashlib.sha256(content).hexdigest(),
            observed_encryption_mode="plaintext",
        )
        request.scope["headers"].extend([
            (b"x-backup-expected-encryption", b"plaintext"),
            (b"x-backup-inspection-receipt", issued["receipt"].encode()),
        ])
        if kind == "catalog":
            return await self._endpoint("/api/admin/backups/{artifact_id}/restore/import")(
                "a" * 32, request, stop_services=stop, restart_services=True, confirm_unpaused=confirm_unpaused,
            )
        return await self._endpoint("/api/admin/backup/import")(
            request, stop_services=stop, restart_services=True, confirm_unpaused=confirm_unpaused,
        )

    async def _busy(self, operation):
        with self.assertRaises(HTTPException) as raised:
            await asyncio.wait_for(operation, 2)
        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn("busy", raised.exception.detail.lower())

    def test_public_maintenance_rejects_overlap_then_resamples_its_own_interval(self):
        async def exercise(first, second, contender_stop):
            with tempfile.TemporaryDirectory() as directory:
                runtime, backup, service, receipts = self._fixture(directory)
                entered, release = threading.Event(), threading.Event()
                def hold(kind):
                    if entered.is_set():
                        return
                    entered.set()
                    self.assertTrue(release.wait(5), "owner release timed out")
                backup.hook = hold
                with self._patches(runtime, backup, service, receipts):
                    owner = asyncio.create_task(self._maintenance(first, receipts))
                    try:
                        self.assertTrue(await asyncio.to_thread(entered.wait, HANG_TIMEOUT_SECONDS))
                        samples = list(runtime.samples)
                        await self._busy(self._maintenance(second, receipts, stop=contender_stop))
                        self.assertEqual(runtime.samples, samples, "busy contender sampled runtime")
                        self.assertEqual(len(backup.operations), 1)
                        self.assertEqual(runtime.running, [])
                    finally:
                        release.set()
                        await asyncio.gather(owner, return_exceptions=True)
                    self.assertIsNone(owner.exception())
                    self.assertEqual(runtime.running, ["ui", "history"])
                    backup.hook = lambda kind: None
                    before = len(runtime.calls)
                    response = await self._maintenance(second, receipts)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(runtime.calls[before:], [
                        ("stop", "ui"), ("stop", "history"), ("start", "ui"), ("start", "history"),
                    ])
                    self.assertEqual(backup.operations[-1][1], [])
                for artifact in backup.artifacts:
                    artifact.cleanup()
        for first, second in (("export", "export"), ("export", "import"), ("import", "export"),
                              ("import", "import"), ("debug", "export"), ("export", "debug")):
            for stop in (True, False):
                with self.subTest(first=first, second=second, contender_stop=stop):
                    asyncio.run(exercise(first, second, stop))

    def test_public_maintenance_reserves_before_initial_state_sampling(self):
        async def exercise():
            with tempfile.TemporaryDirectory() as directory:
                runtime, backup, service, receipts = self._fixture(directory)
                entered, release = threading.Event(), threading.Event()
                def hold(phase, key):
                    if phase == "sample" and not entered.is_set():
                        entered.set()
                        self.assertTrue(release.wait(5))
                runtime.hook = hold
                with self._patches(runtime, backup, service, receipts):
                    owner = asyncio.create_task(self._maintenance("export", receipts))
                    try:
                        self.assertTrue(await asyncio.to_thread(entered.wait, HANG_TIMEOUT_SECONDS))
                        await self._busy(self._maintenance("export", receipts))
                        self.assertEqual(runtime.calls, [])
                        self.assertEqual(backup.operations, [])
                    finally:
                        release.set()
                        await asyncio.gather(owner, return_exceptions=True)
                    self.assertIsNone(owner.exception())
                for artifact in backup.artifacts:
                    artifact.cleanup()
        asyncio.run(exercise())

    def test_public_direct_controls_cannot_start_a_maintenance_owned_runtime(self):
        async def exercise(action, key):
            with tempfile.TemporaryDirectory() as directory:
                runtime, backup, service, receipts = self._fixture(directory)
                entered, release = threading.Event(), threading.Event()
                def hold(kind):
                    if entered.is_set():
                        return
                    entered.set()
                    self.assertTrue(release.wait(5))
                backup.hook = hold
                control = self._endpoint(f"/api/admin/runtime/containers/{{container_key}}/{action}")
                with self._patches(runtime, backup, service, receipts):
                    owner = asyncio.create_task(self._maintenance("export", receipts))
                    try:
                        self.assertTrue(await asyncio.to_thread(entered.wait, HANG_TIMEOUT_SECONDS))
                        calls = list(runtime.calls)
                        await self._busy(control(key))
                        self.assertEqual(runtime.calls, calls)
                        self.assertEqual(runtime.running, [])
                    finally:
                        release.set()
                        await asyncio.gather(owner, return_exceptions=True)
                    self.assertIsNone(owner.exception())
                    self.assertEqual((await control(key)).status_code, 200)
                for artifact in backup.artifacts:
                    artifact.cleanup()
        for action in ("start", "restart", "stop"):
            for key in ("ui", "history"):
                with self.subTest(action=action, key=key):
                    asyncio.run(exercise(action, key))

    def test_cancelled_direct_control_retains_runtime_until_worker_settles(self):
        async def exercise(action):
            with tempfile.TemporaryDirectory() as directory:
                runtime, backup, service, receipts = self._fixture(directory)
                entered, release = threading.Event(), threading.Event()
                def hold(phase, key):
                    if phase == action:
                        entered.set()
                        self.assertTrue(release.wait(5))
                runtime.hook = hold
                control = self._endpoint(f"/api/admin/runtime/containers/{{container_key}}/{action}")
                with self._patches(runtime, backup, service, receipts):
                    owner = asyncio.create_task(control("ui"))
                    try:
                        self.assertTrue(await asyncio.to_thread(entered.wait, HANG_TIMEOUT_SECONDS))
                        for _ in range(2):
                            owner.cancel()
                            await self._turn()
                            self.assertFalse(owner.done(), "direct worker abandoned on cancellation")
                            await self._busy(self._maintenance("export", receipts))
                        self.assertEqual(backup.operations, [])
                    finally:
                        release.set()
                        await asyncio.gather(owner, return_exceptions=True)
                    self.assertTrue(owner.cancelled())
                    runtime.hook = lambda phase, key: None
                    self.assertEqual((await self._maintenance("export", receipts)).status_code, 200)
                for artifact in backup.artifacts:
                    artifact.cleanup()
        for action in ("start", "restart"):
            with self.subTest(action=action):
                asyncio.run(exercise(action))

    def test_cancelled_maintenance_retains_runtime_until_operation_and_restore_finish(self):
        async def exercise(kind):
            with tempfile.TemporaryDirectory() as directory:
                runtime, backup, service, receipts = self._fixture(directory)
                entered, release = threading.Event(), threading.Event()
                def hold(kind):
                    if entered.is_set():
                        return
                    entered.set()
                    self.assertTrue(release.wait(5))
                backup.hook = hold
                with self._patches(runtime, backup, service, receipts):
                    owner = asyncio.create_task(self._maintenance(kind, receipts))
                    try:
                        self.assertTrue(await asyncio.to_thread(entered.wait, HANG_TIMEOUT_SECONDS))
                        for _ in range(2):
                            owner.cancel()
                            await self._turn()
                            self.assertFalse(owner.done())
                            await self._busy(self._maintenance("export", receipts))
                    finally:
                        release.set()
                        await asyncio.gather(owner, return_exceptions=True)
                    self.assertTrue(owner.cancelled())
                    self.assertEqual(runtime.running, ["ui", "history"])
                    backup.hook = lambda kind: None
                    self.assertEqual((await self._maintenance("export", receipts)).status_code, 200)
                for artifact in backup.artifacts:
                    artifact.cleanup()
        for kind in ("export", "import"):
            with self.subTest(kind=kind):
                asyncio.run(exercise(kind))

    def test_failed_stop_or_operation_keeps_gate_through_failed_restoration(self):
        from admin_service.services.runtime_control import DockerRuntimeError
        async def exercise(failure):
            with tempfile.TemporaryDirectory() as directory:
                runtime, backup, service, receipts = self._fixture(directory)
                entered, release = threading.Event(), threading.Event()
                if failure == "stop":
                    runtime.stop_failures["history"] = "synthetic stop failure"
                if failure == "operation":
                    def fail(kind):
                        raise DockerRuntimeError("synthetic operation failure")
                    backup.hook = fail
                runtime.start_failures["ui"] = "synthetic restart failure"
                def hold(phase, key):
                    if phase == "start" and key == "ui" and not entered.is_set():
                        entered.set()
                        self.assertTrue(release.wait(5))
                runtime.hook = hold
                with self._patches(runtime, backup, service, receipts):
                    owner = asyncio.create_task(self._maintenance("export", receipts))
                    try:
                        self.assertTrue(await asyncio.to_thread(entered.wait, HANG_TIMEOUT_SECONDS))
                        await self._busy(self._maintenance("import", receipts))
                        await self._busy(self._endpoint(
                            "/api/admin/runtime/containers/{container_key}/start")("ui"))
                    finally:
                        release.set()
                        await asyncio.gather(owner, return_exceptions=True)
                    if failure in ("stop", "operation"):
                        error = owner.exception()
                        self.assertIsInstance(error, HTTPException)
                        self.assertEqual(error.status_code, 400)
                        self.assertIn("synthetic restart failure", error.detail)
                    else:
                        self.assertEqual(owner.result().headers["X-Admin-Restart-Failures"], "ui")
                    self.assertEqual(runtime.running, ["history"])
                    if failure == "stop":
                        self.assertEqual(backup.operations, [])
                    runtime.hook = lambda phase, key: None
                    runtime.stop_failures.clear()
                    runtime.start_failures.clear()
                    backup.hook = lambda kind: None
                    await self._endpoint("/api/admin/runtime/containers/{container_key}/start")("ui")
                    self.assertEqual((await self._maintenance("export", receipts)).status_code, 200)
                for artifact in backup.artifacts:
                    artifact.cleanup()
        for failure in ("stop", "operation", "restore"):
            with self.subTest(failure=failure):
                asyncio.run(exercise(failure))

    def test_disjoint_direct_control_is_available_while_another_target_is_owned(self):
        async def exercise():
            with tempfile.TemporaryDirectory() as directory:
                runtime, backup, service, receipts = self._fixture(directory)
                entered, release = threading.Event(), threading.Event()
                def hold(phase, key):
                    if phase == "restart" and key == "ui":
                        entered.set()
                        self.assertTrue(release.wait(5))
                runtime.hook = hold
                control = self._endpoint("/api/admin/runtime/containers/{container_key}/restart")
                with self._patches(runtime, backup, service, receipts):
                    owner = asyncio.create_task(control("ui"))
                    try:
                        self.assertTrue(await asyncio.to_thread(entered.wait, HANG_TIMEOUT_SECONDS))
                        self.assertEqual((await asyncio.wait_for(control("history"), 2)).status_code, 200)
                        await self._busy(self._endpoint(
                            "/api/admin/runtime/containers/{container_key}/start")("ui"))
                        await self._busy(self._maintenance("import", receipts))
                    finally:
                        release.set()
                        await asyncio.gather(owner, return_exceptions=True)
                    self.assertIsNone(owner.exception())
        asyncio.run(exercise())

    def test_catalog_inspect_import_preserves_receipts_and_acquisition_error_cleanup(self):
        from admin_service.services.backup_scheduler_client import SchedulerUnavailableError
        async def exercise():
            with tempfile.TemporaryDirectory() as directory:
                runtime, backup, service, receipts = self._fixture(directory)
                handles, workspaces = [], []
                outcome = "ok"
                def download(artifact_id, handle, **_kwargs):
                    handles.append(handle)
                    # The production handle is fd-backed; the acquisition prefix
                    # is private and this test redirects only that workspace.
                    handle.write(b"synthetic lifecycle archive")
                    if outcome == "unavailable":
                        raise SchedulerUnavailableError("synthetic acquisition failure")
                    return SimpleNamespace(status=404 if outcome == "missing" else 200, payload={})
                original_mkdtemp = tempfile.mkdtemp
                def make_workspace(*args, **kwargs):
                    if kwargs.get("prefix") == "truenas-jbod-ui-admin-catalog-":
                        path = original_mkdtemp(dir=directory, prefix="catalog-")
                        workspaces.append(Path(path))
                        return path
                    return original_mkdtemp(*args, **kwargs)
                with self._patches(runtime, backup, service, receipts), patch(
                    "admin_service.routes.get_backup_scheduler_client",
                    return_value=SimpleNamespace(download_to=download),
                ), patch("history_service.work_folders.tempfile.mkdtemp", side_effect=make_workspace):
                    inspect_route = self._endpoint("/api/admin/backups/{artifact_id}/restore/inspect")
                    import_route = self._endpoint("/api/admin/backups/{artifact_id}/restore/import")
                    response = await inspect_route("a" * 32, make_request())
                    inspection = json.loads(response.body)
                    self.assertEqual(inspection["encryption_mode"], "plaintext")
                    request, _ = make_streaming_request([])
                    request.scope["headers"].extend([
                        (b"x-backup-expected-encryption", b"plaintext"),
                        (b"x-backup-inspection-receipt", inspection["inspection_receipt"].encode()),
                    ])
                    response = await import_route("a" * 32, request, stop_services=True, restart_services=True)
                    self.assertEqual(json.loads(response.body)["restarted_containers"], ["ui", "history"])
                    with self.assertRaises(HTTPException) as rejected:
                        await import_route("a" * 32, request, stop_services=True, restart_services=True)
                    self.assertEqual(rejected.exception.status_code, 400)
                    self.assertEqual(len(handles), 2, "receipt replay reached catalog acquisition")
                    for outcome, status in (("missing", 404), ("unavailable", 503)):
                        for kind in ("inspect", "import"):
                            request, _ = make_streaming_request([])
                            issued = receipts.issue_digest(
                                hashlib.sha256(b"synthetic lifecycle archive").hexdigest(),
                                observed_encryption_mode="plaintext",
                            )
                            request.scope["headers"].extend([
                                (b"x-backup-expected-encryption", b"plaintext"),
                                (b"x-backup-inspection-receipt", issued["receipt"].encode()),
                            ])
                            with self.assertRaises(HTTPException) as rejected:
                                if kind == "inspect":
                                    await inspect_route("a" * 32, request)
                                else:
                                    await import_route("a" * 32, request, stop_services=True, restart_services=True)
                            self.assertEqual(rejected.exception.status_code, status)
                            admission = receipts.begin_admission(issued["receipt"], expected_encryption_mode="plaintext")
                            receipts.release_admission(admission)
                            self.assertTrue(all(handle.closed for handle in handles))
                            self.assertTrue(all(not path.exists() for path in workspaces))
                    self.assertEqual(backup.operations, [("import", [])])
        asyncio.run(exercise())

    def test_catalog_restore_enforces_size_limit_space_preflight_and_local_enospc(self):
        import errno as errno_module
        import http.client
        import io
        from admin_service.services.backup_scheduler_client import BackupSchedulerClient

        archive = b"synthetic-catalog-archive-" * 32
        digest = hashlib.sha256(archive).hexdigest()

        class FakeSocket:
            def __init__(self, raw: bytes) -> None:
                self.raw = raw

            def makefile(self, *_args, **_kwargs):
                return io.BytesIO(self.raw)

        class FakeConnection:
            def __init__(self, raw: bytes) -> None:
                self.raw = raw

            def request(self, *_args, **_kwargs) -> None:
                return None

            def getresponse(self):
                response = http.client.HTTPResponse(FakeSocket(self.raw))
                response.begin()
                return response

            def close(self) -> None:
                return None

        def build_http(body: bytes, *, length: int | None) -> bytes:
            lines = [
                "HTTP/1.0 200 OK",
                'Content-Disposition: attachment; filename="full.archive"',
                f"X-Backup-Sha256: {digest}",
            ]
            if length is not None:
                lines.append(f"Content-Length: {length}")
            return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + body

        async def exercise():
            with tempfile.TemporaryDirectory() as directory:
                runtime, backup, service, receipts = self._fixture(directory)
                workspaces: list[Path] = []
                original_mkdtemp = tempfile.mkdtemp

                def make_workspace(*args, **kwargs):
                    if kwargs.get("prefix") == "truenas-jbod-ui-admin-catalog-":
                        path = original_mkdtemp(dir=directory, prefix="catalog-")
                        workspaces.append(Path(path))
                        return path
                    return original_mkdtemp(*args, **kwargs)

                client = BackupSchedulerClient("/nonexistent/scheduler.sock")
                inspect_route = self._endpoint("/api/admin/backups/{artifact_id}/restore/inspect")

                with self._patches(runtime, backup, service, receipts), patch(
                    "admin_service.routes.get_backup_scheduler_client", return_value=client,
                ), patch("history_service.work_folders.tempfile.mkdtemp", side_effect=make_workspace):
                    # 1. Content-Length > BACKUP_MAX_BYTES -> 413
                    with patch.dict(os.environ, {"BACKUP_MAX_BYTES": str(len(archive) - 1)}), patch.object(
                        client, "_connection", return_value=FakeConnection(build_http(archive, length=len(archive)))
                    ):
                        with self.assertRaises(HTTPException) as rejected:
                            await inspect_route("a" * 32, make_request())
                    self.assertEqual(rejected.exception.status_code, 413)
                    self.assertIn("BACKUP_MAX_BYTES", rejected.exception.detail)
                    self.assertTrue(all(not path.exists() for path in workspaces))

                    # 2. Missing Content-Length exceeding BACKUP_MAX_BYTES while streaming -> 413
                    with patch.dict(os.environ, {"BACKUP_MAX_BYTES": str(len(archive) - 1)}), patch.object(
                        client, "_connection", return_value=FakeConnection(build_http(archive, length=None))
                    ):
                        with self.assertRaises(HTTPException) as rejected:
                            await inspect_route("a" * 32, make_request())
                    self.assertEqual(rejected.exception.status_code, 413)
                    self.assertIn("BACKUP_MAX_BYTES", rejected.exception.detail)
                    self.assertTrue(all(not path.exists() for path in workspaces))

                    # 3. Insufficient free space for 2 * Content-Length -> 507
                    usage = SimpleNamespace(total=len(archive) * 4, used=len(archive) * 3, free=len(archive) * 2 - 1)
                    with patch("history_service.backup_capacity.shutil.disk_usage", return_value=usage), patch.object(
                        client, "_connection", return_value=FakeConnection(build_http(archive, length=len(archive)))
                    ):
                        with self.assertRaises(HTTPException) as rejected:
                            await inspect_route("a" * 32, make_request())
                    self.assertEqual(rejected.exception.status_code, 507)
                    self.assertTrue(all(not path.exists() for path in workspaces))

                    # 3b. Lengthless response hitting low free space mid-stream -> 507 before full write
                    stream_chunk = 64
                    # Budget fits chunk 1 (64+64=128) and chunk 2 (128+64=192 <= 256-64), then refuses chunk 3 (192+64=256 > 256-128).
                    budget = 4 * stream_chunk
                    written_sizes: list[int] = []

                    def shrinking_disk_usage(folder):
                        staged = Path(folder) / "bundle.archive"
                        on_disk = staged.stat().st_size if staged.exists() else 0
                        written_sizes.append(on_disk)
                        return SimpleNamespace(total=budget * 2, used=on_disk, free=max(0, budget - on_disk))

                    with patch("admin_service.services.backup_scheduler_client.CHUNK_SIZE", stream_chunk), patch(
                        "history_service.backup_capacity.shutil.disk_usage", side_effect=shrinking_disk_usage,
                    ), patch.object(
                        client, "_connection", return_value=FakeConnection(build_http(archive, length=None))
                    ):
                        with self.assertRaises(HTTPException) as rejected:
                            await inspect_route("a" * 32, make_request())
                    self.assertEqual(rejected.exception.status_code, 507)
                    self.assertEqual(written_sizes, [0, stream_chunk, 2 * stream_chunk])
                    self.assertLess(max(written_sizes), len(archive))
                    self.assertTrue(all(not path.exists() for path in workspaces))

                    # 3c. Oversized decimal Content-Length -> 502 (not 500 ValueError)
                    oversized_raw = (
                        f"HTTP/1.0 200 OK\r\nContent-Length: {'9' * 5000}\r\n\r\n".encode("ascii") + archive
                    )
                    with patch.object(client, "_connection", return_value=FakeConnection(oversized_raw)):
                        with self.assertRaises(HTTPException) as rejected:
                            await inspect_route("a" * 32, make_request())
                    self.assertEqual(rejected.exception.status_code, 502)
                    self.assertTrue(all(not path.exists() for path in workspaces))

                    # 4. Local ENOSPC during destination.write -> 507 (NOT 503 scheduler unavailable)
                    class FailingWriter:
                        def __init__(self, exc: OSError) -> None:
                            self._exc = exc

                        def __enter__(self):
                            return self

                        def __exit__(self, *_args):
                            return False

                        def write(self, _chunk: bytes) -> int:
                            raise self._exc

                        def flush(self) -> None:
                            return None

                        def fileno(self) -> int:
                            return 0

                    def open_failing_writer(exc: OSError):
                        def _fdopen(fd, *_args, **_kwargs):
                            os.close(fd)
                            return FailingWriter(exc)

                        return _fdopen

                    with patch.object(
                        client, "_connection", return_value=FakeConnection(build_http(archive, length=len(archive)))
                    ), patch("admin_service.routes.os.fdopen", side_effect=open_failing_writer(OSError(errno_module.ENOSPC, "No space left on device"))):
                        with self.assertRaises(HTTPException) as rejected:
                            await inspect_route("a" * 32, make_request())
                    self.assertEqual(rejected.exception.status_code, 507)
                    self.assertNotIn("scheduler service is not available", rejected.exception.detail)
                    self.assertTrue(all(not path.exists() for path in workspaces))

                    # 5. Platform-absence simulation (EDQUOT removed): ENOSPC stays 507,
                    # unrelated EACCES/EIO/errno-less OSError stay 500 (not 507, not 503).
                    with patch.dict(vars(errno_module)):
                        if hasattr(errno_module, "EDQUOT"):
                            delattr(errno_module, "EDQUOT")
                        for exc, expected_status in (
                            (OSError(errno_module.ENOSPC, "No space left on device"), 507),
                            (OSError(errno_module.EACCES, "Permission denied"), 500),
                            (OSError(errno_module.EIO, "Input/output error"), 500),
                            (OSError("untyped local storage failure"), 500),
                        ):
                            with patch.object(
                                client, "_connection", return_value=FakeConnection(build_http(archive, length=len(archive)))
                            ), patch("admin_service.routes.os.fdopen", side_effect=open_failing_writer(exc)):
                                with self.assertRaises(HTTPException) as rejected:
                                    await inspect_route("a" * 32, make_request())
                            self.assertEqual(rejected.exception.status_code, expected_status)
                            self.assertNotIn("scheduler service is not available", rejected.exception.detail)
                            self.assertTrue(all(not path.exists() for path in workspaces))

                    # 6. EDQUOT (when defined on this platform) maps to 507.
                    quota_errno = getattr(errno_module, "EDQUOT", None)
                    if quota_errno is not None:
                        with patch.object(
                            client, "_connection", return_value=FakeConnection(build_http(archive, length=len(archive)))
                        ), patch("admin_service.routes.os.fdopen", side_effect=open_failing_writer(OSError(quota_errno, "Disk quota exceeded"))):
                            with self.assertRaises(HTTPException) as rejected:
                                await inspect_route("a" * 32, make_request())
                        self.assertEqual(rejected.exception.status_code, 507)
                        self.assertTrue(all(not path.exists() for path in workspaces))

        asyncio.run(exercise())

    def test_catalog_restore_cancellation_drains_acquisition_before_cleanup(self):
        import os
        from admin_service.services.backup_scheduler_client import SchedulerUnavailableError

        async def exercise(kind, phase, late_error):
            with tempfile.TemporaryDirectory() as directory:
                runtime, backup, service, receipts = self._fixture(directory)
                entered, release, finished = threading.Event(), threading.Event(), threading.Event()
                paths, handles, errors = [], [], []
                original_open = os.open
                original_mkdtemp = tempfile.mkdtemp
                workspace = Path(directory) / "catalog"
                def make_workspace(*args, **kwargs):
                    if kwargs.get("prefix") == "truenas-jbod-ui-admin-catalog-":
                        workspace.mkdir(mode=0o700)
                        return str(workspace)
                    return original_mkdtemp(*args, **kwargs)
                def open_archive(path, flags, *args, **kwargs):
                    if Path(path) == workspace / "bundle.archive":
                        paths.append(Path(path))
                        if phase == "before-open":
                            entered.set()
                            if not release.wait(5):
                                raise AssertionError("catalog open release timed out")
                    return original_open(path, flags, *args, **kwargs)
                def download(artifact_id, handle, **_kwargs):
                    handles.append(handle)
                    try:
                        if phase == "download":
                            entered.set()
                            self.assertTrue(release.wait(5))
                        self.assertEqual(os.fstat(handle.fileno()).st_nlink, 1)
                        handle.write(b"synthetic lifecycle archive")
                        if late_error:
                            raise SchedulerUnavailableError("synthetic late failure")
                        return SimpleNamespace(status=200, payload={})
                    finally:
                        finished.set()
                scheduler = SimpleNamespace(download_to=download)
                request, _ = make_streaming_request([])
                issued = receipts.issue_digest(
                    hashlib.sha256(b"synthetic lifecycle archive").hexdigest(),
                    observed_encryption_mode="plaintext",
                )
                request.scope["headers"].extend([
                    (b"x-backup-expected-encryption", b"plaintext"),
                    (b"x-backup-inspection-receipt", issued["receipt"].encode()),
                ])
                loop = asyncio.get_running_loop()
                old_handler = loop.get_exception_handler()
                loop.set_exception_handler(lambda loop, context: errors.append(context))
                tasks_before = asyncio.all_tasks()
                with self._patches(runtime, backup, service, receipts), patch(
                    "admin_service.routes.get_backup_scheduler_client", return_value=scheduler,
                ), patch("history_service.work_folders.tempfile.mkdtemp", side_effect=make_workspace), patch(
                    "admin_service.routes.os.open", side_effect=open_archive,
                ):
                    endpoint = self._endpoint(f"/api/admin/backups/{{artifact_id}}/restore/{kind}")
                    kwargs = {"stop_services": True, "restart_services": True} if kind == "import" else {}
                    owner = asyncio.create_task(endpoint("a" * 32, request, **kwargs))
                    try:
                        self.assertTrue(await asyncio.to_thread(entered.wait, HANG_TIMEOUT_SECONDS))
                        for _ in range(2):
                            owner.cancel()
                            await self._turn()
                            self.assertFalse(owner.done(), "catalog request returned before acquisition settled")
                            self.assertTrue(workspace.exists())
                            self.assertFalse(finished.is_set())
                            if phase == "download":
                                self.assertFalse(handles[0].closed)
                                self.assertEqual(os.fstat(handles[0].fileno()).st_nlink, 1)
                    finally:
                        release.set()
                        await asyncio.gather(owner, return_exceptions=True)
                        at_return = (finished.is_set(), bool(handles) and handles[0].closed,
                                     workspace.exists(), asyncio.all_tasks() - tasks_before)
                        # Teardown also drains broken-baseline workers; acceptance
                        # uses the snapshot at request return, never this later wait.
                        await asyncio.to_thread(finished.wait, HANG_TIMEOUT_SECONDS)
                    self.assertTrue(owner.cancelled())
                    self.assertEqual(at_return, (True, True, False, set()))
                    admission = receipts.begin_admission(issued["receipt"], expected_encryption_mode="plaintext")
                    receipts.release_admission(admission)
                    self.assertEqual(backup.operations, [])
                    self.assertEqual(runtime.calls, [])
                    await self._turn()
                    self.assertEqual(asyncio.all_tasks() - tasks_before, set())
                    loop.set_exception_handler(old_handler)
                    self.assertEqual(errors, [])
        for kind in ("inspect", "import"):
            for phase in ("before-open", "download"):
                for late_error in (False, True):
                    with self.subTest(kind=kind, phase=phase, late_error=late_error):
                        asyncio.run(exercise(kind, phase, late_error))


class BackupInspectionReceiptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.archive = Path(self.temp_dir.name) / "backup.archive"
        self.archive.write_bytes(b"synthetic archive bytes")
        self.store = BackupInspectionReceiptStore(
            signing_key=b"k" * 32,
            ttl_seconds=30,
            nonce_factory=lambda: bytes.fromhex("12" * 16),
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    @staticmethod
    def _forge_receipt(receipt: str, **replacements: object) -> str:
        encoded_payload, encoded_signature = receipt.split(".", 1)
        padded = encoded_payload + "=" * (-len(encoded_payload) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        payload.update(replacements)
        forged_payload = base64.urlsafe_b64encode(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).rstrip(b"=").decode("ascii")
        return f"{forged_payload}.{encoded_signature}"

    def test_receipt_binds_server_digest_mode_times_and_nonce(self) -> None:
        issued = self.store.issue(
            self.archive,
            observed_encryption_mode="encrypted",
            now=100,
        )
        encoded_payload = issued["receipt"].split(".", 1)[0]
        padded = encoded_payload + "=" * (-len(encoded_payload) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))

        self.assertEqual(payload["archive_sha256"], hashlib.sha256(self.archive.read_bytes()).hexdigest())
        self.assertEqual(payload["encryption_mode"], "encrypted")
        self.assertEqual(payload["issued_at"], 100)
        self.assertEqual(payload["expires_at"], 130)
        self.assertEqual(payload["nonce"], "12" * 16)

    def test_forged_digest_or_mode_is_rejected_without_consuming_receipt(self) -> None:
        for replacement in (
            {"archive_sha256": "0" * 64},
            {"encryption_mode": "plaintext"},
        ):
            with self.subTest(replacement=replacement):
                store = BackupInspectionReceiptStore(
                    signing_key=b"k" * 32,
                    ttl_seconds=30,
                    nonce_factory=lambda: bytes.fromhex("34" * 16),
                )
                issued = store.issue(
                    self.archive,
                    observed_encryption_mode="encrypted",
                    now=100,
                )
                forged = self._forge_receipt(issued["receipt"], **replacement)
                with self.assertRaisesRegex(ValueError, "invalid"):
                    store.consume(
                        forged,
                        self.archive,
                        expected_encryption_mode="encrypted",
                        now=101,
                    )
                store.consume(
                    issued["receipt"],
                    self.archive,
                    expected_encryption_mode="encrypted",
                    now=101,
                )

    def test_archive_swap_after_inspection_is_rejected_without_consuming_receipt(self) -> None:
        original = self.archive.read_bytes()
        issued = self.store.issue(
            self.archive,
            observed_encryption_mode="encrypted",
            now=100,
        )
        self.archive.write_bytes(b"substituted archive bytes")

        with self.assertRaisesRegex(ValueError, "does not match"):
            self.store.consume(
                issued["receipt"],
                self.archive,
                expected_encryption_mode="encrypted",
                now=101,
            )

        self.archive.write_bytes(original)
        self.store.consume(
            issued["receipt"],
            self.archive,
            expected_encryption_mode="encrypted",
            now=102,
        )

    def test_expired_receipt_is_rejected(self) -> None:
        issued = self.store.issue(
            self.archive,
            observed_encryption_mode="plaintext",
            now=100,
        )

        with self.assertRaisesRegex(ValueError, "expired"):
            self.store.consume(
                issued["receipt"],
                self.archive,
                expected_encryption_mode="plaintext",
                now=131,
            )

    def test_admitted_receipt_survives_later_pruning_and_remains_single_use(self) -> None:
        nonces = iter((bytes.fromhex("34" * 16), bytes.fromhex("56" * 16)))
        store = BackupInspectionReceiptStore(
            signing_key=b"k" * 32,
            ttl_seconds=30,
            nonce_factory=lambda: next(nonces),
        )
        issued = store.issue(
            self.archive,
            observed_encryption_mode="plaintext",
            now=100,
        )
        admission = store.begin_admission(
            issued["receipt"],
            expected_encryption_mode="plaintext",
            now=120,
        )

        store.issue_digest(
            "0" * 64,
            observed_encryption_mode="plaintext",
            now=131,
        )
        store.consume(
            issued["receipt"],
            self.archive,
            expected_encryption_mode="plaintext",
            admission=admission,
            now=120,
        )

        with self.assertRaisesRegex(ValueError, "already used"):
            store.consume(
                issued["receipt"],
                self.archive,
                expected_encryption_mode="plaintext",
                now=120,
            )

    def test_receipt_cannot_back_two_concurrent_admissions(self) -> None:
        issued = self.store.issue(
            self.archive,
            observed_encryption_mode="encrypted",
            now=100,
        )
        admission = self.store.begin_admission(
            issued["receipt"],
            expected_encryption_mode="encrypted",
            now=120,
        )

        with self.assertRaisesRegex(ValueError, "already being imported"):
            self.store.begin_admission(
                issued["receipt"],
                expected_encryption_mode="encrypted",
                now=120,
            )

        self.store.release_admission(admission, now=120)
        retry_admission = self.store.begin_admission(
            issued["receipt"],
            expected_encryption_mode="encrypted",
            now=120,
        )
        self.store.release_admission(retry_admission, now=120)

    def test_active_admission_count_is_bounded(self) -> None:
        nonces = iter((bytes.fromhex("78" * 16), bytes.fromhex("9a" * 16)))
        store = BackupInspectionReceiptStore(
            signing_key=b"k" * 32,
            ttl_seconds=30,
            nonce_factory=lambda: next(nonces),
            max_active_admissions=1,
        )
        first = store.issue(
            self.archive,
            observed_encryption_mode="plaintext",
            now=100,
        )
        second = store.issue_digest(
            "0" * 64,
            observed_encryption_mode="plaintext",
            now=100,
        )
        first_admission = store.begin_admission(
            first["receipt"],
            expected_encryption_mode="plaintext",
            now=120,
        )

        with self.assertRaisesRegex(ValueError, "already in progress"):
            store.begin_admission(
                second["receipt"],
                expected_encryption_mode="plaintext",
                now=120,
            )

        store.release_admission(first_admission, now=120)
        second_admission = store.begin_admission(
            second["receipt"],
            expected_encryption_mode="plaintext",
            now=120,
        )
        store.release_admission(second_admission, now=120)

    def test_receipt_is_consumed_once_at_successful_import_admission(self) -> None:
        issued = self.store.issue(
            self.archive,
            observed_encryption_mode="encrypted",
            now=100,
        )
        with self.assertRaisesRegex(ValueError, "encryption mode"):
            self.store.consume(
                issued["receipt"],
                self.archive,
                expected_encryption_mode="plaintext",
                now=101,
            )
        self.store.consume(
            issued["receipt"],
            self.archive,
            expected_encryption_mode="encrypted",
            now=102,
        )
        with self.assertRaisesRegex(ValueError, "already used"):
            self.store.consume(
                issued["receipt"],
                self.archive,
                expected_encryption_mode="encrypted",
                now=103,
            )


class BackupImportRequestLimitTests(unittest.TestCase):
    def test_backup_observer_classifies_http_5xx_as_error(self) -> None:
        @observe_backup_route("inspect")
        async def unavailable() -> None:
            raise HTTPException(status_code=503, detail="synthetic unavailable")

        with patch("admin_service.route_support.observe_backup_operation") as observe_operation:
            with self.assertRaises(HTTPException):
                asyncio.run(unavailable())

        self.assertEqual(observe_operation.call_args.kwargs["outcome"], "error")

    def test_declared_oversize_body_is_rejected_without_reading_stream(self) -> None:
        request, receive_probe = make_streaming_request([b"ignored"], content_length=5)

        with self.assertRaises(HTTPException) as raised:
            asyncio.run(stream_limited_request_body_to_file(request, max_bytes=4))

        self.assertEqual(raised.exception.status_code, 413)
        receive_probe.assert_not_called()

    def test_chunked_body_stops_when_cumulative_limit_is_crossed(self) -> None:
        request, receive_probe = make_streaming_request([b"abc", b"def"])

        with self.assertRaises(HTTPException) as raised:
            asyncio.run(stream_limited_request_body_to_file(request, max_bytes=4))

        self.assertEqual(raised.exception.status_code, 413)
        self.assertEqual(receive_probe.call_count, 2)

    def test_configured_backup_upload_ceiling_refuses_declared_and_streamed_excess(self) -> None:
        for declared in (None, 6):
            request, receive = make_streaming_request([b"abc", b"def"], content_length=declared)
            with (self.subTest(declared=declared), patch.dict(os.environ, {"BACKUP_MAX_BYTES": "5"}),
                  self.assertRaises(HTTPException) as raised):
                asyncio.run(stream_limited_request_body_to_file(request))
            self.assertEqual(raised.exception.status_code, 413)
            self.assertIn("BACKUP_MAX_BYTES", raised.exception.detail)
            self.assertEqual(receive.call_count, 0 if declared else 2)

    def test_backup_upload_legacy_limit_uses_prefix_across_chunks(self) -> None:
        for prefix, allowed in ((b"TJBENC02", True), (b"plainzip", False)):
            with self.subTest(prefix=prefix), tempfile.TemporaryDirectory() as staging, patch(
                "history_service.system_backup.MAX_BACKUP_ARCHIVE_BYTES", 8
            ):
                request, _ = make_streaming_request([prefix[:3], prefix[3:], b"more"])
                upload = stream_limited_request_body_to_file(request, workspace_parent=Path(staging))
                if allowed:
                    path = asyncio.run(upload)
                    self.assertEqual(path.read_bytes(), prefix + b"more")
                else:
                    with self.assertRaises(HTTPException) as raised:
                        asyncio.run(upload)
                    self.assertEqual(raised.exception.status_code, 413)
                    self.assertEqual(list(Path(staging).iterdir()), [])

    def test_file_backed_body_streams_to_private_temporary_file(self) -> None:
        request, receive_probe = make_streaming_request([b"abc", b"def"])

        archive_path = asyncio.run(
            stream_limited_request_body_to_file(request, max_bytes=6)
        )
        try:
            self.assertEqual(archive_path.read_bytes(), b"abcdef")
            self.assertEqual(stat.S_IMODE(archive_path.stat().st_mode), 0o600)
            self.assertEqual(receive_probe.call_count, 2)
        finally:
            archive_path.unlink(missing_ok=True)
            archive_path.parent.rmdir()

    def test_cancelled_body_stream_cleans_private_temporary_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "cancelled-request"
            workspace.mkdir()
            receive_count = 0

            async def receive() -> dict[str, object]:
                nonlocal receive_count
                receive_count += 1
                if receive_count == 1:
                    return {"type": "http.request", "body": b"abc", "more_body": True}
                raise asyncio.CancelledError()

            request = Request(
                {
                    "type": "http",
                    "http_version": "1.1",
                    "method": "POST",
                    "scheme": "http",
                    "path": "/api/admin/backup/import",
                    "raw_path": b"/api/admin/backup/import",
                    "query_string": b"",
                    "headers": [(b"host", b"admin.example.test")],
                    "client": ("127.0.0.1", 12345),
                    "server": ("admin.example.test", 80),
                },
                receive,
            )

            with patch("admin_service.route_support.tempfile.mkdtemp", return_value=str(workspace)):
                with self.assertRaises(asyncio.CancelledError):
                    asyncio.run(stream_limited_request_body_to_file(request, max_bytes=4))

            self.assertFalse(workspace.exists())


class MainAppBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # History opens SQLite while registering its routes. Keep both the store
        # and SQLite scratch private without caching a temporary app in sys.modules.
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        settings = HistorySettings(sqlite_path=str(root / "history.db"))
        with (
            patch("history_service.config.get_history_settings", return_value=settings),
            patch.dict(os.environ, SQLITE_TMPDIR=str(root)),
            patch("app.logging_config.configure_service_logging"),
        ):
            source = Path(__file__).resolve().parents[1] / "history_service" / "main.py"
            cls.history_app = runpy.run_path(str(source))["app"]

    def setUp(self) -> None:
        SNAPSHOT_EXPORT_SOURCE_CACHE.clear()
        ADMIN_PROBE_CACHE.clear()
        self.addCleanup(ADMIN_PROBE_CACHE.clear)

    @staticmethod
    def _call_main_route(path: str) -> object:
        route = next(route for route in main_app.routes if route.path == path)
        if path == "/healthz":
            request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(startup_problems=())))
            return asyncio.run(route.endpoint(request))
        return asyncio.run(route.endpoint())

    def test_admin_sidecar_exposes_one_time_bootstrap_route(self) -> None:
        paths = {route.path for route in admin_app.routes}

        self.assertIn("/api/admin/system-setup/bootstrap", paths)
        self.assertIn("/api/admin/system-setup/sudoers-preview", paths)
        self.assertIn("/api/admin/esxi-host-prep/upload", paths)
        self.assertIn("/api/admin/esxi-host-prep/install", paths)
        self.assertIn("/api/admin/system-setup/{system_id}", paths)
        self.assertIn("/api/admin/system-setup/demo", paths)
        self.assertIn("/api/admin/profiles", paths)
        self.assertIn("/api/admin/profiles/{profile_id}", paths)
        self.assertIn("/api/admin/history/purge-orphaned", paths)
        self.assertIn("/api/admin/history/orphaned", paths)
        self.assertIn("/api/admin/history/adopt-removed-system", paths)
        self.assertIn("/api/admin/debug/export", paths)
        self.assertIn("/api/admin/runtime-behavior", paths)

    def test_admin_history_store_disables_destructive_database_recovery(self) -> None:
        get_history_store.cache_clear()
        try:
            with (
                patch(
                    "admin_service.route_support.get_history_settings",
                    return_value=SimpleNamespace(
                        sqlite_path="/tmp/admin-history.sqlite3",
                        segment_catalog_path="/tmp/admin-history-segments/catalog.json",
                    ),
                ),
                patch("admin_service.route_support.HistoryStore") as history_store,
            ):
                get_history_store()

            history_store.assert_called_once_with(
                "/tmp/admin-history.sqlite3",
                recover_unreadable_database=False,
                segment_catalog_path="/tmp/admin-history-segments/catalog.json",
                initialize=False,
            )
        finally:
            get_history_store.cache_clear()

    def test_host_prep_service_receives_configured_retention_and_quota(self) -> None:
        get_esxi_host_prep_service.cache_clear()
        settings = AdminSettings(
            host_prep_temp_dir="/synthetic/host-prep",
            host_prep_stale_ttl_seconds=1234,
            host_prep_max_packages=3,
            host_prep_max_bytes=1073741824,
        )
        service = object()
        try:
            with (
                patch("admin_service.route_support.get_admin_settings", return_value=settings),
                patch(
                    "admin_service.route_support.ESXiHostPrepService",
                    return_value=service,
                ) as service_type,
            ):
                created = get_esxi_host_prep_service()

            self.assertIs(created, service)
            service_type.assert_called_once_with(
                "/synthetic/host-prep/esxi-packages",
                work_root="/synthetic/host-prep",
                stale_ttl_seconds=1234,
                max_staged_packages=3,
                max_staged_bytes=1073741824,
            )
        finally:
            get_esxi_host_prep_service.cache_clear()

    def test_admin_startup_prunes_stale_host_prep_packages(self) -> None:
        settings = AdminSettings(
            auto_stop_seconds=0,
            public_origin=ADMIN_TEST_PUBLIC_ORIGIN,
        )
        host_prep_service = MagicMock()
        host_prep_service.prune_stale_packages.return_value = {
            "removed": 2,
            "skipped": 1,
            "failed": 0,
            "limited": False,
        }
        release_service = MagicMock()
        release_service.run_periodic_refresh = AsyncMock(return_value=None)
        with (
            patch("admin_service.main.get_admin_settings", return_value=settings),
            patch(
                "admin_service.main.get_esxi_host_prep_service",
                return_value=host_prep_service,
            ),
            patch(
                "admin_service.main.get_release_status_service",
                return_value=release_service,
            ),
        ):
            application = create_app()

            async def exercise_lifespan() -> None:
                async with application.router.lifespan_context(application):
                    pass

            asyncio.run(exercise_lifespan())

        host_prep_service.prune_stale_packages.assert_called_once_with()

    def test_host_prep_cleanup_failure_is_sanitized_and_does_not_block_startup(self) -> None:
        settings = AdminSettings(
            auto_stop_seconds=0,
            public_origin=ADMIN_TEST_PUBLIC_ORIGIN,
        )
        host_prep_service = MagicMock()
        host_prep_service.prune_stale_packages.side_effect = OSError(
            f"{MARKER_ALPHA} /private/staging/vendor.vib"
        )
        release_service = MagicMock()
        release_service.run_periodic_refresh = AsyncMock(return_value=None)
        with (
            patch("admin_service.main.get_admin_settings", return_value=settings),
            patch(
                "admin_service.main.get_esxi_host_prep_service",
                return_value=host_prep_service,
            ),
            patch(
                "admin_service.main.get_release_status_service",
                return_value=release_service,
            ),
        ):
            application = create_app()

            async def exercise_lifespan() -> None:
                async with application.router.lifespan_context(application):
                    pass

            with self.assertLogs("admin_service.main", level="WARNING") as captured:
                asyncio.run(exercise_lifespan())

        messages = "\n".join(captured.output)
        self.assertIn("error_type=OSError", messages)
        self.assertNotIn(MARKER_ALPHA, messages)
        self.assertNotIn("/private/staging", messages)
        self.assertNotIn("vendor.vib", messages)
        release_service.run_periodic_refresh.assert_called_once_with()

    def test_main_app_does_not_expose_embedded_admin_routes(self) -> None:
        paths = {route.path for route in main_app.routes}

        self.assertNotIn("/api/system-backup/export", paths)
        self.assertNotIn("/api/system-backup/import", paths)
        self.assertNotIn("/api/system-setup", paths)
        self.assertNotIn("/api/system-setup/ssh-keys", paths)
        self.assertNotIn("/api/system-setup/ssh-keys/generate", paths)

    def test_history_service_does_not_expose_backup_mutation_routes(self) -> None:
        paths = {route.path for route in self.history_app.routes}

        self.assertNotIn("/api/system/backup/export", paths)
        self.assertNotIn("/api/system/backup/import", paths)

    def test_admin_backup_export_returns_file_response_and_cleans_workspace(self) -> None:
        def exercise(spec_version: str, outcome: str) -> None:
            workspace = Path(tempfile.mkdtemp(prefix="admin-export-response-"))
            archive_path = workspace / "backup.zip"
            archive_path.write_bytes(b"PK-file-backed")
            artifact = FileBackupArtifact(
                filename="backup.zip",
                path=archive_path,
                media_type="application/zip",
                manifest={
                    "packaging": "zip",
                    "schema_version": 1,
                    "groups": [
                        {"key": "config_file", "selected": True, "present": True},
                        {"key": "history_db", "selected": True, "present": False},
                        {"key": "ssh_keys", "selected": False, "present": True},
                    ],
                },
                cleanup_root=workspace,
            )
            maintenance = SimpleNamespace(
                stopped_containers=[],
                restarted_containers=[],
                restart_failures={},
            )
            service = MagicMock()
            service.export_bundle.return_value = (artifact, maintenance)
            route = next(route for route in admin_app.routes if route.path == "/api/admin/backup/export")

            with patch("admin_service.routes.get_maintenance_service", return_value=service):
                response = asyncio.run(
                    route.endpoint(
                        SystemBackupExportRequest(
                            packaging="zip",
                            encrypt=True,
                            passphrase="test-passphrase",
                        ),
                        stop_services=False,
                        restart_services=True,
                    )
                )

            self.assertIsInstance(response, FileResponse)
            self.assertEqual(response.headers["content-disposition"], 'attachment; filename="backup.zip"')
            self.assertEqual(response.headers["x-backup-included-groups"], "config_file")
            self.assertTrue(archive_path.exists())

            async def exercise_response() -> None:
                body_started = asyncio.Event()
                transfer_blocked = asyncio.Event()
                receive_blocked = asyncio.Event()
                sent: list[dict[str, Any]] = []

                async def receive() -> dict[str, object]:
                    # Keep the connection open until the response task is cancelled.
                    # An immediate disconnect can stop an ASGI <2.4 transfer before
                    # send() runs, and is not a request-task cancellation contract.
                    await receive_blocked.wait()
                    return {"type": "http.disconnect"}

                async def send(message: dict[str, object]) -> None:
                    sent.append(message)
                    if message.get("type") == "http.response.body":
                        body_started.set()
                        if outcome == "cancelled":
                            await transfer_blocked.wait()
                        elif outcome == "send-error":
                            raise OSError("synthetic closed connection")

                response.chunk_size = 4
                response_task = asyncio.create_task(
                    response(
                        {"type": "http", "method": "GET", "headers": [],
                         "asgi": {"spec_version": spec_version}},
                        receive,
                        send,
                    )
                )
                try:
                    await asyncio.wait_for(body_started.wait(), timeout=5)
                    self.assertEqual(sent[0]["type"], "http.response.start")
                    self.assertEqual(sent[0]["status"], 200)
                    self.assertEqual(sent[1]["body"], b"PK-f")
                    self.assertTrue(sent[1]["more_body"])
                    if outcome == "cancelled":
                        self.assertTrue(archive_path.exists())
                        response_task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await response_task
                        self.assertTrue(response_task.cancelled())
                    elif outcome == "send-error":
                        with self.assertRaisesRegex(OSError, "synthetic closed connection"):
                            await response_task
                    else:
                        await response_task
                        body = [item for item in sent if item["type"] == "http.response.body"]
                        self.assertEqual(b"".join(item["body"] for item in body), b"PK-file-backed")
                        self.assertFalse(body[-1]["more_body"])
                    self.assertFalse(workspace.exists())
                    self.assertEqual(asyncio.all_tasks(), {asyncio.current_task()})
                finally:
                    if not response_task.done():
                        response_task.cancel()
                    await asyncio.gather(response_task, return_exceptions=True)

            asyncio.run(exercise_response())
            self.assertFalse(workspace.exists())

        for spec_version in ("2.3", "2.4"):
            for outcome in ("completed", "cancelled", "send-error"):
                with self.subTest(spec_version=spec_version, outcome=outcome):
                    exercise(spec_version, outcome)

    def test_admin_backup_import_streams_file_and_cleans_workspace(self) -> None:
        request, receive_probe = make_streaming_request([b"archive-", b"bytes"])
        request.scope["headers"].extend(
            [
                (b"x-backup-expected-encryption", b"plaintext"),
                (b"x-backup-inspection-receipt", b"server-receipt"),
            ]
        )
        maintenance = SimpleNamespace(
            stopped_containers=[],
            restarted_containers=[],
            restart_failures={},
        )
        service = MagicMock()
        observed: dict[str, object] = {}

        def import_from_file(path: Path, **kwargs: object) -> tuple[dict[str, object], object]:
            observed["path"] = path
            observed["content"] = path.read_bytes()
            observed["mode"] = stat.S_IMODE(path.stat().st_mode)
            admission = kwargs.get("admission_callback")
            assert callable(admission)
            admission(hashlib.sha256(observed["content"]).hexdigest(), "plaintext")
            kwargs["starting_callback"]()
            return (
                {
                    "ok": True,
                    "systems": [],
                    "restored_paths": [],
                    "preserved_absent_groups": [],
                },
                maintenance,
            )

        service.import_bundle_from_file.side_effect = import_from_file
        service.import_bundle.side_effect = AssertionError("byte import must not be used")
        route = next(route for route in admin_app.routes if route.path == "/api/admin/backup/import")
        runtime_service = MagicMock()
        runtime_service.managed_containers = {}
        receipt_store = MagicMock()
        receipt_store.begin_admission.return_value = "admission-token"
        request_clock = SimpleNamespace(now=100)

        def receive_after_admission() -> None:
            receipt_store.begin_admission.assert_called_once_with(
                "server-receipt",
                expected_encryption_mode="plaintext",
                now=100,
            )
            request_clock.now = 1000

        receive_probe.side_effect = receive_after_admission

        with (
            patch(
                "admin_service.routes.time.time",
                side_effect=lambda: request_clock.now,
            ),
            patch("admin_service.routes.get_maintenance_service", return_value=service),
            patch("admin_service.routes.get_backup_receipt_store", return_value=receipt_store),
            patch("admin_service.route_support.observe_backup_operation") as observe_operation,
            patch(
                "admin_service.routes.reload_app_settings",
                return_value=SimpleNamespace(default_system_id=None),
            ),
            patch(
                "admin_service.routes.get_runtime_service",
                return_value=runtime_service,
            ),
            patch("admin_service.routes.build_runtime_payload", new=AsyncMock(return_value={})),
            patch("admin_service.routes.serialize_systems", return_value=[]),
        ):
            response = asyncio.run(
                route.endpoint(
                    request,
                    stop_services=True,
                    restart_services=False,
                )
            )

        self.assertIsInstance(response, JSONResponse)
        self.assertEqual(observed["content"], b"archive-bytes")
        self.assertEqual(observed["mode"], 0o600)
        archive_path = observed["path"]
        assert isinstance(archive_path, Path)
        self.assertFalse(archive_path.exists())
        self.assertFalse(archive_path.parent.exists())
        service.import_bundle_from_file.assert_called_once()
        self.assertEqual(receipt_store.consume_digest.call_args_list, [
            call(
                "server-receipt",
                hashlib.sha256(b"archive-bytes").hexdigest(),
                expected_encryption_mode="plaintext",
                admission="admission-token",
                now=100,
                check_only=check_only,
            )
            for check_only in (True, False)
        ])
        receipt_store.release_admission.assert_called_once_with("admission-token")
        receipt_store.consume.assert_not_called()
        service.import_bundle.assert_not_called()
        observed_metric = observe_operation.call_args.kwargs
        self.assertEqual(observed_metric["operation"], "import")
        self.assertEqual(observed_metric["outcome"], "success")
        self.assertGreaterEqual(observed_metric["duration_seconds"], 0)

    def test_admin_backup_import_consumes_receipt_after_preflight_before_stop(self) -> None:
        """The receipt is checked before the stop and used up when the restore starts (#1861)."""
        request, _receive_probe = make_streaming_request([b"archive-bytes"])
        request.scope["headers"].extend(
            [
                (b"x-backup-expected-encryption", b"plaintext"),
                (b"x-backup-inspection-receipt", b"server-receipt"),
            ]
        )
        events: list[str] = []
        maintenance = SimpleNamespace(
            stopped_containers=[],
            restarted_containers=[],
            restart_failures={},
            final_running_containers=[],
        )
        service = MagicMock()

        def import_from_file(path: Path, **kwargs: object) -> tuple[dict[str, object], object]:
            events.append("preflight")
            admission = kwargs.get("admission_callback")
            if callable(admission):
                admission(hashlib.sha256(Path(path).read_bytes()).hexdigest(), "plaintext")
            events.append("stop")
            kwargs["starting_callback"]()
            return (
                {
                    "ok": True,
                    "systems": [],
                    "restored_paths": [],
                    "preserved_absent_groups": [],
                },
                maintenance,
            )

        service.import_bundle_from_file.side_effect = import_from_file
        receipt_store = MagicMock()
        receipt_store.consume_digest.side_effect = lambda *_args, **kwargs: events.append(
            "check" if kwargs["check_only"] else "consume"
        )
        receipt_store.consume.side_effect = lambda *_args, **_kwargs: events.append("consume")
        runtime_service = MagicMock()
        runtime_service.managed_containers = {}
        route = next(route for route in admin_app.routes if route.path == "/api/admin/backup/import")

        with (
            patch("admin_service.routes.get_maintenance_service", return_value=service),
            patch("admin_service.routes.get_backup_receipt_store", return_value=receipt_store),
            patch("admin_service.route_support.observe_backup_operation"),
            patch(
                "admin_service.routes.reload_app_settings",
                return_value=SimpleNamespace(default_system_id=None),
            ),
            patch("admin_service.routes.get_runtime_service", return_value=runtime_service),
            patch("admin_service.routes.build_runtime_payload", new=AsyncMock(return_value={})),
            patch("admin_service.routes.serialize_systems", return_value=[]),
        ):
            response = asyncio.run(
                route.endpoint(
                    request,
                    stop_services=True,
                    restart_services=False,
                )
            )

        self.assertEqual(events, ["preflight", "check", "stop", "consume"])
        self.assertEqual(json.loads(response.body)["final_running_containers"], [])

    def test_admin_backup_inspection_streams_file_and_returns_only_sanitized_metadata(self) -> None:
        request, _receive_probe = make_streaming_request([b"archive-bytes"])
        request.scope["headers"].append(
            (b"x-backup-passphrase-base64", b"c3ludGhldGljIHBhc3NwaHJhc2U=")
        )
        service = MagicMock()
        service.inspect_bundle_file.return_value = {
            "ok": True,
            "schema_version": 2,
            "app_version": "0.22.3",
            "app_version_note": (
                "This backup was made by v0.22.3; settings and history will be "
                "brought up to date during restore."
            ),
            "exported_at": "2030-01-02T03:04:05+00:00",
            "encrypted": True,
            "packaging": "7z",
            "selected_groups": ["config_file", "history_db"],
            "present_groups": ["config_file", "history_db"],
            "absent_groups": [],
            "member_count": 3,
            "total_uncompressed_bytes": 4096,
            "aggregate_counts": {
                "systems": 2,
                "history": {"event_count": 42},
            },
        }

        def inspect_with_identity(path: Path, **kwargs: object) -> dict[str, object]:
            callback = kwargs.get("identity_callback")
            assert callable(callback)
            callback(hashlib.sha256(path.read_bytes()).hexdigest(), "encrypted")
            return service.inspect_bundle_file.return_value

        service.inspect_bundle_file.side_effect = inspect_with_identity
        receipt_store = MagicMock()
        receipt_store.issue_digest.return_value = {
            "receipt": "server-receipt",
            "expires_at": 123456,
        }
        route = next(
            route for route in admin_app.routes
            if route.path == "/api/admin/backup/inspect"
        )

        with (
            patch("admin_service.routes.get_backup_service", return_value=service),
            patch("admin_service.routes.get_backup_receipt_store", return_value=receipt_store),
            patch("admin_service.route_support.observe_backup_operation") as observe_operation,
        ):
            response = asyncio.run(route.endpoint(request))

        payload = json.loads(response.body)
        self.assertEqual(
            payload,
            {
                **service.inspect_bundle_file.return_value,
                "encryption_mode": "encrypted",
                "inspection_receipt": "server-receipt",
                "inspection_receipt_expires_at": 123456,
            },
        )
        # The admin page needs the older-version note to show it while the operator confirms.
        self.assertEqual(
            payload["app_version_note"],
            "This backup was made by v0.22.3; settings and history will be "
            "brought up to date during restore.",
        )
        inspected_path = service.inspect_bundle_file.call_args.args[0]
        self.assertFalse(inspected_path.exists())
        self.assertFalse(inspected_path.parent.exists())
        self.assertEqual(
            service.inspect_bundle_file.call_args.kwargs,
            {
                "passphrase": "synthetic passphrase",
                "identity_callback": ANY,
            },
        )
        receipt_store.issue_digest.assert_called_once_with(
            hashlib.sha256(b"archive-bytes").hexdigest(),
            observed_encryption_mode="encrypted",
        )
        receipt_store.issue.assert_not_called()
        observed_metric = observe_operation.call_args.kwargs
        self.assertEqual(observed_metric["operation"], "inspect")
        self.assertEqual(observed_metric["outcome"], "success")
        self.assertGreaterEqual(observed_metric["duration_seconds"], 0)

    def test_admin_backup_inspection_cancellation_drains_worker_before_workspace_cleanup(self) -> None:
        request, _receive_probe = make_streaming_request([b"archive-bytes"])
        worker_started = threading.Event()
        release_worker = threading.Event()
        worker_finished = threading.Event()
        observed_path: list[Path] = []
        service = MagicMock()

        def inspect_from_file(path: Path, **kwargs: object) -> dict[str, object]:
            observed_path.append(path)
            worker_started.set()
            release_worker.wait(5)
            self.assertTrue(path.exists())
            callback = kwargs.get("identity_callback")
            assert callable(callback)
            callback(hashlib.sha256(path.read_bytes()).hexdigest(), "plaintext")
            worker_finished.set()
            return {"ok": True, "encrypted": False}

        service.inspect_bundle_file.side_effect = inspect_from_file
        receipt_store = MagicMock()
        receipt_store.issue_digest.return_value = {"receipt": "receipt", "expires_at": 123}
        route = next(
            route for route in admin_app.routes if route.path == "/api/admin/backup/inspect"
        )

        async def exercise() -> None:
            with (
                patch("admin_service.routes.get_backup_service", return_value=service),
                patch("admin_service.routes.get_backup_receipt_store", return_value=receipt_store),
            ):
                task = asyncio.create_task(route.endpoint(request))
                self.assertTrue(await asyncio.to_thread(worker_started.wait, 5))
                for _ in range(2):
                    task.cancel()
                    turn = asyncio.Event()
                    asyncio.get_running_loop().call_soon(turn.set)
                    await turn.wait()
                    self.assertFalse(worker_finished.is_set())
                    self.assertTrue(observed_path[0].exists())
                release_worker.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        asyncio.run(exercise())
        self.assertTrue(worker_finished.is_set())
        self.assertFalse(observed_path[0].exists())
        self.assertFalse(observed_path[0].parent.exists())

    def test_admin_backup_import_rejection_records_only_bounded_outcome(self) -> None:
        request, _receive_probe = make_streaming_request([])
        route = next(route for route in admin_app.routes if route.path == "/api/admin/backup/import")

        with patch("admin_service.route_support.observe_backup_operation") as observe_operation:
            with self.assertRaises(HTTPException) as raised:
                asyncio.run(
                    route.endpoint(
                        request,
                        stop_services=True,
                        restart_services=True,
                    )
                )

        self.assertEqual(raised.exception.status_code, 400)
        observed_metric = observe_operation.call_args.kwargs
        self.assertEqual(
            set(observed_metric),
            {"service_name", "operation", "outcome", "duration_seconds"},
        )
        self.assertEqual(observed_metric["operation"], "import")
        self.assertEqual(observed_metric["outcome"], "rejected")

    def test_admin_backup_inspection_error_records_no_exception_content(self) -> None:
        request, _receive_probe = make_streaming_request([b"archive-bytes"])
        service = MagicMock()
        service.inspect_bundle_file.side_effect = RuntimeError(
            "secret-token /private/history.db system-alpha"
        )
        route = next(
            route for route in admin_app.routes
            if route.path == "/api/admin/backup/inspect"
        )

        with (
            patch("admin_service.routes.get_backup_service", return_value=service),
            patch("admin_service.route_support.observe_backup_operation") as observe_operation,
        ):
            with self.assertRaises(RuntimeError):
                asyncio.run(route.endpoint(request))

        observed_metric = observe_operation.call_args.kwargs
        self.assertEqual(
            set(observed_metric),
            {"service_name", "operation", "outcome", "duration_seconds"},
        )
        self.assertEqual(observed_metric["operation"], "inspect")
        self.assertEqual(observed_metric["outcome"], "error")
        serialized = json.dumps(observed_metric)
        for forbidden in ("secret-token", "/private/history.db", "system-alpha", "RuntimeError"):
            self.assertNotIn(forbidden, serialized)

    def test_admin_backup_import_without_stops_keeps_impacted_services_needing_restart(self) -> None:
        request, _receive_probe = make_streaming_request([b"archive-bytes"])
        request.scope["headers"].extend(
            [
                (b"x-backup-expected-encryption", b"plaintext"),
                (b"x-backup-inspection-receipt", b"server-receipt"),
            ]
        )
        maintenance = SimpleNamespace(
            stopped_containers=[],
            restarted_containers=[],
            restart_failures={},
        )
        maintenance_service = MagicMock()
        maintenance_service.import_bundle_from_file.return_value = (
            {
                "ok": True,
                "systems": [],
                "restored_paths": [],
                "preserved_absent_groups": [],
            },
            maintenance,
        )
        runtime_service = DockerRuntimeService(
            AdminSettings(docker_socket_path="/nonexistent.sock")
        )
        runtime_service.mark_restart_required(("ui",))
        route = next(
            route for route in admin_app.routes
            if route.path == "/api/admin/backup/import"
        )

        with (
            patch(
                "admin_service.routes.get_maintenance_service",
                return_value=maintenance_service,
            ),
            patch("admin_service.routes.get_backup_receipt_store", return_value=MagicMock()),
            patch(
                "admin_service.routes.reload_app_settings",
                return_value=SimpleNamespace(default_system_id=None),
            ),
            patch(
                "admin_service.routes.get_runtime_service",
                return_value=runtime_service,
            ),
            patch(
                "admin_service.routes.build_runtime_payload",
                new=AsyncMock(return_value={}),
            ),
            patch("admin_service.routes.serialize_systems", return_value=[]),
        ):
            asyncio.run(
                route.endpoint(
                    request,
                    stop_services=False,
                    restart_services=True,
                )
            )

        self.assertEqual(runtime_service.pending_restart_keys, {"ui", "history"})

    def test_admin_backup_import_cancellation_drains_worker_before_workspace_cleanup(self) -> None:
        request, _receive_probe = make_streaming_request([b"archive-bytes"])
        request.scope["headers"].extend(
            [
                (b"x-backup-expected-encryption", b"plaintext"),
                (b"x-backup-inspection-receipt", b"server-receipt"),
            ]
        )
        worker_started = threading.Event()
        release_worker = threading.Event()
        worker_finished = threading.Event()
        observed_path: list[Path] = []
        service = MagicMock()

        def import_from_file(path: Path, **_kwargs: object) -> object:
            observed_path.append(path)
            worker_started.set()
            release_worker.wait(5)
            self.assertTrue(path.exists())
            worker_finished.set()
            return (
                {"ok": True, "systems": [], "restored_paths": []},
                SimpleNamespace(
                    stopped_containers=[],
                    restarted_containers=[],
                    restart_failures={},
                ),
            )

        service.import_bundle_from_file.side_effect = import_from_file
        route = next(
            route for route in admin_app.routes if route.path == "/api/admin/backup/import"
        )

        async def exercise() -> None:
            with (
                patch("admin_service.routes.get_maintenance_service", return_value=service),
                patch("admin_service.routes.get_backup_receipt_store", return_value=MagicMock()),
            ):
                task = asyncio.create_task(
                    route.endpoint(
                        request,
                        stop_services=True,
                        restart_services=True,
                    )
                )
                self.assertTrue(await asyncio.to_thread(worker_started.wait, 5))
                for _ in range(2):
                    task.cancel()
                    turn = asyncio.Event()
                    asyncio.get_running_loop().call_soon(turn.set)
                    await turn.wait()
                    self.assertFalse(worker_finished.is_set())
                    self.assertTrue(observed_path[0].exists())
                release_worker.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        asyncio.run(exercise())
        self.assertTrue(worker_finished.is_set())
        self.assertFalse(observed_path[0].exists())
        self.assertFalse(observed_path[0].parent.exists())

    def test_admin_backup_export_cleans_workspace_when_response_setup_fails(self) -> None:
        workspace = Path(tempfile.mkdtemp(prefix="admin-export-setup-failure-"))
        archive_path = workspace / "backup.zip"
        archive_path.write_bytes(b"PK-file-backed")
        artifact = FileBackupArtifact(
            filename="backup.zip",
            path=archive_path,
            media_type="application/zip",
            manifest={"packaging": "zip", "schema_version": 1},
            cleanup_root=workspace,
        )
        maintenance = SimpleNamespace(
            stopped_containers=[],
            restarted_containers=[],
            restart_failures={},
        )
        service = MagicMock()
        service.export_bundle.return_value = (artifact, maintenance)
        route = next(route for route in admin_app.routes if route.path == "/api/admin/backup/export")

        with (
            patch("admin_service.routes.get_maintenance_service", return_value=service),
            patch(
                "admin_service.routes.TemporaryFileResponse",
                side_effect=RuntimeError("response setup failed"),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "response setup failed"):
                asyncio.run(
                    route.endpoint(
                        SystemBackupExportRequest(
                            packaging="zip",
                            encrypt=True,
                            passphrase="test-passphrase",
                        ),
                        stop_services=False,
                        restart_services=True,
                    )
                )

        self.assertFalse(workspace.exists())

    def test_admin_backup_export_cleans_workspace_when_request_is_cancelled(self) -> None:
        workspace = Path(tempfile.mkdtemp(prefix="admin-export-cancelled-"))
        archive_path = workspace / "backup.zip"
        archive_path.write_bytes(b"PK-file-backed")
        artifact = FileBackupArtifact(
            filename="backup.zip",
            path=archive_path,
            media_type="application/zip",
            manifest={"packaging": "zip", "schema_version": 1},
            cleanup_root=workspace,
        )
        maintenance = SimpleNamespace(
            stopped_containers=[],
            restarted_containers=[],
            restart_failures={},
        )
        worker_started = threading.Event()
        release_worker = threading.Event()
        service = MagicMock()

        def export_bundle(*_: object, **__: object) -> tuple[FileBackupArtifact, object]:
            worker_started.set()
            release_worker.wait(timeout=1.0)
            return artifact, maintenance

        service.export_bundle.side_effect = export_bundle
        route = next(route for route in admin_app.routes if route.path == "/api/admin/backup/export")

        async def cancel_export() -> None:
            with patch("admin_service.routes.get_maintenance_service", return_value=service):
                export_task = asyncio.create_task(
                    route.endpoint(
                        SystemBackupExportRequest(
                            packaging="zip",
                            encrypt=True,
                            passphrase="test-passphrase",
                        ),
                        stop_services=False,
                        restart_services=True,
                    )
                )
                started = await asyncio.to_thread(worker_started.wait, HANG_TIMEOUT_SECONDS)
                self.assertTrue(started)
                export_task.cancel()
                release_worker.set()
                with self.assertRaises(asyncio.CancelledError):
                    await export_task

        asyncio.run(cancel_export())
        self.assertFalse(workspace.exists())

    def test_admin_backup_export_cleanup_survives_repeated_cancellation(self) -> None:
        workspace = Path(tempfile.mkdtemp(prefix="admin-export-cancelled-twice-"))
        archive_path = workspace / "backup.zip"
        archive_path.write_bytes(b"PK-file-backed")
        artifact = FileBackupArtifact(
            filename="backup.zip",
            path=archive_path,
            media_type="application/zip",
            manifest={"packaging": "zip", "schema_version": 1},
            cleanup_root=workspace,
        )
        maintenance = SimpleNamespace(
            stopped_containers=[],
            restarted_containers=[],
            restart_failures={},
        )
        worker_started = threading.Event()
        release_worker = threading.Event()
        service = MagicMock()

        def export_bundle(*_: object, **__: object) -> tuple[FileBackupArtifact, object]:
            worker_started.set()
            release_worker.wait(timeout=1.0)
            return artifact, maintenance

        service.export_bundle.side_effect = export_bundle
        route = next(route for route in admin_app.routes if route.path == "/api/admin/backup/export")

        async def cancel_export_twice() -> None:
            with patch("admin_service.routes.get_maintenance_service", return_value=service):
                export_task = asyncio.create_task(
                    route.endpoint(
                        SystemBackupExportRequest(
                            packaging="zip",
                            encrypt=True,
                            passphrase="test-passphrase",
                        ),
                        stop_services=False,
                        restart_services=True,
                    )
                )
                started = await asyncio.to_thread(worker_started.wait, HANG_TIMEOUT_SECONDS)
                self.assertTrue(started)
                export_task.cancel()
                await asyncio.sleep(0)
                export_task.cancel()
                release_worker.set()
                with self.assertRaises(asyncio.CancelledError):
                    await export_task

        asyncio.run(cancel_export_twice())
        self.assertFalse(workspace.exists())

    def test_unhandled_exception_handlers_redact_exception_details(self) -> None:
        for app, port, expected_detail in (
            (main_app, 8080, "Something went wrong on the server. The application log has details."),
            (admin_app, 8082, "Unhandled admin service error; see admin logs."),
        ):
            handler = app.exception_handlers[Exception]
            response = asyncio.run(
                handler(
                    make_request(port=port),
                    RuntimeError("Traceback: password=topsecret failure"),
                )
            )
            payload = json.loads(response.body.decode("utf-8"))

            self.assertEqual(response.status_code, 500)
            self.assertEqual(payload["detail"], expected_detail)
            joined = json.dumps(payload)
            self.assertNotIn("Traceback", joined)
            self.assertNotIn("topsecret", joined)

    def test_snapshot_export_busy_uses_the_retryable_busy_handler(self) -> None:
        self.assertIs(
            main_app.exception_handlers.get(SnapshotExportBusyError),
            mapped_exception_handler,
        )
        self.assertEqual(EXCEPTION_RESPONSES[SnapshotExportBusyError].retry_after_seconds, 5)

    def test_main_app_exposes_storage_view_runtime_route(self) -> None:
        paths = {route.path for route in main_app.routes}

        self.assertIn("/sas-fabric", paths)
        self.assertIn("/api/storage-views", paths)
        self.assertIn("/api/sas-fabric", paths)
        self.assertIn("/api/sas-fabric/aliases", paths)
        self.assertIn("/api/storage-views/{view_id}/slots/{slot_index}/history", paths)
        self.assertIn("/api/system-locator", paths)
        self.assertIn("/livez", paths)
        self.assertIn("/healthz", paths)

    def test_admin_and_history_services_expose_livez(self) -> None:
        admin_paths = {route.path for route in admin_app.routes}
        history_paths = {route.path for route in self.history_app.routes}

        self.assertIn("/livez", admin_paths)
        self.assertIn("/livez", history_paths)

    def test_main_ui_template_omits_storage_view_runtime_panel(self) -> None:
        template_path = Path(__file__).resolve().parents[1] / "app" / "templates" / "index.html"
        template_text = template_path.read_text(encoding="utf-8")

        self.assertNotIn('id="storage-views-panel"', template_text)
        self.assertNotIn("Selected Storage View", template_text)

    def test_main_ui_template_includes_version_meta(self) -> None:
        template_path = Path(__file__).resolve().parents[1] / "app" / "templates" / "index.html"
        template_text = template_path.read_text(encoding="utf-8")

        self.assertIn('id="app-version-value"', template_text)
        self.assertIn('id="app-version-note"', template_text)

    def test_main_ui_template_exposes_sas_fabric_panel(self) -> None:
        template_path = Path(__file__).resolve().parents[1] / "app" / "templates" / "index.html"
        template_text = template_path.read_text(encoding="utf-8")

        self.assertIn('id="sas-fabric-toggle-button"', template_text)
        self.assertIn('id="sas-fabric-view-link"', template_text)
        self.assertIn('id="sas-fabric-panel"', template_text)
        self.assertIn("Fabric Inspector", template_text)

    def test_main_templates_allow_dedicated_sas_fabric_script(self) -> None:
        template_dir = Path(__file__).resolve().parents[1] / "app" / "templates"
        base_text = (template_dir / "base.html").read_text(encoding="utf-8")
        fabric_text = (template_dir / "sas_fabric.html").read_text(encoding="utf-8")

        self.assertIn("{% block scripts %}", base_text)
        self.assertIn("window.SAS_FABRIC_BOOTSTRAP", fabric_text)
        self.assertIn("sas_fabric_view.js", fabric_text)
        self.assertIn('data-fabric-mode="lanes"', fabric_text)
        self.assertIn('data-fabric-mode="impact"', fabric_text)
        self.assertIn('data-fabric-mode="trace"', fabric_text)
        self.assertIn('data-fabric-mode="disk"', fabric_text)
        self.assertIn('id="fabric-focus-strip"', fabric_text)
        self.assertIn('id="fabric-page-eyebrow"', fabric_text)
        self.assertIn('id="fabric-back-button"', fabric_text)
        self.assertNotIn('id="fabric-back-link"', fabric_text)

    def test_main_ui_template_exposes_refresh_timing_bootstrap(self) -> None:
        template_path = Path(__file__).resolve().parents[1] / "app" / "templates" / "index.html"
        template_text = template_path.read_text(encoding="utf-8")

        self.assertIn('id="refresh-timing-strip"', template_text)
        self.assertIn('id="cache-timing-chips"', template_text)
        self.assertIn("snapshotCacheTtlSeconds", template_text)
        self.assertIn("sourceBundleCacheTtlSeconds", template_text)
        self.assertIn("smartCacheTtlSeconds", template_text)
        self.assertIn("sgSesDeviceCacheTtlSeconds", template_text)

    def test_every_page_loads_scripts_and_styles_of_its_own_version(self) -> None:
        # Otherwise a browser can combine a page with script files from before an update (#2192).
        root = Path(__file__).resolve().parents[1]
        for folder in ("app/templates", "admin_service/templates"):
            assets = [
                (template.name, address)
                for template in sorted((root / folder).glob("*.html"))
                for address in re.findall(r"""(?:<script src|rel="stylesheet" href)="([^"]+)\"""", template.read_text(encoding="utf-8"))
            ]
            self.assertGreaterEqual(len(assets), 6, folder)
            for name, address in assets:
                with self.subTest(folder=folder, template=name, address=address):
                    self.assertRegex(address, r"^\{\{ url_for\('static', path='[\w.]+'\) \}\}\?v=\{\{ app_version \}\}$")

    def test_admin_ui_template_includes_version_stat(self) -> None:
        template_path = Path(__file__).resolve().parents[1] / "admin_service" / "templates" / "index.html"
        template_text = template_path.read_text(encoding="utf-8")

        self.assertIn('id="admin-app-version"', template_text)
        self.assertIn('id="admin-release-note"', template_text)
        self.assertIn('<option value="none">Password only (no key)</option>', template_text)
        self.assertIn('id="setup-esxi-host-prep-panel"', template_text)
        self.assertIn('id="setup-esxi-host-prep-package-select"', template_text)
        self.assertIn('id="setup-platform-requirements"', template_text)

    def test_main_ui_script_filters_admin_only_storage_views_from_selector(self) -> None:
        script_path = Path(__file__).resolve().parents[1] / "app" / "static" / "app.js"
        script_text = script_path.read_text(encoding="utf-8")

        self.assertIn('view.render?.show_in_main_ui !== false', script_text)
        self.assertIn('get("storage_view_id")', script_text)
        self.assertIn('rawValue.startsWith("view:")', script_text)

    def test_main_ui_script_keeps_navigation_stale_first_with_background_led_verify(self) -> None:
        script_path = Path(__file__).resolve().parents[1] / "app" / "static" / "app.js"
        script_text = script_path.read_text(encoding="utf-8")

        self.assertIn('await refreshSnapshot(false, "system-switch");', script_text)
        self.assertIn('await refreshSnapshot(false, "enclosure-switch");', script_text)
        self.assertIn('queueIdentifyVerify("startup");', script_text)
        self.assertIn('queueIdentifyVerify("system-switch");', script_text)
        self.assertIn('queueIdentifyVerify("enclosure-switch");', script_text)
        self.assertIn('void refreshSnapshot(true, `${reason}-led-verify`);', script_text)
        self.assertIn("snapshotMatchesSelectedSystem()", script_text)

    def test_main_ui_script_uses_bootstrap_refresh_timing(self) -> None:
        script_path = Path(__file__).resolve().parents[1] / "app" / "static" / "app.js"
        script_text = script_path.read_text(encoding="utf-8")

        self.assertIn("const refreshTiming = bootstrap.refreshTiming || {};", script_text)
        self.assertIn("const SMART_SUMMARY_CACHE_TTL_MS = SMART_CACHE_TTL_SECONDS * 1000;", script_text)
        self.assertIn("renderCacheTimingChips", script_text)
        self.assertIn("data-cache-timing-key", script_text)
        self.assertNotIn("const SMART_SUMMARY_CACHE_TTL_MS = 5 * 60 * 1000;", script_text)

    def test_main_ui_script_wires_sas_fabric_render_surface(self) -> None:
        script_path = Path(__file__).resolve().parents[1] / "app" / "static" / "app.js"
        script_text = script_path.read_text(encoding="utf-8")

        self.assertIn("/api/sas-fabric", script_text)
        self.assertIn("updateSasFabricViewLink", script_text)
        self.assertIn("renderSasFabric", script_text)
        self.assertIn("sasFabricSelectedSlotSet", script_text)
        self.assertIn("fabric-highlight", script_text)
        self.assertIn("data-sas-fabric-expand-slots", script_text)

    def test_dedicated_sas_fabric_script_wires_map_modes(self) -> None:
        script_path = Path(__file__).resolve().parents[1] / "app" / "static" / "sas_fabric_view.js"
        script_text = script_path.read_text(encoding="utf-8")
        script_text += script_path.with_name("sas_fabric_view_copy.js").read_text(encoding="utf-8")

        self.assertIn("/api/inventory", script_text)
        self.assertIn("/api/sas-fabric", script_text)
        self.assertIn("renderLanesMode", script_text)
        self.assertIn("renderImpactMode", script_text)
        self.assertIn("renderTraceMode", script_text)
        self.assertIn("renderDiskPathMode", script_text)
        self.assertIn("sortFabricNodesForLane", script_text)
        self.assertIn("compareFabricTraceFlow", script_text)
        self.assertIn("fabricViewCopy", script_text)
        self.assertIn("linux_ses", script_text)
        self.assertIn("storage_quantastor", script_text)
        self.assertIn("storage_esxi", script_text)
        self.assertIn("Storage Lanes", script_text)
        self.assertIn("SES Link", script_text)
        self.assertIn("Quantastor HA-node", script_text)
        self.assertIn("Storage Fabric evidence", script_text)
        self.assertIn("numeric: true", script_text)
        self.assertIn("slotLayoutRows", script_text)
        self.assertIn("bestDiagnosticNode", script_text)
        self.assertIn("defaultSelectionRef", script_text)
        self.assertIn("data-fabric-mode-target", script_text)
        self.assertIn("Enclosure not read", script_text)
        self.assertNotIn("Backplane Zone", script_text)
        self.assertIn("disk-path-board", script_text)
        self.assertIn("disk-path-bay-layout", script_text)
        self.assertIn("tooltipText", script_text)
        self.assertIn("expanderPhyForDevice", script_text)
        self.assertIn("IOC exceptions", script_text)
        self.assertIn("renderTraceBreadcrumbs", script_text)
        self.assertIn("relatedTracesForNode", script_text)
        self.assertIn("traceIsInSelectionTrail", script_text)
        self.assertIn("data-fabric-breadcrumb", script_text)
        self.assertNotIn("data-fabric-trace-disabled", script_text)
        self.assertIn("(visited)", script_text)
        self.assertIn("data-fabric-trace-home", script_text)
        self.assertIn('<span class="fabric-trace-index">1</span>', script_text)
        self.assertIn("renderDiagnosticTableControls", script_text)
        self.assertIn("data-fabric-diagnostic-page", script_text)
        self.assertIn("data-fabric-diagnostic-filter-key", script_text)
        self.assertIn("data-fabric-diagnostic-severity-key", script_text)
        self.assertIn("data-fabric-diagnostic-confidence-key", script_text)
        self.assertIn("Diagnostic event impact summary", script_text)
        self.assertIn("T10 standard", script_text)
        self.assertIn("data-fabric-alias-form", script_text)
        self.assertIn("data-fabric-alias-edit", script_text)
        self.assertIn("/api/sas-fabric/aliases", script_text)
        self.assertIn("Time / Order", script_text)
        self.assertIn("Filters search only these.", script_text)
        self.assertIn("Previous event page", script_text)
        self.assertIn("PCI address", script_text)
        self.assertIn("PCIe slot", script_text)
        self.assertIn("HBA slot", script_text)
        self.assertIn('"decoded_records", "event_table"', script_text)
        self.assertNotIn("const decodedRows = list(diagnostics?.decoded_records)", script_text)
        self.assertIn('`${values.length} record${values.length === 1 ? "" : "s"}`', script_text)
        self.assertIn("Fabric Inspector", script_text)

    def test_dedicated_sas_fabric_disk_path_link_card_stays_local(self) -> None:
        script_path = Path(__file__).resolve().parents[1] / "app" / "static" / "sas_fabric_view.js"
        script_text = script_path.read_text(encoding="utf-8")
        start = script_text.index("function renderDiskPathBranch")
        end = script_text.index("function renderDiskPathMode")
        disk_path_branch = script_text[start:end]

        self.assertIn("kind: labels.path", disk_path_branch)
        self.assertIn("const pathNodeId =", disk_path_branch)
        self.assertIn("const pathTraceId =", disk_path_branch)
        self.assertIn("nodeId: pathNodeId", disk_path_branch)
        self.assertIn('traceId: pathNodeId ? "" : pathTraceId', disk_path_branch)
        self.assertNotIn('modeTarget: "impact"', disk_path_branch)

    def test_dedicated_sas_fabric_disk_path_keeps_active_bay_during_node_clicks(self) -> None:
        script_path = Path(__file__).resolve().parents[1] / "app" / "static" / "sas_fabric_view.js"
        script_text = script_path.read_text(encoding="utf-8")
        start = script_text.index("function selectedDiskTrace")
        end = script_text.index("function backplaneZoneForSlot")
        selected_disk_trace = script_text[start:end]

        self.assertIn("selectedDiskTraceId", script_text)
        self.assertIn("function rememberDiskTrace", script_text)
        self.assertIn("function rememberedDiskTrace", script_text)
        self.assertIn("rememberDiskTrace(trace.id, fabric)", selected_disk_trace)
        self.assertIn("const rememberedTrace = rememberedDiskTrace(fabric)", selected_disk_trace)
        self.assertLess(
            selected_disk_trace.index("const rememberedTrace = rememberedDiskTrace(fabric)"),
            selected_disk_trace.index("const candidateSlots"),
        )

    def test_admin_script_disables_linux_bootstrap_flow_for_esxi(self) -> None:
        script_path = Path(__file__).resolve().parents[1] / "admin_service" / "static" / "admin.js"
        script_text = script_path.read_text(encoding="utf-8")

        self.assertIn("platformSupportsBootstrap", script_text)
        self.assertIn("setupPlatformUsesSshOnlyHost", script_text)
        self.assertIn("renderSetupPlatformRequirements", script_text)
        self.assertIn("setupPlatformRequirements", script_text)
        self.assertIn("You will need", script_text)
        self.assertIn("truenas_host: primaryHost", script_text)
        self.assertIn('value === "generate" || value === "manual" || value === "none"', script_text)
        self.assertIn('setupSshSudoPasswordField.classList.toggle("hidden", !savedSudoSupported)', script_text)
        self.assertIn("VMware ESXi does not use the one-time Linux service-account bootstrap.", script_text)
        self.assertIn("VMware ESXi does not use the Linux sudoers/bootstrap path.", script_text)
        self.assertIn("Password only (no key) does not provide a service key for bootstrap.", script_text)
        self.assertIn("midclt user.update", script_text)
        self.assertIn("platformSupportsEsxiHostPrep", script_text)
        self.assertIn("/api/admin/esxi-host-prep/upload", script_text)
        self.assertIn("/api/admin/esxi-host-prep/install", script_text)
        self.assertIn("runtime-behavior-save-button", script_path.with_name("admin_elements.js").read_text(encoding="utf-8"))
        self.assertIn("/api/admin/runtime-behavior", script_text)
        self.assertIn("is-env-owned", script_text)

    def test_main_app_livez_is_lightweight(self) -> None:
        response = self._call_main_route("/livez")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.body)["status"], "ok")
        self.assertEqual(json.loads(response.body)["version"], __version__)

    def test_admin_and_history_livez_report_shared_version(self) -> None:
        admin_route = next(route for route in admin_app.routes if route.path == "/livez")
        history_route = next(route for route in self.history_app.routes if route.path == "/livez")

        admin_response = asyncio.run(admin_route.endpoint())
        history_response = asyncio.run(history_route.endpoint())

        self.assertEqual(json.loads(admin_response.body)["version"], __version__)
        self.assertEqual(json.loads(history_response.body)["version"], __version__)

    def test_history_service_uses_shared_app_version(self) -> None:
        self.assertEqual(self.history_app.version, __version__)

    def test_main_app_healthz_serializes_sources_without_dumping_cached_snapshot(self) -> None:
        cases = (
            ("healthy", {"api": {"enabled": True, "ok": True, "message": "reachable"},
                         "ssh": {"enabled": False, "ok": False, "message": None}}, "ok"),
            ("degraded", {"api": {"enabled": True, "ok": False, "message": "unavailable"}}, "degraded"),
            ("missing-api", {"ssh": {"enabled": True, "ok": True, "message": None}}, "degraded"),
            ("empty-sources", {}, "degraded"),
        )
        for name, sources, dependency_status in cases:
            with self.subTest(name=name):
                snapshot = InventorySnapshot(
                    slots=[],
                    refresh_interval_seconds=30,
                    last_updated=datetime(2026, 4, 25, 12, 0, tzinfo=timezone.utc),
                    sources={key: SourceStatus(**value) for key, value in sources.items()},
                    warnings=["cached warning", "synthetic warning: café"],
                )
                # Keep an exact oracle for the previous parent-serialization contract.
                problems = (
                    []
                    if dependency_status == "ok"
                    else [f"TrueNAS API degraded: {sources.get('api', {}).get('message') or 'no details recorded'}"]
                )
                expected = {
                    "status": "ok" if not problems else "degraded",
                    "summary": problems[0] if problems else "All sources OK",
                    "problems": problems,
                    "dependency_status": dependency_status,
                    "last_updated": "2026-04-25T12:00:00+00:00",
                    "sources": snapshot.model_dump(mode="json")["sources"],
                    "warnings": ["cached warning", "synthetic warning: café"],
                    "cache_state": "cached",
                    "scope": "default_system",
                    "systems": [],
                }
                self.assertEqual(expected["sources"], sources)
                fake_service = MagicMock()
                fake_service.peek_cached_snapshot.return_value = snapshot
                fake_registry = MagicMock()
                fake_registry.get_service.return_value = fake_service
                fake_registry.settings.systems = []

                with (
                    patch("app.routes.get_inventory_registry", return_value=fake_registry),
                    patch.object(
                        InventorySnapshot, "model_dump",
                        side_effect=AssertionError("healthz must not serialize the parent snapshot"),
                    ) as parent_dump,
                ):
                    response = self._call_main_route("/healthz")

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.body, JSONResponse(expected).body)
                parent_dump.assert_not_called()
                fake_registry.get_service.assert_called_once_with(None)
                fake_service.peek_cached_snapshot.assert_called_once_with()
                fake_service.get_snapshot.assert_not_called()

    def test_main_app_healthz_reports_unknown_when_cache_is_empty(self) -> None:
        fake_service = MagicMock()
        fake_service.peek_cached_snapshot.return_value = None
        fake_registry = MagicMock()
        fake_registry.get_service.return_value = fake_service
        fake_registry.settings.systems = []

        with patch("app.routes.get_inventory_registry", return_value=fake_registry):
            response = self._call_main_route("/healthz")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.body,
            JSONResponse({
                "status": "ok",
                "summary": "Waiting for the first inventory",
                "problems": [],
                "dependency_status": "unknown",
                "last_updated": None,
                "sources": {},
                "warnings": [],
                "cache_state": "empty",
                "scope": "default_system",
                "systems": [],
            }).body,
        )
        fake_registry.get_service.assert_called_once_with(None)
        fake_service.peek_cached_snapshot.assert_called_once_with()
        fake_service.get_snapshot.assert_not_called()

    def test_snapshot_export_estimate_uses_stale_smart_cache(self) -> None:
        route = next(route for route in main_app.routes if route.path == "/api/export/enclosure-snapshot/estimate")
        snapshot = MagicMock()
        snapshot.slots = [SimpleNamespace(slot=i, present=True) for i in (0, 1)]
        snapshot.last_updated = datetime.now(timezone.utc)
        fake_summary = MagicMock()
        fake_summary.model_dump.return_value = {"available": True}
        fake_service = MagicMock()
        fake_service.system.id = "archive-core"
        fake_service.system.truenas.platform = "core"
        fake_service.cached_export_inventory = AsyncMock(return_value=(snapshot, None))
        fake_service.cached_export_smart = AsyncMock(return_value={"0": {"available": True}})
        fake_service.get_current_or_cached_snapshot = AsyncMock(return_value=(snapshot, None))
        fake_service.get_slot_smart_summaries = AsyncMock(
            return_value=[SimpleNamespace(slot=0, summary=fake_summary)]
        )
        fake_registry = MagicMock()
        fake_registry.get_service.return_value = fake_service
        fake_exporter = MagicMock()
        fake_exporter.estimate_enclosure_snapshot_export = AsyncMock(return_value={"ok": True})

        with (
            patch("app.routes.get_inventory_registry", return_value=fake_registry),
            patch("app.routes.get_snapshot_export_service", return_value=fake_exporter),
        ):
            response = asyncio.run(
                route.endpoint(
                    make_request(port=8080),
                    SnapshotExportRequest(selected_slot=0),
                    system_id=None,
                    enclosure_id="front",
                )
            )

        self.assertEqual(response.status_code, 200)
        fake_service.get_slot_smart_summaries.assert_not_awaited()
        fake_service.cached_export_inventory.assert_awaited_once_with("front", view_inputs=False)
        self.assertEqual(json.loads(response.body)["unread_smart_bays"], 1)

    def test_snapshot_export_download_reuses_estimate_source_inputs_when_packaging_changes(self) -> None:
        estimate_route = next(route for route in main_app.routes if route.path == "/api/export/enclosure-snapshot/estimate")
        export_route = next(route for route in main_app.routes if route.path == "/api/export/enclosure-snapshot")
        snapshot = MagicMock()
        snapshot.slots = [SimpleNamespace(slot=i, present=True) for i in (0, 1)]
        snapshot.last_updated = datetime.now(timezone.utc)
        fake_summary = MagicMock()
        fake_summary.model_dump.return_value = {"available": True}
        fake_service = MagicMock()
        fake_service.system.id = "archive-core"
        fake_service.system.truenas.platform = "core"
        source_config = {
            "id": "archive-core",
            "truenas": {"host": "https://api206.route.invalid"},
            "ssh": {"host": "ssh206.route.invalid", "extra_hosts": [], "ha_nodes": []},
            "bmc": {"host": "bmc206.route.invalid"},
        }
        fake_service.system.model_dump.return_value = source_config
        fake_service.cached_export_inventory = AsyncMock(return_value=(snapshot, None))
        fake_service.cached_export_smart = AsyncMock(return_value={"0": {"available": True}})
        fake_service.get_current_or_cached_snapshot = AsyncMock(return_value=(snapshot, None))
        fake_service.get_slot_smart_summaries = AsyncMock(
            return_value=[SimpleNamespace(slot=0, summary=fake_summary)]
        )
        fake_registry = MagicMock()
        fake_registry.get_service.return_value = fake_service
        fake_exporter = MagicMock()
        fake_exporter.estimate_enclosure_snapshot_export = AsyncMock(return_value={"ok": True})
        fake_exporter.build_enclosure_snapshot_export = AsyncMock(
            return_value=PackagedSnapshotExport(
                filename="snapshot.zip",
                content=b"zip",
                media_type="application/zip",
                size_bytes=3,
                html_size_bytes=12,
                packaging="zip",
                redaction="full",
                size_limit_bytes=24 * 1024 * 1024,
            )
        )

        with (
            patch("app.routes.get_inventory_registry", return_value=fake_registry),
            patch("app.routes.get_snapshot_export_service", return_value=fake_exporter),
        ):
            estimate_response = asyncio.run(
                estimate_route.endpoint(
                    make_request(port=8080),
                    SnapshotExportRequest(
                        selected_slot=0,
                        selected_storage_view_id="boot-doms",
                        history_window_hours=168,
                        history_panel_open=True,
                        io_chart_mode="total",
                        packaging="auto",
                    ),
                    system_id=None,
                    enclosure_id="front",
                )
            )
            export_response = asyncio.run(
                export_route.endpoint(
                    make_request(port=8080),
                    SnapshotExportRequest(
                        selected_slot=0,
                        selected_storage_view_id="boot-doms",
                        history_window_hours=168,
                        history_panel_open=True,
                        io_chart_mode="total",
                        packaging="zip",
                    ),
                    system_id=None,
                    enclosure_id="front",
                )
            )

        self.assertEqual(estimate_response.status_code, 200)
        self.assertEqual(export_response.status_code, 200)
        self.assertEqual(export_response.headers["X-Export-Packaging"], "zip")
        self.assertEqual(
            fake_exporter.estimate_enclosure_snapshot_export.await_args.kwargs.get("configured_hostnames"),
            ["api206.route.invalid", "ssh206.route.invalid", "bmc206.route.invalid"],
        )
        self.assertEqual(
            fake_exporter.build_enclosure_snapshot_export.await_args.kwargs.get("configured_hostnames"),
            ["api206.route.invalid", "ssh206.route.invalid", "bmc206.route.invalid"],
        )
        self.assertEqual(
            fake_exporter.estimate_enclosure_snapshot_export.await_args.kwargs.get("selected_storage_view_id"),
            "boot-doms",
        )
        self.assertEqual(
            fake_exporter.build_enclosure_snapshot_export.await_args.kwargs.get("selected_storage_view_id"),
            "boot-doms",
        )
        self.assertNotIn("source_config", fake_exporter.estimate_enclosure_snapshot_export.await_args.kwargs)
        self.assertNotIn("source_config", fake_exporter.build_enclosure_snapshot_export.await_args.kwargs)
        self.assertEqual(fake_service.system.model_dump.call_count, 2)
        fake_service.system.model_dump.assert_called_with(mode="json")
        fake_service.get_current_or_cached_snapshot.assert_awaited_once_with(selected_enclosure_id="front")
        fake_service.get_slot_smart_summaries.assert_awaited_once_with(
            [0, 1],
            selected_enclosure_id="front",
            allow_stale_cache=True,
        )

    def test_resolve_admin_launch_url_returns_public_url_when_sidecar_is_healthy(self) -> None:
        request = make_request(port=8080)
        settings = Settings(
            admin=AdminSurfaceConfig(
                service_url="http://enclosure-admin:8002",
                public_url="http://127.0.0.1:8082",
                port=8082,
                timeout_seconds=0.5,
            )
        )
        response = MagicMock()
        response.__enter__.return_value.status = 200

        with (
            request_context("e" * 32),
            patch("app.route_support.urllib.request.urlopen", return_value=response) as urlopen,
        ):
            launch_url = resolve_admin_launch_url(request, settings)

        self.assertEqual(launch_url, AdminLaunchState(url="http://127.0.0.1:8082", stopped=False))
        outbound_request = urlopen.call_args.args[0]
        self.assertEqual(outbound_request.get_header("X-request-id"), "e" * 32)

    def test_resolve_admin_launch_url_reports_stopped_when_sidecar_is_down(self) -> None:
        request = make_request(port=8080)
        settings = Settings(
            admin=AdminSurfaceConfig(
                service_url="http://enclosure-admin:8002",
                public_url="http://127.0.0.1:8082",
                port=8082,
                timeout_seconds=0.5,
            )
        )

        with patch(
            "app.route_support.urllib.request.urlopen",
            side_effect=urllib.error.URLError("connection refused"),
        ):
            launch_url = resolve_admin_launch_url(request, settings)

        self.assertEqual(launch_url, AdminLaunchState(url=None, stopped=True))

    def test_resolve_admin_launch_url_reports_stopped_when_sidecar_times_out(self) -> None:
        request = make_request(port=8080)
        settings = Settings(
            admin=AdminSurfaceConfig(
                service_url="http://enclosure-admin:8002",
                public_url="http://127.0.0.1:8082",
                port=8082,
                timeout_seconds=0.5,
            )
        )

        with patch(
            "app.route_support.urllib.request.urlopen",
            side_effect=TimeoutError("timed out"),
        ):
            launch_url = resolve_admin_launch_url(request, settings)

        self.assertEqual(launch_url, AdminLaunchState(url=None, stopped=True))

    def test_admin_runtime_version_probe_propagates_current_server_request_id(self) -> None:
        service = DockerRuntimeService(AdminSettings(docker_socket_path="/nonexistent.sock"))
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({"version": "0.22.3"}).encode()

        with (
            request_context("f" * 32),
            patch("admin_service.services.runtime_control.urllib.request.urlopen", return_value=response) as urlopen,
        ):
            version = service._probe_running_version("http://enclosure-ui:8000/livez")

        outbound_request = urlopen.call_args.args[0]
        self.assertEqual(version, "0.22.3")
        self.assertEqual(outbound_request.get_header("X-request-id"), "f" * 32)


class AdminHeaderDecodeTests(unittest.TestCase):
    def test_decode_optional_secret_header_preserves_trailing_spaces(self) -> None:
        encoded = "cGFkZGVkIHNlY3JldCAgIA=="

        decoded = decode_optional_secret_header(encoded)

        self.assertEqual(decoded, "padded secret   ")

    def test_decode_optional_secret_header_rejects_invalid_base64(self) -> None:
        with self.assertRaisesRegex(ValueError, "valid base64"):
            decode_optional_secret_header("not base64!!!")


class AdminHistoryStoreTests(unittest.TestCase):
    def test_admin_history_store_is_noninitializing_for_maintenance(self) -> None:
        root = Path(__file__).resolve().parents[1]
        source = (root / "admin_service" / "route_support.py").read_text(encoding="utf-8")
        start = source.index("def get_history_store()")
        end = source.index("\ndef decode_optional_secret_header", start)
        self.assertIn("initialize=False", source[start:end])


class AdminStatePayloadTests(unittest.TestCase):
    def test_debug_export_bootstrap_defaults_do_not_stop_services(self) -> None:
        defaults = self._build_minimal_state(Settings())["backup_defaults"]
        self.assertIs(defaults["debug_stop_services"], False)
        self.assertIs(defaults["debug_restart_services"], True)
        self.assertIs(defaults["stop_services"], False)
        self.assertIs(defaults["restart_services"], True)
        self.assertIs(defaults["import_stop_services"], True)
        self.assertIs(defaults["import_restart_services"], True)

    def test_debug_export_template_defaults_do_not_stop_services(self) -> None:
        from html.parser import HTMLParser

        class Inputs(HTMLParser):
            def __init__(self) -> None:
                super().__init__()
                self.inputs: dict[str, dict[str, str | None]] = {}

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                attributes = dict(attrs)
                if tag == "input" and attributes.get("id"):
                    self.inputs[str(attributes["id"])] = attributes

        parser = Inputs()
        template = admin_templates.get_template("index.html")
        request = make_request()
        request.scope["router"] = admin_app.router
        parser.feed(template.render(request=request, admin_bootstrap_json="{}"))
        for toggle, checked in (
            ("debug-export-stop-toggle", False),
            ("debug-export-restart-toggle", True),
            ("backup-export-stop-toggle", False),
            ("backup-export-restart-toggle", True),
            ("backup-import-stop-toggle", True),
            ("backup-import-restart-toggle", True),
        ):
            with self.subTest(toggle=toggle):
                self.assertEqual("checked" in parser.inputs[toggle], checked)

    def test_debug_export_route_default_reaches_maintenance_without_stopping(self) -> None:
        self._exercise_debug_export_route(stop_services=None, restart_services=True)

    def test_debug_export_route_preserves_explicit_stop_and_restart_choices(self) -> None:
        for restart in (False, True):
            with self.subTest(restart=restart):
                self._exercise_debug_export_route(stop_services=True, restart_services=restart)

    def _exercise_debug_export_route(
        self, *, stop_services: bool | None, restart_services: bool
    ) -> None:
        from app.models.domain import DebugBundleExportRequest
        from tests.test_admin_maintenance import FakeBackupService, FakeRuntimeService, build_service

        route = next(route for route in admin_app.routes if route.path == "/api/admin/debug/export")
        defaults = {parameter.name: parameter.default for parameter in route.dependant.query_params}
        runtime = FakeRuntimeService(["ui", "history"])
        class DebugBackup(FakeBackupService):
            def export_debug_bundle_to_file(self, **kwargs: Any) -> Any:
                super().export_debug_bundle_to_file(**kwargs)
                return SimpleNamespace(
                    path="synthetic-debug.tar.zst", filename="synthetic-debug.tar.zst",
                    manifest={}, media_type="application/octet-stream", cleanup=lambda: None,
                )

        backup = DebugBackup()
        service = build_service(runtime, backup)
        stopped = defaults["stop_services"] if stop_services is None else stop_services
        with (
            patch("admin_service.routes.get_maintenance_service", return_value=service),
        ):
            response = asyncio.run(route.endpoint(
                DebugBundleExportRequest(),
                stop_services=stopped,
                restart_services=restart_services,
            ))
        self.assertEqual(len(backup.debug_calls), 1)
        expected_stops = ["ui", "history"] if stop_services else []
        expected_restarts = expected_stops if restart_services else []
        self.assertEqual(runtime.calls, [("stop", key) for key in expected_stops]
                         + [("start", key) for key in expected_restarts])
        headers = response.headers
        self.assertEqual(headers["X-Admin-Stopped-Containers"], ",".join(expected_stops))
        self.assertEqual(headers["X-Admin-Restarted-Containers"], ",".join(expected_restarts))
        self.assertEqual(headers["X-Admin-Restart-Failures"], "")
        self.assertEqual(backup.debug_calls[0]["maintenance_payload"]["stopped_containers"], expected_stops)
        self.assertIs(defaults["restart_services"], True)
        if stop_services is None:
            self.assertIs(defaults["stop_services"], False)
            self.assertEqual(runtime.running, ["ui", "history"])

    @staticmethod
    def _build_minimal_state(settings: Settings) -> dict[str, Any]:
        request = make_request(port=8082)
        runtime_service = MagicMock()
        key_manager = MagicMock()
        key_manager.list_keys.return_value = []
        host_prep_service = MagicMock()
        host_prep_service.list_staged_packages.return_value = []
        release_service = MagicMock()
        release_service.snapshot.return_value = {}
        with (
            patch("admin_service.route_support.reload_app_settings", return_value=settings),
            patch("admin_service.route_support.get_runtime_service", return_value=runtime_service),
            patch("admin_service.route_support.build_runtime_payload", new=AsyncMock(return_value={})),
            patch("admin_service.route_support.SSHKeyManager", return_value=key_manager),
            patch("admin_service.route_support.get_esxi_host_prep_service", return_value=host_prep_service),
            patch("admin_service.route_support.get_release_status_service", return_value=release_service),
            patch("admin_service.route_support.get_admin_settings", return_value=AdminSettings()),
            patch("admin_service.route_support.get_history_settings", return_value=HistorySettings()),
        ):
            return asyncio.run(build_admin_state_payload(request))

    def test_admin_healthz_shape_remains_minimal_and_backward_compatible(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/healthz")

        with patch("admin_service.routes.get_admin_settings", return_value=AdminSettings()):
            response = asyncio.run(route.endpoint())

        self.assertEqual(set(json.loads(response.body)), {"status", "started_at", "expires_at"})

    def test_build_admin_state_payload_warns_for_missing_profile_references(self) -> None:
        private_host = "private-host.example.invalid"
        private_secret = "PRIVATE-SECRET-MARKER"
        settings = Settings(
            systems=[
                SystemConfig(
                    id="system-a",
                    default_profile_id="missing-default",
                    enclosure_profiles={"enc-a": "missing-enclosure"},
                    truenas=TrueNASConfig(host=private_host, api_key=private_secret),
                )
            ]
        )

        payload = self._build_minimal_state(settings)

        warnings = payload["configuration_warnings"]
        self.assertEqual(len(warnings), 2)
        self.assertEqual(
            {(warning["reference_type"], warning["profile_id"]) for warning in warnings},
            {
                ("default_profile_id", "missing-default"),
                ("enclosure_profiles", "missing-enclosure"),
            },
        )
        self.assertEqual({warning["system_id"] for warning in warnings}, {"system-a"})
        self.assertEqual(
            {warning.get("enclosure_id") for warning in warnings if warning["reference_type"] == "enclosure_profiles"},
            {"enc-a"},
        )
        serialized = json.dumps(warnings)
        self.assertNotIn(private_host, serialized)
        self.assertNotIn(private_secret, serialized)

    def test_build_admin_state_payload_omits_warnings_for_valid_profiles(self) -> None:
        settings = Settings(
            profiles=[
                EnclosureProfileConfig(
                    id="custom-profile",
                    label="Custom",
                    rows=1,
                    columns=1,
                    slot_layout=[[0]],
                )
            ],
            systems=[
                SystemConfig(
                    id="system-a",
                    default_profile_id="generic-front-24-1x24",
                    enclosure_profiles={"enc-a": "custom-profile"},
                )
            ],
        )

        payload = self._build_minimal_state(settings)

        self.assertEqual(payload["configuration_warnings"], [])

    def test_build_admin_state_payload_includes_unknown_config_keys(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "config.yaml"
            config_path.write_text("histroy:\n  timeout_seconds: 5\n", encoding="utf-8")
            payload = self._build_minimal_state(Settings(config_file=str(config_path)))

        self.assertEqual(
            payload["configuration_warnings"],
            [
                {
                    "code": "unknown_config_key",
                    "key": "histroy",
                    "message": "config.yaml: unknown key `histroy` is ignored; did you mean `history`?",
                }
            ],
        )

    def test_build_admin_state_payload_bounds_missing_profile_warnings(self) -> None:
        settings = Settings(
            systems=[
                SystemConfig(
                    id=f"system-{index}",
                    default_profile_id=f"missing-default-{index}-" + ("x" * 512),
                    enclosure_profiles={
                        f"enc-{index}": f"missing-enclosure-{index}-" + ("y" * 512)
                    },
                )
                for index in range(80)
            ]
        )

        warnings = self._build_minimal_state(settings)["configuration_warnings"]

        self.assertLessEqual(len(warnings), 50)
        self.assertTrue(warnings)
        self.assertTrue(all(len(json.dumps(warning)) <= 768 for warning in warnings))

    def test_admin_ui_renders_configuration_warnings_from_state(self) -> None:
        root = Path(__file__).resolve().parents[1]
        template = (root / "admin_service" / "templates" / "index.html").read_text(encoding="utf-8")
        script = (root / "admin_service" / "static" / "admin.js").read_text(encoding="utf-8")

        self.assertIn('id="admin-configuration-warnings"', template)
        self.assertIn("configuration_warnings", script)
        self.assertIn("renderConfigurationWarnings", script)

    def test_admin_profiles_say_which_ones_a_system_can_use_as_its_chassis_layout(self) -> None:
        # #952: the Chassis layout list reads this flag; the card and rear-group
        # profiles stay in the catalog for step 4 and for saved systems.
        settings = Settings(
            profiles=[
                EnclosureProfileConfig(
                    id="synthetic-m2-card", label="Synthetic M.2 card", face_style="nvme-carrier", rows=1, columns=2,
                ),
                EnclosureProfileConfig(
                    id="synthetic-shelf", label="Synthetic shelf", face_style="front-drive", rows=1, columns=4,
                ),
            ]
        )
        flags = {profile["id"]: profile["system_layout"] for profile in serialize_profiles(settings)}

        self.assertEqual(
            {profile_id for profile_id, flag in flags.items() if not flag},
            {ESXI_AOC_SLG4_2H8M2_PROFILE_ID, SUPERMICRO_FATTWIN_REAR_2_PROFILE_ID, "synthetic-m2-card"},
        )
        self.assertTrue(flags["synthetic-shelf"])
        self.assertTrue(flags[SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID])

    def test_build_admin_state_payload_includes_profile_defaults_and_public_origin(self) -> None:
        settings = Settings(
            config_file="C:/tmp/config/config.yaml",
            paths=PathConfig(
                runtime_overrides_file="C:/tmp/config/runtime-overrides.yaml",
                mapping_file="C:/tmp/data/slot_mappings.json",
                log_file="C:/tmp/logs/app.log",
                profile_file="C:/tmp/config/profiles.yaml",
                slot_detail_cache_file="C:/tmp/data/slot_detail_cache.json",
            ),
            systems=[
                SystemConfig(
                    id="archive-core",
                    label="Archive CORE",
                    default_profile_id="lab-4x4",
                    storage_views=[
                        {
                            "id": "front-bays",
                            "label": "Front Bays",
                            "kind": "ses_enclosure",
                            "template_id": "ses-auto",
                            "profile_id": "lab-4x4",
                            "enabled": True,
                            "order": 10,
                            "render": {
                                "show_in_main_ui": True,
                                "show_in_admin_ui": True,
                                "default_collapsed": False,
                            },
                            "binding": {
                                "mode": "auto",
                                "enclosure_ids": ["enc-a"],
                                "pool_names": [],
                                "serials": [],
                                "pcie_addresses": [],
                                "device_names": [],
                            },
                        }
                    ],
                    truenas=TrueNASConfig(
                        host="https://archive-core.local",
                        api_key="API-KEY-1",
                        verify_ssl=False,
                        tls_ca_bundle_path="/app/config/tls/archive-core.pem",
                        tls_server_name="TrueNAS.example.test",
                        enclosure_filter="front",
                    ),
                    ssh=SSHConfig(
                        enabled=True,
                        host="archive-core.local",
                        user="jbodmap",
                        key_path="/run/ssh/id_truenas",
                        commands=[f"/usr/sbin/zpool status -gP --label {MARKER_ALPHA}"],
                    ),
                )
            ],
            default_system_id="archive-core",
            profiles=[
                {
                    "id": "lab-4x4",
                    "label": "Lab 4x4",
                    "summary": "Compact 16-bay lab mockup.",
                    "rows": 4,
                    "columns": 4,
                    "slot_layout": [
                        [0, 1, 2, 3],
                        [4, 5, 6, 7],
                        [8, 9, 10, 11],
                        [12, 13, 14, 15],
                    ],
                }
            ],
        )
        request = make_request(port=8082)
        runtime_service = MagicMock()
        runtime_service.status_payload.return_value = {
            "available": True,
            "detail": None,
            "containers": [
                {
                    "key": "ui",
                    "label": "Main UI",
                    "status": "running",
                    "status_text": "Up 2 minutes (healthy)",
                    "running": True,
                    "can_stop": True,
                    "can_start": False,
                }
            ],
        }
        key_manager = MagicMock()
        key_manager.list_keys.return_value = [
            {
                "name": "id_truenas",
                "runtime_private_path": "/run/ssh/id_truenas",
                "fingerprint": "SHA256:abc123",
                "algorithm": "ed25519",
            }
        ]
        host_prep_service = MagicMock()
        host_prep_service.list_staged_packages.return_value = [
            {
                "token": "storcli-1",
                "filename": "BCM-vmware-storcli64.zip",
                "extension": ".zip",
                "install_mode": "component_bundle",
                "size_bytes": 4096,
                "created_at": "2026-04-26T20:00:00+00:00",
                "staged_path": "/tmp/truenas-jbod-ui-host-prep/storcli-1/BCM-vmware-storcli64.zip",
            }
        ]

        with patch("admin_service.route_support.reload_app_settings", return_value=settings):
            with patch("admin_service.route_support.get_runtime_service", return_value=runtime_service):
                with patch("admin_service.route_support.SSHKeyManager", return_value=key_manager):
                    with patch("admin_service.route_support.get_esxi_host_prep_service", return_value=host_prep_service):
                        with patch(
                            "admin_service.route_support.get_admin_settings",
                            return_value=AdminSettings(
                                auto_stop_seconds=3600,
                                host_prep_temp_dir="/tmp/truenas-jbod-ui-host-prep",
                                allow_plaintext_backup_export=True,
                            ),
                        ):
                            with patch(
                                "admin_service.route_support.get_history_settings",
                                return_value=HistorySettings(sqlite_path="/tmp/history/history.db"),
                            ):
                                payload = asyncio.run(build_admin_state_payload(request))

        self.assertTrue(payload["ok"])
        self.assertEqual(payload["configuration_warnings"], [])
        self.assertEqual(payload["app_version"], __version__)
        self.assertEqual(payload["layout_slot_number_base"], settings.layout.slot_number_base)
        self.assertIsNone(payload["admin"]["public_origin"])
        self.assertFalse(payload["backup_defaults"]["debug_stop_services"])
        self.assertTrue(payload["backup_defaults"]["debug_restart_services"])
        self.assertEqual(payload["default_system_id"], "archive-core")
        self.assertEqual(payload["systems"][0]["truenas_host"], "https://archive-core.local")
        self.assertFalse(payload["systems"][0]["verify_ssl"])
        self.assertEqual(payload["systems"][0]["tls_ca_bundle_path"], "/app/config/tls/archive-core.pem")
        self.assertEqual(payload["systems"][0]["tls_server_name"], "TrueNAS.example.test")
        self.assertTrue(payload["systems"][0]["ssh_enabled"])
        self.assertFalse(payload["systems"][0]["bmc_enabled"])
        self.assertEqual(payload["systems"][0]["ssh_key_path"], "/run/ssh/id_truenas")
        self.assertEqual(payload["systems"][0]["ssh_commands"], ["Saved command 1 (hidden)"])
        self.assertTrue(payload["systems"][0]["ssh_commands_redacted"])
        self.assertEqual(payload["systems"][0]["ssh_commands_count"], 1)
        self.assertNotIn(MARKER_ALPHA, json.dumps(payload["systems"][0]))
        self.assertEqual(payload["systems"][0]["storage_views"][0]["id"], "front-bays")
        self.assertEqual(payload["systems"][0]["storage_views"][0]["template_id"], "ses-auto")
        self.assertEqual(payload["systems"][0]["storage_views"][0]["profile_id"], "lab-4x4")
        self.assertEqual(payload["storage_view_templates"][0]["id"], "ses-auto")
        templates_by_id = {template["id"]: template for template in payload["storage_view_templates"]}
        aoc_template = templates_by_id["aoc-slg4-2h8m2-2"]
        self.assertTrue(aoc_template["default_render"]["show_in_main_ui"])
        self.assertEqual(aoc_template["default_binding"]["device_names"], [])
        self.assertEqual(aoc_template["default_binding"]["pcie_addresses"], [])
        self.assertEqual(
            aoc_template["platform_binding_defaults"]["esxi"]["device_names"],
            ["13:0", "13:1"],
        )
        passive_template = templates_by_id["m2-carrier-passive-2"]
        self.assertEqual(passive_template["default_binding"]["mode"], "auto")
        self.assertEqual(passive_template["platform_binding_defaults"], {})
        self.assertIn("runtime_behavior", payload)
        self.assertTrue(any(field["key"] == "source_bundle_cache_ttl_seconds" for field in payload["runtime_behavior"]["fields"]))
        custom_profile = next(profile for profile in payload["profiles"] if profile["id"] == "lab-4x4")
        self.assertEqual(custom_profile["slot_count"], 16)
        self.assertTrue(custom_profile["is_custom"])
        self.assertEqual(custom_profile["reference_count"], 2)
        self.assertIn("core", payload["setup_platform_defaults"])
        self.assertIn(
            "sudo -n /usr/sbin/mprutil show adapters",
            payload["setup_platform_defaults"]["core"]["ssh_commands"],
        )
        self.assertIn("/usr/sbin/pciconf -lv", payload["setup_platform_defaults"]["core"]["ssh_commands"])
        self.assertIn(
            "sysctl -a 2>/dev/null | egrep '^dev\\.mpr\\.[0-9]+\\.%(location|parent):' || true",
            payload["setup_platform_defaults"]["core"]["ssh_commands"],
        )
        self.assertIn(
            "sudo -n /usr/local/sbin/dmidecode -t slot",
            payload["setup_platform_defaults"]["core"]["ssh_commands"],
        )
        self.assertTrue(
            any("/var/log/messages" in command for command in payload["setup_platform_defaults"]["core"]["ssh_commands"])
        )
        jargon = re.compile(
            r"sidecar|runtime|read UI|enrichment|evidence|first.pass|middleware|wildcard|payload|/dev/sg",
            re.IGNORECASE,
        )
        for platform_key, defaults in payload["setup_platform_defaults"].items():
            requirements = defaults["requirements"]
            self.assertEqual(
                set(requirements), {"summary", "required", "optional", "guidance"}, platform_key
            )
            self.assertTrue(requirements["summary"], platform_key)
            self.assertTrue(requirements["required"], platform_key)
            for text in [requirements["summary"], requirements["guidance"], *requirements["required"], *requirements["optional"]]:
                self.assertIsNone(jargon.search(text), f"{platform_key}: {text}")
                self.assertNotIn("Quantastor", text, platform_key)
        scale_requirements = payload["setup_platform_defaults"]["scale"]["requirements"]
        self.assertIn("API key", scale_requirements["required"][0])
        self.assertTrue(any("SSH login" in item for item in scale_requirements["optional"]))
        linux_requirements = payload["setup_platform_defaults"]["linux"]["requirements"]
        self.assertTrue(any("SSH login" in item for item in linux_requirements["required"]))
        esxi_requirements = payload["setup_platform_defaults"]["esxi"]["requirements"]
        self.assertIn("host-managed", esxi_requirements["summary"])
        self.assertIn("StorCLI", esxi_requirements["summary"])
        self.assertIn("BMC", esxi_requirements["summary"])
        self.assertIn("/c0", esxi_requirements["guidance"])
        quantastor_requirements = payload["setup_platform_defaults"]["quantastor"]["requirements"]
        self.assertIn("QuantaStor", quantastor_requirements["summary"])
        self.assertIn("esxi", payload["setup_platform_defaults"])
        self.assertIn("ipmi", payload["setup_platform_defaults"])
        self.assertEqual(payload["ssh_keys"][0]["name"], "id_truenas")
        self.assertEqual(payload["esxi_host_prep"]["temp_dir"], "/tmp/truenas-jbod-ui-host-prep")
        self.assertEqual(payload["esxi_host_prep"]["staged_packages"][0]["filename"], "BCM-vmware-storcli64.zip")
        self.assertEqual(payload["paths"]["history_db"], "/tmp/history/history.db")
        self.assertEqual(payload["paths"]["runtime_overrides_file"], "C:/tmp/config/runtime-overrides.yaml")
        self.assertEqual(payload["paths"]["tls_dir"], str(Path("C:/tmp/config") / "tls"))
        self.assertIn("included_paths", payload["backup_defaults"])
        self.assertIn("debug_included_paths", payload["backup_defaults"])
        self.assertIn("runtime_overrides_file", payload["backup_defaults"]["included_paths"])
        self.assertTrue(payload["backup_defaults"]["debug_scrub_secrets"])
        self.assertTrue(payload["backup_defaults"]["debug_scrub_disk_identifiers"])
        self.assertTrue(payload["backup_defaults"]["allow_plaintext_backup_export"])
        self.assertTrue(any(group["key"] == "ssh_keys" for group in payload["backup_defaults"]["path_groups"]))

    def test_build_admin_state_payload_includes_release_status(self) -> None:
        request = make_request(port=8082)
        runtime_service = MagicMock()
        runtime_service.status_payload.return_value = {"available": False, "detail": None, "containers": []}
        key_manager = MagicMock()
        key_manager.list_keys.return_value = []
        release_service = MagicMock()
        release_service.snapshot.return_value = {
            "current_version": __version__,
            "status": "dev-build",
            "summary": "Dev build · latest stable v0.14.1",
            "latest_tag": "v0.14.1",
            "latest_url": "https://github.com/gcs8/truenas-jbod-ui/releases/tag/v0.14.1",
        }

        with patch("admin_service.route_support.reload_app_settings", return_value=Settings()):
            with patch("admin_service.route_support.get_runtime_service", return_value=runtime_service):
                with patch("admin_service.route_support.SSHKeyManager", return_value=key_manager):
                    with patch("admin_service.route_support.get_release_status_service", return_value=release_service):
                        with patch(
                            "admin_service.route_support.get_admin_settings",
                            return_value=AdminSettings(),
                        ):
                            with patch(
                                "admin_service.route_support.get_history_settings",
                                return_value=HistorySettings(sqlite_path="/tmp/history/history.db"),
                            ):
                                payload = asyncio.run(build_admin_state_payload(request))

        self.assertEqual(payload["release_status"]["status"], "dev-build")
        self.assertEqual(payload["release_status"]["latest_tag"], "v0.14.1")
        self.assertEqual(payload["admin"]["auto_stop_seconds"], 0)
        self.assertIsNone(payload["admin"]["expires_at"])

    def test_build_admin_state_payload_redacts_saved_secret_fields(self) -> None:
        settings = Settings(
            systems=[
                SystemConfig(
                    id="esxi-ft-node-2",
                    label="esxi-ft-node-2",
                    truenas=TrueNASConfig(
                        host="192.0.2.121",
                        api_key=MARKER_ALPHA,
                        api_user="root",
                        api_password=MARKER_BRAVO,
                        platform="esxi",
                        verify_ssl=False,
                    ),
                    ssh=SSHConfig(
                        enabled=True,
                        host="192.0.2.121",
                        user="root",
                        key_path="",
                        password=MARKER_CHARLIE,
                        sudo_password=MARKER_DELTA,
                        strict_host_key_checking=False,
                        commands=["vmware -v"],
                    ),
                    bmc=BMCConfig(
                        enabled=True,
                        host="192.0.2.200",
                        username="ADMIN",
                        password=MARKER_ECHO,
                    ),
                )
            ],
            default_system_id="esxi-ft-node-2",
        )
        runtime_service = MagicMock()
        runtime_service.status_payload.return_value = {"available": False, "detail": None, "containers": []}
        key_manager = MagicMock()
        key_manager.list_keys.return_value = []

        with patch("admin_service.route_support.reload_app_settings", return_value=settings):
            with patch("admin_service.route_support.get_runtime_service", return_value=runtime_service):
                with patch("admin_service.route_support.SSHKeyManager", return_value=key_manager):
                    with patch("admin_service.route_support.get_admin_settings", return_value=AdminSettings()):
                        with patch(
                            "admin_service.route_support.get_history_settings",
                            return_value=HistorySettings(sqlite_path="/tmp/history/history.db"),
                        ):
                            payload = asyncio.run(build_admin_state_payload(make_request(port=8082)))

        saved_system = payload["systems"][0]
        self.assertEqual(saved_system["truenas_host"], "192.0.2.121")
        self.assertEqual(saved_system["ssh_host"], "192.0.2.121")
        self.assertEqual(saved_system["ssh_key_path"], "")
        self.assertEqual(saved_system["api_key"], "")
        self.assertTrue(saved_system["api_key_configured"])
        self.assertEqual(saved_system["api_password"], "")
        self.assertTrue(saved_system["api_password_configured"])
        self.assertEqual(saved_system["ssh_password"], "")
        self.assertTrue(saved_system["ssh_password_configured"])
        self.assertEqual(saved_system["ssh_sudo_password"], "")
        self.assertTrue(saved_system["ssh_sudo_password_configured"])
        self.assertEqual(saved_system["bmc_password"], "")
        self.assertTrue(saved_system["bmc_password_configured"])
        rendered_payload = json.dumps(payload)
        self.assertNotIn(MARKER_ALPHA, rendered_payload)
        self.assertNotIn(MARKER_BRAVO, rendered_payload)
        self.assertNotIn(MARKER_CHARLIE, rendered_payload)
        self.assertNotIn(MARKER_DELTA, rendered_payload)
        self.assertNotIn(MARKER_ECHO, rendered_payload)

    def test_admin_bootstrap_template_escapes_script_breakout(self) -> None:
        request = make_request(port=8082)
        request.scope["router"] = admin_app.router
        rendered = admin_templates.get_template("index.html").render(
            request=request,
            admin_bootstrap_json=json.dumps(
                {
                    "ok": True,
                    "systems": [
                        {
                            "id": "script-breakout",
                            "label": "</script><script>window.__admin_xss = true;</script>",
                        }
                    ],
                }
            ),
        )

        self.assertIn("\\u003c/script\\u003e", rendered)
        self.assertNotIn("</script><script>window.__admin_xss", rendered)

    def test_admin_js_avoids_dom_reinterpretation_for_code_scanning_surfaces(self) -> None:
        admin_js = (
            Path(__file__).resolve().parents[1]
            / "admin_service"
            / "static"
            / "admin.js"
        ).read_text(encoding="utf-8")

        self.assertNotIn("elements.releaseNote.innerHTML", admin_js)
        self.assertNotIn("elements.runtimeCards.innerHTML", admin_js)
        self.assertIn("function safeHttpUrl(value)", admin_js)
        self.assertIn("const latestUrl = safeHttpUrl(releaseStatus.latest_url);", admin_js)
        self.assertNotIn("const latestUrl = String(releaseStatus.latest_url || \"\").trim();", admin_js)

    def test_sas_fabric_compact_labels_do_not_replace_dev_prefix_with_itself(self) -> None:
        sas_js = (
            Path(__file__).resolve().parents[1]
            / "app"
            / "static"
            / "sas_fabric_view.js"
        ).read_text(encoding="utf-8")

        self.assertNotIn('.replace(/^\\/dev\\//, "/dev/")', sas_js)

    def test_admin_js_preserve_sentinel_is_limited_to_saved_system_flows(self) -> None:
        admin_js = (
            Path(__file__).resolve().parents[1]
            / "admin_service"
            / "static"
            / "admin.js"
        ).read_text(encoding="utf-8")

        self.assertEqual(admin_js.count("preserveRedactedSecrets: true"), 3)
        self.assertIn(
            "const payload = collectSetupPayload({ preserveRedactedSecrets: true });",
            admin_js,
        )
        self.assertIn(
            "const setupPayload = collectSetupPayload({ preserveRedactedSecrets: true });",
            admin_js,
        )

    def test_quantastor_ssh_enrichment_redacts_exception_details_from_result(self) -> None:
        payload = QuantastorNodeDiscoveryRequest(
            truenas_host="https://qs.example.test",
            api_user="qsadmin",
            api_password="api-secret",
            ssh_enabled=True,
            ssh_host="192.0.2.10",
            ssh_user="root",
            ssh_password="ssh-secret",
        )
        raw_data = TrueNASRawData(
            enclosures=[],
            disks=[],
            pools=[],
            disk_temperatures={},
            smart_test_results=[],
        )
        nodes = [{"id": "node-a", "label": "Node A", "host": ""}]

        with patch(
            "admin_service.route_support.SSHProbe.run_commands",
            new=AsyncMock(side_effect=RuntimeError("Traceback: password=ssh-secret timed out")),
        ):
            result = asyncio.run(enrich_quantastor_nodes_from_ssh(payload, raw_data, nodes))

        self.assertFalse(result["ok"])
        self.assertIn("failures", result)
        joined = json.dumps(result)
        self.assertNotIn("Traceback", joined)
        self.assertNotIn("ssh-secret", joined)
        self.assertIn("see admin logs", joined)

    def test_quantastor_ssh_enrichment_keeps_api_credentials_out_of_remote_arguments(self) -> None:
        secret = "synthetic-admin-argv-marker"
        payload = QuantastorNodeDiscoveryRequest(
            truenas_host="https://qs.example.test",
            api_user="readonly-user",
            api_password=secret,
            ssh_enabled=True,
            ssh_host="192.0.2.10",
            ssh_user="operator",
            ssh_password="synthetic-ssh-password",
        )
        raw_data = TrueNASRawData(
            enclosures=[],
            disks=[],
            pools=[],
            disk_temperatures={},
            smart_test_results=[],
        )
        nodes = [{"id": "node-a", "label": "Node A", "host": ""}]
        captured: dict[str, object] = {}

        async def run_commands(commands, *, stdin_data=None):
            captured["commands"] = list(commands)
            captured["stdin_data"] = stdin_data
            raise RuntimeError("synthetic transport stop")

        with patch(
            "admin_service.route_support.SSHProbe.run_commands",
            new=AsyncMock(side_effect=run_commands),
        ):
            result = asyncio.run(enrich_quantastor_nodes_from_ssh(payload, raw_data, nodes))

        self.assertFalse(result["ok"])
        commands = captured["commands"]
        self.assertIsInstance(commands, list)
        assert isinstance(commands, list)
        self.assertEqual(len(commands), 1)
        command = commands[0]
        self.assertNotIn(secret, command)
        self.assertNotIn("--server", command)
        self.assertIn("QS_SERVER", command)
        stdin_data = captured["stdin_data"]
        self.assertIsInstance(stdin_data, str)
        assert isinstance(stdin_data, str)
        encoded_spec = stdin_data.strip()
        self.assertNotIn(encoded_spec, command)
        self.assertEqual(
            base64.b64decode(encoded_spec, validate=True).decode("utf-8"),
            f"localhost,readonly-user,{secret}",
        )

    def test_annotate_runtime_versions_marks_out_of_sync_services(self) -> None:
        runtime_payload = {
            "available": True,
            "detail": None,
            "containers": [
                {"key": "ui", "running": True, "running_version": "0.14.1"},
                {"key": "history", "running": True, "running_version": "0.15.0-dev"},
                {"key": "admin", "running": True, "running_version": "0.15.0-dev"},
            ],
        }
        release_status = {
            "status": "dev-build",
            "summary": "Dev build · latest stable v0.14.1",
            "latest_tag": "v0.14.1",
        }

        annotated = annotate_runtime_versions(runtime_payload, release_status)

        ui_container = next(item for item in annotated["containers"] if item["key"] == "ui")
        history_container = next(item for item in annotated["containers"] if item["key"] == "history")
        self.assertEqual(ui_container["latest_version"], "v0.14.1")
        self.assertEqual(ui_container["release_status"]["status"], "current")
        self.assertEqual(ui_container["version_sync_state"], "out_of_sync")
        self.assertIn("0.15.0-dev", ui_container["version_sync_summary"])
        self.assertEqual(history_container["release_status"]["status"], "dev-build")
        self.assertEqual(history_container["version_sync_state"], "out_of_sync")

    def test_annotate_runtime_versions_handles_probe_failures(self) -> None:
        runtime_payload = {
            "available": True,
            "detail": None,
            "containers": [
                {
                    "key": "history",
                    "running": True,
                    "running_version": None,
                    "version_probe_error": "Version probe failed for http://enclosure-history:8001/livez: timed out.",
                }
            ],
        }
        release_status = {
            "status": "current",
            "summary": "Latest tagged release",
            "latest_tag": "v0.14.1",
        }

        annotated = annotate_runtime_versions(runtime_payload, release_status)

        history_container = annotated["containers"][0]
        self.assertEqual(history_container["release_status"]["status"], "known")
        self.assertEqual(history_container["version_sync_state"], "unknown")
        self.assertIn("Version probe failed", history_container["version_sync_summary"])

    def test_build_admin_state_payload_includes_quantastor_ha_nodes(self) -> None:
        settings = Settings(
            systems=[
                SystemConfig(
                    id="example-qs-ha",
                    label="ExampleQS HA",
                    truenas=TrueNASConfig(
                        host="https://192.0.2.40",
                        api_user="jbodmap",
                        api_password="secret",
                        platform="quantastor",
                        verify_ssl=False,
                    ),
                    ssh=SSHConfig(
                        enabled=True,
                        host="192.0.2.30",
                        extra_hosts=["192.0.2.31"],
                        ha_enabled=True,
                        ha_nodes=[
                            {
                                "system_id": "node-a",
                                "label": "ExampleQS Left",
                                "host": "192.0.2.30",
                            },
                            {
                                "system_id": "node-b",
                                "label": "ExampleQS Right",
                                "host": "192.0.2.31",
                            },
                        ],
                        user="jbodmap",
                        key_path="/run/ssh/id_truenas",
                    ),
                    storage_views=[
                        {
                            "id": "boot-doms-b",
                            "label": "Boot SATADOMs B",
                            "kind": "boot_devices",
                            "template_id": "satadom-pair-2",
                            "enabled": True,
                            "order": 30,
                            "render": {
                                "show_in_main_ui": True,
                                "show_in_admin_ui": True,
                                "default_collapsed": False,
                            },
                            "binding": {
                                "mode": "hybrid",
                                "target_system_id": "node-b",
                                "enclosure_ids": [],
                                "pool_names": ["ExampleQS-BOOT-B"],
                                "serials": [],
                                "pcie_addresses": [],
                                "device_names": ["sda", "sdb"],
                            },
                        }
                    ],
                )
            ],
            default_system_id="example-qs-ha",
        )
        runtime_service = MagicMock()
        runtime_service.status_payload.return_value = {"available": True, "detail": None, "containers": []}
        key_manager = MagicMock()
        key_manager.list_keys.return_value = []

        with patch("admin_service.route_support.reload_app_settings", return_value=settings):
            with patch("admin_service.route_support.get_runtime_service", return_value=runtime_service):
                with patch("admin_service.route_support.SSHKeyManager", return_value=key_manager):
                    with patch("admin_service.route_support.get_admin_settings", return_value=AdminSettings()):
                        with patch(
                            "admin_service.route_support.get_history_settings",
                            return_value=HistorySettings(sqlite_path="/tmp/history/history.db"),
                        ):
                            payload = asyncio.run(build_admin_state_payload(make_request(port=8082)))

        self.assertTrue(payload["systems"][0]["ha_enabled"])
        self.assertEqual(payload["systems"][0]["ha_nodes"][0]["system_id"], "node-a")
        self.assertEqual(payload["systems"][0]["ha_nodes"][1]["host"], "192.0.2.31")
        self.assertEqual(
            payload["systems"][0]["storage_views"][0]["binding"]["target_system_id"],
            "node-b",
        )

    def test_build_admin_state_payload_seeds_primary_chassis_view_for_auto_profile_legacy_systems(self) -> None:
        settings = Settings(
            systems=[
                SystemConfig(
                    id="legacy-core",
                    label="Legacy CORE",
                    truenas=TrueNASConfig(
                        host="https://legacy-core.local",
                        platform="core",
                    ),
                )
            ],
            default_system_id="legacy-core",
        )

        runtime_service = MagicMock()
        runtime_service.status_payload.return_value = {"available": True, "detail": None, "containers": []}
        key_manager = MagicMock()
        key_manager.list_keys.return_value = []

        with patch("admin_service.route_support.reload_app_settings", return_value=settings):
            with patch("admin_service.route_support.get_runtime_service", return_value=runtime_service):
                with patch("admin_service.route_support.SSHKeyManager", return_value=key_manager):
                    with patch("admin_service.route_support.get_admin_settings", return_value=AdminSettings()):
                        with patch(
                            "admin_service.route_support.get_history_settings",
                            return_value=HistorySettings(sqlite_path="/tmp/history/history.db"),
                        ):
                            payload = asyncio.run(build_admin_state_payload(make_request(port=8082)))

        inferred_view = payload["systems"][0]["storage_views"][0]
        self.assertEqual(inferred_view["id"], "primary-chassis")
        self.assertEqual(inferred_view["template_id"], "ses-auto")
        self.assertEqual(inferred_view["kind"], "ses_enclosure")
        # #953: the generated view follows the system's layout instead of
        # carrying the registry's pick, so a Save cannot pin it.
        self.assertIsNone(inferred_view["profile_id"])
        self.assertTrue(inferred_view["generated"])
        self.assertTrue(inferred_view["render"]["show_in_main_ui"])

    @staticmethod
    def _admin_systems_for(settings: Settings) -> list[dict[str, Any]]:
        runtime_service = MagicMock()
        runtime_service.status_payload.return_value = {"available": True, "detail": None, "containers": []}
        key_manager = MagicMock()
        key_manager.list_keys.return_value = []
        with patch("admin_service.route_support.reload_app_settings", return_value=settings):
            with patch("admin_service.route_support.get_runtime_service", return_value=runtime_service):
                with patch("admin_service.route_support.SSHKeyManager", return_value=key_manager):
                    with patch("admin_service.route_support.get_admin_settings", return_value=AdminSettings()):
                        with patch(
                            "admin_service.route_support.get_history_settings",
                            return_value=HistorySettings(sqlite_path="/tmp/history/history.db"),
                        ):
                            payload = asyncio.run(build_admin_state_payload(make_request(port=8082)))
        return payload["systems"]

    def test_admin_state_keeps_an_intentionally_pinned_primary_chassis(self) -> None:
        settings = Settings(
            systems=[
                SystemConfig(
                    id="pinned-core",
                    label="Pinned CORE",
                    truenas=TrueNASConfig(host="https://core.example.test", platform="core"),
                    storage_views=[
                        {
                            "id": "primary-chassis",
                            "label": "Primary Chassis",
                            "kind": "ses_enclosure",
                            "template_id": "ses-auto",
                            "profile_id": "supermicro-ssg-6048r-front-24",
                            "binding": {"mode": "auto"},
                        }
                    ],
                )
            ],
            default_system_id="pinned-core",
        )

        system = self._admin_systems_for(settings)[0]

        view = system["storage_views"][0]
        self.assertEqual(view["profile_id"], "supermicro-ssg-6048r-front-24")
        self.assertFalse(view["generated"])
        self.assertTrue(system["auto_storage_views"])

    def test_admin_state_leaves_a_deleted_primary_chassis_deleted(self) -> None:
        settings = Settings(
            systems=[
                SystemConfig(
                    id="emptied-core",
                    label="Emptied CORE",
                    truenas=TrueNASConfig(host="https://core.example.test", platform="core"),
                    auto_storage_views=False,
                )
            ],
            default_system_id="emptied-core",
        )

        system = self._admin_systems_for(settings)[0]

        self.assertEqual(system["storage_views"], [])
        self.assertFalse(system["auto_storage_views"])

    def test_build_admin_state_payload_infers_unifi_embedded_boot_media_view(self) -> None:
        settings = Settings(
            systems=[
                SystemConfig(
                    id="unvr",
                    label="UniFi UNVR",
                    default_profile_id=UNIFI_UNVR_FRONT_4_PROFILE_ID,
                    truenas=TrueNASConfig(
                        host="https://unvr.local",
                        platform="linux",
                    ),
                    ssh=SSHConfig(
                        enabled=True,
                        host="unvr.local",
                        user="root",
                    ),
                )
            ],
            default_system_id="unvr",
        )

        runtime_service = MagicMock()
        runtime_service.status_payload.return_value = {"available": True, "detail": None, "containers": []}
        key_manager = MagicMock()
        key_manager.list_keys.return_value = []

        with patch("admin_service.route_support.reload_app_settings", return_value=settings):
            with patch("admin_service.route_support.get_runtime_service", return_value=runtime_service):
                with patch("admin_service.route_support.SSHKeyManager", return_value=key_manager):
                    with patch("admin_service.route_support.get_admin_settings", return_value=AdminSettings()):
                        with patch(
                            "admin_service.route_support.get_history_settings",
                            return_value=HistorySettings(sqlite_path="/tmp/history/history.db"),
                        ):
                            payload = asyncio.run(build_admin_state_payload(make_request(port=8082)))

        views = payload["systems"][0]["storage_views"]
        self.assertEqual([view["id"] for view in views], ["primary-chassis", "embedded-boot-media"])
        boot_view = next(view for view in views if view["id"] == "embedded-boot-media")
        self.assertEqual(boot_view["template_id"], "embedded-boot-media-1")
        self.assertEqual(boot_view["binding"]["device_names"], ["boot"])
        self.assertTrue(any(template["id"] == "embedded-boot-media-1" for template in payload["storage_view_templates"]))

    def test_build_admin_state_payload_prefers_saved_storage_views_over_seeded_chassis(self) -> None:
        settings = Settings(
            systems=[
                SystemConfig(
                    id="legacy-core",
                    label="Legacy CORE",
                    truenas=TrueNASConfig(
                        host="https://legacy-core.local",
                        platform="core",
                    ),
                    storage_views=[
                        {
                            "id": "nvme-card",
                            "label": "4x NVMe Carrier",
                            "kind": "nvme_carrier",
                            "template_id": "nvme-carrier-4",
                            "enabled": True,
                            "order": 20,
                            "render": {
                                "show_in_main_ui": True,
                                "show_in_admin_ui": True,
                                "default_collapsed": False,
                            },
                            "binding": {
                                "mode": "auto",
                                "enclosure_ids": [],
                                "pool_names": [],
                                "serials": [],
                                "pcie_addresses": [],
                                "device_names": [],
                            },
                        }
                    ],
                )
            ],
            default_system_id="legacy-core",
        )

        runtime_service = MagicMock()
        runtime_service.status_payload.return_value = {"available": True, "detail": None, "containers": []}
        key_manager = MagicMock()
        key_manager.list_keys.return_value = []

        with patch("admin_service.route_support.reload_app_settings", return_value=settings):
            with patch("admin_service.route_support.get_runtime_service", return_value=runtime_service):
                with patch("admin_service.route_support.SSHKeyManager", return_value=key_manager):
                    with patch("admin_service.route_support.get_admin_settings", return_value=AdminSettings()):
                        with patch(
                            "admin_service.route_support.get_history_settings",
                            return_value=HistorySettings(sqlite_path="/tmp/history/history.db"),
                        ):
                            payload = asyncio.run(build_admin_state_payload(make_request(port=8082)))

        views = payload["systems"][0]["storage_views"]
        self.assertEqual(len(views), 1)
        self.assertEqual(views[0]["id"], "nvme-card")
        self.assertEqual(views[0]["template_id"], "nvme-carrier-4")


    def test_resolve_public_origin_only_offers_a_configured_address(self) -> None:
        request = make_request(host="192.0.2.10", port=8082)

        self.assertIsNone(resolve_public_origin(AdminSettings(auto_stop_seconds=0), request))
        self.assertEqual(
            resolve_public_origin(
                AdminSettings(auto_stop_seconds=0, public_origin="http://nas.example.test:8082/"),
                request,
            ),
            "http://nas.example.test:8082",
        )

    def test_debug_export_route_defaults_to_not_pausing_services(self) -> None:
        debug_route = next(route for route in admin_app.routes if route.path == "/api/admin/debug/export")
        backup_route = next(route for route in admin_app.routes if route.path == "/api/admin/backup/export")
        import_route = next(route for route in admin_app.routes if route.path == "/api/admin/backup/import")

        for route in (debug_route, backup_route):
            with self.subTest(path=route.path):
                parameters = inspect.signature(route.endpoint).parameters
                self.assertIs(parameters["stop_services"].default.default, False)
                self.assertIs(parameters["restart_services"].default.default, True)
        self.assertIs(inspect.signature(import_route.endpoint).parameters["stop_services"].default.default, True)


class AdminSudoPreviewRouteTests(unittest.TestCase):
    def test_runtime_behavior_route_applies_without_a_main_ui_restart(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/runtime-behavior")
        settings = Settings(config_file="C:/tmp/config/config.yaml")
        runtime_service = MagicMock()
        runtime_service.status_payload.return_value = {
            "available": True,
            "detail": None,
            "containers": [],
        }

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            with patch("admin_service.routes.get_runtime_service", return_value=runtime_service):
                with patch(
                    "admin_service.routes.save_runtime_behavior_overrides",
                    return_value={"fields": [{"key": "source_bundle_cache_ttl_seconds", "owner": "admin"}]},
                ) as save_overrides:
                    with patch(
                        "admin_service.routes.build_runtime_payload",
                        new=AsyncMock(return_value={"available": True, "containers": []}),
                    ), patch("admin_service.routes.record_config_change") as journal:
                        response = asyncio.run(
                            route.endpoint({"values": {"source_bundle_cache_ttl_seconds": 120}})
                        )

        payload = json.loads(response.body)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["runtime_behavior"]["fields"][0]["key"], "source_bundle_cache_ttl_seconds")
        save_overrides.assert_called_once_with(settings, {"source_bundle_cache_ttl_seconds": 120})
        runtime_service.mark_restart_required.assert_not_called()
        self.assertEqual(payload["restart_required"], [])
        self.assertEqual(payload["detail"], "Timing saved. The main UI applies it when it next handles a page or API request; no restart needed.")
        # A save applied on the main UI's next request is still journalled (#575/#580).
        journal.assert_called_once_with("runtime_overrides.save", "source_bundle_cache_ttl_seconds")

    def test_system_save_notes_fixed_device_sg_ses_lines_on_discovery_platforms(self) -> None:
        route = next(
            route for route in admin_app.routes
            if route.path == "/api/admin/system-setup" and "POST" in getattr(route, "methods", set())
        )
        commands = [
            "/usr/bin/lsscsi -g",
            "sudo -n /usr/bin/sg_ses -p aes /dev/sg27",
            "sudo -n /usr/bin/sg_ses -p ec /dev/sg27",
        ]
        settings = Settings(config_file="/app/config/config.yaml")
        for platform, noted in (("scale", True), ("quantastor", True), ("linux", False)):
            with self.subTest(platform=platform):
                saved = SystemConfig(
                    id="synthetic", label="Synthetic", truenas=TrueNASConfig(platform=platform),
                    ssh=SSHConfig(enabled=True, host="192.0.2.10", commands=commands),
                )
                setup_service = MagicMock()
                setup_service.save_system.return_value = (saved, True)
                setup_service.last_save_note = None
                with (
                    patch("admin_service.routes.reload_app_settings", side_effect=[settings, settings]),
                    patch("admin_service.routes.SystemSetupService", return_value=setup_service),
                    patch("admin_service.routes.get_runtime_service", return_value=MagicMock()),
                    patch("admin_service.routes.build_runtime_payload", new=AsyncMock(return_value={})),
                ):
                    response = asyncio.run(route.endpoint(MagicMock()))
                detail = json.loads(response.body)["detail"]
                self.assertEqual("2 saved SSH commands read SES pages" in detail, noted, detail)
                self.assertNotIn("/dev/sg27", detail)

    def test_config_save_still_marks_restart_for_restart_only_settings(self) -> None:
        """Public origin, debug docs, perf and paths need a new main UI process (#432/#615)."""
        route = next(route for route in admin_app.routes if route.path == "/api/admin/runtime-behavior")
        before = Settings(config_file="/app/config/config.yaml")
        cases = {
            "app.public_origin": {"app": before.app.model_copy(update={"public_origin": "https://nas.example.test"})},
            "app.debug": {"app": before.app.model_copy(update={"debug": True})},
            "perf": {"perf": before.perf.model_copy(update={"enabled": True})},
            "paths": {"paths": before.paths.model_copy(update={"log_file": "/app/logs/other.log"})},
        }
        for key, update in cases.items():
            with self.subTest(key=key):
                after = before.model_copy(update=update)
                runtime_service = MagicMock()
                with (
                    patch("admin_service.routes.reload_app_settings", side_effect=[before, after]),
                    patch("admin_service.routes.get_runtime_service", return_value=runtime_service),
                    patch("admin_service.routes.save_runtime_behavior_overrides", return_value={"fields": []}),
                    patch("admin_service.routes.build_runtime_payload", new=AsyncMock(return_value={"containers": []})),
                ):
                    response = asyncio.run(route.endpoint({"values": {"smart_cache_ttl_seconds": 60}}))
                payload = json.loads(response.body)
                runtime_service.mark_restart_required.assert_called_once_with(("ui",))
                self.assertEqual(payload["restart_required"], ["ui"])
                self.assertEqual(payload["restart_settings"], [key])
                self.assertEqual(payload["detail"], "Timing saved. The main UI needs a restart to apply this.")

    def test_create_demo_system_route_accepts_missing_payload_and_applies_without_restart(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/system-setup/demo")
        initial_settings = Settings(
            config_file="C:/tmp/config/config.yaml",
            paths=PathConfig(
                mapping_file="C:/tmp/data/slot_mappings.json",
                log_file="C:/tmp/logs/app.log",
                profile_file="C:/tmp/config/profiles.yaml",
                slot_detail_cache_file="C:/tmp/data/slot_detail_cache.json",
            ),
        )
        refreshed_settings = Settings(
            config_file="C:/tmp/config/config.yaml",
            paths=PathConfig(
                mapping_file="C:/tmp/data/slot_mappings.json",
                log_file="C:/tmp/logs/app.log",
                profile_file="C:/tmp/config/profiles.yaml",
                slot_detail_cache_file="C:/tmp/data/slot_detail_cache.json",
            ),
            systems=[
                SystemConfig(
                    id="demo-builder-lab",
                    label="Demo Builder Lab",
                    default_profile_id="demo-builder-lab-chassis",
                    truenas=TrueNASConfig(
                        host="https://demo-builder.invalid",
                        platform="linux",
                    ),
                )
            ],
            profiles=[
                EnclosureProfileConfig(
                    id="demo-builder-lab-chassis",
                    label="Demo Builder Lab Chassis",
                    summary="Synthetic demo profile.",
                    face_style="front-drive",
                    latch_edge="top",
                    bay_size="2.5",
                    rows=3,
                    columns=4,
                    slot_layout=[[0, 1, 2, 3], [4, 5, 6, 7], [8, 9, 10, 11]],
                )
            ],
        )
        demo_factory = MagicMock()
        demo_factory.create_demo_system.return_value = {
            "system": refreshed_settings.systems[0],
            "profile": refreshed_settings.profiles[0],
            "updated_existing": False,
            "updated_profile": False,
        }
        runtime_service = MagicMock()
        runtime_service.status_payload.return_value = {"available": True, "detail": None, "containers": []}

        with patch("admin_service.routes.reload_app_settings", side_effect=[initial_settings, refreshed_settings]):
            with patch("admin_service.routes.DemoSystemFactory", return_value=demo_factory):
                with patch("admin_service.routes.get_runtime_service", return_value=runtime_service):
                    response = asyncio.run(route.endpoint())

        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["system"]["id"], "demo-builder-lab")
        self.assertEqual(payload["profile"]["id"], "demo-builder-lab-chassis")
        runtime_service.mark_restart_required.assert_not_called()
        self.assertEqual(payload["restart_required"], [])
        self.assertEqual(
            payload["detail"],
            "Demo builder system Demo Builder Lab saved. The main UI applies it when it next handles a page or API request; no restart needed.",
        )

    def test_delete_system_route_returns_updated_system_list(self) -> None:
        route = next(
            route for route in admin_app.routes
            if route.path == "/api/admin/system-setup/{system_id}" and "DELETE" in getattr(route, "methods", set())
        )
        initial_settings = Settings(
            systems=[
                SystemConfig(
                    id="qs-cryostorage",
                    label="QS CryoStorage",
                    truenas=TrueNASConfig(
                        host="https://192.0.2.40",
                        platform="quantastor",
                    ),
                ),
                SystemConfig(
                    id="archive-core",
                    label="Archive CORE",
                    truenas=TrueNASConfig(
                        host="https://archive-core.local",
                        platform="core",
                    ),
                ),
            ],
            default_system_id="qs-cryostorage",
        )
        refreshed_settings = Settings(
            systems=[
                SystemConfig(
                    id="archive-core",
                    label="Archive CORE",
                    truenas=TrueNASConfig(
                        host="https://archive-core.local",
                        platform="core",
                    ),
                )
            ],
            default_system_id="archive-core",
        )
        setup_service = MagicMock()
        setup_service.delete_system.return_value = ("QS CryoStorage", "archive-core")
        runtime_service = MagicMock()
        runtime_service.status_payload.return_value = {"available": True, "detail": None, "containers": []}

        with patch("admin_service.routes.reload_app_settings", side_effect=[initial_settings, refreshed_settings]):
            with patch("admin_service.routes.SystemSetupService", return_value=setup_service):
                with patch("admin_service.routes.get_runtime_service", return_value=runtime_service):
                    response = asyncio.run(route.endpoint(system_id="qs-cryostorage"))

        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["system_id"], "qs-cryostorage")
        self.assertEqual(payload["deleted_label"], "QS CryoStorage")
        self.assertEqual(payload["default_system_id"], "archive-core")
        self.assertFalse(payload["history_purge"]["requested"])
        self.assertEqual([system["id"] for system in payload["systems"]], ["archive-core"])
        runtime_service.mark_restart_required.assert_not_called()
        self.assertEqual(payload["restart_required"], [])
        self.assertTrue(payload["detail"].endswith("The main UI applies it when it next handles a page or API request; no restart needed."))

    def test_delete_system_route_can_purge_matching_history(self) -> None:
        route = next(
            route for route in admin_app.routes
            if route.path == "/api/admin/system-setup/{system_id}" and "DELETE" in getattr(route, "methods", set())
        )
        initial_settings = Settings(
            systems=[
                SystemConfig(
                    id="qs-cryostorage",
                    label="QS CryoStorage",
                    truenas=TrueNASConfig(
                        host="https://192.0.2.40",
                        platform="quantastor",
                    ),
                ),
                SystemConfig(
                    id="archive-core",
                    label="Archive CORE",
                    truenas=TrueNASConfig(
                        host="https://archive-core.local",
                        platform="core",
                    ),
                ),
            ],
            default_system_id="qs-cryostorage",
        )
        refreshed_settings = Settings(
            systems=[
                SystemConfig(
                    id="archive-core",
                    label="Archive CORE",
                    truenas=TrueNASConfig(
                        host="https://archive-core.local",
                        platform="core",
                    ),
                )
            ],
            default_system_id="archive-core",
        )
        setup_service = MagicMock()
        setup_service.delete_system.return_value = ("QS CryoStorage", "archive-core")
        runtime_service = MagicMock()
        runtime_service.status_payload.return_value = {"available": True, "detail": None, "containers": []}
        history_store = MagicMock()
        history_store.delete_system_history.return_value = {
            "tracked_slots": 1,
            "event_count": 2,
            "metric_sample_count": 3,
            "total_rows": 6,
            "removed_system_ids": ["qs-cryostorage"],
        }

        with patch("admin_service.routes.reload_app_settings", side_effect=[initial_settings, refreshed_settings]):
            with patch("admin_service.routes.SystemSetupService", return_value=setup_service):
                with patch("admin_service.routes.get_runtime_service", return_value=runtime_service):
                    with patch("admin_service.routes.get_history_store", return_value=history_store):
                        response = asyncio.run(route.endpoint(system_id="qs-cryostorage", purge_history=True))

        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["history_purge"]["requested"])
        self.assertTrue(payload["history_purge"]["ok"])
        self.assertEqual(payload["history_purge"]["summary"]["total_rows"], 6)
        history_store.delete_system_history.assert_called_once_with("qs-cryostorage")
        runtime_service.mark_restart_required.assert_not_called()
        self.assertEqual(payload["restart_required"], [])
        self.assertTrue(payload["detail"].endswith("The main UI applies it when it next handles a page or API request; no restart needed."))

    def test_delete_system_route_redacts_history_purge_failure_detail(self) -> None:
        route = next(
            route for route in admin_app.routes
            if route.path == "/api/admin/system-setup/{system_id}" and "DELETE" in getattr(route, "methods", set())
        )
        initial_settings = Settings(
            systems=[
                SystemConfig(
                    id="qs-cryostorage",
                    label="QS CryoStorage",
                    truenas=TrueNASConfig(
                        host="https://192.0.2.40",
                        platform="quantastor",
                    ),
                )
            ],
            default_system_id="qs-cryostorage",
        )
        refreshed_settings = Settings(systems=[], default_system_id=None)
        setup_service = MagicMock()
        setup_service.delete_system.return_value = ("QS CryoStorage", None)
        runtime_service = MagicMock()
        runtime_service.status_payload.return_value = {"available": True, "detail": None, "containers": []}
        history_store = MagicMock()
        history_store.delete_system_history.side_effect = RuntimeError("Traceback: token=history-secret")

        with patch("admin_service.routes.reload_app_settings", side_effect=[initial_settings, refreshed_settings, refreshed_settings]):
            with patch("admin_service.routes.SystemSetupService", return_value=setup_service):
                with patch("admin_service.routes.get_runtime_service", return_value=runtime_service):
                    with patch("admin_service.routes.get_history_store", return_value=history_store):
                        response = asyncio.run(route.endpoint(system_id="qs-cryostorage", purge_history=True))

        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(payload["history_purge"]["ok"])
        self.assertEqual(payload["history_purge"]["detail"], "Saved history purge failed; see admin logs.")
        joined = json.dumps(payload)
        self.assertNotIn("Traceback", joined)
        self.assertNotIn("history-secret", joined)

    def test_purge_orphaned_history_route_returns_cleanup_summary(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/history/purge-orphaned")
        settings = Settings(
            systems=[
                SystemConfig(
                    id="archive-core",
                    label="Archive CORE",
                    truenas=TrueNASConfig(
                        host="https://archive-core.local",
                        platform="core",
                    ),
                )
            ],
            default_system_id="archive-core",
        )
        history_store = MagicMock()
        history_store.list_history_system_summaries.return_value = [{"system_id": "qs-cryostorage", "total_rows": 8}]
        history_store.purge_orphaned_history.return_value = {
            "tracked_slots": 1,
            "event_count": 2,
            "metric_sample_count": 5,
            "total_rows": 8,
            "removed_system_ids": ["qs-cryostorage"],
        }

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            with patch("admin_service.routes.get_history_store", return_value=history_store):
                preview_route = next(item for item in admin_app.routes if item.path == "/api/admin/history/orphaned")
                preview = json.loads(asyncio.run(preview_route.endpoint()).body)
                response = asyncio.run(route.endpoint({"preview_token": preview["purge_preview_token"], "confirm_irreversible": True}))

        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["summary"]["removed_system_ids"], ["qs-cryostorage"])
        self.assertEqual(payload["valid_system_ids"], ["archive-core"])
        history_store.purge_orphaned_history.assert_called_once_with(["archive-core"], expected_summaries=history_store.list_history_system_summaries.return_value)

    def test_list_history_systems_route_returns_row_counts_for_every_system(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/history/systems")
        history_store = MagicMock()
        history_store.list_history_system_summaries.return_value = [
            {"system_id": "archive-core", "system_label": "Archive CORE", "total_rows": 1240},
        ]

        with patch("admin_service.routes.get_history_store", return_value=history_store):
            response = asyncio.run(route.endpoint())

        payload = json.loads(response.body.decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["systems"][0]["system_id"], "archive-core")
        self.assertEqual(payload["systems"][0]["total_rows"], 1240)
        history_store.list_history_system_summaries.assert_called_once_with()

    def test_list_history_systems_route_fails_closed_without_leaking_store_errors(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/history/systems")
        history_store = MagicMock()
        history_store.list_history_system_summaries.side_effect = RuntimeError("private sqlite path")

        with patch("admin_service.routes.get_history_store", return_value=history_store):
            with self.assertRaises(HTTPException) as raised:
                asyncio.run(route.endpoint())

        self.assertEqual(raised.exception.status_code, 500)
        self.assertEqual(raised.exception.detail, "Unable to inspect saved history; see admin logs.")

    def test_container_descriptions_avoid_implementation_words(self) -> None:
        jargon = re.compile(r"sidecar|read UI|read-mostly|first.pass|surface|collector", re.IGNORECASE)
        runtime = DockerRuntimeService(AdminSettings())
        for container in runtime.managed_containers.values():
            self.assertIsNone(jargon.search(container["description"]), container["description"])

    def test_list_orphaned_history_route_returns_history_sources(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/history/orphaned")
        settings = Settings(
            systems=[
                SystemConfig(
                    id="archive-core",
                    label="Archive CORE",
                    truenas=TrueNASConfig(
                        host="https://archive-core.local",
                        platform="core",
                    ),
                )
            ],
            default_system_id="archive-core",
        )
        history_store = MagicMock()
        history_store.list_history_system_summaries.return_value = [
            {
                "system_id": "qs-cryostorage",
                "system_label": "QS CryoStorage",
                "tracked_slots": 1,
                "event_count": 2,
                "metric_sample_count": 5,
                "total_rows": 8,
            }
        ]

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            with patch("admin_service.routes.get_history_store", return_value=history_store):
                response = asyncio.run(route.endpoint())

        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["orphaned_systems"][0]["system_id"], "qs-cryostorage")
        self.assertEqual(payload["valid_system_ids"], ["archive-core"])
        # One shared unfiltered scan; the route drops the saved systems itself.
        history_store.list_history_system_summaries.assert_called_once_with()

    def _blocking_summary_store(self, release: "threading.Event", calls: list[int]) -> MagicMock:
        history_store = MagicMock()

        def slow_scan() -> list[dict[str, object]]:
            calls.append(1)
            release.wait(10)
            return [
                {"system_id": "archive-core", "total_rows": 3},
                {"system_id": "qs-cryostorage", "total_rows": 8},
            ]

        history_store.list_history_system_summaries.side_effect = slow_scan
        return history_store

    def test_concurrent_history_scans_share_one_worker_and_mint_their_own_tokens(self) -> None:
        import threading

        preview = next(route for route in admin_app.routes if route.path == "/api/admin/history/orphaned").endpoint
        systems = next(route for route in admin_app.routes if route.path == "/api/admin/history/systems").endpoint
        settings = Settings(
            systems=[SystemConfig(id="archive-core", label="Archive CORE", truenas=TrueNASConfig(host="https://archive-core.example.test", platform="core"))],
            default_system_id="archive-core",
        )
        release, calls = threading.Event(), []
        history_store = self._blocking_summary_store(release, calls)

        async def scenario() -> list[object]:
            tasks = [asyncio.ensure_future(preview()) for _ in range(6)] + [asyncio.ensure_future(systems())]
            await asyncio.sleep(0.2)
            release.set()
            return await asyncio.gather(*tasks)

        with patch("admin_service.routes.reload_app_settings", return_value=settings), patch(
            "admin_service.routes.get_history_store", return_value=history_store
        ):
            responses = asyncio.run(scenario())

        self.assertEqual(len(calls), 1, "every concurrent caller must join one scan")
        previews = [json.loads(response.body) for response in responses[:6]]
        self.assertEqual({item["orphaned_systems"][0]["system_id"] for item in previews}, {"qs-cryostorage"})
        self.assertEqual(len({item["purge_preview_token"] for item in previews}), 6)
        self.assertEqual(len(json.loads(responses[6].body)["systems"]), 2)

    def test_a_scan_is_not_reused_after_it_finishes_or_after_history_changes(self) -> None:
        import threading

        preview = next(route for route in admin_app.routes if route.path == "/api/admin/history/orphaned").endpoint
        purge = next(route for route in admin_app.routes if route.path == "/api/admin/history/purge-orphaned").endpoint
        settings = Settings(systems=[])
        release, calls = threading.Event(), []
        history_store = self._blocking_summary_store(release, calls)
        history_store.purge_orphaned_history.return_value = {"total_rows": 0, "removed_system_ids": []}

        async def scenario() -> None:
            release.set()
            first = json.loads((await preview()).body)
            await preview()
            self.assertEqual(len(calls), 2, "a finished scan is never served again")
            release.clear()
            stale = asyncio.ensure_future(preview())
            await asyncio.sleep(0.1)
            await purge({"preview_token": first["purge_preview_token"], "confirm_irreversible": True})
            fresh = asyncio.ensure_future(preview())
            await asyncio.sleep(0.1)
            release.set()
            await asyncio.gather(stale, fresh)

        with patch("admin_service.routes.reload_app_settings", return_value=settings), patch(
            "admin_service.routes.get_history_store", return_value=history_store
        ):
            asyncio.run(scenario())

        self.assertEqual(len(calls), 4, "a caller after a purge must not join the scan that predates it")

    def test_history_scans_hold_at_most_two_worker_threads(self) -> None:
        import threading

        from admin_service import routes as admin_routes

        release = threading.Event()
        running, peak, lock = [0], [0], threading.Lock()
        history_store = MagicMock()

        def scan() -> list[dict[str, object]]:
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            release.wait(10)
            with lock:
                running[0] -= 1
            return []

        history_store.list_history_system_summaries.side_effect = scan
        scans = admin_routes.HistorySummaryScans()

        async def scenario() -> None:
            tasks = []
            for _ in range(4):
                tasks.append(asyncio.ensure_future(scans.scan()))
                await asyncio.sleep(0.05)
                scans.history_changed()  # each caller now needs its own scan
            # The scans start on worker threads; wait for them, not a fixed time.
            # Read the count only once every scan is running or queued on the
            # limit, so a wider limit cannot hide behind a late thread start.
            limit = scans._limit
            try:
                await wait_until(lambda: running[0] + len(limit._waiters or ()) == len(tasks))
                with lock:
                    self.assertEqual(running[0], admin_routes.HISTORY_SCAN_CONCURRENCY)
            finally:
                release.set()
            await asyncio.gather(*tasks)

        with patch("admin_service.routes.get_history_store", return_value=history_store):
            asyncio.run(scenario())
        self.assertEqual(history_store.list_history_system_summaries.call_count, 4)
        self.assertEqual(peak[0], admin_routes.HISTORY_SCAN_CONCURRENCY)

    def test_a_cancelled_waiter_does_not_cancel_the_shared_scan(self) -> None:
        import threading

        from admin_service import routes as admin_routes

        release = threading.Event()
        history_store = MagicMock()
        history_store.list_history_system_summaries.side_effect = lambda: (release.wait(10), [{"system_id": "a"}])[1]
        scans = admin_routes.HistorySummaryScans()

        async def scenario() -> list[dict[str, object]]:
            abandoned = asyncio.ensure_future(scans.scan())
            kept = asyncio.ensure_future(scans.scan())
            await asyncio.sleep(0.1)
            abandoned.cancel()
            release.set()
            return await kept

        with patch("admin_service.routes.get_history_store", return_value=history_store):
            self.assertEqual(asyncio.run(scenario()), [{"system_id": "a"}])
        self.assertEqual(history_store.list_history_system_summaries.call_count, 1)

    def test_list_orphaned_history_route_treats_missing_noninitializing_database_as_empty(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/history/orphaned")
        settings = Settings(systems=[])

        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "history" / "history.db"
            history_store = HistoryStore(
                str(db_path),
                recover_unreadable_database=False,
                initialize=False,
            )

            with patch("admin_service.routes.reload_app_settings", return_value=settings):
                with patch("admin_service.routes.get_history_store", return_value=history_store):
                    response = asyncio.run(route.endpoint())

            payload = json.loads(response.body.decode("utf-8"))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(payload["orphaned_systems"], [])
            self.assertFalse(db_path.exists())

    def test_adopt_removed_system_history_route_redacts_inspection_failure_detail(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/history/adopt-removed-system")
        settings = Settings(
            systems=[
                SystemConfig(
                    id="example-qs-ha",
                    label="ExampleQS HA",
                    truenas=TrueNASConfig(
                        host="https://192.0.2.40",
                        platform="quantastor",
                    ),
                )
            ],
            default_system_id="example-qs-ha",
        )
        history_store = MagicMock()
        history_store.list_history_system_summaries.side_effect = RuntimeError(
            "Traceback: token=history-secret"
        )

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            with patch("admin_service.routes.get_history_store", return_value=history_store):
                with self.assertRaises(HTTPException) as raised:
                    asyncio.run(
                        route.endpoint(
                            payload=HistoryAdoptRequest(
                                source_system_id="qs-cryostorage",
                                target_system_id="example-qs-ha",
                            )
                        )
                    )

        self.assertEqual(raised.exception.status_code, 500)
        self.assertEqual(raised.exception.detail, "Unable to inspect orphaned history; see admin logs.")
        self.assertNotIn("Traceback", str(raised.exception.detail))
        self.assertNotIn("history-secret", str(raised.exception.detail))
        history_store.adopt_system_history.assert_not_called()

    def test_adopt_removed_system_history_route_rehomes_orphaned_history(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/history/adopt-removed-system")
        settings = Settings(
            systems=[
                SystemConfig(
                    id="example-qs-ha",
                    label="ExampleQS HA",
                    truenas=TrueNASConfig(
                        host="https://192.0.2.40",
                        platform="quantastor",
                    ),
                )
            ],
            default_system_id="example-qs-ha",
        )
        history_store = MagicMock()
        history_store.list_history_system_summaries.side_effect = [
            [
                {
                    "system_id": "qs-cryostorage",
                    "system_label": "QS CryoStorage",
                    "tracked_slots": 2,
                    "event_count": 3,
                    "metric_sample_count": 4,
                    "total_rows": 9,
                }
            ],
            [],
        ]
        history_store.adopt_system_history.return_value = {
            "source_system_id": "qs-cryostorage",
            "target_system_id": "example-qs-ha",
            "target_system_label": "ExampleQS HA",
            "tracked_slots": 2,
            "event_count": 3,
            "metric_sample_count": 4,
            "total_rows": 9,
            "slot_state_conflicts": 1,
        }

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            with patch("admin_service.routes.get_history_store", return_value=history_store):
                response = asyncio.run(
                    route.endpoint(
                        payload=HistoryAdoptRequest(
                            source_system_id="qs-cryostorage",
                            target_system_id="example-qs-ha",
                        )
                    )
                )

        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertNotIn("warning", payload)
        self.assertEqual(payload["summary"]["total_rows"], 9)
        self.assertEqual(payload["target_system_id"], "example-qs-ha")
        self.assertEqual(payload["orphaned_systems"], [])
        history_store.adopt_system_history.assert_called_once_with(
            "qs-cryostorage",
            "example-qs-ha",
            target_system_label="ExampleQS HA",
        )

    def test_adoption_rejects_invalid_sources_and_targets_without_mutation(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/history/adopt-removed-system")
        settings = Settings(systems=[SystemConfig(
            id="current-system", label="Current system",
            truenas=TrueNASConfig(host="https://host.example.test", platform="quantastor"),
        )])
        for source_id, target_id in (
            (" ", "current-system"), ("removed-system", " "),
            ("current-system", "current-system"), ("removed-system", "unknown-system"),
            ("not-orphaned", "current-system"),
        ):
            with self.subTest(source=source_id, target=target_id):
                history_store = MagicMock()
                history_store.list_history_system_summaries.return_value = []
                with patch("admin_service.routes.reload_app_settings", return_value=settings), patch(
                    "admin_service.routes.get_history_store", return_value=history_store,
                ), self.assertRaises(HTTPException) as raised:
                    asyncio.run(route.endpoint(payload=HistoryAdoptRequest(
                        source_system_id=source_id, target_system_id=target_id,
                    )))
                self.assertEqual(raised.exception.status_code, 400)
                history_store.adopt_system_history.assert_not_called()

    def test_adoption_success_survives_optional_rescan_failure(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/history/adopt-removed-system")
        orphaned_route = next(route for route in admin_app.routes if route.path == "/api/admin/history/orphaned")
        settings = Settings(systems=[SystemConfig(
            id="current-system", label="Current system",
            truenas=TrueNASConfig(host="https://host.example.test", platform="quantastor"),
        )])
        source = {"system_id": "removed-system", "total_rows": 4}
        committed = {"total_rows": 4, "target_system_id": "current-system"}
        remaining = [{"system_id": "other-removed-system", "total_rows": 2}]
        for error_type in (RuntimeError, ValueError):
            with self.subTest(error_type=error_type):
                history_store = MagicMock()
                history_store.list_history_system_summaries.side_effect = [
                    [source], error_type("synthetic private rescan detail"), remaining,
                ]
                history_store.adopt_system_history.return_value = committed

                async def scenario():
                    response = await route.endpoint(payload=HistoryAdoptRequest(
                        source_system_id="removed-system", target_system_id="current-system",
                    ))
                    refresh = await orphaned_route.endpoint()
                    return response, refresh

                with patch("admin_service.routes.reload_app_settings", return_value=settings), patch(
                    "admin_service.routes.get_history_store", return_value=history_store,
                ):
                    response, refresh = asyncio.run(scenario())
                payload = json.loads(response.body)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["summary"], committed)
                self.assertEqual(payload["source"], source)
                self.assertEqual(payload["target_system_id"], "current-system")
                self.assertNotIn("orphaned_systems", payload)
                self.assertIn("Refresh", payload["warning"])
                self.assertNotIn("synthetic private", json.dumps(payload))
                self.assertEqual(json.loads(refresh.body)["orphaned_systems"], remaining)
                self.assertEqual(history_store.list_history_system_summaries.call_count, 3)
                history_store.adopt_system_history.assert_called_once_with(
                    "removed-system", "current-system", target_system_label="Current system",
                )

    def test_adopt_removed_system_history_route_redacts_adoption_failure_detail(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/history/adopt-removed-system")
        settings = Settings(
            systems=[
                SystemConfig(
                    id="example-qs-ha",
                    label="ExampleQS HA",
                    truenas=TrueNASConfig(
                        host="https://192.0.2.40",
                        platform="quantastor",
                    ),
                )
            ],
            default_system_id="example-qs-ha",
        )
        history_store = MagicMock()
        history_store.list_history_system_summaries.return_value = [
            {
                "system_id": "qs-cryostorage",
                "system_label": "QS CryoStorage",
                "tracked_slots": 2,
                "event_count": 3,
                "metric_sample_count": 4,
                "total_rows": 9,
            }
        ]
        history_store.adopt_system_history.side_effect = RuntimeError("Traceback: token=history-secret")

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            with patch("admin_service.routes.get_history_store", return_value=history_store):
                with self.assertRaises(HTTPException) as raised:
                    asyncio.run(
                        route.endpoint(
                            payload=HistoryAdoptRequest(
                                source_system_id="qs-cryostorage",
                                target_system_id="example-qs-ha",
                            )
                        )
                    )

        self.assertEqual(raised.exception.status_code, 500)
        self.assertEqual(raised.exception.detail, "Unable to adopt removed system history; see admin logs.")
        self.assertNotIn("Traceback", str(raised.exception.detail))
        self.assertNotIn("history-secret", str(raised.exception.detail))

    def test_storage_view_candidate_route_returns_unmapped_inventory_candidates(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/storage-views/candidates")
        settings = Settings(
            systems=[
                SystemConfig(
                    id="archive-core",
                    label="Archive CORE",
                    truenas=TrueNASConfig(
                        host="https://archive-core.local",
                        api_key="token",
                        platform="core",
                    ),
                )
            ],
            default_system_id="archive-core",
        )
        service = MagicMock()
        service.system.id = "archive-core"
        service.get_storage_view_candidates = AsyncMock(
            return_value=[
                {
                    "candidate_id": "SER-NVME-1",
                    "label": "SER-NVME-1",
                    "serial": "SER-NVME-1",
                    "device_names": ["nvd0"],
                    "recommended_binding": {
                        "serials": ["SER-NVME-1"],
                        "pcie_addresses": ["0000:5e:00.0"],
                        "device_names": ["nvd0"],
                    },
                }
            ]
        )
        registry = MagicMock()
        registry.get_service.return_value = service

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            with patch("admin_service.routes.InventoryRegistry", return_value=registry):
                response = asyncio.run(route.endpoint(system_id="archive-core", force=True))

        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["system_id"], "archive-core")
        self.assertEqual(payload["candidates"][0]["serial"], "SER-NVME-1")
        service.get_storage_view_candidates.assert_awaited_once_with(force_refresh=True, target_system_id=None)

    def test_quantastor_node_discovery_route_returns_hardware_backed_nodes(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/system-setup/quantastor-nodes")
        client = AsyncMock()
        client.fetch_all.return_value = TrueNASRawData(
            enclosures=[],
            systems=[
                {"id": "cluster", "name": "Cluster View", "storageSystemClusterId": "cluster-a"},
                {"id": "node-a", "name": "ExampleQS Left", "mainIpAddress": "192.0.2.30", "storageSystemClusterId": "cluster-a"},
                {"id": "node-b", "name": "ExampleQS Right", "managementIpAddress": "192.0.2.31", "storageSystemClusterId": "cluster-a", "isMaster": True},
                {"id": "qs-cryostorage", "name": "QS CryoStorage", "hostname": "198.51.100.130", "storageSystemClusterId": "cluster-a"},
            ],
            disks=[],
            pools=[],
            pool_devices=[],
            ha_groups=[],
            hw_disks=[],
            hw_enclosures=[
                {"id": "enc-a", "storageSystemId": "node-a"},
                {"id": "enc-b", "storageSystemId": "node-b"},
            ],
            disk_temperatures={},
            smart_test_results=[],
        )

        with patch("admin_service.routes.QuantastorRESTClient", return_value=client):
            response = asyncio.run(
                route.endpoint(
                    QuantastorNodeDiscoveryRequest(
                        truenas_host="https://192.0.2.40",
                        api_user="jbodmap",
                        api_password="secret",
                        verify_ssl=False,
                    )
                )
            )

        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual([node["system_id"] for node in payload["nodes"]], ["node-a", "node-b"])
        self.assertEqual(payload["nodes"][1]["host"], "192.0.2.31")

    def test_quantastor_node_discovery_route_fills_hosts_from_rest_gateway_ports(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/system-setup/quantastor-nodes")
        client = AsyncMock()
        client.fetch_all.return_value = TrueNASRawData(
            enclosures=[],
            systems=[
                {"id": "node-a", "name": "ExampleQS Left", "storageSystemClusterId": "cluster-a"},
                {"id": "node-b", "name": "ExampleQS Right", "storageSystemClusterId": "cluster-a"},
                {"id": "helper-vm", "name": "ExampleQS Helper", "storageSystemClusterId": "cluster-a"},
            ],
            disks=[], pools=[], pool_devices=[], ha_groups=[], hw_disks=[],
            hw_enclosures=[{"id": "enc-a", "storageSystemId": "node-a"}, {"id": "enc-b", "storageSystemId": "node-b"}],
            disk_temperatures={}, smart_test_results=[],
        )
        # targetPortEnum through the grid VIP lists every node's ports.
        client.fetch_network_ports.return_value = [
            {"name": "bond0.1338", "storageSystemId": "node-a", "ipAddress": "192.0.2.20", "gateway": None},
            {"name": "eno1", "storageSystemId": "node-a", "ipAddress": "192.0.2.30", "gateway": "192.0.2.1",
             "isVirtualInterface": False},
            {"name": "eno1:gm", "storageSystemId": "node-b", "ipAddress": "192.0.2.40", "gateway": "192.0.2.1",
             "isVirtualInterface": True, "isVirtualPort": True},
            {"name": "bond0.1337:hab0", "storageSystemId": "node-b", "ipAddress": "192.0.2.41", "gateway": "192.0.2.1",
             "isVirtualInterface": True, "isVirtualPort": True},
            {"name": "bond0.1337", "storageSystemId": "node-b", "ipAddress": "192.0.2.31", "gateway": "192.0.2.1",
             "isVirtualInterface": False, "isVirtualPort": True, "isVlan": True},
            {"name": "ens192", "storageSystemId": "helper-vm", "ipAddress": "198.51.100.30", "gateway": "198.51.100.1"},
        ]
        for typed, expected in (({}, ["192.0.2.30", "192.0.2.31"]), ({"node-a": "192.0.2.130"}, ["192.0.2.130", "192.0.2.31"])):
            with self.subTest(typed=typed):
                with patch("admin_service.routes.QuantastorRESTClient", return_value=client):
                    with patch("admin_service.route_support.SSHProbe") as ssh_probe:
                        response = asyncio.run(route.endpoint(QuantastorNodeDiscoveryRequest(
                            truenas_host="https://192.0.2.40", api_user="jbodmap", api_password="secret",
                            verify_ssl=False, ssh_enabled=True, ssh_host="192.0.2.40", ssh_user="jbodmap",
                            ssh_key_path="/run/ssh/id_jbodmap", ssh_strict_host_key_checking=False,
                            ha_nodes=[{"system_id": system_id, "label": label, "host": typed.get(system_id)}
                                      for system_id, label in (("node-a", "ExampleQS Left"), ("node-b", "ExampleQS Right"))],
                        )))
                payload = json.loads(response.body.decode("utf-8"))
                self.assertEqual(response.status_code, 200)
                self.assertEqual([(n["system_id"], n["host"]) for n in payload["nodes"]],
                                 list(zip(["node-a", "node-b"], expected)))
                self.assertFalse(payload["host_discovery"]["attempted"])
                ssh_probe.assert_not_called()

    def test_quantastor_node_discovery_route_fills_hosts_from_ssh_gateway_ports(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/system-setup/quantastor-nodes")
        settings = Settings(ssh=SSHConfig(known_hosts_path="/runtime/data/known_hosts"))
        client = AsyncMock()
        client.fetch_all.return_value = TrueNASRawData(
            enclosures=[],
            systems=[
                {"id": "node-a", "name": "ExampleQS Left", "storageSystemClusterId": "cluster-a"},
                {"id": "node-b", "name": "ExampleQS Right", "storageSystemClusterId": "cluster-a"},
            ],
            disks=[],
            pools=[],
            pool_devices=[],
            ha_groups=[],
            hw_disks=[],
            hw_enclosures=[
                {"id": "enc-a", "storageSystemId": "node-a"},
                {"id": "enc-b", "storageSystemId": "node-b"},
            ],
            disk_temperatures={},
            smart_test_results=[],
        )
        network_ports = json.dumps(
            [
                {
                    "name": "eno1",
                    "storageSystemId": "node-a",
                    "ipAddress": "192.0.2.30",
                    "gateway": "192.0.2.1",
                },
                {
                    "name": "eno1",
                    "storageSystemId": "node-b",
                    "ipAddress": "192.0.2.31",
                    "gateway": "192.0.2.1",
                },
            ]
        )
        probe = MagicMock()
        probe.run_commands = AsyncMock(
            return_value=[
                SSHCommandResult(
                    command="/usr/bin/qs network-port-list --json",
                    ok=True,
                    stdout=network_ports,
                    exit_code=0,
                )
            ]
        )

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            with patch("admin_service.routes.QuantastorRESTClient", return_value=client):
                with patch("admin_service.route_support.SSHProbe", return_value=probe) as ssh_probe:
                    response = asyncio.run(
                        route.endpoint(
                            QuantastorNodeDiscoveryRequest(
                                truenas_host="https://quantastor.example.test",
                                api_user="jbodmap",
                                api_password="secret",
                                verify_ssl=False,
                                ssh_enabled=True,
                                ssh_host="quantastor.example.test",
                                ssh_user="jbodmap",
                                ssh_key_path="/run/ssh/id_jbodmap",
                                ssh_known_hosts_path="/request-selected-known-hosts",
                                ssh_strict_host_key_checking=False,
                                ha_nodes=[
                                    {"system_id": "node-a", "label": "ExampleQS Left", "host": "192.0.2.30"},
                                    {"system_id": "node-b", "label": "ExampleQS Right"},
                                ],
                            )
                        )
                    )

        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual([node["host"] for node in payload["nodes"]], ["192.0.2.30", "192.0.2.31"])
        self.assertTrue(payload["host_discovery"]["ok"])
        self.assertEqual(payload["host_discovery"]["filled_hosts"], 1)
        probe.run_commands.assert_awaited_once()
        self.assertEqual(ssh_probe.call_args.args[0].known_hosts_path, "/runtime/data/known_hosts")

    def test_live_enclosures_route_returns_resolved_profile_info(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/storage-views/live-enclosures")
        settings = Settings(
            systems=[
                SystemConfig(
                    id="archive-core",
                    label="Archive CORE",
                    truenas=TrueNASConfig(
                        host="https://archive-core.local",
                        api_key="token",
                        platform="core",
                    ),
                )
            ],
            default_system_id="archive-core",
        )
        service = MagicMock()
        service.system = settings.systems[0]
        service.system.id = "archive-core"
        service.settings = settings
        service.get_snapshot = AsyncMock(
            return_value=MagicMock(
                enclosures=[
                    EnclosureOption(
                        id="5000c500ee000001",
                        label="Front 24 Bay",
                        name="SES Front 24",
                        rows=6,
                        columns=4,
                        slot_count=24,
                        slot_layout=[[0, 6, 12, 18]],
                    )
                ]
            )
        )
        service.profile_registry.resolve_for_enclosure.return_value = MagicMock(
            id="supermicro-ssg-6048r-front-24",
            label="Supermicro SSG-6048R Front 24",
        )
        registry = MagicMock()
        registry.get_service.return_value = service

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            with patch("admin_service.routes.InventoryRegistry", return_value=registry):
                response = asyncio.run(route.endpoint(system_id="archive-core", force=False))

        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["system_id"], "archive-core")
        self.assertEqual(payload["enclosures"][0]["id"], "5000c500ee000001")
        self.assertEqual(payload["enclosures"][0]["label"], "Front 24 Bay")
        self.assertEqual(payload["enclosures"][0]["profile_id"], "supermicro-ssg-6048r-front-24")
        self.assertEqual(payload["enclosures"][0]["profile_label"], "Supermicro SSG-6048R Front 24")
        service.get_snapshot.assert_awaited_once_with(force_refresh=False, require_discovery=True)

    def test_live_enclosures_route_returns_the_automatic_view_order(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/storage-views/live-enclosures")
        settings = Settings(
            systems=[
                SystemConfig(
                    id="synthetic-system",
                    label="Synthetic system",
                    truenas=TrueNASConfig(host="https://synthetic.example.test", api_key="token", platform="core"),
                )
            ],
            default_system_id="synthetic-system",
        )
        snapshot = MagicMock(
            enclosures=[
                EnclosureOption(id="enc-a", label="Empty shelf", slot_count=24),
                EnclosureOption(id="enc-b", label="Full shelf", slot_count=24),
            ]
        )
        service = MagicMock()
        service.system = settings.systems[0]
        service.settings = settings
        service.get_snapshot = AsyncMock(return_value=snapshot)
        service.get_storage_view_runtime = AsyncMock(
            return_value=MagicMock(view_order=["enclosure:enc-b", "view:boot", "enclosure:enc-a"])
        )
        service.profile_registry.resolve_for_enclosure.return_value = None
        registry = MagicMock()
        registry.get_service.return_value = service

        def call() -> tuple[int, dict]:
            with patch("admin_service.routes.reload_app_settings", return_value=settings):
                with patch("admin_service.routes.InventoryRegistry", return_value=registry):
                    response = asyncio.run(route.endpoint(system_id="synthetic-system", force=False))
            return response.status_code, json.loads(response.body.decode("utf-8"))

        status, payload = call()
        self.assertEqual(status, 200)
        self.assertEqual(payload["automatic_view_order"], ["enclosure:enc-b", "view:boot", "enclosure:enc-a"])
        # The order comes from the snapshot this request already built.
        service.get_storage_view_runtime.assert_awaited_once_with(snapshot=snapshot, ignore_saved_view_order=True)

        service.get_storage_view_runtime = AsyncMock(side_effect=RuntimeError("busy"))
        status, payload = call()
        self.assertEqual(status, 200)
        self.assertIsNone(payload["automatic_view_order"])
        self.assertEqual([item["id"] for item in payload["enclosures"]], ["enc-a", "enc-b"])

    def test_save_profile_route_returns_updated_profile_list(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/profiles" and "POST" in getattr(route, "methods", set()))
        initial_settings = Settings(
            config_file="C:/tmp/config/config.yaml",
            paths=PathConfig(
                mapping_file="C:/tmp/data/slot_mappings.json",
                log_file="C:/tmp/logs/app.log",
                profile_file="C:/tmp/config/profiles.yaml",
                slot_detail_cache_file="C:/tmp/data/slot_detail_cache.json",
            ),
        )
        refreshed_settings = Settings(
            config_file="C:/tmp/config/config.yaml",
            paths=PathConfig(
                mapping_file="C:/tmp/data/slot_mappings.json",
                log_file="C:/tmp/logs/app.log",
                profile_file="C:/tmp/config/profiles.yaml",
                slot_detail_cache_file="C:/tmp/data/slot_detail_cache.json",
            ),
            profiles=[
                EnclosureProfileConfig(
                    id="custom-front-24",
                    label="Custom Front 24",
                    summary="Saved custom front-drive profile.",
                    face_style="front-drive",
                    latch_edge="top",
                    bay_size="2.5",
                    rows=1,
                    columns=24,
                    slot_layout=[list(range(24))],
                )
            ],
        )
        profile_service = MagicMock()
        profile_service.save_profile.return_value = (refreshed_settings.profiles[0], False)
        runtime_service = MagicMock()
        runtime_service.status_payload.return_value = {"available": True, "detail": None, "containers": []}

        with patch("admin_service.routes.reload_app_settings", side_effect=[initial_settings, refreshed_settings]):
            with patch("admin_service.routes.ProfileBuilderService", return_value=profile_service):
                with patch("admin_service.routes.get_runtime_service", return_value=runtime_service):
                    response = asyncio.run(
                        route.endpoint(
                            payload=EnclosureProfileRequest(
                                source_profile_id="generic-front-24-1x24",
                                id="custom-front-24",
                                label="Custom Front 24",
                                summary="Saved custom front-drive profile.",
                                face_style="front-drive",
                                latch_edge="top",
                                bay_size="2.5",
                                rows=1,
                                columns=24,
                                slot_count=24,
                            )
                        )
                    )

        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["profile"]["id"], "custom-front-24")
        self.assertFalse(payload["updated_existing"])
        self.assertIn("custom-front-24", [profile["id"] for profile in payload["profiles"]])
        runtime_service.mark_restart_required.assert_not_called()
        self.assertEqual(payload["restart_required"], [])
        self.assertTrue(payload["detail"].endswith("The main UI applies it when it next handles a page or API request; no restart needed."))

    def test_delete_profile_route_returns_updated_profile_list(self) -> None:
        route = next(
            route
            for route in admin_app.routes
            if route.path == "/api/admin/profiles/{profile_id}" and "DELETE" in getattr(route, "methods", set())
        )
        initial_settings = Settings(
            config_file="C:/tmp/config/config.yaml",
            paths=PathConfig(
                mapping_file="C:/tmp/data/slot_mappings.json",
                log_file="C:/tmp/logs/app.log",
                profile_file="C:/tmp/config/profiles.yaml",
                slot_detail_cache_file="C:/tmp/data/slot_detail_cache.json",
            ),
            profiles=[
                EnclosureProfileConfig(
                    id="custom-front-24",
                    label="Custom Front 24",
                    summary="Saved custom front-drive profile.",
                    face_style="front-drive",
                    latch_edge="top",
                    bay_size="2.5",
                    rows=1,
                    columns=24,
                    slot_layout=[list(range(24))],
                )
            ],
        )
        refreshed_settings = Settings(
            config_file="C:/tmp/config/config.yaml",
            paths=PathConfig(
                mapping_file="C:/tmp/data/slot_mappings.json",
                log_file="C:/tmp/logs/app.log",
                profile_file="C:/tmp/config/profiles.yaml",
                slot_detail_cache_file="C:/tmp/data/slot_detail_cache.json",
            ),
        )
        profile_service = MagicMock()
        profile_service.delete_profile.return_value = "Custom Front 24"
        runtime_service = MagicMock()
        runtime_service.status_payload.return_value = {"available": True, "detail": None, "containers": []}

        with patch("admin_service.routes.reload_app_settings", side_effect=[initial_settings, refreshed_settings]):
            with patch("admin_service.routes.ProfileBuilderService", return_value=profile_service):
                with patch("admin_service.routes.get_runtime_service", return_value=runtime_service):
                    response = asyncio.run(route.endpoint(profile_id="custom-front-24"))

        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["deleted_label"], "Custom Front 24")
        self.assertNotIn("custom-front-24", [profile["id"] for profile in payload["profiles"]])
        runtime_service.mark_restart_required.assert_not_called()
        self.assertEqual(payload["restart_required"], [])
        self.assertTrue(payload["detail"].endswith("The main UI applies it when it next handles a page or API request; no restart needed."))

    def test_sudoers_preview_route_returns_exact_rendered_content(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/system-setup/sudoers-preview")

        response = asyncio.run(
            route.endpoint(
                SystemSetupSudoPreviewRequest(
                    platform="scale",
                    service_user="jbodmap",
                    install_sudo_rules=True,
                    sudo_commands=[
                        "/usr/sbin/zpool status -gP",
                        "sudo -n /usr/bin/sg_ses -p aes /dev/sg26",
                        "sudo -n /usr/bin/sg_ses -p ec /dev/sg37",
                        "sudo -n /usr/bin/sg_ses --join --filter /dev/sg26",
                        "sudo -n /usr/bin/custom-reader --label synthetic-preview-marker",
                    ],
                )
            )
        )
        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["enabled"])
        self.assertFalse(payload["write_commands_included"])
        self.assertEqual(payload["filename"], "midclt user.update USER_ID")
        self.assertEqual(payload["path_candidates"], [])
        self.assertIn("sudo_commands_nopasswd", payload["content"])
        self.assertIn("/usr/bin/sg_ses ^-p aes /dev/sg[0-9]+$", payload["content"])
        self.assertIn("/usr/bin/sg_ses ^-p ec /dev/sg[0-9]+$", payload["content"])
        self.assertIn("/usr/bin/sg_ses ^--join --filter /dev/sg[0-9]+$", payload["content"])
        self.assertNotIn("--set=ident", payload["content"])
        self.assertNotIn("--clear=ident", payload["content"])
        self.assertNotIn("disk.sync_all", payload["content"])
        self.assertNotIn("/usr/sbin/zpool status -gP", payload["content"])
        self.assertEqual(payload["dropped_command_names"], ["custom-reader"])
        self.assertNotIn("synthetic-preview-marker", json.dumps(payload))

    def test_sudoers_preview_route_adds_write_commands_only_on_opt_in(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/system-setup/sudoers-preview")
        response = asyncio.run(
            route.endpoint(
                SystemSetupSudoPreviewRequest(
                    platform="scale",
                    service_user="jbodmap",
                    install_sudo_rules=True,
                    allow_write_commands=True,
                )
            )
        )
        payload = json.loads(response.body.decode("utf-8"))

        self.assertTrue(payload["write_commands_included"])
        self.assertIn("--set=ident", payload["content"])
        self.assertIn("--clear=ident", payload["content"])
        self.assertIn("/usr/bin/midclt call disk.sync_all", payload["content"])
        self.assertNotIn("NOPASSWD: ALL", payload["content"])

    def test_sudoers_preview_route_includes_core_mprutil_topology_rules(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/system-setup/sudoers-preview")

        response = asyncio.run(
            route.endpoint(
                SystemSetupSudoPreviewRequest(
                    platform="core",
                    service_user="jbodmap",
                    install_sudo_rules=True,
                    sudo_commands=[
                        "sudo -n /usr/sbin/sesutil show",
                        "sudo -n /usr/sbin/mprutil -u 1 show expanders",
                    ],
                )
            )
        )
        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["filename"], "midclt user.update USER_ID")
        self.assertEqual(payload["path_candidates"], [])
        self.assertIn("TrueNAS CORE bootstrap runs this same one-line middleware command", payload["detail"])
        self.assertIn("midclt call user.update USER_ID", payload["content"])
        self.assertNotIn("Cmnd_Alias", payload["content"])
        command_tokens = shlex.split(payload["content"].strip())
        command_payload = json.loads(command_tokens[-1])
        self.assertIn("/usr/sbin/mprutil show adapters", command_payload["sudo_commands"])
        self.assertIn("/usr/sbin/mprutil ^-u [0-9]+ show expanders$", command_payload["sudo_commands"])
        self.assertIn("/usr/local/sbin/dmidecode -t slot", command_payload["sudo_commands"])
        self.assertIn("/usr/bin/tail -n 4000 /var/log/messages", command_payload["sudo_commands"])
        self.assertNotIn("/usr/sbin/mprutil -u 1 show expanders", command_payload["sudo_commands"])
        self.assertNotIn("/usr/sbin/mprutil *", command_payload["sudo_commands"])

    def test_sudoers_preview_route_handles_disabled_rules(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/system-setup/sudoers-preview")

        response = asyncio.run(
            route.endpoint(
                SystemSetupSudoPreviewRequest(
                    platform="core",
                    service_user="readonly",
                    install_sudo_rules=False,
                    sudo_commands=["sudo -n /usr/sbin/sesutil show"],
                )
            )
        )
        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["enabled"])
        self.assertEqual(payload["filename"], "midclt user.update USER_ID")
        self.assertIn("skip running", payload["detail"])
        self.assertIn("# CORE midclt permission update disabled", payload["content"])

    def test_sudoers_preview_route_disables_esxi_bootstrap_flow(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/system-setup/sudoers-preview")

        response = asyncio.run(
            route.endpoint(
                SystemSetupSudoPreviewRequest(
                    platform="esxi",
                    service_user="root",
                    install_sudo_rules=True,
                    sudo_commands=[],
                )
            )
        )
        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["enabled"])
        self.assertEqual(payload["filename"], "truenas-jbod-ui-root")
        self.assertIn("does not use the Linux one-time bootstrap or sudoers flow", payload["detail"])
        self.assertIn("# VMware ESXi does not use the Linux sudoers/bootstrap flow.", payload["content"])

    def _saved_sudo_command_settings(self, config_file: Path) -> Settings:
        return Settings(
            config_file=str(config_file),
            systems=[
                SystemConfig(
                    id="saved-scale",
                    label="Saved SCALE",
                    truenas=TrueNASConfig(host="https://saved.example.test", platform="scale"),
                    ssh=SSHConfig(
                        enabled=True,
                        host="saved.example.test",
                        user="jbodmap",
                        commands=[
                            "/usr/sbin/zpool status -gP",
                            "sudo -n /usr/sbin/smartctl -a /dev/sda",
                        ],
                    ),
                )
            ],
        )

    def test_sudoers_preview_route_resolves_saved_sudo_commands_from_source_system(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/system-setup/sudoers-preview")
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = self._saved_sudo_command_settings(Path(temp_dir) / "config" / "config.yaml")
            with patch("admin_service.routes.reload_app_settings", return_value=settings):
                response = asyncio.run(
                    route.endpoint(
                        SystemSetupSudoPreviewRequest(
                            platform="scale",
                            service_user="jbodmap",
                            install_sudo_rules=True,
                            sudo_commands=[],
                            ssh_commands_source_system_id="saved-scale",
                        )
                    )
                )
        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["enabled"])
        self.assertNotIn("/usr/sbin/smartctl -a /dev/sda", payload["content"])
        self.assertIn("/usr/sbin/smartctl ^-x /dev/", payload["content"])
        self.assertNotIn("/usr/sbin/zpool status -gP", payload["content"])
        # Unknown saved sudo lines are dropped; bounded platform reads remain.
        self.assertNotIn("/usr/bin/sg_ses -p aes /dev/sg*", payload["content"])

    def test_sudoers_preview_route_rejects_credential_shaped_saved_commands(self) -> None:
        marker = "synthetic-preview-credential-marker"
        route = next(route for route in admin_app.routes if route.path == "/api/admin/system-setup/sudoers-preview")
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = Settings(
                config_file=str(Path(temp_dir) / "config" / "config.yaml"),
                systems=[
                    SystemConfig(
                        id="saved-scale",
                        truenas=TrueNASConfig(host="https://saved.example.test", platform="scale"),
                        ssh=SSHConfig(
                            enabled=True,
                            host="saved.example.test",
                            user="jbodmap",
                            commands=[f"sudo -n /usr/bin/synthetic-tool --token {marker}"],
                        ),
                    )
                ],
            )
            with patch("admin_service.routes.reload_app_settings", return_value=settings):
                with self.assertRaises(HTTPException) as context:
                    asyncio.run(
                        route.endpoint(
                            SystemSetupSudoPreviewRequest(
                                platform="scale",
                                service_user="jbodmap",
                                install_sudo_rules=True,
                                sudo_commands=[],
                                ssh_commands_source_system_id="saved-scale",
                            )
                        )
                    )

        self.assertEqual(context.exception.status_code, 400)
        self.assertNotIn(marker, str(context.exception.detail))
        self.assertIn("credential-shaped", str(context.exception.detail))

    def test_sudoers_preview_route_rejects_an_unknown_saved_command_source(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/system-setup/sudoers-preview")
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = self._saved_sudo_command_settings(Path(temp_dir) / "config" / "config.yaml")
            with patch("admin_service.routes.reload_app_settings", return_value=settings):
                with self.assertRaises(HTTPException) as context:
                    asyncio.run(
                        route.endpoint(
                            SystemSetupSudoPreviewRequest(
                                platform="scale",
                                service_user="jbodmap",
                                install_sudo_rules=True,
                                sudo_commands=[],
                                ssh_commands_source_system_id="removed-system",
                            )
                        )
                    )

        self.assertEqual(context.exception.status_code, 400)
        self.assertIn("saved SSH command list is unavailable", str(context.exception.detail))

    def test_bootstrap_route_resolves_saved_sudo_commands_from_source_system(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/system-setup/bootstrap")
        remote_commands: list[str] = []

        from tests.account_bootstrap_fixture import FakeProbe, SYNTHETIC_PUBLIC_KEY

        class RecordingProbe(FakeProbe):
            def run_command_sync(self, command: str, *, stdin_data: str | None = None) -> SSHCommandResult:
                remote_commands.append(f"{command}\n{stdin_data or ''}")
                return SSHCommandResult(
                    command=command,
                    ok=True,
                    stdout="BOOTSTRAP_SERVICE_USER=jbodmap\n",
                    stderr="",
                    exit_code=0,
                )

        def make_service(config_path: str, **kwargs: object) -> ServiceAccountBootstrapService:
            return ServiceAccountBootstrapService(config_path, probe_factory=RecordingProbe, **kwargs)

        with tempfile.TemporaryDirectory() as temp_dir:
            config_file = Path(temp_dir) / "config" / "config.yaml"
            config_file.parent.mkdir(parents=True)
            settings = self._saved_sudo_command_settings(config_file)
            with (
                patch("admin_service.routes.reload_app_settings", return_value=settings),
                patch("admin_service.routes.ServiceAccountBootstrapService", side_effect=make_service),
            ):
                response = asyncio.run(
                    route.endpoint(
                        SystemSetupBootstrapRequest(
                            platform="scale",
                            host="saved.example.test",
                            bootstrap_user="root",
                            bootstrap_password="one-time-secret",
                            service_user="jbodmap",
                            service_public_key=SYNTHETIC_PUBLIC_KEY,
                            install_sudo_rules=True,
                            sudo_commands=[],
                            ssh_commands_source_system_id="saved-scale",
                        )
                    )
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(remote_commands), 1)
        installed = remote_commands[0].split("midclt_payload=", 1)[1]
        self.assertNotIn("/usr/sbin/smartctl -a /dev/sda", installed)
        self.assertIn("/usr/sbin/smartctl ^-x /dev/", installed)
        self.assertNotIn("/usr/sbin/zpool status -gP", installed)
        self.assertNotIn("/usr/bin/sg_ses -p aes /dev/sg*", installed)

    def test_saved_sudo_commands_are_sanitized_like_request_supplied_commands(self) -> None:
        # An over-long saved line must go through the same request-model validator (per-item
        # 1024-character cap) as a command typed into the editor, so both paths render alike.
        long_command = "sudo -n /usr/sbin/smartctl -a /dev/sda --marker-" + ("x" * 1200)
        preview_route = next(
            route for route in admin_app.routes if route.path == "/api/admin/system-setup/sudoers-preview"
        )
        bootstrap_route = next(
            route for route in admin_app.routes if route.path == "/api/admin/system-setup/bootstrap"
        )
        settings = Settings(
            config_file="C:/tmp/config/config.yaml",
            systems=[
                SystemConfig(
                    id="saved-scale",
                    truenas=TrueNASConfig(host="https://saved.example.test", platform="scale"),
                    ssh=SSHConfig(enabled=True, host="saved.example.test", user="jbodmap", commands=[long_command]),
                )
            ],
        )
        expected_commands = SystemSetupBootstrapRequest(
            platform="scale",
            host="saved.example.test",
            bootstrap_user="root",
            bootstrap_password="one-time-secret",
            service_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyOnly saved-test",
            sudo_commands=[long_command],
        ).sudo_commands
        self.assertEqual(len(expected_commands[0]), 1024)

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            from_saved = asyncio.run(
                preview_route.endpoint(
                    SystemSetupSudoPreviewRequest(
                        platform="scale",
                        service_user="jbodmap",
                        install_sudo_rules=True,
                        sudo_commands=[],
                        ssh_commands_source_system_id="saved-scale",
                    )
                )
            )
        from_request = asyncio.run(
            preview_route.endpoint(
                SystemSetupSudoPreviewRequest(
                    platform="scale",
                    service_user="jbodmap",
                    install_sudo_rules=True,
                    sudo_commands=[long_command],
                )
            )
        )
        self.assertEqual(
            json.loads(from_saved.body.decode("utf-8"))["content"],
            json.loads(from_request.body.decode("utf-8"))["content"],
        )

        received: list[SystemSetupBootstrapRequest] = []

        class RecordingBootstrapService:
            def __init__(self, config_path: str, *, known_hosts_path: str | None = None) -> None:
                self.config_path = config_path
                self.known_hosts_path = known_hosts_path

            def bootstrap_service_account(self, payload: SystemSetupBootstrapRequest) -> dict[str, object]:
                received.append(payload)
                return {"ok": True}

        with (
            patch("admin_service.routes.reload_app_settings", return_value=settings),
            patch("admin_service.routes.ServiceAccountBootstrapService", RecordingBootstrapService),
        ):
            response = asyncio.run(
                bootstrap_route.endpoint(
                    SystemSetupBootstrapRequest(
                        platform="scale",
                        host="saved.example.test",
                        bootstrap_user="root",
                        bootstrap_password="one-time-secret",
                        service_user="jbodmap",
                        service_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyOnly saved-test",
                        install_sudo_rules=True,
                        sudo_commands=[],
                        ssh_commands_source_system_id="saved-scale",
                    )
                )
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0].sudo_commands, expected_commands)
        self.assertEqual(received[0].bootstrap_password, "one-time-secret")

    def test_bootstrap_route_rejects_esxi_platform(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/system-setup/bootstrap")
        settings = Settings(config_file="C:/tmp/config/config.yaml")

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            with self.assertRaises(HTTPException) as context:
                asyncio.run(
                    route.endpoint(
                        SystemSetupBootstrapRequest(
                            platform="esxi",
                            host="198.51.100.120",
                            bootstrap_user="root",
                            bootstrap_password="secret",
                            service_user="root",
                            service_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyOnly esxi-test",
                            install_sudo_rules=False,
                        )
                    )
                )

        self.assertEqual(context.exception.status_code, 400)
        self.assertIn("does not use the Linux one-time bootstrap or sudoers flow", str(context.exception.detail))

    def test_esxi_host_prep_upload_route_stages_raw_body_and_returns_packages(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/esxi-host-prep/upload")
        request, receive_probe = make_streaming_request(
            [b"storcli-", b"bytes"],
            content_length=len(b"storcli-bytes"),
        )
        request.body = AsyncMock(side_effect=AssertionError("request.body() must not be used"))
        host_prep_service = MagicMock()
        reservation = SimpleNamespace(
            token="a" * 32,
            max_bytes=len(b"storcli-bytes"),
            workspace_prefix="truenas-jbod-ui-host-prep-upload-" + ("a" * 32) + "-",
        )
        host_prep_service.reserve_stage_upload.return_value = nullcontext(reservation)
        host_prep_service.stage_reserved_package.return_value = {
            "token": "storcli-1",
            "filename": "BCM-vmware-storcli64.zip",
        }
        host_prep_service.list_staged_packages.return_value = [
            host_prep_service.stage_reserved_package.return_value
        ]

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "host-prep-upload"
            workspace.mkdir()
            with patch("admin_service.route_support.tempfile.mkdtemp", return_value=str(workspace)):
                with patch("admin_service.routes.get_esxi_host_prep_service", return_value=host_prep_service):
                    response = asyncio.run(route.endpoint(request=request, filename="BCM-vmware-storcli64.zip"))
            self.assertFalse(workspace.exists())

        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["package"]["token"], "storcli-1")
        self.assertEqual(payload["packages"][0]["filename"], "BCM-vmware-storcli64.zip")
        self.assertEqual(receive_probe.call_count, 2)
        request.body.assert_not_called()
        host_prep_service.reserve_stage_upload.assert_called_once_with(len(b"storcli-bytes"))
        host_prep_service.stage_reserved_package.assert_called_once_with(
            reservation,
            "BCM-vmware-storcli64.zip",
            b"storcli-bytes",
        )

    def test_esxi_host_prep_upload_removes_its_spool_before_quota_accounting(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/esxi-host-prep/upload")
        request, _ = make_streaming_request([b"payload"], content_length=7)

        with tempfile.TemporaryDirectory() as temp_dir:
            host_prep_service = ESXiHostPrepService(
                temp_dir,
                max_staged_packages=1,
                max_staged_bytes=7,
            )
            with patch(
                "admin_service.routes.get_esxi_host_prep_service",
                return_value=host_prep_service,
            ):
                response = asyncio.run(
                    route.endpoint(request=request, filename="vendor.vib")
                )

            payload = json.loads(response.body.decode("utf-8"))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(payload["package"]["size_bytes"], 7)
            self.assertEqual(
                [path.name for path in Path(temp_dir).iterdir()],
                [payload["package"]["token"]],
            )

    def test_esxi_host_prep_upload_cancellation_retains_reservation_until_spool_read_finishes(
        self,
    ) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/esxi-host-prep/upload")

        async def exercise() -> None:
            with tempfile.TemporaryDirectory() as temp_dir:
                service = ESXiHostPrepService(
                    temp_dir,
                    max_staged_packages=1,
                    max_staged_bytes=7,
                )
                request, _ = make_streaming_request([b"payload"], content_length=7)
                read_entered = threading.Event()
                read_release = threading.Event()
                read_finished = threading.Event()

                def blocking_read(path: Path) -> bytes:
                    try:
                        with path.open("rb") as source:
                            read_entered.set()
                            if not read_release.wait(timeout=5):
                                raise AssertionError("Timed out waiting to release spool read")
                            return source.read()
                    finally:
                        read_finished.set()

                with (
                    patch("admin_service.routes.get_esxi_host_prep_service", return_value=service),
                    patch.object(Path, "read_bytes", blocking_read),
                ):
                    task = asyncio.create_task(
                        route.endpoint(request=request, filename="vendor.vib")
                    )
                    self.assertTrue(await asyncio.to_thread(read_entered.wait, 5))
                    for _ in range(2):
                        task.cancel()
                        event_loop_turn = asyncio.Event()
                        asyncio.get_running_loop().call_soon(event_loop_turn.set)
                        await event_loop_turn.wait()
                    try:
                        with service.reserve_stage_upload(7):
                            acquired_while_read_running = True
                    except HostPrepStagingQuotaError:
                        acquired_while_read_running = False
                    finally:
                        read_release.set()

                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    self.assertTrue(await asyncio.to_thread(read_finished.wait, 5))

                self.assertFalse(acquired_while_read_running)

        asyncio.run(exercise())

    def test_esxi_host_prep_upload_cancellation_retains_reservation_until_stage_finishes(
        self,
    ) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/esxi-host-prep/upload")

        async def exercise() -> None:
            with tempfile.TemporaryDirectory() as temp_dir:
                service = ESXiHostPrepService(
                    temp_dir,
                    max_staged_packages=1,
                    max_staged_bytes=7,
                )
                request, _ = make_streaming_request([b"payload"], content_length=7)
                stage_entered = threading.Event()
                stage_release = threading.Event()
                stage_worker_finished = threading.Event()
                real_mkdir = Path.mkdir
                real_stage_reserved_package = service.stage_reserved_package

                def blocking_package_mkdir(path: Path, *args: Any, **kwargs: Any) -> None:
                    if path.parent == service.work_root and path.name.endswith("-package"):
                        stage_entered.set()
                        if not stage_release.wait(timeout=5):
                            raise AssertionError("Timed out waiting to release staged package")
                    real_mkdir(path, *args, **kwargs)

                def tracked_stage_reserved_package(*args: Any, **kwargs: Any) -> dict[str, Any]:
                    try:
                        return real_stage_reserved_package(*args, **kwargs)
                    finally:
                        stage_worker_finished.set()

                with (
                    patch("admin_service.routes.get_esxi_host_prep_service", return_value=service),
                    patch.object(Path, "mkdir", blocking_package_mkdir),
                    patch.object(
                        service,
                        "stage_reserved_package",
                        tracked_stage_reserved_package,
                    ),
                ):
                    task = asyncio.create_task(
                        route.endpoint(request=request, filename="vendor.vib")
                    )
                    self.assertTrue(await asyncio.to_thread(stage_entered.wait, 5))
                    for _ in range(2):
                        task.cancel()
                        event_loop_turn = asyncio.Event()
                        asyncio.get_running_loop().call_soon(event_loop_turn.set)
                        await event_loop_turn.wait()
                    try:
                        with service.reserve_stage_upload(7):
                            acquired_while_stage_running = True
                    except HostPrepStagingQuotaError:
                        acquired_while_stage_running = False
                    finally:
                        stage_release.set()

                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    self.assertTrue(await asyncio.to_thread(stage_worker_finished.wait, 5))

                self.assertFalse(acquired_while_stage_running)
                self.assertEqual(len(service.list_staged_packages()), 1)

        asyncio.run(exercise())

    def test_esxi_host_prep_upload_rejects_declared_oversize_without_reading_stream(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/esxi-host-prep/upload")
        request, receive_probe = make_streaming_request(
            [b"ignored"],
            content_length=MAX_UPLOAD_BYTES + 1,
        )
        host_prep_service = MagicMock()
        host_prep_service.stage_package.return_value = {
            "token": "should-not-stage",
            "filename": "BCM-vmware-storcli64.zip",
        }
        host_prep_service.list_staged_packages.return_value = []

        with patch("admin_service.route_support.tempfile.mkdtemp") as make_workspace:
            with patch("admin_service.routes.get_esxi_host_prep_service", return_value=host_prep_service) as get_service:
                with self.assertRaises(HTTPException) as raised:
                    asyncio.run(route.endpoint(request=request, filename="BCM-vmware-storcli64.zip"))

        self.assertEqual(raised.exception.status_code, 413)
        self.assertEqual(
            raised.exception.detail,
            "ESXi host-prep upload request body is too large.",
        )
        receive_probe.assert_not_called()
        make_workspace.assert_not_called()
        get_service.assert_not_called()
        host_prep_service.stage_package.assert_not_called()

    def test_esxi_host_prep_upload_maps_quota_failure_to_generic_insufficient_storage(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/esxi-host-prep/upload")
        request, _ = make_streaming_request([b"payload"], content_length=7)
        host_prep_service = MagicMock()
        reservation = SimpleNamespace(
            token="b" * 32,
            max_bytes=7,
            workspace_prefix="truenas-jbod-ui-host-prep-upload-" + ("b" * 32) + "-",
        )
        host_prep_service.reserve_stage_upload.return_value = nullcontext(reservation)
        host_prep_service.stage_reserved_package.side_effect = HostPrepStagingQuotaError(
            "private staging path and quota values"
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "host-prep-upload"
            workspace.mkdir()
            with (
                patch("admin_service.route_support.tempfile.mkdtemp", return_value=str(workspace)),
                patch("admin_service.routes.get_esxi_host_prep_service", return_value=host_prep_service),
                self.assertRaises(HTTPException) as raised,
            ):
                asyncio.run(route.endpoint(request=request, filename="vendor.vib"))
            self.assertFalse(workspace.exists())

        self.assertEqual(raised.exception.status_code, 507)
        self.assertEqual(
            raised.exception.detail,
            "ESXi host-prep staging capacity is unavailable.",
        )
        self.assertNotIn("private", str(raised.exception.detail))

    def test_esxi_host_prep_upload_rejects_full_quota_before_reading_stream(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/esxi-host-prep/upload")
        request, receive_probe = make_streaming_request([b"x"], content_length=1)

        with tempfile.TemporaryDirectory() as temp_dir:
            host_prep_service = ESXiHostPrepService(
                temp_dir,
                max_staged_packages=1,
                max_staged_bytes=7,
            )
            host_prep_service.stage_package("existing.vib", b"payload")
            with (
                patch("admin_service.routes.get_esxi_host_prep_service", return_value=host_prep_service),
                self.assertRaises(HTTPException) as raised,
            ):
                asyncio.run(route.endpoint(request=request, filename="blocked.vib"))

        self.assertEqual(raised.exception.status_code, 507)
        self.assertEqual(
            raised.exception.detail,
            "ESXi host-prep staging capacity is unavailable.",
        )
        receive_probe.assert_not_called()

    def test_esxi_host_prep_chunked_upload_reserves_full_request_limit(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/esxi-host-prep/upload")
        request, receive_probe = make_streaming_request([b"x"])

        with tempfile.TemporaryDirectory() as temp_dir:
            host_prep_service = ESXiHostPrepService(
                temp_dir,
                max_staged_packages=1,
                max_staged_bytes=7,
            )
            with (
                patch("admin_service.routes.get_esxi_host_prep_service", return_value=host_prep_service),
                self.assertRaises(HTTPException) as raised,
            ):
                asyncio.run(route.endpoint(request=request, filename="blocked.vib"))

        self.assertEqual(raised.exception.status_code, 507)
        self.assertEqual(
            raised.exception.detail,
            "ESXi host-prep staging capacity is unavailable.",
        )
        receive_probe.assert_not_called()

    def test_esxi_host_prep_install_route_returns_install_status_payload(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/esxi-host-prep/install")
        settings = Settings(ssh=SSHConfig(known_hosts_path="/runtime/data/known_hosts"))
        host_prep_service = MagicMock()
        host_prep_service.install_package.return_value = {
            "ok": False,
            "detail": "StorCLI is installed, but no compatible MegaRAID controller is currently visible to it on this ESXi host.",
            "remote_path": "/tmp/truenas-jbod-ui-storcli.zip",
            "install_result": {"operation": "install_package", "ok": False, "exit_code": 1, "reason": "ssh_command_failed"},
            "verification": {"summary": {"controller_visible": False, "controller_count": 0}},
            "cleanup_result": {"operation": "cleanup_package", "ok": True, "exit_code": 0, "reason": None},
        }
        host_prep_service.list_staged_packages.return_value = [
            {"token": "a" * 32, "filename": "BCM-vmware-storcli64.zip"}
        ]

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            with patch("admin_service.routes.get_esxi_host_prep_service", return_value=host_prep_service):
                response = asyncio.run(
                    route.endpoint(
                        payload=ESXiHostPrepInstallRequest(
                            host="192.0.2.121",
                            user="root",
                            password="secret",
                            known_hosts_path="/request-selected-known-hosts",
                            strict_host_key_checking=False,
                            upload_token="a" * 32,
                        )
                    )
                )

        payload = json.loads(response.body.decode("utf-8"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["install_ok"])
        self.assertIn("no compatible MegaRAID controller", payload["detail"])
        self.assertEqual(payload["packages"][0]["token"], "a" * 32)
        self.assertEqual(
            host_prep_service.install_package.call_args.kwargs["known_hosts_path"],
            "/runtime/data/known_hosts",
        )

    def test_system_setup_request_preserves_distinct_quantastor_label_only_nodes(self) -> None:
        payload = SystemSetupRequest(
            label="Quantastor HA",
            platform="quantastor",
            truenas_host="https://192.0.2.30",
            ha_enabled=True,
            ha_nodes=[
                {"label": "Node Alpha"},
                {"label": "Node Beta"},
            ],
        )

        self.assertEqual(
            [node.label for node in payload.ha_nodes],
            ["Node Alpha", "Node Beta"],
        )

    def test_esxi_host_prep_route_resolves_saved_password_sentinel(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/esxi-host-prep/install")
        settings = Settings(
            systems=[
                SystemConfig(
                    id="saved-esxi",
                    label="Saved ESXi",
                    truenas=TrueNASConfig(host="192.0.2.25", platform="esxi"),
                    ssh=SSHConfig(
                        enabled=True,
                        host="192.0.2.25",
                        user="root",
                        password=MARKER_ALPHA,
                        known_hosts_path="/app/data/known_hosts",
                        timeout_seconds=240,
                    ),
                )
            ]
        )
        host_prep_service = MagicMock()
        host_prep_service.install_package.return_value = {"ok": True, "detail": "installed"}
        host_prep_service.list_staged_packages.return_value = []

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            with patch("admin_service.routes.get_esxi_host_prep_service", return_value=host_prep_service):
                asyncio.run(
                    route.endpoint(
                        payload=ESXiHostPrepInstallRequest(
                            system_id="saved-esxi",
                            host="192.0.2.25",
                            user="root",
                            password=PRESERVE_SECRET_SENTINEL,
                            timeout_seconds=240,
                            upload_token="a" * 32,
                        )
                    )
                )

        install_payload = host_prep_service.install_package.call_args.args[0]
        self.assertEqual(install_payload.password, MARKER_ALPHA)
        self.assertEqual(install_payload.timeout_seconds, 240)

    def test_esxi_host_prep_rejects_saved_password_for_different_endpoint(self) -> None:
        route = next(route for route in admin_app.routes if route.path == "/api/admin/esxi-host-prep/install")
        settings = Settings(
            systems=[
                SystemConfig(
                    id="saved-esxi",
                    label="Saved ESXi",
                    truenas=TrueNASConfig(host="192.0.2.25", platform="esxi"),
                    ssh=SSHConfig(
                        enabled=True,
                        host="192.0.2.25",
                        user="root",
                        password=MARKER_ALPHA,
                    ),
                )
            ]
        )
        host_prep_service = MagicMock()

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            with patch("admin_service.routes.get_esxi_host_prep_service", return_value=host_prep_service):
                with self.assertRaises(HTTPException) as captured:
                    asyncio.run(
                        route.endpoint(
                            payload=ESXiHostPrepInstallRequest(
                                system_id="saved-esxi",
                                host="198.51.100.25",
                                user="root",
                                password=PRESERVE_SECRET_SENTINEL,
                                upload_token="a" * 32,
                            )
                        )
                    )

        self.assertEqual(captured.exception.status_code, 400)
        host_prep_service.install_package.assert_not_called()

    def test_quantastor_discovery_route_resolves_saved_secret_sentinels(self) -> None:
        route = next(
            route
            for route in admin_app.routes
            if route.path == "/api/admin/system-setup/quantastor-nodes"
        )
        settings = Settings(
            systems=[
                SystemConfig(
                    id="saved-quantastor",
                    label="Saved Quantastor",
                    truenas=TrueNASConfig(
                        host="https://192.0.2.30",
                        platform="quantastor",
                        api_user="admin",
                        api_password=MARKER_ALPHA,
                        verify_ssl=True, tls_ca_bundle_path="saved.pem", tls_pin_leaf=True,
                    ),
                    ssh=SSHConfig(
                        enabled=True,
                        host="192.0.2.31",
                        user="svc",
                        password=MARKER_BRAVO,
                        known_hosts_path="/app/data/known_hosts",
                        timeout_seconds=45,
                    ),
                )
            ]
        )
        client = MagicMock()
        client.fetch_all = AsyncMock(return_value=SimpleNamespace())
        client.fetch_network_ports = AsyncMock(return_value=[])
        enrich = AsyncMock(return_value={"attempted": False, "ok": True})

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            with patch("admin_service.routes.QuantastorRESTClient", return_value=client) as client_factory:
                with patch("admin_service.routes.serialize_quantastor_nodes", return_value=[]):
                    with patch("admin_service.routes.enrich_quantastor_nodes_from_ssh", enrich):
                        asyncio.run(
                            route.endpoint(
                                QuantastorNodeDiscoveryRequest(
                                    system_id="saved-quantastor",
                                    truenas_host="https://192.0.2.30",
                                    api_user="admin",
                                    api_password=PRESERVE_SECRET_SENTINEL,
                                    verify_ssl=True, tls_ca_bundle_path="saved.pem",
                                    ssh_enabled=True,
                                    ssh_host="192.0.2.31",
                                    ssh_user="svc",
                                    ssh_password=PRESERVE_SECRET_SENTINEL,
                                    ssh_timeout_seconds=45,
                                )
                            )
                        )

        api_config = client_factory.call_args.args[0]
        discovery_payload = enrich.call_args.args[0]
        self.assertEqual(api_config.api_password, MARKER_ALPHA)
        self.assertTrue(api_config.tls_pin_leaf)
        self.assertEqual(discovery_payload.ssh_password, MARKER_BRAVO)
        self.assertEqual(discovery_payload.ssh_timeout_seconds, 45)

    def test_quantastor_discovery_rejects_preserved_ssh_password_for_caller_supplied_ha_destination(self) -> None:
        route = next(
            route
            for route in admin_app.routes
            if route.path == "/api/admin/system-setup/quantastor-nodes"
        )
        settings = Settings(
            systems=[
                SystemConfig(
                    id="saved-quantastor",
                    truenas=TrueNASConfig(
                        host="https://saved-api.example.test",
                        platform="quantastor",
                        api_user="saved-api-operator",
                        api_password="SYNTHETIC-SAVED-API-PASSWORD-362",
                    ),
                    ssh=SSHConfig(
                        enabled=True,
                        host="saved-node-a.example.test",
                        ha_enabled=True,
                        ha_nodes=[
                            {"system_id": "node-a", "host": "saved-node-a.example.test"},
                        ],
                        user="saved-ssh-operator",
                        password="SYNTHETIC-SAVED-SSH-PASSWORD-362",
                    ),
                )
            ]
        )
        client = MagicMock()
        client.fetch_all = AsyncMock(return_value=SimpleNamespace())
        client.fetch_network_ports = AsyncMock(return_value=[])
        enrich = AsyncMock(return_value={"attempted": False, "ok": True})

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            with patch("admin_service.routes.QuantastorRESTClient", return_value=client) as client_factory:
                with patch("admin_service.routes.serialize_quantastor_nodes", return_value=[]):
                    with patch("admin_service.routes.enrich_quantastor_nodes_from_ssh", enrich):
                        with self.assertRaises(HTTPException) as captured:
                            asyncio.run(
                                route.endpoint(
                                    QuantastorNodeDiscoveryRequest(
                                        system_id="saved-quantastor",
                                        truenas_host="https://saved-api.example.test",
                                        api_user="saved-api-operator",
                                        api_password="SYNTHETIC-FRESH-API-PASSWORD-362",
                                        ssh_enabled=True,
                                        ssh_host="saved-node-a.example.test",
                                        ssh_user="saved-ssh-operator",
                                        ssh_password=PRESERVE_SECRET_SENTINEL,
                                        ha_nodes=[
                                            {
                                                "system_id": "node-b",
                                                "host": "replacement-node-b.example.test",
                                            }
                                        ],
                                    )
                                )
                            )

        self.assertEqual(captured.exception.status_code, 400)
        client_factory.assert_not_called()
        enrich.assert_not_awaited()

    def test_quantastor_discovery_rejects_preserved_api_password_for_replacement_ssh_sink(self) -> None:
        route = next(
            route
            for route in admin_app.routes
            if route.path == "/api/admin/system-setup/quantastor-nodes"
        )
        saved_api_password = "SYNTHETIC-SAVED-API-PASSWORD-CROSS-SINK-362"
        fresh_ssh_password = "SYNTHETIC-FRESH-SSH-PASSWORD-CROSS-SINK-362"
        transport_events: list[str] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "config.yaml"
            original_config = b"systems: []\n"
            config_path.write_bytes(original_config)
            settings = Settings(
                config_file=str(config_path),
                systems=[
                    SystemConfig(
                        id="saved-quantastor",
                        truenas=TrueNASConfig(
                            host="https://saved-api.example.test",
                            platform="quantastor",
                            api_user="saved-api-operator",
                            api_password=saved_api_password,
                        ),
                        ssh=SSHConfig(
                            enabled=True,
                            host="saved-node-a.example.test",
                            ha_enabled=True,
                            ha_nodes=[
                                {
                                    "system_id": "node-a",
                                    "host": "saved-node-a.example.test",
                                }
                            ],
                            user="saved-ssh-operator",
                            password="SYNTHETIC-SAVED-SSH-PASSWORD-CROSS-SINK-362",
                        ),
                    )
                ],
            )
            raw_data = TrueNASRawData(
                enclosures=[],
                systems=[
                    {
                        "id": "node-a",
                        "name": "Synthetic node A",
                        "storageSystemClusterId": "synthetic-cluster",
                    },
                    {
                        "id": "node-b",
                        "name": "Synthetic node B",
                        "storageSystemClusterId": "synthetic-cluster",
                    },
                ],
                disks=[],
                pools=[],
                pool_devices=[],
                ha_groups=[],
                hw_disks=[],
                hw_enclosures=[
                    {"id": "synthetic-enclosure-a", "storageSystemId": "node-a"},
                    {"id": "synthetic-enclosure-b", "storageSystemId": "node-b"},
                ],
                disk_temperatures={},
                smart_test_results=[],
            )

            class SyntheticQuantastorClient:
                def __init__(self, _config: TrueNASConfig) -> None:
                    pass

                async def fetch_all(self) -> TrueNASRawData:
                    transport_events.append("rest")
                    return raw_data

            async def record_ssh_transport(_probe, _commands, *, stdin_data=None):
                transport_events.append("ssh-with-stdin" if stdin_data else "ssh-without-stdin")
                return []

            persisted = MagicMock()
            captured: HTTPException | None = None
            with patch("admin_service.routes.reload_app_settings", return_value=settings):
                with patch("admin_service.routes.QuantastorRESTClient", SyntheticQuantastorClient):
                    with patch("admin_service.route_support.SSHProbe.run_commands", new=record_ssh_transport):
                        with patch("admin_service.routes.SystemSetupService.save_system", persisted):
                            try:
                                asyncio.run(
                                    route.endpoint(
                                        QuantastorNodeDiscoveryRequest(
                                            system_id="saved-quantastor",
                                            truenas_host="https://saved-api.example.test",
                                            api_user="saved-api-operator",
                                            api_password=PRESERVE_SECRET_SENTINEL,
                                            ssh_enabled=True,
                                            ssh_host="replacement-node-b.example.test",
                                            ssh_user="saved-ssh-operator",
                                            ssh_password=fresh_ssh_password,
                                            ha_nodes=[
                                                {
                                                    "system_id": "node-b",
                                                    "host": "replacement-node-b.example.test",
                                                }
                                            ],
                                        )
                                    )
                                )
                            except HTTPException as exc:
                                captured = exc

            self.assertEqual(transport_events, [])
            persisted.assert_not_called()
            self.assertEqual(config_path.read_bytes(), original_config)

        self.assertIsNotNone(captured)
        assert captured is not None
        self.assertEqual(captured.status_code, 400)
        detail = str(captured.detail)
        self.assertIn("cannot be reused. Enter it again and save.", detail)
        self.assertNotIn(saved_api_password, detail)
        self.assertNotIn(fresh_ssh_password, detail)

    def test_quantastor_discovery_never_logs_preserved_credentials_from_ssh_exception(self) -> None:
        route = next(
            route for route in admin_app.routes
            if route.path == "/api/admin/system-setup/quantastor-nodes"
        )
        secret = secrets.token_hex(32)
        saved_host = "saved-node.example.test"
        settings = Settings(systems=[SystemConfig(
            id="saved-quantastor",
            truenas=TrueNASConfig(
                host="https://saved-api.example.test", platform="quantastor",
                api_user="operator", api_password=secret,
            ),
            ssh=SSHConfig(
                enabled=True, host=saved_host, user="operator",
                password="synthetic-ssh-password",
            ),
        )])
        raw_data = TrueNASRawData(
            enclosures=[], disks=[], pools=[], disk_temperatures={}, smart_test_results=[],
            systems=[{"id": "node-a", "name": "Synthetic node"}],
        )
        transport_hosts: list[str] = []
        encoded_inputs: list[str] = []

        async def fail_transport(probe, commands, *, stdin_data=None):
            transport_hosts.append(probe.config.host)
            self.assertTrue(isinstance(stdin_data, str), "Expected credential-bearing SSH stdin")
            decoded = base64.b64decode(stdin_data.strip(), validate=True).decode("utf-8")
            # Boolean assertions keep random credentials out of failure diagnostics.
            self.assertTrue(secret in decoded, "Saved API credential did not reach approved SSH stdin")
            self.assertFalse(secret in repr(commands), "Credential entered command arguments")
            encoded_inputs.append(stdin_data.strip())
            raise RuntimeError(f"Synthetic transport failure: {decoded}; input={stdin_data}")

        client = MagicMock()
        client.fetch_all = AsyncMock(return_value=raw_data)
        client.fetch_network_ports = AsyncMock(return_value=[])
        with (
            patch("admin_service.routes.reload_app_settings", return_value=settings),
            patch("admin_service.routes.QuantastorRESTClient", return_value=client),
            patch("admin_service.route_support.SSHProbe.run_commands", new=fail_transport),
            self.assertLogs(level="WARNING") as captured,
        ):
            response = asyncio.run(route.endpoint(QuantastorNodeDiscoveryRequest(
                system_id="saved-quantastor", truenas_host="https://saved-api.example.test",
                api_user="operator", api_password=PRESERVE_SECRET_SENTINEL,
                ssh_enabled=True, ssh_host=saved_host, ssh_user="operator",
                ssh_password=PRESERVE_SECRET_SENTINEL,
            )))

        self.assertEqual(transport_hosts, [saved_host])
        # Enrichment catches transport assertions too; prove the fake reached its intended failure.
        self.assertEqual(len(encoded_inputs), 1)
        client.fetch_all.assert_awaited_once()
        result = json.loads(response.body)
        self.assertTrue(result["host_discovery"]["attempted"])
        self.assertFalse(result["host_discovery"]["ok"])
        self.assertEqual(len(captured.records), 1)
        log_text = repr([record.__dict__ for record in captured.records]) + repr(captured.output)
        for sensitive in (secret, *encoded_inputs):
            self.assertFalse(sensitive in log_text, "Credential-bearing transport data leaked into warning logs")
            self.assertFalse(sensitive in response.body.decode(), "Credential-bearing data leaked into response")
        record = captured.records[0]
        self.assertIn("SSH cluster node interface discovery failed: reason=internal_error type=RuntimeError", record.getMessage())
        self.assertIn("Stack (exception message omitted)", record.getMessage())
        self.assertEqual(record.levelname, "ERROR")
        self.assertIsNone(record.exc_info)
        self.assertIsNone(record.exc_text)

    def test_quantastor_discovery_rejects_saved_secrets_for_different_endpoint(self) -> None:
        route = next(
            route
            for route in admin_app.routes
            if route.path == "/api/admin/system-setup/quantastor-nodes"
        )
        settings = Settings(
            systems=[
                SystemConfig(
                    id="saved-quantastor",
                    label="Saved Quantastor",
                    truenas=TrueNASConfig(
                        host="https://192.0.2.30",
                        platform="quantastor",
                        api_user="admin",
                        api_password=MARKER_ALPHA,
                    ),
                    ssh=SSHConfig(
                        enabled=True,
                        host="192.0.2.31",
                        user="svc",
                        password=MARKER_BRAVO,
                    ),
                )
            ]
        )

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            with patch("admin_service.routes.QuantastorRESTClient") as client_factory:
                with self.assertRaises(HTTPException) as captured:
                    asyncio.run(
                        route.endpoint(
                            QuantastorNodeDiscoveryRequest(
                                system_id="saved-quantastor",
                                truenas_host="https://198.51.100.30",
                                api_user="admin",
                                api_password=PRESERVE_SECRET_SENTINEL,
                            )
                        )
                    )

        self.assertEqual(captured.exception.status_code, 400)
        client_factory.assert_not_called()

    def test_quantastor_discovery_rejects_saved_secrets_for_case_distinct_api_path(self) -> None:
        route = next(
            route
            for route in admin_app.routes
            if route.path == "/api/admin/system-setup/quantastor-nodes"
        )
        settings = Settings(
            systems=[
                SystemConfig(
                    id="saved-quantastor",
                    label="Saved Quantastor",
                    truenas=TrueNASConfig(
                        host="https://192.0.2.30/Tenant",
                        platform="quantastor",
                        api_user="admin",
                        api_password=MARKER_ALPHA,
                    ),
                )
            ]
        )

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            with patch("admin_service.routes.QuantastorRESTClient") as client_factory:
                with self.assertRaises(HTTPException) as captured:
                    asyncio.run(
                        route.endpoint(
                            QuantastorNodeDiscoveryRequest(
                                system_id="saved-quantastor",
                                truenas_host="https://192.0.2.30/tenant",
                                api_user="admin",
                                api_password=PRESERVE_SECRET_SENTINEL,
                            )
                        )
                    )

        self.assertEqual(captured.exception.status_code, 400)
        client_factory.assert_not_called()

    def test_quantastor_discovery_rejects_saved_secrets_for_identical_invalid_port(self) -> None:
        route = next(
            route
            for route in admin_app.routes
            if route.path == "/api/admin/system-setup/quantastor-nodes"
        )
        invalid_endpoint = "https://192.0.2.30:not-a-port/Tenant"
        settings = Settings(
            systems=[
                SystemConfig(
                    id="saved-quantastor",
                    label="Saved Quantastor",
                    truenas=TrueNASConfig(
                        host=invalid_endpoint,
                        platform="quantastor",
                        api_user="admin",
                        api_password=MARKER_ALPHA,
                    ),
                )
            ]
        )

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            with patch("admin_service.routes.QuantastorRESTClient") as client_factory:
                with self.assertRaises(HTTPException) as captured:
                    asyncio.run(
                        route.endpoint(
                            QuantastorNodeDiscoveryRequest(
                                system_id="saved-quantastor",
                                truenas_host=invalid_endpoint,
                                api_user="admin",
                                api_password=PRESERVE_SECRET_SENTINEL,
                            )
                        )
                    )

        self.assertEqual(captured.exception.status_code, 400)
        client_factory.assert_not_called()


class AdminBootstrapEmbeddingTests(unittest.TestCase):
    def test_admin_bootstrap_payload_is_script_safe(self) -> None:
        payload = {
            "systems": [
                {
                    "id": "lab",
                    "label": "</script><script>alert(1)</script>",
                    "note": "line one" + chr(0x2028) + "line two <!-- not a comment",
                }
            ]
        }

        stub_request = SimpleNamespace(
            url_for=lambda name, **path_params: f"/static/{path_params.get('path', '')}"
        )
        rendered = admin_templates.get_template("index.html").render(
            request=stub_request,
            admin_bootstrap_json=json.dumps(payload),
        )

        self.assertIn("window.ADMIN_BOOTSTRAP = {", rendered)
        self.assertNotIn("</script><script>alert(1)", rendered)
        self.assertNotIn(chr(0x2028), rendered)
        self.assertNotIn("<!--", rendered)

        start = rendered.index("window.ADMIN_BOOTSTRAP = ") + len("window.ADMIN_BOOTSTRAP = ")
        end = rendered.index(";\n", start)
        self.assertEqual(json.loads(rendered[start:end]), payload)
