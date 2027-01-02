from __future__ import annotations

import asyncio
import base64
import logging
import os
import signal
import tempfile
from datetime import datetime, timedelta, timezone
from functools import lru_cache, wraps
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import yaml
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context

from admin_service.config import AdminSettings, get_admin_settings
from admin_service.services.backup_receipts import BackupInspectionReceiptStore
from admin_service.services.backup_scheduler_client import BackupSchedulerClient
from admin_service.services.esxi_host_prep import (
    PACKAGES_FOLDER,
    ESXiHostPrepService,
)
from admin_service.services.maintenance import AdminMaintenanceService
from admin_service.services.runtime_control import DOCKER_FAILURES, DockerRuntimeService
from app import __version__
from app.compose_profiles import kubernetes_runtime
from app.config import (
    PROXMOX_SAVED_TOKEN_PREFIX,
    SSHConfig,
    Settings,
    build_unknown_config_key_warnings,
    get_settings,
    runtime_behavior_settings_payload,
)
from app.env_values import env_log_level
from app.error_replies import error_reply
from app.logging_config import configure_service_logging
from app.http_auth import (
    BrowserWriteOriginDecision,
    basic_auth_matches,
    browser_write_origin_decision,
    configured_origin_identity,
    origin_identity,
    parse_host_header,
    request_host_allows_writes,
    unlisted_host_rejection_detail,
)
from app.metrics import observe_backup_operation
from app.request_context import current_request_id, generate_request_id
from app.script_json import register_script_json_filters
from app.models.domain import (
    QuantastorNodeDiscoveryRequest,
)
from app.services.combined_shelf_ids import combined_history_scope_warnings
from app.services.inventory import InventoryService
from app.services.bmc_bays import needs_bmc_number
from app.services.profile_builder import collect_profile_references
from app.services.profile_registry import ProfileRegistry, build_profile_reference_warnings, profile_is_system_layout
from app.services.quantastor_cli import build_quantastor_cli_invocation
from app.services.release_status import ReleaseStatusService, describe_release_status
from app.services.ssh_key_manager import SSHKeyManager, list_keys_with_warnings
from app.services.ssh_probe import SSHCommandResult, SSHLocalFailure, SSHProbe, ssh_exception_result, ssh_failure_public_summary
from app.services.storage_view_templates import list_storage_view_templates
from app.services.storage_views import resolve_system_storage_views, system_storage_views_are_generated
from app.services.system_setup import (
    PRESERVE_SECRET_SENTINEL,
    SECRET_REUSE_MISMATCH_DETAIL,
    default_ssh_commands_for_platform,
    legacy_delete_blocked_reason,
    resolve_preserved_secret,
    saved_token_unusable,
    setup_requirements_for_platform,
    system_is_unconfigured_placeholder,
)
from app.services.parsers import normalize_text
from history_service import backup_capacity, restore_marker, work_folders
from history_service.config import get_history_settings
from history_service.store import HistoryStore
from history_service.system_backup import (
    SENSITIVE_GROUP_KEYS,
    SystemBackupService,
    default_backup_included_paths,
    default_debug_included_paths,
    describe_bundle_groups,
    legacy_packed_limit,
)


BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
register_script_json_filters(templates.env)


@pass_context
def _url_path(context: Any, name: str, **path_params: Any) -> str:
    # Behind an HTTPS proxy Admin sees HTTP, and browsers block http:// scripts on an HTTPS page (#1972).
    return urlsplit(str(context["request"].url_for(name, **path_params))).path


templates.env.globals["url_for"] = _url_path


class TemporaryFileResponse(FileResponse):
    def __init__(self, *args: Any, cleanup: Callable[[], None], **kwargs: Any) -> None:
        self._cleanup = cleanup
        super().__init__(*args, **kwargs)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await asyncio.to_thread(self._cleanup)


async def run_file_export_worker(
    operation: Callable[..., Any],
    *args: Any,
    **kwargs: Any,
) -> tuple[Any, Any]:
    worker = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except BaseException:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        if worker.done() and not worker.cancelled():
            try:
                artifact, _maintenance = worker.result()
            except BaseException:
                pass
            else:
                artifact.cleanup()
        raise


configure_service_logging(
    log_level=env_log_level(),
    log_format=os.getenv("LOG_FORMAT", "text"),
    service_name="enclosure-admin",
)
# Keeps the "admin_service.main" logger name that operators' log filters already match.
logger = logging.getLogger("admin_service.main")


def admin_request_id() -> str:
    """The correlation id for the request being served (#418).

    `install_metrics` already mints one per request and logs it, so admin error
    responses publish that id rather than a second, unrelated one. A client
    cannot choose it: the middleware generates it and keeps any inbound
    `X-Request-ID` as the parent only. The fallback covers a failure raised
    outside the request context (a startup probe, or a direct handler call).
    """
    return current_request_id() or generate_request_id()


def admin_error_response(
    detail: Any,
    status_code: int,
    *,
    headers: dict[str, str] | None = None,
    log_level: int = logging.WARNING,
    exc_info: Any = None,
    state: str | None = None,
    code: str | None = None,
) -> Response:
    """One admin error surface: the correlation id in the body, header and log.

    The log line carries the id and the status only. Paths, hosts, request
    bodies and exception text stay out of it, so an operator can quote the id in
    a support thread without carrying appliance data along with it.
    """
    request_id = admin_request_id()
    logger.log(
        log_level,
        "Admin request failed (request id %s, status %s).",
        request_id,
        status_code,
        exc_info=exc_info,
    )
    extras: dict[str, Any] = {}
    if state:
        extras["state"] = state
    if code:
        extras["code"] = code
    return error_reply(detail, status_code, headers=headers, request_id=request_id, **extras)


def build_offline_recovery_state(
    *,
    expires_at: datetime | None,
    now: datetime | None,
    kubernetes: bool = False,
) -> dict[str, Any]:
    """What the operator should do once the sidecar's auto-stop time has passed.

    The browser clock must not be the thing that declares a shutdown, so the
    server states whether the deadline has passed and what to do about it. The
    guidance never offers to extend the TTL: only restarting the sidecar does.
    """
    if expires_at is None or now is None or now < expires_at:
        return {"expired": False, "summary": "", "next_step": ""}
    return {
        "expired": True,
        "summary": "Admin's auto-stop time has passed.",
        "next_step": (
            "Kubernetes normally restarts Admin. Reload this page in a moment."
            if kubernetes
            else "It stops on its own and does not come back by itself. If this page "
            "stops responding, run `docker compose up -d enclosure-admin` "
            "on the Docker host and reload it. This page cannot keep it running."
        ),
    }


async def system_not_configured_exception_handler(
    _: Request,
    exc: Exception,
) -> JSONResponse:
    return admin_error_response(str(exc), 404)


def observe_backup_route(operation: str):
    def decorator(handler: Callable[..., Any]):
        @wraps(handler)
        async def observed_handler(*args: Any, **kwargs: Any):
            started = asyncio.get_running_loop().time()
            outcome = "error"
            try:
                response = await handler(*args, **kwargs)
                outcome = "success"
                return response
            except HTTPException as exc:
                if 400 <= exc.status_code < 500:
                    outcome = "rejected"
                raise
            finally:
                observe_backup_operation(
                    service_name="enclosure-admin",
                    operation=operation,
                    outcome=outcome,
                    duration_seconds=max(0.0, asyncio.get_running_loop().time() - started),
                )

        return observed_handler

    return decorator


def _basic_auth_matches(authorization: str | None, settings: AdminSettings) -> bool:
    return basic_auth_matches(
        authorization,
        settings.auth_username,
        settings.auth_password,
    )


def _accepted_origin(request: Request, settings: AdminSettings) -> str:
    return (settings.public_origin or f"{request.url.scheme}://{request.url.netloc}").rstrip("/")


def _origin_decision(request: Request, settings: AdminSettings) -> BrowserWriteOriginDecision:
    # #779, #737: the Host-derived origin is only trusted for IPs, localhost and listed names.
    # A configured origin is compared without its trailing slashes; one made only
    # of slashes stays configured and matches no request origin.
    configured = settings.public_origin
    if configured:
        configured = configured.rstrip("/") or configured
    return browser_write_origin_decision(
        request,
        configured,
        settings.allowed_host_names,
        allow_host_fallback=True,
    )


def _unlisted_host(request: Request, settings: AdminSettings) -> bool:
    return _origin_decision(request, settings) == "unlisted_host"


def _request_origin_allowed(request: Request, settings: AdminSettings) -> bool:
    return _origin_decision(request, settings) == "allow"


def write_origin_notice(request: Request, settings: AdminSettings) -> str | None:
    """Notice shown on load when this address will be refused on save (#1972)."""
    if settings.public_origin or request_host_allows_writes(request, settings.allowed_host_names):
        return None
    hosts = request.headers.getlist("host")
    name = parse_host_header(hosts[0]) if len(hosts) == 1 else None
    where = "the Admin workload environment and roll out the change" if kubernetes_runtime() else ".env and recreate the admin container"
    if name is None:
        return f"Saving is blocked because this request's Host header could not be read. Open Admin by IP address, or set ADMIN_PUBLIC_ORIGIN in {where}. You can still read this page."
    allowed = ",".join(sorted({*settings.allowed_host_names, name}))
    return f"Saving is blocked at {name}. Open Admin by IP address or localhost, or set ADMIN_ALLOWED_HOSTS={allowed} in {where}. You can still read this page."


def _describe_request_origin(request: Request) -> str:
    identity = origin_identity(request.headers.get("origin") or request.headers.get("referer"))
    if identity is None:
        return "an unknown address"
    scheme, host, port = identity
    default_port = 443 if scheme == "https" else 80
    return f"{scheme}://{host}" if port == default_port else f"{scheme}://{host}:{port}"


def cross_origin_rejection_detail(request: Request, settings: AdminSettings) -> str:
    if _unlisted_host(request, settings):
        return unlisted_host_rejection_detail(
            request,
            service="The admin service",
            origin_setting="ADMIN_PUBLIC_ORIGIN",
            container="admin",
        )
    opened_at = _describe_request_origin(request)
    accepted = _accepted_origin(request, settings)
    if kubernetes_runtime():
        return (
            f"This page was opened at {opened_at}. Open the admin UI at {accepted}, or set ADMIN_PUBLIC_ORIGIN "
            f"to {opened_at} in the Admin workload environment and roll out the change."
        )
    return (
        f"This page was opened at {opened_at}, but the admin service only accepts changes "
        f"from {accepted}. Open the admin UI at {accepted}, or set ADMIN_PUBLIC_ORIGIN in "
        f".env to {opened_at} and recreate the admin container."
    )


def validate_admin_export_policy(
    settings: AdminSettings,
    *,
    encrypt: bool,
    scrub_secrets: bool,
) -> None:
    if encrypt or scrub_secrets or settings.allow_plaintext_backup_export:
        return
    raise ValueError(
        "Plaintext backup export is disabled. Enable encryption or explicitly set "
        "ADMIN_ALLOW_PLAINTEXT_BACKUP_EXPORT=true for a trusted-operator deployment."
    )


def limited_request_content_length(
    request: Request,
    *,
    max_bytes: int | None = None,
    body_description: str = "Backup import",
) -> int | None:
    too_large_detail = f"{body_description} request body is too large."
    raw_content_length = request.headers.get("content-length")
    if raw_content_length is None:
        return None
    try:
        content_length = int(raw_content_length)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Content-Length must be an integer.") from exc
    if content_length < 0:
        raise HTTPException(status_code=400, detail="Content-Length must not be negative.")
    if max_bytes is not None and content_length > max_bytes:
        raise HTTPException(status_code=413, detail=too_large_detail)
    return content_length


async def stream_limited_request_body_to_file(
    request: Request,
    *,
    max_bytes: int | None = None,
    body_description: str = "Backup import",
    workspace_parent: Path | None = None,
    workspace_prefix: str = "truenas-jbod-ui-admin-import-",
) -> Path:
    backup_upload = max_bytes is None
    if backup_upload:
        try:
            max_bytes = backup_capacity.operator_limit()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    declared = limited_request_content_length(
        request, max_bytes=None if backup_upload else max_bytes, body_description=body_description,
    )
    too_large_detail = f"{body_description} request body is too large."
    if backup_upload and max_bytes is not None:
        too_large_detail = f"{body_description} exceeds the configured BACKUP_MAX_BYTES of {max_bytes}."
        if declared is not None and declared > max_bytes:
            raise HTTPException(status_code=413, detail=too_large_detail)

    staging = workspace_parent or Path(tempfile.gettempdir())

    async def require_upload_space(size: int) -> None:
        # Leave enough room for the private inspection copy, even without a
        # Content-Length. Run filesystem queries outside the event loop.
        try:
            await _run_retained_staging_io(backup_capacity.require_space, staging, size, "Backup upload")
        except ValueError as exc:
            raise HTTPException(status_code=507, detail=str(exc)) from exc

    if backup_upload and declared is not None:
        await require_upload_space(2 * declared)
    # Staging file I/O (create, write, fsync, close, cleanup) runs in a worker
    # thread so slow storage cannot stop the event loop (#1230). Only one
    # write is in flight: the next chunk is read after the previous write
    # settles, which bounds the buffered body to one chunk.
    archive_path, descriptor = await _run_retained_staging_io(
        _open_private_upload_file,
        workspace_parent,
        workspace_prefix,
        discard_result=lambda opened: _discard_upload_file(*opened),
    )
    try:
        total = 0
        prefix = b""
        legacy_limit = None
        async for chunk in request.stream():
            total += len(chunk)
            if backup_upload and len(prefix) < 8:
                prefix += chunk[:8 - len(prefix)]
                if len(prefix) == 8:
                    legacy_limit = legacy_packed_limit(prefix)
            if legacy_limit is not None and max(total, declared or 0) > legacy_limit:
                raise HTTPException(status_code=413, detail=f"{body_description} exceeds the legacy archive size limit.")
            if max_bytes is not None and total > max_bytes:
                raise HTTPException(status_code=413, detail=too_large_detail)
            if chunk:
                if backup_upload:
                    await require_upload_space(total + len(chunk))
                await _run_retained_staging_io(_write_all, descriptor, chunk)
        # The worker closes the descriptor even when fsync fails, so cleanup
        # must not close that number again.
        closing, descriptor = descriptor, None
        await _run_retained_staging_io(_fsync_and_close, closing)
        return archive_path
    except BaseException:
        # Every earlier staging call has settled (each one is retained across
        # cancellation), so nothing else uses the file when it is removed.
        await _run_retained_staging_io(_discard_upload_file, archive_path, descriptor)
        raise


async def _run_retained_staging_io(
    function: Callable[..., Any],
    *args: Any,
    discard_result: Callable[[Any], None] | None = None,
) -> Any:
    """Run blocking staging I/O in a worker and wait for it even if cancelled.

    Cancelling the request must not let cleanup remove a file that the worker
    is still writing, so a cancellation is re-raised only after the worker
    has finished. ``discard_result`` releases a result that a cancelled
    caller will never receive, such as a newly created staging file.
    """
    operation = asyncio.ensure_future(asyncio.to_thread(function, *args))
    try:
        await asyncio.wait((operation,))
    except asyncio.CancelledError as cancellation:
        while not operation.done():
            try:
                await asyncio.wait((operation,))
            except asyncio.CancelledError:
                continue
        if (
            not operation.cancelled()
            and operation.exception() is None
            and discard_result is not None
        ):
            await _run_retained_staging_io(discard_result, operation.result())
        raise cancellation
    return operation.result()


def _open_private_upload_file(workspace_parent: Path | None, workspace_prefix: str) -> tuple[Path, int]:
    workspace = (
        work_folders.make(workspace_prefix)
        if workspace_parent is None
        else Path(tempfile.mkdtemp(prefix=workspace_prefix, dir=str(workspace_parent)))
    )
    archive_path = workspace / "bundle.archive"
    try:
        descriptor = os.open(
            archive_path,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
    except BaseException:
        archive_path.unlink(missing_ok=True)
        workspace.rmdir()
        raise
    return archive_path, descriptor


def _write_all(descriptor: int, chunk: bytes) -> None:
    view = memoryview(chunk)
    while view:
        written = os.write(descriptor, view)
        view = view[written:]


def _fsync_and_close(descriptor: int) -> None:
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _discard_upload_file(archive_path: Path, descriptor: int | None) -> None:
    if descriptor is not None:
        try:
            os.close(descriptor)
        except OSError:
            pass
    archive_path.unlink(missing_ok=True)
    archive_path.parent.rmdir()


SERVICE_STARTED_AT = datetime.now(timezone.utc)


def reload_app_settings() -> Settings:
    get_settings.cache_clear()
    return get_settings()


@lru_cache
def get_history_store() -> HistoryStore:
    history_settings = get_history_settings()
    return HistoryStore(
        history_settings.sqlite_path,
        recover_unreadable_database=False,
        segment_catalog_path=history_settings.segment_catalog_path,
        initialize=False,
    )


def decode_optional_secret_header(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    try:
        decoded = base64.b64decode(value.encode("ascii"), validate=True)
    except (UnicodeEncodeError, ValueError) as exc:
        raise ValueError("Backup passphrase header was not valid base64.") from exc
    try:
        return decoded.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Backup passphrase header was not valid UTF-8.") from exc


def resolve_saved_secondary_secret(
    settings: Settings,
    system_id: str | None,
    incoming: str | None,
    saved_value: Callable[[Any], str | None],
    matches_saved_connection: Callable[[Any], bool],
) -> str | None:
    if incoming != PRESERVE_SECRET_SENTINEL:
        return incoming
    system = next((item for item in settings.systems if item.id == system_id), None)
    if system is None or not matches_saved_connection(system):
        raise ValueError(SECRET_REUSE_MISMATCH_DETAIL)
    existing = saved_value(system) if system is not None else None
    return resolve_preserved_secret(incoming, existing)


@lru_cache
def get_backup_service() -> SystemBackupService:
    history_settings = get_history_settings()
    return SystemBackupService(history_settings, get_history_store(), get_settings(), backup_folders={
        "HISTORY_BACKUP_DIR": history_settings.backup_dir,
        "HISTORY_LONG_TERM_BACKUP_DIR": history_settings.long_term_backup_dir,
        "SCHEDULED_BACKUP_DIR": (os.getenv("SCHEDULED_BACKUP_DIR") or "").strip(),
    })


@lru_cache
def get_backup_scheduler_client() -> BackupSchedulerClient:
    return BackupSchedulerClient()


@lru_cache
def get_backup_receipt_store() -> BackupInspectionReceiptStore:
    return BackupInspectionReceiptStore()


@lru_cache
def get_runtime_service() -> DockerRuntimeService:
    return DockerRuntimeService(get_admin_settings())


@lru_cache
def get_maintenance_service() -> AdminMaintenanceService:
    admin_settings = get_admin_settings()
    return AdminMaintenanceService(
        get_backup_service(),
        get_runtime_service(),
        clean_backup_targets=admin_settings.clean_backup_targets,
    )


@lru_cache
def get_esxi_host_prep_service() -> ESXiHostPrepService:
    admin_settings = get_admin_settings()
    return ESXiHostPrepService(
        str(Path(admin_settings.host_prep_temp_dir) / PACKAGES_FOLDER),
        work_root=admin_settings.host_prep_temp_dir,
        stale_ttl_seconds=admin_settings.host_prep_stale_ttl_seconds,
        max_staged_packages=admin_settings.host_prep_max_packages,
        max_staged_bytes=admin_settings.host_prep_max_bytes,
    )


@lru_cache
def get_release_status_service() -> ReleaseStatusService:
    settings = reload_app_settings()
    return ReleaseStatusService(
        current_version=__version__,
        enabled=settings.app.release_check_enabled,
        repo_full_name=settings.app.release_check_repo,
        interval_seconds=settings.app.release_check_interval_seconds,
        timeout_seconds=settings.app.release_check_timeout_seconds,
    )


def _format_count(value: int, singular: str, plural: str | None = None) -> str:
    label = singular if value == 1 else (plural or f"{singular}s")
    return f"{value} {label}"


def format_history_cleanup_summary(summary: dict[str, Any]) -> str:
    tracked_slots = int(summary.get("tracked_slots", 0) or 0)
    event_count = int(summary.get("event_count", 0) or 0)
    metric_sample_count = int(summary.get("metric_sample_count", 0) or 0)
    return ", ".join(
        (
            _format_count(tracked_slots, "tracked slot"),
            _format_count(event_count, "event"),
            _format_count(metric_sample_count, "metric sample"),
        )
    )


def format_history_system_summary(summary: dict[str, Any]) -> str:
    total_rows = int(summary.get("total_rows", 0) or 0)
    return (
        f"{summary.get('system_label') or summary.get('system_id')} "
        f"({_format_count(total_rows, 'saved history row')}; {format_history_cleanup_summary(summary)})"
    )


def validate_admin_public_origin(admin_settings: AdminSettings) -> None:
    if (
        admin_settings.auth_mode == "basic"
        and configured_origin_identity(admin_settings.public_origin) is None
    ):
        raise ValueError(
            "ADMIN_PUBLIC_ORIGIN must be an absolute HTTP(S) origin that matches the address "
            "shown in the browser for the admin UI, for example http://jbod-admin.example.test:8082. "
            "Basic authentication requires this origin check."
        )


def interrupted_restore_notice() -> str | None:
    return restore_marker.notice("admin", *_restore_marker_folders())


def interrupted_restore_warning() -> list[dict[str, Any]]:
    """The notice, and whether "Finish or undo" can settle it or only another restore can (#2106)."""
    if not (line := interrupted_restore_notice()):
        return []
    journal = restore_marker.journal_operation(restore_marker.history_paths()[0])
    return [{"code": "restore_interrupted", "message": line, "can_settle": journal not in (None, "rotate")}]


def restore_marker_present() -> bool:
    return restore_marker.has_marker(*_restore_marker_folders())


def _restore_marker_folders() -> tuple[Path, Path]:
    return restore_marker.config_folder(), restore_marker.history_paths()[0].parent


def clean_up_after_killed_jobs() -> None:
    """At start-up: name an interrupted restore, and remove work folders nobody uses (#1967)."""
    try:
        if line := interrupted_restore_notice():
            logger.error("%s", line)
        restore_marker.remove_abandoned_work_folders(*_restore_marker_folders())
    except Exception as exc:
        logger.warning("Clean-up after killed backups and restores failed: %s", exc)


def build_combined_shelf_history_warnings(history_settings: Any) -> list[dict[str, str]]:
    """History scopes still filed under a split combined shelf id (#1006).

    Optional context for the banner: a missing, segmented or unreadable
    history database contributes nothing rather than failing the admin page.
    """

    if history_settings.segment_catalog_path or not Path(history_settings.sqlite_path).is_file():
        return []
    try:
        scopes = get_history_store().list_scopes(include_activity_counts=False)
    except Exception:  # noqa: BLE001 - an optional warning must not break the admin state.
        logger.warning("Unable to check history for combined shelf scopes", exc_info=True)
        return []
    return combined_history_scope_warnings(scopes)


async def build_admin_state_payload(request: Request) -> dict[str, Any]:
    settings = reload_app_settings()
    runtime_service = get_runtime_service()
    key_manager = SSHKeyManager(settings.config_file)
    admin_settings = get_admin_settings()
    history_settings = get_history_settings()
    expires_at = compute_expires_at(admin_settings)
    release_status = get_release_status_service().snapshot()
    (
        runtime_payload,
        (ssh_keys, key_warnings),
        combined_shelf_warnings,
        staged_packages,
    ) = await asyncio.gather(
        build_runtime_payload(runtime_service),
        asyncio.to_thread(list_keys_with_warnings, key_manager, settings),
        asyncio.to_thread(build_combined_shelf_history_warnings, history_settings),
        asyncio.to_thread(get_esxi_host_prep_service().list_staged_packages),
    )
    serialized_systems = serialize_systems(settings)
    return {
        "ok": True,
        "app_version": __version__,
        "release_status": release_status,
        "admin": {
            "title": admin_settings.app_name,
            "config_managed": admin_settings.config_managed,
            "started_at": SERVICE_STARTED_AT.isoformat(),
            "expires_at": expires_at.isoformat() if expires_at else None,
            "auto_stop_seconds": admin_settings.auto_stop_seconds,
            "public_origin": resolve_public_origin(admin_settings, request),
            "accepted_origin": _accepted_origin(request, admin_settings),
            "write_origin_notice": write_origin_notice(request, admin_settings),
            "offline_recovery": build_offline_recovery_state(
                kubernetes=runtime_payload.get("mode") == "kubernetes",
                expires_at=expires_at,
                now=datetime.now(timezone.utc),
            ),
        },
        "systems": serialized_systems,
        "default_system_id": settings.default_system_id if serialized_systems else None,
        "profiles": serialize_profiles(settings),
        "layout_slot_number_base": settings.layout.slot_number_base,
        "configuration_warnings": [
            *interrupted_restore_warning(),
            *settings.admin.address_warnings,
            *build_unknown_config_key_warnings(settings),
            *build_profile_reference_warnings(settings),
            *combined_shelf_warnings,
        ],
        "storage_view_templates": serialize_storage_view_templates(),
        "setup_platform_defaults": serialize_platform_defaults(),
        "ssh_keys": ssh_keys,
        "ssh_key_warnings": key_warnings,
        "esxi_host_prep": {
            "temp_dir": admin_settings.host_prep_temp_dir,
            "staged_packages": staged_packages,
        },
        "runtime": runtime_payload,
        "runtime_behavior": runtime_behavior_settings_payload(settings),
        "backup_defaults": {
            "packaging": "tar.zst",
            "stop_services": False,
            "restart_services": True,
            "import_stop_services": True,
            "import_restart_services": True,
            "included_paths": [*default_backup_included_paths(), *sorted(SENSITIVE_GROUP_KEYS)],
            "debug_packaging": "tar.zst",
            "debug_stop_services": False,
            "debug_restart_services": True,
            "debug_included_paths": default_debug_included_paths(),
            "debug_scrub_secrets": True,
            "debug_scrub_disk_identifiers": True,
            "allow_plaintext_backup_export": admin_settings.allow_plaintext_backup_export,
            "path_groups": describe_bundle_groups(settings, history_settings),
        },
        "paths": {
            "config_file": settings.config_file,
            "runtime_overrides_file": settings.paths.runtime_overrides_file,
            "profile_file": settings.paths.profile_file,
            "mapping_file": settings.paths.mapping_file,
            "sas_fabric_alias_file": settings.paths.sas_fabric_alias_file,
            "slot_detail_cache_file": settings.paths.slot_detail_cache_file,
            "history_db": history_settings.sqlite_path,
            "tls_dir": str(Path(settings.config_file).parent / "tls"),
        },
    }


async def build_runtime_payload(runtime_service: DockerRuntimeService | None = None) -> dict[str, Any]:
    service = runtime_service or get_runtime_service()
    runtime_payload = await asyncio.to_thread(service.status_payload)
    return annotate_runtime_versions(runtime_payload, get_release_status_service().snapshot())


RUNTIME_OBSERVATION_CONTAINER_FIELDS = (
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
    "version_sync_state",
)


def project_runtime_observation(runtime_payload: dict[str, Any] | None) -> dict[str, Any]:
    payload = dict(runtime_payload or {})
    available = bool(payload.get("available"))
    containers: list[dict[str, Any]] = []
    for raw_container in payload.get("containers") or []:
        if not isinstance(raw_container, dict):
            continue
        container = {
            field_name: raw_container.get(field_name)
            for field_name in RUNTIME_OBSERVATION_CONTAINER_FIELDS
        }
        raw_release_status = raw_container.get("release_status")
        release_status = raw_release_status if isinstance(raw_release_status, dict) else {}
        container["release_status"] = {
            "status": release_status.get("status"),
            "summary": release_status.get("summary"),
        }
        container["version_sync_summary"] = (
            "Running container could not report a version."
            if raw_container.get("version_probe_error")
            else raw_container.get("version_sync_summary")
        )
        if "response_ms" in raw_container:
            container["response_ms"] = raw_container["response_ms"]
        containers.append(container)
    mode = payload.get("mode")
    metadata = {}
    if mode in ("docker", "kubernetes", "unknown"):
        metadata["mode"] = mode
    if "can_pause_writers" in payload:
        metadata["can_pause_writers"] = payload["can_pause_writers"]
    if mode == "kubernetes":
        pod = payload.get("pod") or {}
        metadata["pod"] = {key: pod[key] for key in ("name", "namespace", "node") if pod.get(key)}
    detail = None
    if not available:
        if "mode" not in metadata:
            detail = "Docker runtime control is unavailable."
        elif mode == "docker" and payload.get("detail") in DOCKER_FAILURES:
            detail = payload["detail"]
    return {
        **metadata,
        "available": available,
        "detail": detail,
        "version_state": payload.get("version_state"),
        "version_detail": payload.get("version_detail"),
        "containers": containers,
    }


def annotate_runtime_versions(
    runtime_payload: dict[str, Any] | None,
    release_status: dict[str, Any] | None,
) -> dict[str, Any]:
    payload = dict(runtime_payload or {})
    # A health observation is not a container lifecycle or release comparison.
    if not payload.get("available"):
        return payload
    containers = [dict(item) for item in payload.get("containers", [])]
    release_payload = dict(release_status or {})
    latest_tag = str(release_payload.get("latest_tag") or "").strip() or None
    running_versions = sorted(
        {
            str(item.get("running_version") or "").strip()
            for item in containers
            if item.get("running") and str(item.get("running_version") or "").strip()
        }
    )
    probe_errors_present = any(item.get("running") and item.get("version_probe_error") for item in containers)
    for item in containers:
        running_version = str(item.get("running_version") or "").strip() or None
        if running_version:
            release_state, release_summary = describe_release_status(running_version, latest_tag)
        elif latest_tag:
            release_state, release_summary = "known", f"Latest stable {latest_tag}"
        else:
            release_state = str(release_payload.get("status") or "unknown")
            release_summary = str(release_payload.get("summary") or "Checking for updates...")

        if item.get("running") is None:
            sync_state, sync_summary = "unknown", ""
        elif not item["running"]:
            sync_state = "stopped"
            sync_summary = "Container is not running."
        elif item.get("version_probe_error"):
            sync_state = "unknown"
            sync_summary = f"Version probe failed: {item['version_probe_error']}"
        elif len(running_versions) > 1 and running_version:
            peer_versions = [version for version in running_versions if version != running_version]
            sync_state = "out_of_sync"
            sync_summary = f"Differs from {', '.join(peer_versions)}."
        elif probe_errors_present and running_version:
            sync_state = "partial"
            sync_summary = "Other running containers could not report a version."
        elif running_version:
            sync_state = "aligned"
            sync_summary = "Matches other running containers."
        else:
            sync_state = "unknown"
            sync_summary = "Running container did not report a version."

        item["latest_version"] = latest_tag
        item["release_status"] = {
            "status": release_state,
            "summary": release_summary,
        }
        item["version_sync_state"] = sync_state
        item["version_sync_summary"] = sync_summary

    payload["containers"] = containers
    return payload


def _load_raw_config_dict(config_file: str) -> dict[str, Any]:
    path = Path(config_file)
    if not path.is_file():
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def unused_token_note(before: Settings, after: Settings, system_id: str) -> str | None:
    """Admin keeps the token file that a save or delete put out of use, as it keeps SSH keys. Say so."""
    old, new = (next((item.truenas.token_secret_file for item in settings.systems if item.id == system_id), None) or ""
                for settings in (before, after))
    if old == new or not old.startswith(PROXMOX_SAVED_TOKEN_PREFIX):
        return None
    return (f"The old token secret stays in config/ssh as the unused file {Path(old).name}, and in full backups with "
            "secrets: if it must stop working, revoke the token in Proxmox, then delete the file by hand.")


def serialize_systems(settings: Settings) -> list[dict[str, Any]]:
    raw_config = _load_raw_config_dict(settings.config_file)
    if system_is_unconfigured_placeholder(settings, raw_config):
        return []
    profile_registry = ProfileRegistry(settings)
    has_saved = bool(raw_config.get("systems"))
    return [
        {
            "id": system.id,
            "label": system.label,
            "platform": system.truenas.platform,
            "default_profile_id": system.default_profile_id,
            "is_default": system.id == settings.default_system_id,
            "in_systems_list": has_saved,
            **({"from_env": not has_saved, "delete_blocked_reason": blocked}
               if (blocked := legacy_delete_blocked_reason(raw_config, system.id)) else {}),
            "truenas_host": system.truenas.host,
            "api_key": "",
            "api_key_configured": bool(system.truenas.api_key),
            "api_user": system.truenas.api_user,
            **({"token_id": system.truenas.token_id, "tls_leaf_sha256": system.truenas.tls_leaf_sha256,
                "token_secret_configured": (system.truenas.token_secret_file or "").startswith(PROXMOX_SAVED_TOKEN_PREFIX),
                "token_secret_unusable": saved_token_unusable(settings.config_file, system.truenas.token_secret_file)}
               if system.truenas.platform == "proxmox" else {}),
            "api_password": "",
            "api_password_configured": bool(system.truenas.api_password),
            "verify_ssl": bool(system.truenas.verify_ssl),
            "tls_ca_bundle_path": system.truenas.tls_ca_bundle_path,
            "tls_pin_leaf": system.truenas.tls_pin_leaf,
            "tls_server_name": system.truenas.tls_server_name,
            "enclosure_filter": system.truenas.enclosure_filter,
            "timeout_seconds": system.truenas.timeout_seconds,
            "ssh_enabled": bool(system.ssh.enabled),
            "ssh_host": system.ssh.host,
            "ssh_extra_hosts": list(system.ssh.extra_hosts),
            "ha_enabled": bool(
                system.ssh.ha_enabled
                or (
                    system.truenas.platform == "quantastor"
                    and (system.ssh.ha_nodes or system.ssh.extra_hosts)
                )
            ),
            "ha_nodes": serialize_system_ha_nodes(system),
            "ssh_port": system.ssh.port,
            "ssh_user": system.ssh.user,
            "ssh_key_id": system.ssh.key_id,
            "ssh_key_path": system.ssh.key_path,
            "ssh_key_path_explicit": "key_path" in system.ssh.model_fields_set,
            "ssh_password": "",
            "ssh_password_configured": bool(system.ssh.password),
            "ssh_sudo_password": "",
            "ssh_sudo_password_configured": bool(system.ssh.sudo_password),
            "ssh_strict_host_key_checking": bool(system.ssh.strict_host_key_checking),
            "ssh_timeout_seconds": system.ssh.timeout_seconds,
            "ssh_commands": [
                f"Saved command {index} (hidden)"
                for index, _command in enumerate(system.ssh.commands, start=1)
            ],
            "ssh_commands_redacted": bool(system.ssh.commands),
            "ssh_commands_count": len(system.ssh.commands),
            "bmc_enabled": bool(system.bmc.enabled),
            "bmc_host": system.bmc.host,
            "bmc_username": system.bmc.username,
            "bmc_password": "",
            "bmc_password_configured": bool(system.bmc.password),
            "bmc_verify_ssl": bool(system.bmc.verify_ssl),
            "first_bmc_bay_number": system.first_bmc_bay_number,
            "bmc_timeout_seconds": system.bmc.timeout_seconds,
            "storage_views": serialize_storage_views(system, profile_registry),
            "auto_storage_views": bool(system.auto_storage_views),
            "view_order": list(system.view_order),
        }
        for system in settings.systems
    ]


def serialize_system_ha_nodes(system: Any) -> list[dict[str, Any]]:
    explicit_nodes = list(getattr(system.ssh, "ha_nodes", []) or [])
    if explicit_nodes:
        return [
            {
                "system_id": node.system_id,
                "label": node.label,
                "host": node.host,
            }
            for node in explicit_nodes[:3]
            if node.system_id or node.label or node.host
        ]

    if getattr(system.truenas, "platform", None) != "quantastor":
        return []

    legacy_hosts = [
        normalize_text(system.ssh.host),
        *[
            normalize_text(value)
            for value in (system.ssh.extra_hosts or [])
        ],
    ]
    nodes: list[dict[str, Any]] = []
    for index, host in enumerate(host for host in legacy_hosts if host):
        nodes.append(
            {
                "system_id": None,
                "label": f"Configured Node {index + 1}",
                "host": host,
            }
        )
    return nodes[:3]


def serialize_storage_views(system: Any, profile_registry: ProfileRegistry) -> list[dict[str, Any]]:
    stored_views = resolve_system_storage_views(system, profile_registry)
    # Generated views are shown in the editor but are not saved until the user
    # changes them, so a Save cannot pin a layout nobody chose (#953).
    generated = system_storage_views_are_generated(system)
    return [
        {
            "id": storage_view.id,
            "generated": generated,
            "label": storage_view.label,
            "kind": storage_view.kind,
            "template_id": storage_view.template_id,
            "profile_id": storage_view.profile_id,
            "enabled": bool(storage_view.enabled),
            "order": storage_view.order,
            "render": storage_view.render.model_dump(mode="json"),
            "binding": storage_view.binding.model_dump(mode="json", exclude_none=True),
            "layout_overrides": (
                storage_view.layout_overrides.model_dump(mode="json")
                if storage_view.layout_overrides is not None
                else None
            ),
        }
        for storage_view in sorted(
            stored_views,
            key=lambda item: (item.order, item.label.lower(), item.id),
        )
    ]


def serialize_storage_view_templates() -> list[dict[str, Any]]:
    return [
        template.model_dump(mode="json")
        for template in list_storage_view_templates()
    ]


def serialize_profiles(settings: Settings) -> list[dict[str, Any]]:
    registry = ProfileRegistry(settings)
    custom_profile_ids = {profile.id for profile in settings.profiles}
    reference_map = collect_profile_references(settings)
    profiles = []
    for profile in registry.list_profiles():
        references = reference_map.get(profile.id, {})
        is_custom = profile.id in custom_profile_ids
        profiles.append(
            {
                **profile.model_dump(mode="json"),
                "slot_count": profile.slot_count,
                "is_custom": is_custom,
                "source": "custom" if is_custom else "built-in",
                "reference_count": int(references.get("count", 0) or 0),
                "needs_bmc_number": needs_bmc_number(profile),
                "system_layout": profile_is_system_layout(profile),
            }
        )
    return profiles


def serialize_quantastor_nodes(raw_data: Any) -> list[dict[str, Any]]:
    if raw_data is None:
        return []

    hardware_system_ids = {
        system_id
        for system_id in (
            normalize_text(str(item.get("storageSystemId")) if item.get("storageSystemId") is not None else None)
            for item in [*(getattr(raw_data, "hw_disks", []) or []), *(getattr(raw_data, "hw_enclosures", []) or [])]
        )
        if system_id
    }
    gateway_hosts_by_system = InventoryService._quantastor_gateway_hosts_by_system(raw_data)
    nodes: list[dict[str, Any]] = []
    for system_row in getattr(raw_data, "systems", []) or []:
        system_id = normalize_text(str(system_row.get("id")) if system_row.get("id") is not None else None)
        if not system_id:
            continue
        if hardware_system_ids and system_id not in hardware_system_ids:
            continue
        hosts = [
            *gateway_hosts_by_system.get(system_id, []),
            *InventoryService._extract_quantastor_system_hosts(system_row),
        ]
        nodes.append(
            {
                "system_id": system_id,
                "label": (
                    normalize_text(
                        str(system_row.get("name") or system_row.get("hostname") or system_row.get("description") or system_id)
                    )
                    or system_id
                ),
                "host": next((host for index, host in enumerate(hosts) if host and host not in hosts[:index]), None),
                "cluster_id": normalize_text(
                    str(system_row.get("storageSystemClusterId"))
                    if system_row.get("storageSystemClusterId") is not None
                    else None
                ),
                "is_master": bool(system_row.get("isMaster")),
            }
        )
    return nodes


async def enrich_quantastor_nodes_from_ssh(
    payload: QuantastorNodeDiscoveryRequest,
    raw_data: Any,
    nodes: list[dict[str, Any]],
    *,
    trust_file: Callable[[str], str | None] = lambda _host: None,
) -> dict[str, Any]:
    missing_hosts = [node for node in nodes if not normalize_text(node.get("host"))]
    if not missing_hosts:
        return {"attempted": False, "ok": True, "message": "All discovered Quantastor nodes already include SSH hosts."}
    if not payload.ssh_enabled:
        return {
            "attempted": False,
            "ok": False,
            "message": "Quantastor REST did not publish node SSH hosts; enable SSH enrichment to try node interface discovery.",
        }
    if not payload.ssh_user:
        return {
            "attempted": False,
            "ok": False,
            "message": "Quantastor REST did not publish node SSH hosts; enter an SSH user to try node interface discovery.",
        }
    if not payload.ssh_key_path and not payload.ssh_password:
        return {
            "attempted": False,
            "ok": False,
            "message": "Quantastor REST did not publish node SSH hosts; select an SSH key or password to try node interface discovery.",
        }

    seed_hosts = quantastor_node_discovery_seed_hosts(payload)
    if not seed_hosts:
        return {
            "attempted": False,
            "ok": False,
            "message": (
                "Quantastor REST did not publish node SSH hosts and no safe node SSH seed is filled. "
                "Enter at least one HA node SSH host, then load nodes again."
            ),
        }

    command, stdin_data = build_quantastor_network_port_list_invocation(payload)
    failures: list[str] = []
    for seed_host in seed_hosts:
        try:
            known_hosts_path = trust_file(seed_host)
        except HTTPException as exc:
            failures.append(f"{seed_host}: {exc.detail}")
            continue
        ssh_config = SSHConfig(
            enabled=True,
            host=seed_host,
            port=payload.ssh_port,
            user=payload.ssh_user or "",
            key_path=payload.ssh_key_path or "",
            password=payload.ssh_password or "",
            known_hosts_path=known_hosts_path,
            strict_host_key_checking=payload.ssh_strict_host_key_checking,
            timeout_seconds=payload.ssh_timeout_seconds,
            commands=[],
        )
        try:
            probe = SSHProbe(ssh_config)
            if stdin_data is None:
                results = await probe.run_commands([command])
            else:
                results = await probe.run_commands([command], stdin_data=stdin_data)
        except Exception as exc:
            result = ssh_exception_result("cluster node interface discovery", exc)
        else:
            result = results[0] if results else SSHCommandResult(
                command=command, ok=False, local_failure=SSHLocalFailure("result_missing"),
            )
        if not result.ok:
            hint = "; see admin logs" if result.local_failure and result.local_failure.exception_type else ""
            failures.append(f"{seed_host}: SSH interface discovery failed: {ssh_failure_public_summary(result)}{hint}")
            continue
        parsed = InventoryService._parse_quantastor_cli_json(result.stdout)
        rows = ensure_quantastor_rows(parsed)
        if not rows:
            failures.append(f"{seed_host}: network-port-list returned no usable rows")
            continue
        raw_data.cli_network_ports = rows
        host_map = InventoryService._quantastor_gateway_hosts_by_system(raw_data)
        filled = merge_quantastor_node_hosts(nodes, host_map)
        if filled:
            return {
                "attempted": True,
                "ok": True,
                "seed_host": seed_host,
                "filled_hosts": filled,
                "message": (
                    f"Filled {filled} Quantastor HA node SSH host"
                    f"{'' if filled == 1 else 's'} from default-gateway interface data."
                ),
            }
        failures.append(f"{seed_host}: no default-gateway node IPs matched discovered HA nodes")

    return {
        "attempted": True,
        "ok": False,
        "seed_hosts": seed_hosts,
        "message": "Quantastor REST did not publish node SSH hosts and SSH interface discovery did not fill them.",
        "failures": failures[:3],
    }


def quantastor_node_discovery_seed_hosts(payload: QuantastorNodeDiscoveryRequest) -> list[str]:
    api_host = InventoryService._normalize_host_identity(payload.truenas_host)
    hosts: list[str] = []
    for node in payload.ha_nodes or []:
        host = InventoryService._normalize_host_identity(node.host)
        if host and not InventoryService._quantastor_hosts_match(host, api_host) and host not in hosts:
            hosts.append(host)
    ssh_host = InventoryService._normalize_host_identity(payload.ssh_host)
    if ssh_host and not InventoryService._quantastor_hosts_match(ssh_host, api_host) and ssh_host not in hosts:
        hosts.append(ssh_host)
    return hosts


def quantastor_discovery_hosts_are_readable(payload: QuantastorNodeDiscoveryRequest) -> bool:
    return all(
        InventoryService._normalize_host_identity(host)
        for host in (payload.ssh_host, *(node.host for node in payload.ha_nodes))
        if normalize_text(host)
    )


def quantastor_discovery_uses_saved_ssh(payload: QuantastorNodeDiscoveryRequest, system: Any) -> bool:
    """Whether every host that discovery will contact is one of the system's own, with the same SSH sign-in."""
    ssh = system.ssh
    saved_hosts = {
        InventoryService._normalize_host_identity(host)
        for host in (ssh.host, *ssh.extra_hosts, *(node.host for node in ssh.ha_nodes))
    }
    return (
        ssh.enabled
        and system.truenas.platform == "quantastor"
        and payload.ssh_port == ssh.port
        and normalize_text(payload.ssh_user) == normalize_text(ssh.user)
        and payload.ssh_strict_host_key_checking == ssh.strict_host_key_checking
        and saved_hosts.issuperset(quantastor_node_discovery_seed_hosts(payload))
    )


def quantastor_request_node_host_map(payload: QuantastorNodeDiscoveryRequest) -> dict[str, list[str]]:
    host_map: dict[str, list[str]] = {}
    api_host = InventoryService._normalize_host_identity(payload.truenas_host)
    for node in payload.ha_nodes or []:
        system_id = normalize_text(node.system_id)
        host = InventoryService._normalize_host_identity(node.host)
        if not system_id or not host or InventoryService._quantastor_hosts_match(host, api_host):
            continue
        host_map.setdefault(system_id, [])
        if host not in host_map[system_id]:
            host_map[system_id].append(host)
    return host_map


def build_quantastor_network_port_list_command(payload: QuantastorNodeDiscoveryRequest) -> str:
    return build_quantastor_network_port_list_invocation(payload)[0]


def build_quantastor_network_port_list_invocation(
    payload: QuantastorNodeDiscoveryRequest,
) -> tuple[str, str | None]:
    server_spec = None
    if payload.api_user and payload.api_password:
        server_spec = f"localhost,{payload.api_user},{payload.api_password}"
    return build_quantastor_cli_invocation("network-port-list", server_spec=server_spec)


def ensure_quantastor_rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("result", "list", "items", "objects", "data"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        if all(isinstance(value, dict) for value in payload.values()):
            return [value for value in payload.values() if isinstance(value, dict)]
        if payload:
            return [payload]
    return []


def merge_quantastor_node_hosts(nodes: list[dict[str, Any]], host_map: dict[str, list[str]]) -> int:
    by_system_id = {
        normalize_text(node.get("system_id")): node
        for node in nodes
        if normalize_text(node.get("system_id"))
    }
    filled = 0
    for system_id, hosts in host_map.items():
        node = by_system_id.get(system_id)
        if not node or normalize_text(node.get("host")):
            continue
        host = next((normalize_text(item) for item in hosts if normalize_text(item)), None)
        if not host:
            continue
        node["host"] = host
        filled += 1
    return filled


def serialize_platform_defaults() -> dict[str, dict[str, object]]:
    return {
        platform: {
            "ssh_commands": default_ssh_commands_for_platform(platform),
            "requirements": setup_requirements_for_platform(platform),
        }
        for platform in ("core", "scale", "linux", "quantastor", "esxi", "ipmi", "proxmox")
    }


def serialize_live_enclosures(service: Any, enclosures: list[Any]) -> list[dict[str, Any]]:
    serialized: list[dict[str, Any]] = []
    for enclosure in enclosures:
        resolved_profile = service.profile_registry.resolve_for_enclosure(
            service.system,
            enclosure,
            fallback_label=enclosure.label,
            fallback_rows=enclosure.rows if enclosure.rows else service.settings.layout.rows,
            fallback_columns=enclosure.columns if enclosure.columns else service.settings.layout.columns,
            fallback_slot_count=enclosure.slot_count if enclosure.slot_count else service.settings.layout.slot_count,
            fallback_slot_layout=enclosure.slot_layout,
        )
        serialized.append(
            {
                "id": enclosure.id,
                "label": enclosure.label,
                "name": enclosure.name,
                "slot_count": enclosure.slot_count,
                "profile_id": resolved_profile.id if resolved_profile else enclosure.profile_id,
                "profile_label": resolved_profile.label if resolved_profile else None,
            }
        )
    return serialized


def compute_expires_at(settings: AdminSettings) -> datetime | None:
    if settings.auto_stop_seconds <= 0:
        return None
    return SERVICE_STARTED_AT + timedelta(seconds=settings.auto_stop_seconds)


def resolve_public_origin(settings: AdminSettings, request: Request) -> str | None:
    # Only a configured origin is worth offering as "open the admin UI here";
    # the request's own address is where the page already is.
    if settings.public_origin:
        return settings.public_origin.rstrip("/")
    return None


async def _shutdown_after_ttl(auto_stop_seconds: int) -> None:
    await asyncio.sleep(auto_stop_seconds)
    os.kill(os.getpid(), signal.SIGTERM)
