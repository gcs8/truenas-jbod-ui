from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import secrets
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TypeVar

from fastapi import (
    APIRouter,
    HTTPException,
    Query,
    Request,
)
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from pydantic import ValidationError
from starlette.concurrency import iterate_in_threadpool

from admin_service.config import get_admin_settings
from admin_service.managed_config import unwritable_settings_folder
from admin_service.route_support import (
    SERVICE_STARTED_AT,
    TemporaryFileResponse,
    _format_count,
    admin_error_response,
    build_admin_state_payload,
    build_runtime_payload,
    clean_up_after_killed_jobs,
    compute_expires_at,
    decode_optional_secret_header,
    enrich_quantastor_nodes_from_ssh,
    format_history_cleanup_summary,
    format_history_system_summary,
    get_backup_receipt_store,
    get_backup_scheduler_client,
    get_backup_service,
    get_esxi_host_prep_service,
    get_history_settings,
    get_history_store,
    get_maintenance_service,
    get_runtime_service,
    limited_request_content_length,
    logger,
    observe_backup_route,
    project_runtime_observation,
    quantastor_discovery_hosts_are_readable,
    quantastor_discovery_uses_saved_ssh,
    quantastor_node_discovery_seed_hosts,
    quantastor_request_node_host_map,
    reload_app_settings,
    resolve_saved_secondary_secret,
    restore_marker_present,
    run_file_export_worker,
    serialize_live_enclosures,
    serialize_profiles,
    serialize_quantastor_nodes,
    serialize_systems,
    stream_limited_request_body_to_file,
    templates,
    validate_admin_export_policy,
    unused_token_note,
)
from admin_service.services.account_bootstrap import (
    BootstrapRefused,
    ServiceAccountBootstrapService,
    saved_sudo_commands_for_system,
)
from admin_service.services import backup_scheduler_client
from admin_service.services.backup_scheduler_client import SchedulerNoAnswerError, SchedulerUnavailableError
from admin_service.services.esxi_host_prep import (
    MAX_UPLOAD_BYTES as MAX_ESXI_HOST_PREP_UPLOAD_BYTES,
)
from admin_service.services.esxi_host_prep import (
    STAGING_QUOTA_ERROR,
    HostPrepStagingLeftoverError,
    HostPrepStagingQuotaError,
)
from admin_service.services.runtime_control import (
    DockerRuntimeError,
    RuntimeBusyError,
    reserve_runtime_targets,
)
from admin_service.services.tls_trust import TLSTrustStoreService  # noqa: F401  (kept importable here)
from admin_service.transport_routes import add_transport_routes
from app import __version__
from history_service.failed_disks import list_failed_disks
from history_service.lost_history import can_start_over, describe, known_loss, start_over
from app.services.bmc_bays import bmc_number_advice, needs_bmc_number
from app.services.profile_registry import ProfileRegistry
from app.services.supermicro_bmc import SupermicroBMCService
from app.config import (
    BMCConfig,
    PROXMOX_TOKEN_SECRET_PREFIX,
    Settings,
    TrueNASConfig,
    restart_only_changes,
    save_runtime_behavior_overrides,
)
from app.models.domain import (
    DebugBundleExportRequest,
    DemoSystemRequest,
    EnclosureProfileRequest,
    ESXiHostPrepInstallRequest,
    HistoryAdoptRequest,
    QuantastorNodeDiscoveryRequest,
    SSHKeyGenerateRequest,  # noqa: F401  (kept importable here)
    SSHLoginCheckRequest,
    SystemBackupExportRequest,
    SystemSetupBootstrapRequest,
    SystemSetupRequest,
    SystemSetupSudoPreviewRequest,
    TLSCertificateImportRequest,  # noqa: F401  (kept importable here)
    TLSCertificateInspectRequest,  # noqa: F401  (kept importable here)
    TLSRemoteCertificateTrustRequest,  # noqa: F401  (kept importable here)
)
from app.secret_files import ReplacedDurabilityUncertainError
from app.services.bootstrap_grants import normalize_ssh_host
from app.services.config_change_journal import record_config_change
from app.services.credential_authority import (
    api_credential_authority,
    credential_authorities_are_approved,
    same_credential_authority,
    ssh_credential_authorities,
)
from app.services.demo_system_factory import DemoSystemFactory
from app.services.file_lock import HeldFileLock
from app.services.inventory_registry import InventoryRegistry
from app.services.parsers import fixed_device_sg_ses_note, fixed_device_sg_ses_reads, normalize_text
from app.services.profile_builder import ProfileBuilderService
from app.services.quantastor_api import QuantastorRESTClient
from app.services.ssh_key_manager import SSHKeyManager  # noqa: F401  (kept importable here)
from app.services.system_setup import _CONFIG_WRITE_LOCK, PRESERVE_SECRET_SENTINEL, SystemSetupService, new_system_known_hosts_path
from app.services.tls_context import host_uses_tls  # noqa: F401  (kept importable here)
from history_service.migration_lock import HistoryWriteLockBusy, RestoreUndone
from history_service.segmented_restore import ImportRollbackIncompleteError
from history_service import backup_capacity, restore_recovery, work_folders
from history_service.startup import HistoryStartupError


def _is_storage_capacity_error(exc: OSError) -> bool:
    quota_errno = getattr(errno, "EDQUOT", None)
    return exc.errno == errno.ENOSPC or (quota_errno is not None and exc.errno == quota_errno)


# History-summary scans allowed to hold worker threads at once, so a slow scan
# never takes the whole default executor from the rest of the admin API.
HISTORY_SCAN_CONCURRENCY = 2


# Give a warm list one round trip. A slow scan is collected by later GETs.
HISTORY_LIST_WAIT_SECONDS = 0.5
HISTORY_LIST_RESULT_SECONDS = 60


@dataclass
class _SummaryScan:
    task: asyncio.Task[list[dict[str, Any]]]
    started: float
    deferred: bool = False
    finished: float | None = None


class HistorySummaryScans:
    """Share running scans. Only the passive listing can reuse a deferred result."""

    def __init__(self, concurrency: int = HISTORY_SCAN_CONCURRENCY, read: Callable[[], list[dict[str, Any]]] | None = None) -> None:
        self.concurrency = concurrency
        self._read = read or (lambda: get_history_store().list_history_system_summaries())
        self._loop: asyncio.AbstractEventLoop | None = None
        self._current: _SummaryScan | None = None
        self._limit: asyncio.Semaphore | None = None

    def history_changed(self) -> None:
        # An old worker can finish, but cannot publish into the new generation.
        self._current = None

    def _acquire(self, *, listing: bool = False) -> _SummaryScan:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop, self._current = loop, None
            self._limit = asyncio.Semaphore(self.concurrency)
        current = self._current
        if current is not None:
            if not current.task.done():
                return current
            if listing and current.deferred and (
                current.finished is None or loop.time() - current.finished < HISTORY_LIST_RESULT_SECONDS
            ):
                return current
        limit = self._limit
        assert limit is not None

        async def run_scan() -> list[dict[str, Any]]:
            async with limit:
                return await asyncio.to_thread(self._read)

        entry = _SummaryScan(loop.create_task(run_scan()), loop.time())
        self._current = entry

        def finished(done: asyncio.Task[Any]) -> None:
            entry.finished = loop.time()
            if not done.cancelled():
                done.exception()  # retrieved even if every waiter disconnected

        entry.task.add_done_callback(finished)
        return entry

    async def scan(self) -> list[dict[str, Any]]:
        # Explicit previews and adoption never use a completed listing result.
        return list(await asyncio.shield(self._acquire().task))

    async def list_or_progress(self) -> tuple[list[dict[str, Any]] | None, int]:
        entry = self._acquire(listing=True)
        if not entry.deferred and not entry.task.done():
            # wait() does not cancel the worker at timeout or on disconnect.
            await asyncio.wait([entry.task], timeout=HISTORY_LIST_WAIT_SECONDS)
        if entry is not self._current:
            return None, 0  # a mutation invalidated this scan while the request waited
        if not entry.task.done():
            entry.deferred = True
            return None, int(asyncio.get_running_loop().time() - entry.started)
        if entry.task.exception() is not None and self._current is entry:
            self._current = None  # report a deferred failure once, then allow retry
        return entry.task.result(), 0


def bootstrap_ssh_target(
    settings: Settings, host: str, system_id: str | None, new_system: bool = False,
) -> tuple[str, str | None]:
    """Recover the saved spelling for legacy hashes even when Admin sends lowercase."""
    if new_system:
        # Never read or change a saved system's file, whatever ID was typed.
        return host, new_system_known_hosts_path(settings)
    name = normalize_ssh_host(host)
    targets = [system.ssh for system in settings.systems if system_id is None or system.id == system_id]
    if system_id is not None and not targets:
        raise HTTPException(status_code=409, detail="Reload the saved system before checking SSH trust.")

    def spelling(ssh):
        for saved in (ssh.host, *ssh.extra_hosts, *(node.host for node in ssh.ha_nodes)):
            if name and normalize_ssh_host(saved) == name:
                return saved
        return None

    if system_id is not None:
        ssh = targets[0]
        return spelling(ssh) or host, ssh.known_hosts_path
    # An older client may omit the ID. Don't guess between trust files.
    matches = [(saved, ssh.known_hosts_path) for ssh in targets if (saved := spelling(ssh))]
    if len({path for _, path in matches}) > 1:
        raise HTTPException(status_code=409, detail=(
            "Save this system first. If it already exists, select the saved system before checking SSH trust."
        ))
    return matches[0] if matches else (host, new_system_known_hosts_path(settings))


def setup_trust_file(settings: Settings, host: str, system_id: str | None, new_system: bool) -> str | None:
    """The trust file for a setup step that also runs before the system is saved (#1848)."""
    saved = system_id if any(system.id == system_id for system in settings.systems) else None
    return bootstrap_ssh_target(settings, host, saved, new_system)[1]


SSHLogin = TypeVar("SSHLogin", bound=SSHLoginCheckRequest)


def with_saved_ssh_password(settings: Settings, payload: SSHLogin) -> SSHLogin:
    """Fill in a kept password, only for the login it was saved for."""
    try:
        password = resolve_saved_secondary_secret(
            settings,
            payload.system_id,
            payload.password,
            lambda system: system.ssh.password,
            lambda system: credential_authorities_are_approved(
                ssh_credential_authorities(
                    platform=payload.platform,
                    hosts=[payload.host],
                    port=payload.port,
                    username=payload.user,
                    strict_host_key_checking=payload.strict_host_key_checking,
                ),
                ssh_credential_authorities(
                    platform=system.truenas.platform,
                    hosts=[system.ssh.host],
                    port=system.ssh.port,
                    username=system.ssh.user,
                    strict_host_key_checking=system.ssh.strict_host_key_checking,
                ),
            ),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return payload.model_copy(update={"password": password})


async def _check_admin_key(settings: Settings, path: str | None, *, saving: bool = False) -> None:
    if path:
        try:
            await asyncio.to_thread(SSHKeyManager(settings.config_file).external.check_path, path, saving=saving)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


def _is_history_busy_error(exc: BaseException | None) -> bool:
    if isinstance(exc, HistoryWriteLockBusy):
        return True
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return True
    message = str(exc).lower()
    return "database is locked" in message or "database table is locked" in message


def build_router(admin_settings: Any) -> APIRouter:
    router = APIRouter()
    # Bounded, short-lived, one-use proof of the exact preview shown to the operator.
    purge_previews: dict[str, tuple[float, list[str], list[dict[str, Any]]]] = {}
    summary_scans = HistorySummaryScans()
    history_changed = summary_scans.history_changed
    scan_history_summaries = summary_scans.scan
    restore_examinations = HistorySummaryScans(read=lambda: [restore_recovery.examine(get_history_store())])

    def without_system_ids(
        summaries: list[dict[str, Any]], system_ids: list[str] | tuple[str, ...]
    ) -> list[dict[str, Any]]:
        excluded = {system_id.strip() for system_id in system_ids if system_id and system_id.strip()}
        return [summary for summary in summaries if summary.get("system_id") not in excluded]

    async def container_action_response(
        container_key: str,
        *,
        action: str,
        admin_detail: str,
    ) -> JSONResponse:
        if container_key == "admin":
            raise HTTPException(status_code=400, detail=admin_detail)
        runtime_service = get_runtime_service()
        def control() -> None:
            with reserve_runtime_targets((container_key,)):
                getattr(runtime_service, f"{action}_container")(container_key)

        try:
            await run_retained_thread_worker(control)
        except RuntimeBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except DockerRuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return JSONResponse({"ok": True, "runtime": await build_runtime_payload(runtime_service)})

    def export_file_response(artifact: Any, headers: dict[str, str]) -> Response:
        try:
            return TemporaryFileResponse(
                path=artifact.path,
                media_type=artifact.media_type or "application/octet-stream",
                headers=headers,
                cleanup=artifact.cleanup,
            )
        except Exception:
            artifact.cleanup()
            raise

    async def config_mutation_response(
        content: dict[str, Any],
        *,
        before: Any,
        after: Any,
        lead: str,
        note: str | None = None,
    ) -> JSONResponse:
        """Answer a config save, saying whether the main UI applies it on its next request.

        The main UI checks config.yaml, runtime-overrides.yaml and profiles.yaml
        before its next non-static request (#432). Only a change to a setting in
        ``RESTART_ONLY_SETTINGS`` still needs a new main UI process; then the
        answer carries ``restart_required: ["ui"]`` and the admin page shows
        the Restart main UI now button.
        """
        runtime_service = get_runtime_service()
        restart_keys = restart_only_changes(before, after)
        if restart_keys:
            await asyncio.to_thread(runtime_service.mark_restart_required, ("ui",))
            content["restart_required"] = ["ui"]
            content["restart_settings"] = restart_keys
            content["detail"] = f"{lead} The main UI needs a restart to apply this."
        else:
            content["restart_required"] = []
            content["detail"] = (
                f"{lead} The main UI applies it when it next handles a page or API request; "
                "no restart needed."
            )
        if note:
            content["detail"] = f"{content['detail']} {note}"
        content["runtime"] = await build_runtime_payload(runtime_service)
        return JSONResponse(content)

    async def run_retained_thread_worker(
        function: Any,
        *args: Any,
        on_committed: Any = None,
        **kwargs: Any,
    ) -> Any:
        operation = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        try:
            await asyncio.wait((operation,))
        except asyncio.CancelledError as cancellation:
            while not operation.done():
                try:
                    await asyncio.wait((operation,))
                except asyncio.CancelledError:
                    continue
            if not operation.cancelled():
                if operation.exception() is None and on_committed is not None:
                    on_committed(operation.result())
            raise cancellation
        result = operation.result()
        if on_committed is not None:
            on_committed(result)
        return result

    def expected_backup_encryption_mode(request: Request) -> str:
        mode = request.headers.get("X-Backup-Expected-Encryption", "")
        if mode not in {"encrypted", "plaintext"}:
            raise HTTPException(
                status_code=400,
                detail=(
                    "X-Backup-Expected-Encryption must be exactly encrypted or plaintext."
                ),
            )
        return mode

    @router.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        bootstrap = await build_admin_state_payload(request)
        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "request": request,
                "app_version": bootstrap["app_version"],
                "admin_bootstrap_json": json.dumps(bootstrap),
                "config_managed": admin_settings.config_managed,
                "runtime_mode": bootstrap["runtime"].get("mode"),
                "unwritable_settings_folder": unwritable_settings_folder(bootstrap["paths"]["config_file"]),
                "write_origin_notice": bootstrap["admin"].get("write_origin_notice"),
            },
        )

    @router.get("/api/admin/state")
    async def get_admin_state(request: Request) -> JSONResponse:
        return JSONResponse(await build_admin_state_payload(request))

    @router.get("/api/admin/runtime")
    async def get_admin_runtime() -> JSONResponse:
        runtime_payload = await build_runtime_payload()
        return JSONResponse({"ok": True, "runtime": project_runtime_observation(runtime_payload)})

    @router.post("/api/admin/runtime-behavior")
    async def update_runtime_behavior(payload: dict[str, Any]) -> JSONResponse:
        # Refuse a malformed body before loading settings or starting a save,
        # and journal only the mapping that was validated (#1231).
        values = payload.get("values") if isinstance(payload, dict) else None
        if not isinstance(values, dict):
            raise HTTPException(
                status_code=400,
                detail="values must be a mapping of timing setting names to values.",
            )
        settings = reload_app_settings()
        try:
            runtime_behavior = await asyncio.to_thread(
                save_runtime_behavior_overrides,
                settings,
                values,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await asyncio.to_thread(record_config_change, "runtime_overrides.save", ",".join(sorted(values)))

        return await config_mutation_response(
            {"ok": True, "runtime_behavior": runtime_behavior},
            before=settings,
            after=reload_app_settings(),
            lead="Timing saved.",
        )

    @router.post("/api/admin/runtime/containers/{container_key}/stop")
    async def stop_container(container_key: str) -> JSONResponse:
        return await container_action_response(
            container_key,
            action="stop",
            admin_detail="Admin can't stop itself from this page.",
        )

    @router.post("/api/admin/runtime/containers/{container_key}/start")
    async def start_container(container_key: str) -> JSONResponse:
        return await container_action_response(
            container_key,
            action="start",
            admin_detail="Admin is already running.",
        )

    @router.post("/api/admin/runtime/containers/{container_key}/restart")
    async def restart_container(container_key: str) -> JSONResponse:
        return await container_action_response(
            container_key,
            action="restart",
            admin_detail="Admin can't restart itself from this page.",
        )

    @router.post("/api/admin/backup/export")
    async def export_backup(
        payload: SystemBackupExportRequest,
        stop_services: bool = Query(default=False),
        restart_services: bool = Query(default=True),
    ) -> Response:
        try:
            validate_admin_export_policy(
                admin_settings,
                encrypt=payload.encrypt,
                scrub_secrets=False,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        maintenance_service = get_maintenance_service()
        try:
            artifact, maintenance = await run_file_export_worker(
                maintenance_service.export_bundle,
                payload,
                stop_services=stop_services,
                restart_services=restart_services,
            )
        except RuntimeBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, DockerRuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        headers = {
            "Content-Disposition": f'attachment; filename="{artifact.filename}"',
            "X-Backup-Encrypted": "true" if payload.encrypt else "false",
            "X-Backup-Packaging": str(artifact.manifest.get("packaging") or payload.packaging),
            "X-Backup-Schema-Version": str(artifact.manifest.get("schema_version") or 1),
            "X-Backup-Included-Groups": ",".join(
                str(entry["key"])
                for entry in (artifact.manifest.get("groups") or [])
                if isinstance(entry, dict) and entry.get("selected") and entry.get("present") and entry.get("key")
            ),
            "X-Admin-Stopped-Containers": ",".join(maintenance.stopped_containers),
            "X-Admin-Restarted-Containers": ",".join(maintenance.restarted_containers),
            "X-Admin-Restart-Failures": ",".join(maintenance.restart_failures),
        }
        return export_file_response(artifact, headers)

    @router.post("/api/admin/debug/export")
    async def export_debug_bundle(
        payload: DebugBundleExportRequest,
        stop_services: bool = Query(default=False),
        restart_services: bool = Query(default=True),
    ) -> Response:
        try:
            validate_admin_export_policy(
                admin_settings,
                encrypt=payload.encrypt,
                scrub_secrets=payload.scrub_secrets,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        maintenance_service = get_maintenance_service()
        try:
            artifact, maintenance = await run_file_export_worker(
                maintenance_service.export_debug_bundle,
                payload,
                stop_services=stop_services,
                restart_services=restart_services,
            )
        except RuntimeBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, DockerRuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        headers = {
            "Content-Disposition": f'attachment; filename="{artifact.filename}"',
            "X-Debug-Encrypted": "true" if payload.encrypt else "false",
            "X-Debug-Packaging": str(artifact.manifest.get("packaging") or payload.packaging),
            "X-Debug-Schema-Version": str(artifact.manifest.get("schema_version") or 1),
            "X-Debug-Scrubbed": "true" if (payload.scrub_secrets or payload.scrub_disk_identifiers) else "false",
            "X-Debug-Scrub-Secrets": "true" if payload.scrub_secrets else "false",
            "X-Debug-Scrub-Disk-Identifiers": "true" if payload.scrub_disk_identifiers else "false",
            "X-Admin-Stopped-Containers": ",".join(maintenance.stopped_containers),
            "X-Admin-Restarted-Containers": ",".join(maintenance.restarted_containers),
            "X-Admin-Restart-Failures": ",".join(maintenance.restart_failures),
        }
        return export_file_response(artifact, headers)

    async def upload_archive_source(request: Request, body_description: str) -> Path:
        return await stream_limited_request_body_to_file(request, body_description=body_description)

    @router.post("/api/admin/backup/inspect")
    @observe_backup_route("inspect")
    async def inspect_backup(request: Request) -> JSONResponse:
        return await inspect_archive(request, upload_archive_source)

    async def inspect_archive(request: Request, archive_source: Any) -> JSONResponse:
        archive_path = await archive_source(request, "Backup inspection")
        try:
            if archive_path.stat().st_size == 0:
                raise HTTPException(status_code=400, detail="Backup inspection request body was empty.")
            try:
                passphrase = decode_optional_secret_header(
                    request.headers.get("X-Backup-Passphrase-Base64")
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if passphrase is None:
                passphrase = request.headers.get("X-Backup-Passphrase") or None
            def inspect_and_issue_receipt() -> tuple[dict[str, Any], dict[str, Any]]:
                issued: dict[str, Any] = {}

                def issue_for_identity(archive_digest: str, mode: str) -> None:
                    issued.update(
                        get_backup_receipt_store().issue_digest(
                            archive_digest,
                            observed_encryption_mode=mode,
                        )
                    )

                result = get_backup_service().inspect_bundle_file(
                    archive_path,
                    passphrase=passphrase,
                    identity_callback=issue_for_identity,
                )
                if not issued:
                    raise RuntimeError("Backup inspection identity was not bound.")
                return result, issued

            try:
                result, issued = await run_retained_thread_worker(
                    inspect_and_issue_receipt,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            encryption_mode = "encrypted" if result.get("encrypted") is True else "plaintext"
            return JSONResponse(
                {
                    **result,
                    "encryption_mode": encryption_mode,
                    "inspection_receipt": issued["receipt"],
                    "inspection_receipt_expires_at": issued["expires_at"],
                }
            )
        finally:
            archive_path.unlink(missing_ok=True)
            archive_path.parent.rmdir()

    @router.post("/api/admin/backup/import")
    @observe_backup_route("import")
    async def import_backup(
        request: Request,
        stop_services: bool = Query(default=True),
        restart_services: bool = Query(default=True),
        confirm_unpaused: bool = Query(default=False),
    ) -> JSONResponse:
        return await import_archive(
            request,
            upload_archive_source,
            stop_services,
            restart_services,
            confirm_unpaused=confirm_unpaused,
        )

    def finalize_restored(outcome: tuple[dict[str, Any], Any], subject: str) -> None:
        _, maintenance = outcome
        history_changed()
        restore_examinations.history_changed()
        record_config_change("backup.restore", subject)
        runtime_service = get_runtime_service()
        impacted = tuple(
            key for key in admin_settings.clean_backup_targets
            if key in runtime_service.managed_containers
        )
        restarted = tuple(
            key for key in maintenance.restarted_containers
            if key in impacted
        )
        runtime_service.clear_restart_required(restarted)
        runtime_service.mark_restart_required(
            tuple(key for key in impacted if key not in restarted)
        )

    async def report_restored(result: dict[str, Any], maintenance: Any) -> JSONResponse:
        settings = reload_app_settings()
        runtime_service = get_runtime_service()
        serialized_systems = serialize_systems(settings)
        return JSONResponse(
            {
                **result,
                "systems": serialized_systems,
                "default_system_id": settings.default_system_id if serialized_systems else None,
                "stopped_containers": maintenance.stopped_containers,
                "restarted_containers": maintenance.restarted_containers,
                "restart_failures": dict(maintenance.restart_failures),
                "final_running_containers": getattr(
                    maintenance,
                    "final_running_containers",
                    [],
                ),
                "runtime": await build_runtime_payload(runtime_service),
            }
        )

    async def import_archive(
        request: Request,
        archive_source: Any,
        stop_services: bool,
        restart_services: bool,
        *,
        confirm_unpaused: bool = False,
    ) -> JSONResponse:
        admission_started_at = int(time.time())
        expected_mode = expected_backup_encryption_mode(request)
        receipt = request.headers.get("X-Backup-Inspection-Receipt", "")
        if not receipt:
            raise HTTPException(
                status_code=400,
                detail="X-Backup-Inspection-Receipt is required before import.",
            )
        receipt_store = get_backup_receipt_store()
        admission: str | None = None
        try:
            try:
                admission = receipt_store.begin_admission(
                    receipt,
                    expected_encryption_mode=expected_mode,
                    now=admission_started_at,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            archive_path = await archive_source(request, "Backup import")
            try:
                if archive_path.stat().st_size == 0:
                    raise HTTPException(status_code=400, detail="Backup import request body was empty.")
                try:
                    passphrase = decode_optional_secret_header(
                        request.headers.get("X-Backup-Passphrase-Base64")
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                if passphrase is None:
                    passphrase = request.headers.get("X-Backup-Passphrase") or None
                maintenance_service = get_maintenance_service()

                def admitted_import() -> Any:
                    checked_digest = ""

                    def use_receipt(*, check_only: bool = False) -> None:
                        receipt_store.consume_digest(
                            receipt,
                            checked_digest,
                            expected_encryption_mode=expected_mode,
                            admission=admission,
                            now=admission_started_at,
                            check_only=check_only,
                        )

                    # Check the receipt before anything stops, but use it up only
                    # when data is about to change: a refusal keeps it (#1861).
                    def check_admission(archive_digest: str, observed_mode: str) -> None:
                        nonlocal checked_digest
                        if observed_mode != expected_mode:
                            raise ValueError(
                                "Backup inspection receipt encryption mode does not match the import mode."
                            )
                        checked_digest = archive_digest
                        use_receipt(check_only=True)

                    return maintenance_service.import_bundle_from_file(
                        archive_path,
                        passphrase=passphrase,
                        expected_encrypted=expected_mode == "encrypted",
                        stop_services=stop_services,
                        restart_services=restart_services,
                        confirm_unpaused=confirm_unpaused,
                        admission_callback=check_admission,
                        starting_callback=use_receipt,
                    )

                try:
                    result, maintenance = await run_retained_thread_worker(
                        admitted_import,
                        on_committed=lambda outcome: finalize_restored(outcome, "system backup import"),
                    )
                except RestoreUndone as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                except sqlite3.OperationalError as exc:
                    if not _is_history_busy_error(exc):
                        raise
                    # A held lock refuses before History is touched. SQLite can also be busy
                    # after the swap; then the copy made just before it was put back.
                    detail = "History was busy, nothing was changed. Try again."
                    if not isinstance(exc, HistoryWriteLockBusy):
                        detail = (
                            "History was busy and the restore was undone. "
                            "Readings saved while it ran can be missing. Try again."
                        )
                    raise HTTPException(status_code=409, detail=detail) from exc
                except ImportRollbackIncompleteError as exc:
                    # Log formats leave out exception text, and only this names the folder with the earlier files.
                    logging.getLogger(__name__).error("Restore could not be fully undone. %s", exc, exc_info=exc)
                    if not _is_history_busy_error(exc.__cause__):
                        raise
                    detail = (
                        "History was busy and the restore could not be fully undone. "
                        f"Check the settings and history before you continue. {exc}"
                    )
                    raise HTTPException(status_code=409, detail=detail) from exc
                except RuntimeBusyError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                except (ValueError, DockerRuntimeError, HistoryStartupError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc

                return await report_restored(result, maintenance)
            finally:
                archive_path.unlink(missing_ok=True)
                archive_path.parent.rmdir()
        finally:
            if admission is not None:
                receipt_store.release_admission(admission)

    # It changes nothing, but it reads the whole History and holds its lock. As a
    # POST it is refused for another site's page.
    @router.post("/api/admin/restore/interrupted/check")
    async def examine_interrupted_restore() -> JSONResponse:
        try:
            [found] = await restore_examinations.scan()
            return JSONResponse({"ok": True, **found})
        except HistoryWriteLockBusy as exc:
            raise HTTPException(status_code=409, detail="History is busy. Nothing was changed. Try again in a minute.") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/api/admin/restore/interrupted")
    async def settle_interrupted_restore(payload: dict[str, Any]) -> JSONResponse:
        choice = payload.get("choice")
        if choice not in ("finish", "undo"):
            raise HTTPException(status_code=400, detail="Choose whether to finish or to undo the restore.")
        try:
            result, maintenance = await run_retained_thread_worker(
                get_maintenance_service().settle_interrupted_restore, get_history_store(), choice,
                confirm_unpaused=payload.get("confirm_unpaused") is True,
                on_committed=lambda outcome: finalize_restored(outcome, f"interrupted restore: {choice}"),
            )
        except HistoryWriteLockBusy as exc:
            raise HTTPException(status_code=409, detail="History is busy. Nothing was changed. Try again in a minute.") from exc
        except RuntimeBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, DockerRuntimeError, HistoryStartupError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # Its unencrypted work folder is no longer needed.
        await asyncio.to_thread(clean_up_after_killed_jobs)
        return await report_restored(result, maintenance)

    @router.post("/api/admin/esxi-host-prep/upload")
    async def upload_esxi_host_prep_package(
        request: Request,
        filename: str = Query(..., min_length=1),
    ) -> JSONResponse:
        declared_bytes = limited_request_content_length(
            request,
            max_bytes=MAX_ESXI_HOST_PREP_UPLOAD_BYTES,
            body_description="ESXi host-prep upload",
        )
        service = get_esxi_host_prep_service()
        try:
            with service.reserve_stage_upload(declared_bytes) as reservation:
                upload_path = await stream_limited_request_body_to_file(
                    request,
                    max_bytes=reservation.max_bytes,
                    body_description="ESXi host-prep upload",
                    workspace_parent=service.work_root,
                    workspace_prefix=reservation.workspace_prefix,
                )
                try:
                    if upload_path.stat().st_size == 0:
                        raise HTTPException(
                            status_code=400,
                            detail="ESXi host-prep upload request body was empty.",
                        )
                    content = await run_retained_thread_worker(upload_path.read_bytes)
                    upload_path.unlink()
                    upload_path.parent.rmdir()
                    package = await run_retained_thread_worker(
                        service.stage_reserved_package,
                        reservation,
                        filename,
                        content,
                    )
                    return JSONResponse(
                        {
                            "ok": True,
                            "package": package,
                            "packages": await asyncio.to_thread(service.list_staged_packages),
                        }
                    )
                finally:
                    upload_path.unlink(missing_ok=True)
                    try:
                        upload_path.parent.rmdir()
                    except FileNotFoundError:
                        pass
        except HostPrepStagingLeftoverError as exc:
            raise HTTPException(status_code=507, detail=(
                f"Something in {service.packages_path} is not a complete ESXi package, so Admin accepts no new upload. "
                "Look in that folder in the Admin container, move or remove what doesn't belong there, then upload again."
            )) from exc
        except HostPrepStagingQuotaError as exc:
            raise HTTPException(status_code=507, detail=STAGING_QUOTA_ERROR) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(status_code=507, detail=(
                f"Admin can't store the package in {service.packages_path}: {exc.strerror or exc}. Check that Admin "
                f"can write there and in {service.work_root}, and that there is free space, then upload again."
            )) from exc

    @router.post("/api/admin/esxi-host-prep/install")
    async def install_esxi_host_prep_package(payload: ESXiHostPrepInstallRequest) -> JSONResponse:
        settings = reload_app_settings()
        await _check_admin_key(settings, payload.key_path)
        payload = with_saved_ssh_password(settings, payload)
        service = get_esxi_host_prep_service()
        try:
            result = await asyncio.to_thread(
                service.install_package,
                payload,
                known_hosts_path=setup_trust_file(settings, payload.host, payload.system_id, payload.new_system),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(
            {
                "ok": True,
                "install_ok": bool(result.get("ok")),
                **{key: value for key, value in result.items() if key != "ok"},
                "packages": await asyncio.to_thread(service.list_staged_packages),
            }
        )

    # The SSH key and TLS trust routes live in admin_service.transport_routes
    # and are added here, at their place in the route table.
    add_transport_routes(router, sys.modules[__name__])

    @router.post("/api/admin/system-setup/quantastor-nodes")
    async def discover_quantastor_nodes(payload: QuantastorNodeDiscoveryRequest) -> JSONResponse:
        settings = reload_app_settings()
        if payload.ssh_enabled:
            await _check_admin_key(settings, payload.ssh_key_path)

        def matches_saved_api_credential_authority(system: Any) -> bool:
            if not same_credential_authority(
                api_credential_authority(
                    platform="quantastor",
                    host=payload.truenas_host,
                    username=payload.api_user,
                    verify_tls=payload.verify_ssl,
                    tls_ca_bundle_path=payload.tls_ca_bundle_path,
                    tls_server_name=payload.tls_server_name,
                ),
                api_credential_authority(
                    platform=system.truenas.platform,
                    host=system.truenas.host,
                    username=system.truenas.api_user,
                    verify_tls=system.truenas.verify_ssl,
                    tls_ca_bundle_path=system.truenas.tls_ca_bundle_path,
                    tls_server_name=system.truenas.tls_server_name,
                ),
            ):
                return False

            ssh_sink_hosts = quantastor_node_discovery_seed_hosts(payload)
            if (
                not payload.api_user
                or not payload.ssh_enabled
                or not payload.ssh_user
                or not (payload.ssh_key_path or payload.ssh_password)
                or not ssh_sink_hosts
            ):
                return True
            return quantastor_discovery_uses_saved_ssh(payload, system)

        try:
            payload = payload.model_copy(
                update={
                    "api_password": resolve_saved_secondary_secret(
                        settings,
                        payload.system_id,
                        payload.api_password,
                        lambda system: system.truenas.api_password,
                        matches_saved_api_credential_authority,
                    ),
                    "ssh_password": resolve_saved_secondary_secret(
                        settings,
                        payload.system_id,
                        payload.ssh_password,
                        lambda system: system.ssh.password,
                        lambda system: quantastor_discovery_hosts_are_readable(payload)
                        and quantastor_discovery_uses_saved_ssh(payload, system),
                    ),
                }
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        saved = next((item.truenas for item in settings.systems if item.id == payload.system_id), None)
        pin_leaf = saved is not None and saved.tls_pin_leaf
        if pin_leaf and (not payload.verify_ssl or payload.tls_ca_bundle_path != saved.tls_ca_bundle_path):
            raise HTTPException(
                status_code=400,
                detail="Discovery requires the saved TLS certificate pin. Save the system first to use a changed certificate.",
            )
        try:
            config = TrueNASConfig(
                host=payload.truenas_host,
                api_user=payload.api_user,
                api_password=payload.api_password,
                platform="quantastor",
                verify_ssl=payload.verify_ssl,
                tls_ca_bundle_path=payload.tls_ca_bundle_path,
                tls_pin_leaf=pin_leaf or payload.tls_pin_leaf,
                tls_server_name=payload.tls_server_name,
                timeout_seconds=payload.timeout_seconds,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid discovery settings. Check HTTPS and TLS trust.") from exc
        client = QuantastorRESTClient(config)
        try:
            raw_data = await client.fetch_all()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - surface discovery failures directly in setup.
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        # targetPortEnum names each node's physical default-gateway port by node UUID; no SSH needed.
        raw_data.cli_network_ports = await client.fetch_network_ports()
        nodes = serialize_quantastor_nodes(raw_data)
        # A host the operator typed wins over a discovered one, for rebuilds or odd routing.
        typed_hosts = quantastor_request_node_host_map(payload)
        for node in nodes:
            node["host"] = next(iter(typed_hosts.get(node["system_id"], [])), node["host"])
        host_discovery = await enrich_quantastor_nodes_from_ssh(
            payload,
            raw_data,
            nodes,
            trust_file=lambda host: setup_trust_file(settings, host, payload.system_id, payload.new_system),
        )
        return JSONResponse({"ok": True, "nodes": nodes, "host_discovery": host_discovery})

    @router.post("/api/admin/system-setup/bmc-bays")
    async def check_bmc_bays(payload: SystemSetupRequest) -> JSONResponse:
        # Only credentials entered for this check. Never resolve a saved password for a draft host.
        profile = ProfileRegistry(reload_app_settings()).get(payload.default_profile_id)
        if (payload.platform != "ipmi" or payload.replace_existing or not needs_bmc_number(profile)
                or payload.bmc_password == PRESERVE_SECRET_SENTINEL):
            raise HTTPException(400, "Choose a new BMC-only system, enter its password and select a layout without fixed bay numbers.")
        config = BMCConfig(enabled=True, host=payload.bmc_host, username=payload.bmc_username,
                           password=payload.bmc_password, verify_ssl=payload.bmc_verify_ssl, timeout_seconds=payload.bmc_timeout_seconds)
        try:
            inventory = await asyncio.to_thread(SupermicroBMCService(config).fetch_inventory)
        except Exception as exc:
            raise HTTPException(503, "The BMC disk list could not be read. Check the connection settings.") from exc
        failure = inventory.source_details.get("web_failure")
        if failure == "authentication_failed":
            raise HTTPException(400, "BMC sign-in failed. Check the username and password.")
        if failure in {"unreachable", "timeout"}:
            raise HTTPException(503, "The BMC is unreachable or timed out. Check the BMC address.")
        if failure == "certificate_verification":
            raise HTTPException(400, "The BMC's certificate isn't trusted, so its disk list was not read. "
                                     "The box Verify BMC TLS certificate decides whether the certificate is checked.")
        # A BMC that answers properly but lists no RAID controllers has not failed.
        if failure and not inventory.any_disk_list_read and not (failure == "response_invalid" and inventory.redfish_alone):
            raise HTTPException(503, "The BMC answered with an error or with something this app can't read, "
                                     "so its disk list was not read. Look at the BMC's own web page, then check again.")
        return JSONResponse({"ok": True, "advice": bmc_number_advice(profile, inventory)})

    @router.post("/api/admin/system-setup")
    async def create_system(payload: SystemSetupRequest) -> JSONResponse:
        settings = reload_app_settings()
        if (payload.platform == "ipmi" and not payload.replace_existing and payload.first_bmc_bay_number is None
                and needs_bmc_number(ProfileRegistry(settings).get(payload.default_profile_id))):
            raise HTTPException(400, "Confirm the first BMC bay number for this new system.")
        await _check_admin_key(settings, payload.ssh_key_path, saving=True)
        setup_service = SystemSetupService(settings.config_file)
        try:
            saved_system, updated_existing = await asyncio.to_thread(setup_service.save_system, payload)
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail="Check the system address, platform and certificate settings.") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        refreshed_settings = reload_app_settings()
        skipped_sg_ses_reads = fixed_device_sg_ses_reads(saved_system.truenas.platform, list(saved_system.ssh.commands))
        return await config_mutation_response(
            {
                "ok": True,
                "system": {
                    "id": saved_system.id,
                    "label": saved_system.label,
                    "platform": saved_system.truenas.platform,
                },
                "systems": serialize_systems(refreshed_settings),
                "default_system_id": refreshed_settings.default_system_id,
                "updated_existing": updated_existing,
            },
            before=settings,
            after=refreshed_settings,
            lead="Saved.",
            note=" ".join(
                note
                for note in (
                    fixed_device_sg_ses_note(len(skipped_sg_ses_reads)) if skipped_sg_ses_reads else None,
                    setup_service.last_save_note,
                    "Admin has no token secret for this system. Enter it and save again, or mount it in the "
                    f"main UI as {saved_system.truenas.token_secret_file}."
                    if (saved_system.truenas.token_secret_file or "").startswith(PROXMOX_TOKEN_SECRET_PREFIX) else None,
                    unused_token_note(settings, refreshed_settings, saved_system.id),
                )
                if note
            ) or None,
        )

    @router.post("/api/admin/system-setup/demo")
    async def create_demo_system(payload: DemoSystemRequest | None = None) -> JSONResponse:
        settings = reload_app_settings()
        demo_factory = DemoSystemFactory(settings.config_file, settings.paths.profile_file)
        try:
            result = await asyncio.to_thread(
                demo_factory.create_demo_system,
                payload or DemoSystemRequest(),
                settings,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ReplacedDurabilityUncertainError as exc:
            raise HTTPException(
                status_code=503,
                detail=(
                    "The demo system was written to the config file, but the save could not be confirmed "
                    "as durable. Its profile was kept. Reload System Setup to check the saved state."
                ),
            ) from exc

        refreshed_settings = reload_app_settings()
        saved_system = result["system"]
        saved_profile = result["profile"]
        return await config_mutation_response(
            {
                "ok": True,
                "system": {
                    "id": saved_system.id,
                    "label": saved_system.label,
                    "platform": saved_system.truenas.platform,
                },
                "profile": {
                    "id": saved_profile.id,
                    "label": saved_profile.label,
                },
                "systems": serialize_systems(refreshed_settings),
                "profiles": serialize_profiles(refreshed_settings),
                "default_system_id": refreshed_settings.default_system_id,
                "updated_existing": bool(result.get("updated_existing")),
                "updated_profile": bool(result.get("updated_profile")),
            },
            before=settings,
            after=refreshed_settings,
            lead=f"Demo builder system {saved_system.label} saved.",
        )

    @router.delete("/api/admin/system-setup/{system_id}")
    async def delete_system(system_id: str, purge_history: bool = False) -> JSONResponse:
        settings = reload_app_settings()
        setup_service = SystemSetupService(settings.config_file)
        try:
            deleted_label, next_default_id = await asyncio.to_thread(setup_service.delete_system, system_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        history_purge: dict[str, Any] = {
            "requested": purge_history,
            "ok": True,
            "summary": None,
            "detail": "Saved history left in place.",
        }
        if purge_history:
            history_store = get_history_store()
            try:
                try:
                    purge_summary = await asyncio.to_thread(history_store.delete_system_history, system_id)
                finally:
                    history_changed()
                if purge_summary["total_rows"]:
                    purge_detail = (
                        f"Purged {_format_count(int(purge_summary['total_rows']), 'saved history row')} "
                        f"({format_history_cleanup_summary(purge_summary)})."
                    )
                else:
                    purge_detail = f"No saved history rows matched {system_id}."
                history_purge = {
                    "requested": True,
                    "ok": True,
                    "summary": purge_summary,
                    "detail": purge_detail,
                }
            except Exception:  # noqa: BLE001 - config delete already succeeded, so surface purge failure as warning payload.
                logger.exception("History purge failed after deleting saved system %s", system_id)
                history_purge = {
                    "requested": True,
                    "ok": False,
                    "summary": None,
                    "detail": "Saved history purge failed; see admin logs.",
                }

        refreshed_settings = reload_app_settings()
        detail = f"Removed {deleted_label}."
        if purge_history:
            detail = f"{detail} {history_purge['detail']}"
        return await config_mutation_response(
            {
                "ok": True,
                "system_id": system_id,
                "deleted_label": deleted_label,
                "systems": serialize_systems(refreshed_settings),
                "profiles": serialize_profiles(refreshed_settings),
                "default_system_id": next_default_id,
                "history_purge": history_purge,
            },
            before=settings,
            after=refreshed_settings,
            lead=detail,
            note=unused_token_note(settings, refreshed_settings, system_id),
        )

    @router.post("/api/admin/history/purge-orphaned")
    async def purge_orphaned_history(payload: dict[str, Any]) -> JSONResponse:
        token = payload.get("preview_token")
        proof = purge_previews.pop(token, None) if isinstance(token, str) else None
        if payload.get("confirm_irreversible") is not True or proof is None or proof[0] < time.monotonic():
            raise HTTPException(status_code=409, detail="Preview orphaned history again and confirm irreversible deletion.")

        def purge_confirmed() -> tuple[dict[str, Any], list[str]]:
            # Keep config writers out until the history transaction has committed.
            with _CONFIG_WRITE_LOCK:
                settings = reload_app_settings()
                valid_ids = sorted(system.id for system in settings.systems)
                if valid_ids != proof[1]:
                    raise ValueError("Saved systems changed. Preview again before purging.")
                summary = get_history_store().purge_orphaned_history(valid_ids, expected_summaries=proof[2])
                return summary, valid_ids

        try:
            try:
                summary, valid_system_ids = await run_retained_thread_worker(purge_confirmed)
            finally:
                # Bump after the write settles, so no scan that could predate it is joined.
                history_changed()
        except ValueError as exc:
            raise HTTPException(status_code=409, detail="Orphaned history or saved systems changed. Preview again before purging.") from exc
        except Exception as exc:  # noqa: BLE001 - surface maintenance failures directly in admin.
            logger.exception("Unable to purge orphaned history")
            raise HTTPException(status_code=500, detail="Unable to purge orphaned history; see admin logs.") from exc

        removed_system_ids = list(summary.get("removed_system_ids") or [])
        if summary["total_rows"]:
            removed_text = ", ".join(removed_system_ids)
            detail = (
                f"Purged orphaned history for {removed_text}: "
                f"{_format_count(int(summary['total_rows']), 'saved history row')} "
                f"({format_history_cleanup_summary(summary)})."
            )
        else:
            detail = "No orphaned history rows matched the current config."
        return JSONResponse(
            {
                "ok": True,
                "detail": detail,
                "summary": summary,
                "valid_system_ids": valid_system_ids,
            }
        )

    @router.post("/api/admin/history/start-over")
    async def start_over_with_new_history(payload: dict[str, Any]) -> JSONResponse:
        if payload.get("confirm") is not True:
            raise HTTPException(status_code=400, detail="Confirm that you want to go on without the earlier History.")

        try:
            await run_retained_thread_worker(lambda: start_over(get_history_store()))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except sqlite3.OperationalError as exc:
            read_only = getattr(exc, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_READONLY
            detail = (
                "Admin can't write to the History database. Check the permissions of its folder and file."
                if read_only else "History is busy. Try again in a minute."
            )
            raise HTTPException(status_code=409, detail=detail) from exc
        return JSONResponse({"ok": True, "detail": "History goes on with the new readings."})

    @router.get("/api/admin/history/failed-disks")
    async def list_remembered_failed_disks() -> JSONResponse:
        store = get_history_store()
        if not store.file_path.exists():
            return JSONResponse({"history": False, "disks": [], "more": False, "counted": None},
                                headers={"Cache-Control": "no-store"})
        try:
            disks, more = await asyncio.to_thread(list_failed_disks, store)
        except (OSError, sqlite3.Error) as exc:
            logger.exception("Unable to read the failed disks from History")
            raise HTTPException(status_code=503, detail="Admin couldn't read the History database; see admin logs.") from exc
        # The collecting History leaves its number of failed disks, which has those it can't save, in its lock file.
        lock = HeldFileLock(store.file_path.with_name(f".{store.file_path.name}.collector.lock"))
        try:
            counted = json.loads(await asyncio.to_thread(lock.read_note)).get("last_smart_failure_evidence_disks")
        except (AttributeError, ValueError):
            counted = None
        known = type(counted) is int and counted >= 0
        return JSONResponse({"history": True, "disks": disks, "more": more, "counted": counted if known else None},
                            headers={"Cache-Control": "no-store"})

    @router.get("/api/admin/history/orphaned")
    async def list_orphaned_history(wait_for_preview: bool = False) -> JSONResponse:
        settings = reload_app_settings()
        valid_system_ids = [system.id for system in settings.systems]
        try:
            if wait_for_preview:
                summaries = await scan_history_summaries()
            else:
                summaries, elapsed = await summary_scans.list_or_progress()
                if summaries is None:
                    return JSONResponse(
                        {"status": "counting", "elapsed_seconds": elapsed}, status_code=202,
                        headers={"Retry-After": "5", "Cache-Control": "no-store"},
                    )
            orphaned_systems = without_system_ids(summaries, valid_system_ids)
        except Exception as exc:  # noqa: BLE001 - surface maintenance failures directly in admin.
            logger.exception("Unable to inspect orphaned history")
            raise HTTPException(status_code=500, detail="Unable to inspect orphaned history; see admin logs.") from exc

        now = time.monotonic()
        for token, proof in list(purge_previews.items()):
            if proof[0] < now:
                del purge_previews[token]
        while len(purge_previews) >= 128:
            del purge_previews[next(iter(purge_previews))]
        token = secrets.token_urlsafe(32)
        purge_previews[token] = (now + 300, sorted(valid_system_ids), orphaned_systems)
        return JSONResponse(
            {
                "ok": True,
                "orphaned_systems": orphaned_systems,
                "valid_system_ids": valid_system_ids,
                "purge_preview_token": token,
            },
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/api/admin/history/systems")
    async def list_history_systems() -> JSONResponse:
        try:
            systems = await scan_history_summaries()
        except Exception as exc:  # noqa: BLE001 - surface maintenance failures directly in admin.
            logger.exception("Unable to inspect saved history")
            raise HTTPException(status_code=500, detail="Unable to inspect saved history; see admin logs.") from exc
        return JSONResponse({"ok": True, "systems": systems})

    @router.post("/api/admin/history/adopt-removed-system")
    async def adopt_removed_system_history(payload: HistoryAdoptRequest) -> JSONResponse:
        settings = reload_app_settings()
        valid_system_ids = [system.id for system in settings.systems]
        source_system_id = normalize_text(payload.source_system_id)
        target_system_id = normalize_text(payload.target_system_id)
        if not source_system_id:
            raise HTTPException(status_code=400, detail="Source system id is required.")
        if not target_system_id:
            raise HTTPException(status_code=400, detail="Target system id is required.")
        if source_system_id == target_system_id:
            raise HTTPException(status_code=400, detail="Source and target system ids must be different.")

        target_system = next((system for system in settings.systems if system.id == target_system_id), None)
        if target_system is None:
            raise HTTPException(status_code=400, detail=f"Target system {target_system_id} is not in the saved config.")

        history_store = get_history_store()
        try:
            orphaned_systems = without_system_ids(await scan_history_summaries(), valid_system_ids)
        except Exception as exc:  # noqa: BLE001 - surface maintenance failures directly in admin.
            logger.exception("Unable to inspect orphaned history before adoption")
            raise HTTPException(status_code=500, detail="Unable to inspect orphaned history; see admin logs.") from exc

        source_summary = next(
            (summary for summary in orphaned_systems if summary.get("system_id") == source_system_id),
            None,
        )
        if source_summary is None:
            raise HTTPException(
                status_code=400,
                detail=f"Source system {source_system_id} is not currently orphaned history.",
            )

        try:
            try:
                summary = await asyncio.to_thread(
                    history_store.adopt_system_history,
                    source_system_id,
                    target_system_id,
                    target_system_label=target_system.label,
                )
            finally:
                history_changed()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - surface maintenance failures directly in admin.
            logger.exception("Unable to adopt removed system history")
            raise HTTPException(status_code=500, detail="Unable to adopt removed system history; see admin logs.") from exc

        # Adoption has committed. A failed optional refresh must not invite a
        # retry of the write or claim that no orphaned history remains.
        refresh_result: dict[str, Any]
        try:
            refresh_result = {
                "orphaned_systems": without_system_ids(await scan_history_summaries(), valid_system_ids),
            }
        except Exception:  # noqa: BLE001 - preserve committed adoption and report only the refresh failure.
            logger.exception("Unable to refresh orphaned history after adoption")
            refresh_result = {
                "warning": (
                    "Unable to refresh removed-system history. "
                    "Refresh the history source list before another adoption; see admin logs."
                ),
            }

        if summary["total_rows"]:
            detail = (
                f"Adopted {format_history_system_summary(source_summary)} into "
                f"{target_system.label}. Refresh an open History drawer to pull the updated rows."
            )
            if int(summary.get("slot_state_conflicts", 0) or 0) > 0:
                detail = (
                    f"{detail} Kept {_format_count(int(summary['slot_state_conflicts']), 'current-slot row')} "
                    "already present on the target where scopes overlapped."
                )
        else:
            detail = f"No saved history rows matched {source_system_id}."

        return JSONResponse(
            {
                "ok": True,
                "detail": detail,
                "summary": summary,
                "source": source_summary,
                "target_system_id": target_system.id,
                "target_system_label": target_system.label,
                **refresh_result,
                "valid_system_ids": valid_system_ids,
            }
        )

    async def run_account_setup(payload: SystemSetupBootstrapRequest, *, check_only: bool) -> JSONResponse:
        settings = reload_app_settings()
        host, path = bootstrap_ssh_target(settings, payload.host, payload.system_id, payload.new_system)
        payload = payload.model_copy(update={"host": host})
        bootstrap_service = ServiceAccountBootstrapService(settings.config_file, known_hosts_path=path)
        try:
            if not payload.sudo_commands and payload.ssh_commands_source_system_id:
                # Re-validate so saved commands pass the same request-model sanitizer
                # (per-item length cap) as commands typed into the editor.
                payload = SystemSetupBootstrapRequest.model_validate(
                    {
                        **payload.model_dump(),
                        "sudo_commands": saved_sudo_commands_for_system(
                            settings,
                            payload.ssh_commands_source_system_id,
                        ),
                    }
                )
            action = bootstrap_service.preflight if check_only else bootstrap_service.bootstrap_service_account
            result = await asyncio.to_thread(action, payload)
        except BootstrapRefused as exc:
            return JSONResponse(exc.report, status_code=400)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(result)

    @router.post("/api/admin/system-setup/preflight")
    async def preflight_service_account(payload: SystemSetupBootstrapRequest) -> JSONResponse:
        return await run_account_setup(payload, check_only=True)

    @router.post("/api/admin/system-setup/bootstrap")
    async def bootstrap_service_account(payload: SystemSetupBootstrapRequest) -> JSONResponse:
        return await run_account_setup(payload, check_only=False)

    @router.post("/api/admin/system-setup/sudoers-preview")
    async def preview_sudoers_file(payload: SystemSetupSudoPreviewRequest) -> JSONResponse:
        try:
            if not payload.sudo_commands and payload.ssh_commands_source_system_id:
                # Same re-validation as the bootstrap route: one sanitizer for both sources.
                payload = SystemSetupSudoPreviewRequest.model_validate(
                    {
                        **payload.model_dump(),
                        "sudo_commands": saved_sudo_commands_for_system(
                            reload_app_settings(),
                            payload.ssh_commands_source_system_id,
                        ),
                    }
                )
            result = await asyncio.to_thread(
                ServiceAccountBootstrapService.build_sudoers_preview,
                payload.service_user,
                payload.platform,
                install_sudo_rules=payload.install_sudo_rules,
                allow_write_commands=payload.allow_write_commands,
                requested_commands=payload.sudo_commands,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse({"ok": True, **result})

    @router.get("/api/admin/storage-views/candidates")
    async def list_storage_view_candidates(
        system_id: str | None = None,
        target_system_id: str | None = None,
        force: bool = Query(default=False),
    ) -> JSONResponse:
        settings = reload_app_settings()
        registry = InventoryRegistry(settings)
        service = registry.get_service(system_id)
        try:
            candidates = await service.get_storage_view_candidates(
                force_refresh=force,
                target_system_id=target_system_id,
            )
        except Exception as exc:  # noqa: BLE001 - surface inventory issues as an admin-side error.
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return JSONResponse(
            {
                "ok": True,
                "system_id": service.system.id,
                "candidates": candidates,
            }
        )

    @router.get("/api/admin/storage-views/live-enclosures")
    async def list_storage_view_live_enclosures(
        system_id: str | None = None,
        force: bool = Query(default=False),
    ) -> JSONResponse:
        settings = reload_app_settings()
        registry = InventoryRegistry(settings)
        service = registry.get_service(system_id)
        try:
            snapshot = await service.get_snapshot(force_refresh=force, require_discovery=True)
        except Exception as exc:  # noqa: BLE001 - surface inventory issues as an admin-side error.
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        # The order the main page uses when no order is saved. The editor needs
        # occupied-disk counts to show it, and this response has none. None means
        # it could not be computed now; the editor then offers no reordering.
        automatic_view_order: list[str] | None
        try:
            runtime = await service.get_storage_view_runtime(snapshot=snapshot, ignore_saved_view_order=True)
            automatic_view_order = list(runtime.view_order)
        except Exception:  # noqa: BLE001 - the enclosure list is still useful without the order.
            logger.warning("Automatic view order unavailable for system %s", service.system.id, exc_info=True)
            automatic_view_order = None
        return JSONResponse(
            {
                "ok": True,
                "system_id": service.system.id,
                "enclosures": serialize_live_enclosures(service, snapshot.enclosures),
                "automatic_view_order": automatic_view_order,
            }
        )

    @router.post("/api/admin/profiles")
    async def save_profile(payload: EnclosureProfileRequest) -> JSONResponse:
        settings = reload_app_settings()
        profile_service = ProfileBuilderService(settings.config_file, settings.paths.profile_file)
        try:
            saved_profile, updated_existing = await asyncio.to_thread(
                profile_service.save_profile,
                payload,
                settings,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        refreshed_settings = reload_app_settings()
        serialized_profiles = serialize_profiles(refreshed_settings)
        serialized_profile = next(
            (profile for profile in serialized_profiles if profile["id"] == saved_profile.id),
            None,
        )
        return await config_mutation_response(
            {
                "ok": True,
                "profile": serialized_profile,
                "profiles": serialized_profiles,
                "updated_existing": updated_existing,
            },
            before=settings,
            after=refreshed_settings,
            lead=(
                "Custom enclosure profile updated."
                if updated_existing
                else "Custom enclosure profile saved."
            ),
        )

    @router.delete("/api/admin/profiles/{profile_id}")
    async def delete_profile(profile_id: str) -> JSONResponse:
        settings = reload_app_settings()
        profile_service = ProfileBuilderService(settings.config_file, settings.paths.profile_file)

        def delete_unused() -> str:
            # A system saved meanwhile may use the profile, so look again while no other save can run.
            # delete_profile takes the profile lock: config then profiles, as everywhere.
            with _CONFIG_WRITE_LOCK:
                return profile_service.delete_profile(profile_id, reload_app_settings())

        try:
            deleted_label = await asyncio.to_thread(delete_unused)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        refreshed_settings = reload_app_settings()
        return await config_mutation_response(
            {
                "ok": True,
                "profile_id": profile_id,
                "deleted_label": deleted_label,
                "profiles": serialize_profiles(refreshed_settings),
            },
            before=settings,
            after=refreshed_settings,
            lead=f"Deleted custom profile {deleted_label}.",
        )

    # -- backup library (#398/#573): proxied to the backup scheduler sidecar -----------

    _BACKUP_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
    _UNAVAILABLE_LIBRARY = {
        "available": False,
        "running": None,
        "classes": {
            "config": {"enabled": False, "last_run": None, "pending_changes": 0},
            "full": {"enabled": False, "last_run": None, "next_run_at": None},
        },
        "targets": [],
        "artifacts": [],
        "storage": {},
    }

    def backup_id_or_404(artifact_id: str) -> str:
        import re

        if not re.fullmatch(_BACKUP_ID_PATTERN, artifact_id or ""):
            raise HTTPException(status_code=404, detail="Backup not found.")
        return artifact_id

    scheduler_unavailable_detail = "The backup scheduler service is not available."
    # #1188: the one thing the apply route says when no usable answer to a
    # clean-up came back, whatever the reason. It asks the scheduler nothing
    # more: no later read can tell what this request did. The page uses the
    # same words.
    cleanup_no_answer_detail = (
        "No answer came back for this clean-up. It may have run, may still be running, or may not have "
        "started. Reload this page in a few minutes and check Last clean-up before starting another."
    )

    def is_cleanup_result(payload: Any) -> bool:
        """The shape the scheduler's apply route returns for a finished clean-up."""

        if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
            return False
        for key in ("deleted", "already_missing", "not_attempted", "downgraded", "kept_after_replan"):
            items = payload.get(key)
            if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
                return False
        failed = payload.get("failed")
        return failed is None or (
            isinstance(failed, dict) and isinstance(failed.get("id"), str) and isinstance(failed.get("error"), str)
        )

    async def scheduler_request_by(deadline: float, client: Any, method: str, path: str, **kwargs: Any) -> Any:
        """One scheduler request that ends by ``deadline``, including any wait for a worker thread."""

        remaining = max(0.0, deadline - time.monotonic())
        return await asyncio.wait_for(
            asyncio.to_thread(client.request, method, path, deadline=deadline, **kwargs), timeout=remaining + 1.0
        )

    async def scheduler_call(method: str, path: str, body: dict[str, Any] | None = None) -> JSONResponse:
        client = get_backup_scheduler_client()
        try:
            response = await asyncio.to_thread(client.request, method, path, body=body, actor="admin")
        except SchedulerUnavailableError:
            raise HTTPException(status_code=503, detail=scheduler_unavailable_detail) from None
        payload = response.payload if isinstance(response.payload, dict) else {"detail": "Unexpected answer."}
        if response.status >= 400:
            raise HTTPException(status_code=response.status, detail=str(payload.get("detail") or "Backup request failed."))
        return JSONResponse(payload, status_code=response.status)

    @router.get("/api/admin/backups")
    async def list_backups() -> JSONResponse:
        client = get_backup_scheduler_client()
        try:
            response = await asyncio.to_thread(client.request, "GET", "/internal/backups")
        except SchedulerUnavailableError:
            payload = {**_UNAVAILABLE_LIBRARY, "detail": scheduler_unavailable_detail}
        else:
            payload = response.payload
            if response.status >= 400 or not isinstance(payload, dict):
                payload = {**_UNAVAILABLE_LIBRARY, "detail": "The backup scheduler could not list backups."}
        # The scheduler knows its backups. Without it, the status files and the database still show backup health (#2059, #1968).
        payload = dict(payload)
        scheduler_loss = payload.pop("lost_history", None)
        restore_paused = await asyncio.to_thread(restore_marker_present)
        settings = get_history_settings()
        loss = None if restore_paused else (scheduler_loss or await asyncio.to_thread(known_loss, get_history_store(), settings))
        from history_service.backup_health import status_file_summary

        file_warnings, file_problems, age_note = await asyncio.to_thread(
            status_file_summary,
            archive_path=None if payload.get("available") else settings.backup_archive_status_file,
            scheduled_path=settings.scheduled_backup_status_file,
            scheduler_full=payload.get("classes", {}).get("full"),
            restore_paused=restore_paused,
        )
        warnings = list(dict.fromkeys([*(payload.get("warnings") or []), *file_warnings]))
        problems = list(dict.fromkeys([*(payload.get("problems") or []), *file_problems, *([describe(loss)] if loss else [])]))
        notices = [*(payload.get("notices") or []), *([age_note] if age_note else [])]
        return JSONResponse({**payload, "warnings": warnings, "problems": problems, "notices": notices, "can_start_over": can_start_over(loss)})

    @router.post("/api/admin/backups/run")
    async def run_backup(payload: dict[str, Any]) -> JSONResponse:
        backup_class = payload.get("backup_class") if isinstance(payload, dict) else None
        if backup_class not in ("config", "full"):
            raise HTTPException(status_code=400, detail="backup_class must be config or full.")
        return await scheduler_call("POST", "/internal/backups/run", {"backup_class": backup_class})

    # Policy and target editor (#573). Secrets stay file-only: the view reports
    # present/missing per *_file setting and never returns the path itself.
    @router.get("/api/admin/backups/policy")
    async def get_backup_policy() -> JSONResponse:
        from history_service.backup_archive.editor import (
            PolicyEditError,
            load_editor_view,
        )

        settings = reload_app_settings()
        try:
            view = await asyncio.to_thread(load_editor_view, settings.config_file, dict(os.environ))
        except PolicyEditError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(view)

    @router.put("/api/admin/backups/policy")
    async def save_backup_policy(payload: dict[str, Any]) -> JSONResponse:
        from history_service.backup_archive.editor import (
            PolicyEditError,
            apply_editor_change,
        )

        settings = reload_app_settings()
        try:
            view = await asyncio.to_thread(
                apply_editor_change,
                settings.config_file,
                payload,
                dict(os.environ),
                write_lock=_CONFIG_WRITE_LOCK,
                record_change=record_config_change,
            )
        except PolicyEditError as exc:
            raise HTTPException(
                status_code=409 if exc.conflict else 400,
                detail=str(exc),
            ) from exc
        return JSONResponse({"ok": True, "restart_required": True, **view})

    @router.get("/api/admin/backups/lifecycle/plan")
    async def plan_backup_grooming() -> JSONResponse:
        return await scheduler_call("GET", "/internal/backups/lifecycle/plan")

    @router.post("/api/admin/backups/lifecycle/apply")
    async def apply_backup_grooming(payload: dict[str, Any]) -> JSONResponse:
        token = payload.get("plan_token") if isinstance(payload, dict) else None
        if not isinstance(token, str) or not token or len(token) > 128:
            raise HTTPException(status_code=400, detail="plan_token is required.")
        # #1188: apply reads kept copies back before deleting, so it gets its
        # own deadline. A result comes only from the scheduler's result; its
        # refusals before starting (400, 409) pass through. Anything else once
        # the connection was open, or no answer at all, gets the one fixed
        # message. Only a request that was never sent stays "not available",
        # with a fixed state so the page can say the clean-up did not start.
        client = get_backup_scheduler_client()
        deadline = time.monotonic() + backup_scheduler_client.LIFECYCLE_APPLY_DEADLINE_SECONDS
        try:
            response = await scheduler_request_by(
                deadline, client, "POST", "/internal/backups/lifecycle/apply", body={"plan_token": token}, actor="admin"
            )
        except (SchedulerNoAnswerError, TimeoutError):
            response = None
        except SchedulerUnavailableError:
            return admin_error_response(scheduler_unavailable_detail, 503, state="cleanup_not_sent")
        if response is not None:
            if response.status == 200 and is_cleanup_result(response.payload):
                return JSONResponse(response.payload, status_code=200)
            detail = response.payload.get("detail") if isinstance(response.payload, dict) else None
            if response.status in (400, 409) and isinstance(detail, str) and detail:
                raise HTTPException(status_code=response.status, detail=detail)
        return JSONResponse({"state": "cleanup_state_unknown", "detail": cleanup_no_answer_detail}, status_code=202)

    @router.post("/api/admin/backups/targets/{target_id}/test")
    async def test_backup_target(target_id: str) -> JSONResponse:
        return await scheduler_call("POST", f"/internal/backups/targets/{backup_id_or_404(target_id)}/test")

    @router.get("/api/admin/backups/{artifact_id}")
    async def get_backup(artifact_id: str) -> JSONResponse:
        return await scheduler_call("GET", f"/internal/backups/{backup_id_or_404(artifact_id)}")

    @router.post("/api/admin/backups/{artifact_id}/verify")
    async def verify_backup(artifact_id: str) -> JSONResponse:
        return await scheduler_call("POST", f"/internal/backups/{backup_id_or_404(artifact_id)}/verify")

    @router.post("/api/admin/backups/{artifact_id}/preserve")
    async def preserve_backup(artifact_id: str, payload: dict[str, Any]) -> JSONResponse:
        reason = payload.get("reason") if isinstance(payload, dict) else None
        if not isinstance(reason, str) or not reason.strip():
            raise HTTPException(status_code=400, detail="reason is required.")
        return await scheduler_call(
            "POST", f"/internal/backups/{backup_id_or_404(artifact_id)}/preserve", {"reason": reason}
        )

    @router.delete("/api/admin/backups/{artifact_id}/preserve")
    async def unpreserve_backup(artifact_id: str) -> JSONResponse:
        return await scheduler_call("DELETE", f"/internal/backups/{backup_id_or_404(artifact_id)}/preserve")

    @router.get("/api/admin/backups/{artifact_id}/download")
    async def download_backup(artifact_id: str) -> Response:
        client = get_backup_scheduler_client()
        try:
            response, chunks = await asyncio.to_thread(client.stream, backup_id_or_404(artifact_id))
        except SchedulerUnavailableError:
            raise HTTPException(status_code=503, detail=scheduler_unavailable_detail) from None
        if chunks is None:
            detail = response.payload.get("detail") if isinstance(response.payload, dict) else None
            raise HTTPException(status_code=response.status, detail=str(detail or "Backup could not be read."))
        headers = {"Content-Disposition": f'attachment; filename="{response.payload["filename"]}"'}
        if response.payload.get("length"):
            headers["Content-Length"] = str(response.payload["length"])
        if response.payload.get("sha256"):
            headers["X-Backup-Sha256"] = str(response.payload["sha256"])
        return StreamingResponse(
            iterate_in_threadpool(chunks), media_type="application/octet-stream", headers=headers
        )

    def catalog_archive_source(artifact_id: str) -> Any:
        async def source(_request: Request, body_description: str) -> Path:
            try:
                max_bytes = backup_capacity.operator_limit()
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            too_large_detail = (
                f"{body_description} exceeds the configured BACKUP_MAX_BYTES of {max_bytes}."
                if max_bytes is not None
                else f"{body_description} request body is too large."
            )
            client = get_backup_scheduler_client()
            try:
                workspace = work_folders.make("truenas-jbod-ui-admin-catalog-")
            except OSError as exc:
                if _is_storage_capacity_error(exc):
                    raise HTTPException(
                        status_code=507,
                        detail=f"{body_description} failed: insufficient free disk space or quota in temporary storage.",
                    ) from exc
                raise HTTPException(
                    status_code=500,
                    detail=f"{body_description} could not create temporary backup storage.",
                ) from exc
            archive_path = workspace / "bundle.archive"
            declared_length: list[int | None] = []

            def preflight(content_length: int | None) -> None:
                declared_length.append(content_length)
                if content_length is None:
                    return
                if max_bytes is not None and content_length > max_bytes:
                    raise HTTPException(status_code=413, detail=too_large_detail)
                try:
                    backup_capacity.require_space(workspace, 2 * content_length, body_description)
                except ValueError as exc:
                    raise HTTPException(status_code=507, detail=str(exc)) from exc

            def fetch() -> Any:
                descriptor = os.open(
                    archive_path,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                with os.fdopen(descriptor, "wb") as handle:
                    def before_write(total: int, chunk_size: int) -> None:
                        if total > chunk_size:
                            handle.flush()
                        try:
                            backup_capacity.require_space(workspace, total + chunk_size, body_description)
                        except ValueError as exc:
                            raise HTTPException(status_code=507, detail=str(exc)) from exc

                    result = client.download_to(
                        artifact_id,
                        handle,
                        preflight=preflight,
                        before_write=before_write,
                        max_bytes=max_bytes,
                    )
                    if result.status == 200:
                        handle.flush()
                        os.fsync(handle.fileno())
                if result.status == 200 and declared_length and declared_length[-1] is None:
                    try:
                        backup_capacity.require_space(
                            workspace, archive_path.stat().st_size, body_description
                        )
                    except ValueError as exc:
                        raise HTTPException(status_code=507, detail=str(exc)) from exc
                return result

            try:
                result = await run_retained_thread_worker(fetch)
            except SchedulerUnavailableError:
                archive_path.unlink(missing_ok=True)
                workspace.rmdir()
                raise HTTPException(status_code=503, detail=scheduler_unavailable_detail) from None
            except OSError as exc:
                archive_path.unlink(missing_ok=True)
                workspace.rmdir()
                if _is_storage_capacity_error(exc):
                    raise HTTPException(
                        status_code=507,
                        detail=f"{body_description} failed: insufficient free disk space or quota in temporary storage.",
                    ) from exc
                raise HTTPException(
                    status_code=500,
                    detail=f"{body_description} could not write the temporary backup copy.",
                ) from exc
            except BaseException:
                archive_path.unlink(missing_ok=True)
                workspace.rmdir()
                raise
            if result.status != 200:
                archive_path.unlink(missing_ok=True)
                workspace.rmdir()
                if result.status == 413:
                    raise HTTPException(status_code=413, detail=too_large_detail)
                detail = result.payload.get("detail") if isinstance(result.payload, dict) else None
                raise HTTPException(
                    status_code=result.status if result.status in (404, 409, 413, 502, 503) else 502,
                    detail=str(detail or f"{body_description} could not read the backup."),
                )
            return archive_path

        return source

    @router.post("/api/admin/backups/{artifact_id}/restore/inspect")
    @observe_backup_route("inspect")
    async def inspect_catalog_backup(artifact_id: str, request: Request) -> JSONResponse:
        return await inspect_archive(request, catalog_archive_source(backup_id_or_404(artifact_id)))

    @router.post("/api/admin/backups/{artifact_id}/restore/import")
    @observe_backup_route("import")
    async def import_catalog_backup(
        artifact_id: str,
        request: Request,
        stop_services: bool = Query(default=True),
        restart_services: bool = Query(default=True),
        confirm_unpaused: bool = Query(default=False),
    ) -> JSONResponse:
        return await import_archive(
            request,
            catalog_archive_source(backup_id_or_404(artifact_id)),
            stop_services,
            restart_services,
            confirm_unpaused=confirm_unpaused,
        )

    @router.get("/healthz")
    async def healthz() -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "started_at": SERVICE_STARTED_AT.isoformat(),
                "expires_at": compute_expires_at(get_admin_settings()).isoformat()
                if compute_expires_at(get_admin_settings())
                else None,
            }
        )

    @router.get("/livez")
    async def livez() -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "version": __version__,
            },
            status_code=200,
        )


    return router
