from __future__ import annotations

import asyncio
import email.message
import errno
import hashlib
import json
import logging
import math
import secrets
import socket
import struct
import sys
import time
from pathlib import Path
from collections import deque
from collections.abc import Iterator
from datetime import (
    datetime,  # noqa: F401  (kept importable here)
    timedelta,  # noqa: F401  (kept importable here)
    timezone,  # noqa: F401  (kept importable here)
)
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Header,
    Query,
    Request,
)
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    Response,
)
from pydantic import ValidationError  # noqa: F401  (kept importable here)
from websockets.exceptions import ConnectionClosed

from app import __version__
from app.history_routes import (
    add_history_routes,
    add_storage_view_slot_history_route,
)
from app.models.domain import (
    DiskInventorySyncRequest,
    InventoryReadResponse,
    InventorySnapshot,
    LedAction,
    LedRequest,
    ImportedMappingBundle,
    MappingBundle,
    MappingImportConfirmation,
    MappingRequest,
    SasFabricAliasRequest,
    SasFabricSnapshot,
    SlotView,
    SmartBatchItem,
    SmartBatchRequest,
    SmartBatchResponse,
    SmartSummaryView,
    SnapshotExportRequest,
    StorageViewRuntimePayload,
    SystemLocatorRequest,
    SystemLocatorStatusView,
)
from app.error_replies import error_reply
from app.metrics import observe_led_retired_generation_filter_saturation
from app.perf import (
    add_perf_metadata,
    perf_stage,
)
from app.settings_reload import config_reload_problems
from app.snapshot_http_cache import cached_inventory_response, model_etag_response
from app.route_support import (
    get_settings,
    INVALID_MAPPING_BUNDLE_DETAIL,
    HistoryRefreshProxyRequest,  # noqa: F401  (kept importable here)
    HistoryScopeProxyRequest,  # noqa: F401  (kept importable here)
    HistoryScopesProxyRequest,  # noqa: F401  (kept importable here)
    _load_live_enclosure_export_sources,
    SnapshotExportPreview,
    _load_snapshot_export_source,
    _load_storage_view_export_source,
    build_health_payload,
    build_index_context,
    build_system_health_entry,
    check_slot_bounds,
    ensure_read_slot_bounds,
    ensure_slot_bounds,
    get_history_backend,  # noqa: F401  (kept importable here)
    get_inventory_registry,
    get_release_status_service,
    get_snapshot_export_service,
    health_status_code,
    history_service_problem,
    logger,
    refresh_storage_problems,
    require_read_ui_basic_credentials,
    require_read_ui_mutation_authorization,
    resolve_admin_launch_url,
    resolve_layout_slots,
    resolve_read_layout_slots,
    resolve_read_ui_write_policy,
    runtime_warnings_for,
    storage_probe_is_fresh,
    known_hosts_warnings_for,
    ssh_key_warnings_for,
    readback_after_write,
    templates,
    upgrade_notice_data_dir,
)
from app.services import upgrade_notice
from app.services.backup_health import backup_archive_problems
from app.services.bootstrap_grants import BootstrapWritesUnavailable
from app.services.disk_health import health_words
from app.services.history_backend import (
    HISTORY_BACKEND_DEGRADED_DETAIL,  # noqa: F401  (kept importable here)
    HISTORY_BACKEND_FAILURE_DETAIL,
    HistoryBackendBusyError,  # noqa: F401  (kept importable here)
    HistoryBackendPolicyError,  # noqa: F401  (kept importable here)
)
from app.compose_profiles import HISTORY_OFF_DETAIL
from app.services.history_status import project_public_collector_status  # noqa: F401  (kept importable here)
from app.services.inventory import (
    InventoryService,
    DiskInventorySyncBusy,
    LedSessionBusyError,
    SplitEnclosureError,
    shared_wait_budget,
    user_refresh,
)
from app.services.inventory_snapshot_reads import health_snapshot, inventory_reply
from app.services.mapping_store import (
    MappingImportDigestMismatch,
    MappingRevisionConflict,
    MappingScopeConflict,
)
from app.services.snapshot_export import (
    SnapshotExportTooLargeError,
    collect_configured_hostnames,
)
from app.services.storage_writability import StorageDirectoryUnwritable
from app.services.tls_context import TlsTrustConfigurationError
from app.services.truenas_ws import (
    INTERNAL_FAILURE_CATEGORY,
    TrueNASAPIError,
    bounded_remote_reason,
    classify_remote_failure,
    failure_log_fields,
    is_local_failure_message,
    log_failure,
)
from history_service import restore_marker
from history_service.operation_bounds import (
    ALLOWED_HISTORY_METRICS,  # noqa: F401  (kept importable here)
    HISTORY_READ_BUSY_DETAIL,
    HISTORY_READ_RETRY_AFTER_SECONDS,
    MAX_TARGETS,  # noqa: F401  (kept importable here)
    HistoryBudgetExceeded,  # noqa: F401  (kept importable here)
    HistoryRequestShapeError,  # noqa: F401  (kept importable here)
    build_history_read_plan,  # noqa: F401  (kept importable here)
)
from history_service.refresh_auth import read_limited_request_body  # noqa: F401  (kept importable here)

# Imports marked "kept importable here" are no longer used in this file since
# the history endpoints moved to app.history_routes. They stay so that every
# name this module had is still importable from it, and app.history_routes
# reads several of them from here at request time.

MAX_HISTORY_SCOPES_REQUEST_BYTES = 64 * 1024

_routes_logger = logging.getLogger(__name__)


def _storage_unwritable_response(exc: StorageDirectoryUnwritable) -> JSONResponse:
    """Answer a directory permission or capacity refusal without exposing paths."""
    _routes_logger.error("%s", exc.operator_message)
    return JSONResponse(
        {
            "ok": False,
            "error": exc.error_code,
            "detail": exc.public_detail,
        },
        status_code=503,
        headers={"Retry-After": "5"},
    )


def live_write_policy(request: Request) -> dict[str, Any]:
    """Write policy for the main UI plus the public origin a browser must use.

    The origin is only named when an operator configured one; otherwise the
    browser has no better address to suggest than the one it is already on.
    """
    policy = dict(resolve_read_ui_write_policy(request))
    app_state = getattr(request.app, "state", None)
    public_origin = getattr(app_state, "read_ui_public_origin", None)
    policy["public_origin"] = public_origin if isinstance(public_origin, str) and public_origin else None
    return policy


def _history_read_busy_response() -> JSONResponse:
    return error_reply(
        HISTORY_READ_BUSY_DETAIL, 503, headers={"Retry-After": str(HISTORY_READ_RETRY_AFTER_SECONDS)}
    )


def _history_unavailable_response() -> JSONResponse:
    return error_reply(HISTORY_BACKEND_FAILURE_DETAIL, 503)


def _is_json_media_type(content_type: str | None) -> bool:
    if not content_type:
        return False
    message = email.message.Message()
    message["content-type"] = content_type
    if message.get_content_maintype() != "application":
        return False
    subtype = message.get_content_subtype()
    return subtype == "json" or subtype.endswith("+json")


def interrupted_restore_notice() -> str | None:
    return restore_marker.notice("ui", restore_marker.config_folder())


def _unknown_system_notice(system_id: str, settings: Any) -> str:
    default_label = next(
        (system.label or system.id for system in settings.systems if system.id == settings.default_system_id),
        settings.default_system_id or "the default system",
    )
    return f'System "{system_id}" is not configured. Showing {default_label} instead.'


def _split_enclosure_notice(exc: SplitEnclosureError) -> str:
    return (
        f"Enclosure {exc.enclosure_id} combined {len(exc.member_ids)} shelves that are now shown "
        f"separately ({', '.join(exc.member_ids)}). Showing {exc.member_ids[0]} instead; "
        "update saved links to name one shelf."
    )


SMART_BATCH_TRANSPORT_EXCEPTIONS = (
    TimeoutError,
    ConnectionClosed,
    ConnectionError,
    socket.gaierror,
    socket.herror,
)
# Socket-class errno values a bare `OSError` can carry. `OSError` itself is NOT
# transport: it is equally the base of PermissionError, ENOSPC, EROFS and every
# other filesystem failure, and the slot-detail store raises those unwrapped
# through the SMART batch. Those must keep reaching the data-directory
# handling with its own message instead of being relabelled as a shelf outage.
SMART_BATCH_TRANSPORT_ERRNOS = frozenset(
    number
    for number in (
        getattr(errno, name, None)
        for name in (
            "EADDRNOTAVAIL", "ECONNABORTED", "ECONNREFUSED", "ECONNRESET",
            "EHOSTDOWN", "EHOSTUNREACH", "ENETDOWN", "ENETRESET", "ENETUNREACH",
            "ENOTCONN", "ENOTSOCK", "EPROTO", "ESHUTDOWN", "ETIMEDOUT",
        )
    )
    if number is not None
)


def _is_smart_batch_transport_failure(exc: BaseException) -> bool:
    if isinstance(exc, SMART_BATCH_TRANSPORT_EXCEPTIONS):
        return True
    return isinstance(exc, OSError) and exc.errno in SMART_BATCH_TRANSPORT_ERRNOS


SMART_REMOTE_FAILURE_DETAIL = "SMART data could not be loaded."
STORAGE_VIEW_HISTORY_FAILURE_DETAIL = "Storage view data could not be loaded."
MAPPING_PREVIEW_FAILURE_DETAIL = "The mapping import preview could not be prepared."


def _read_failure_http_exception(
    exc: TrueNASAPIError,
    *,
    operation: str,
    detail: str,
) -> HTTPException:
    """A read route's 400: this service's own sentence as it is, else fixed text."""

    if is_local_failure_message(exc):
        return HTTPException(status_code=400, detail=str(exc))
    log_failure(_routes_logger, operation, exc)
    return HTTPException(status_code=400, detail=detail)


def _smart_remote_http_exception(exc: TrueNASAPIError) -> HTTPException:
    return _read_failure_http_exception(
        exc,
        operation="SMART request",
        detail=SMART_REMOTE_FAILURE_DETAIL,
    )


SMART_READ_FAILURES = (TrueNASAPIError, TlsTrustConfigurationError, OSError, ConnectionClosed)


def _smart_read_http_exception(
    exc: Exception, *, operation: str, scope: str, identifiers: dict[str, str | None],
) -> HTTPException:
    """The one answer of all four SMART read routes to a failed read (#1954)."""

    if isinstance(exc, TrueNASAPIError):
        return _smart_remote_http_exception(exc)
    if _is_smart_batch_transport_failure(exc):
        # A call that outlasts the timeout, or a dropped socket, is a temporary
        # unavailability of this SMART data and not a server fault. One slow
        # disk must never render as a 500 for the whole grid.
        return HTTPException(status_code=503, detail=f"SMART data is temporarily unavailable for this {scope}.")
    # Local faults. A filesystem failure shares OSError's base with the
    # transport but means the data directory is misconfigured, and a missing CA
    # bundle is neither: each says which path to look at.
    trust = isinstance(exc, TlsTrustConfigurationError)
    log_failure(
        logger,
        f"{operation} {'TLS CA bundle load' if trust else 'slot-detail cache write'}",
        exc,
        level=logging.ERROR,
        identifiers=identifiers,
    )
    return HTTPException(
        status_code=500, detail=SMART_BATCH_TLS_TRUST_DETAIL if trust else SMART_BATCH_LOCAL_STORAGE_DETAIL,
    )


def _authorized_action_failure_detail(exc: TrueNASAPIError, *, operation: str) -> str:
    """Failure text for a route behind ``require_read_ui_mutation_authorization``.

    It adds the remote reason the error keeps apart from its message (bounded,
    without control characters). Only those routes may call this; read routes,
    exports, source status and log lines use the message or a fixed category.
    A local fault, wrapped or not, gets fixed text and an ERROR record instead.
    """

    if classify_remote_failure(exc)[0] == INTERNAL_FAILURE_CATEGORY:
        log_failure(_routes_logger, operation, exc)
        return f"{operation} stopped on an internal error; see the service log."
    message = str(exc)
    reason = bounded_remote_reason(getattr(exc, "reason", None))
    if not reason or is_local_failure_message(exc):
        return message
    return f"{message.rstrip('.')}: {reason}"


# The other half of that split: a filesystem failure on the SMART path is the
# local data directory, not the shelf. It does not clear by waiting, and the
# operator has to be told which of the two it is.
SMART_BATCH_LOCAL_STORAGE_DETAIL = (
    "SMART data could not be stored: the application data directory is not "
    "usable. This is a local fault, not a shelf outage, and retrying will not "
    "clear it; check the data directory's permissions, ownership and free space."
)

# A configured CA bundle that cannot be read is also a local fault that
# retrying will not clear, but it lives on the TLS path, so it gets its own
# sentence instead of sending the operator to the data directory.
SMART_BATCH_TLS_TRUST_DETAIL = (
    "SMART data could not be fetched: the configured TLS CA bundle for this "
    "system could not be loaded. This is a local configuration fault, not a "
    "shelf outage; check the CA bundle path and its permissions."
)


class _LedLeaseGenerationGate:
    """Serialize crawler LED calls and reject generations this boot did not issue."""

    MAX_TARGETS: int = 4096
    MAX_TARGETS_PER_CALLER: int = 64
    MAX_RETIRED_FLOORS: int = 4096
    MAX_RETIRED_PER_TARGET: int = 64
    ISSUED_TTL_SECONDS: float = 5 * 60
    ARCHIVE_BYTES: int = 2 * 1024 * 1024
    ARCHIVE_HASHES: int = 4
    ARCHIVE_MAX_FALSE_POSITIVE_RATE: float = 1e-6

    def __init__(self) -> None:
        self._boot_epoch = uuid4()
        # Each application boot starts one keyed filter. At the documented
        # false-positive ceiling it rotates in place, but every bay represented
        # by the old filter enters a monotonic boot-local floor: fresh ISSUEs for
        # that bay fail closed until the next application boot. A retired
        # generation therefore never becomes issuable merely because bits were
        # cleared. The floor is capped; overflow seals every bay for this boot.
        self._archive_key = secrets.token_bytes(16)
        self._retired_archive = bytearray(self.ARCHIVE_BYTES)
        self._archive_bits_set = 0
        self._archive_saturation_bits = math.ceil(
            len(self._retired_archive)
            * 8
            * self.ARCHIVE_MAX_FALSE_POSITIVE_RATE ** (1 / self.ARCHIVE_HASHES)
        )
        self._archive_targets: set[tuple[str, str | None, int]] = set()
        self._retired_generation_floor: set[tuple[str, str | None, int]] = set()
        self._retired_generation_floor_all = False
        self._targets: dict[tuple[str, str | None, int], dict[str, Any]] = {}

    @property
    def boot_epoch(self) -> UUID:
        return self._boot_epoch

    @staticmethod
    def _refusal(detail: str, *, status_code: int = 409) -> HTTPException:
        return HTTPException(
            status_code=status_code,
            detail=detail,
            headers={"X-LED-Dispatch": "not-started"},
        )

    def _archive_bits(self, key: tuple[str, str | None, int], generation: str) -> Iterator[tuple[int, int]]:
        data = json.dumps([*key, generation], separators=(",", ":")).encode()
        digest = hashlib.blake2s(data, key=self._archive_key, digest_size=16).digest()
        for word in struct.unpack(">4I", digest):
            yield divmod(word % (8 * len(self._retired_archive)), 8)

    def _archive(self, key: tuple[str, str | None, int], generation: str) -> None:
        if self._retired_generation_floor_all or key in self._retired_generation_floor:
            return
        self._archive_targets.add(key)
        if len(self._retired_generation_floor | self._archive_targets) > self.MAX_RETIRED_FLOORS:
            self._retired_generation_floor.clear()
            self._retired_generation_floor_all = True
            self._retired_archive = bytearray(self.ARCHIVE_BYTES)
            self._archive_bits_set = 0
            self._archive_targets.clear()
            observe_led_retired_generation_filter_saturation()
            return
        for byte, bit in self._archive_bits(key, generation):
            mask = 1 << bit
            if not self._retired_archive[byte] & mask:
                self._retired_archive[byte] |= mask
                self._archive_bits_set += 1
        if self._archive_bits_set < self._archive_saturation_bits:
            return
        if len(self._retired_generation_floor | self._archive_targets) > self.MAX_RETIRED_FLOORS:
            self._retired_generation_floor.clear()
            self._retired_generation_floor_all = True
        else:
            self._retired_generation_floor.update(self._archive_targets)
        self._retired_archive = bytearray(self.ARCHIVE_BYTES)
        self._archive_bits_set = 0
        self._archive_targets.clear()
        observe_led_retired_generation_filter_saturation()

    def _generation_floor_blocks(self, key: tuple[str, str | None, int]) -> bool:
        return self._retired_generation_floor_all or key in self._retired_generation_floor

    def matches_active_generation(
        self,
        key: tuple[str, str | None, int],
        generation: UUID,
    ) -> bool:
        """Allow cache-bypass only for active or off-only retry generations."""

        target = self._targets.get(key)
        if target is None:
            return False
        self._expire_issued(target, now=time.monotonic())
        generation_text = str(generation)
        return target["clear_retry"] == generation_text or (
            target["current"] == generation_text
            and (target["identified"] or target["in_flight"])
        )

    def _expire_issued(self, target: dict[str, Any], *, now: float) -> None:
        if (
            target["current"] is not None
            and not target["identified"]
            and not target["in_flight"]
            and target["current_expires"] is not None
            and now >= target["current_expires"]
        ):
            self._retire(target, target["current"])

    def _retire(self, target: dict[str, Any], generation: str) -> None:
        retired = target["retired"]
        if generation not in retired:
            if len(retired) == self.MAX_RETIRED_PER_TARGET:
                self._archive(target["key"], retired.popleft())
            retired.append(generation)
        if target["clear_retry"] == generation:
            target["clear_retry"] = None
        if target["current"] == generation:
            target["current"] = None
            target["identified"] = False
            target["in_flight"] = False
            target["current_expires"] = None

    def _make_room(self, caller: str, *, new_target: bool) -> None:
        caller_full = sum(entry["caller"] == caller for entry in self._targets.values()) >= self.MAX_TARGETS_PER_CALLER
        if not caller_full and (not new_target or len(self._targets) < self.MAX_TARGETS):
            return
        now = time.monotonic()
        idle = []
        for key, entry in self._targets.items():
            if (caller_full and entry["caller"] != caller) or entry["users"] or entry["lock"].locked():
                continue
            self._expire_issued(entry, now=now)
            if entry["current"] is None and entry["clear_retry"] is None:
                idle.append((entry["last_used"], key))
        if not idle:
            raise self._refusal(
                "Locate-light lease generation capacity is full; retry after active leases clear.",
                status_code=503,
            )
        _, key = min(idle, key=lambda pair: pair[0])
        for generation in self._targets.pop(key)["retired"]:
            self._archive(key, generation)

    def _target(self, key: tuple[str, str | None, int], caller: str) -> dict[str, Any]:
        target = self._targets.get(key)
        if target is not None:
            target["users"] += 1
            return target
        self._make_room(caller, new_target=True)
        target = {
            "key": key,
            "caller": caller,
            "lock": asyncio.Lock(),
            "current": None,
            "identified": False,
            "in_flight": False,
            "current_expires": None,
            "clear_retry": None,
            "retired": deque(),
            "last_used": time.monotonic(),
            "users": 1,
        }
        self._targets[key] = target
        return target

    @staticmethod
    def _release_target(target: dict[str, Any]) -> None:
        target["users"] -= 1
        target["last_used"] = time.monotonic()

    async def issue(
        self,
        *,
        key: tuple[str, str | None, int],
        generation: UUID,
        caller: str = "",
    ) -> UUID:
        """Issue one generation for this bay and application-process boot."""

        generation_text = str(generation)
        floor_target = self._targets.get(key)
        if self._generation_floor_blocks(key) and (
            floor_target is None or floor_target["current"] != generation_text
        ):
            raise self._refusal(
                "Locate-light lease history for this bay reached its safe archive limit; "
                "retry after the application restarts.",
                status_code=503,
            )
        target = self._target(key, caller)
        try:
            async with target["lock"]:
                now = time.monotonic()
                self._expire_issued(target, now=now)
                if target["current"] == generation_text:
                    return self._boot_epoch  # An idempotent retry does not extend the lease.
                if self._generation_floor_blocks(key):
                    raise self._refusal(
                        "Locate-light lease history for this bay reached its safe archive limit; "
                        "retry after the application restarts.",
                        status_code=503,
                    )
                if target["clear_retry"] == generation_text:
                    raise self._refusal(
                        "This locate-light lease generation has cleanup still pending."
                    )
                if generation_text in target["retired"] or all(
                    self._retired_archive[byte] & (1 << bit) for byte, bit in self._archive_bits(key, generation_text)
                ):
                    raise self._refusal(
                        "This locate-light lease generation was already cleared."
                    )
                if target["current"] is not None:
                    raise self._refusal(
                        "Another locate-light lease generation is active for this bay."
                    )
                if target["caller"] != caller:
                    self._make_room(caller, new_target=False)
                    target["caller"] = caller
                target["current"] = generation_text
                target["identified"] = False
                target["in_flight"] = False
                target["current_expires"] = now + self.ISSUED_TTL_SECONDS
                return self._boot_epoch
        finally:
            self._release_target(target)

    @staticmethod
    def _clear_result_unconfirmed(result: Any) -> bool:
        if not isinstance(result, dict):
            return True
        if (
            result.get("confirmed") is False
            or bool(result.get("partial"))
            or result.get("identify_active") is True
        ):
            return True
        readback_supported = result.get("readback_supported")
        if readback_supported is True and result.get("identify_active") is not False:
            return True
        if (
            readback_supported is not False
            and "identify_active" in result
            and result.get("identify_active") is not False
        ):
            return True
        return False

    async def run(
        self,
        *,
        key: tuple[str, str | None, int],
        generation: UUID | None,
        boot_epoch: UUID | None = None,
        action: LedAction,
        operation: Any,
        caller: str = "",
        require_cleanup_eligible: bool = False,
    ) -> Any:
        if generation is None:
            return await operation()
        generation_text = str(generation)
        target = self._target(key, caller)
        try:
            async with target["lock"]:
                now = time.monotonic()
                self._expire_issued(target, now=now)
                if action == LedAction.identify:
                    if boot_epoch != self._boot_epoch:
                        raise self._refusal(
                            "This locate-light lease generation was not issued by this application process."
                        )
                    if target["clear_retry"] == generation_text:
                        raise self._refusal(
                            "This locate-light lease generation is restricted to cleanup retries."
                        )
                    if generation_text in target["retired"]:
                        raise self._refusal(
                            "This locate-light lease generation was already cleared."
                        )
                    if target["current"] != generation_text:
                        detail = (
                            "This locate-light lease generation was not issued since this application started."
                            if target["current"] is None
                            else "Another locate-light lease generation is active for this bay."
                        )
                        raise self._refusal(detail)
                    previous_expires = target["current_expires"]
                    target["in_flight"] = True
                    target["current_expires"] = None
                    try:
                        result = await operation()
                    except BaseException as exc:
                        target["in_flight"] = False
                        if getattr(exc, "not_dispatched", False) is True:
                            target["current_expires"] = previous_expires
                            self._expire_issued(target, now=time.monotonic())
                        else:
                            target["identified"] = True
                            target["current_expires"] = None
                        raise
                    target["in_flight"] = False
                    target["identified"] = True
                    target["current_expires"] = None
                    return result
                if action == LedAction.clear:
                    if target["current"] not in {None, generation_text}:
                        raise self._refusal(
                            "This clear does not match the active locate-light lease generation."
                        )
                    if require_cleanup_eligible and not (
                        target["clear_retry"] == generation_text
                        or (target["current"] == generation_text and target["identified"])
                    ):
                        raise self._refusal(
                            "Unknown locate-light enclosure or bay.",
                            status_code=404,
                        )
                    result = await operation()
                    previous_retry = target["clear_retry"]
                    if previous_retry is not None and previous_retry != generation_text:
                        self._retire(target, previous_retry)
                    if self._clear_result_unconfirmed(result):
                        if target["current"] == generation_text:
                            target["current"] = None
                            target["identified"] = False
                            target["in_flight"] = False
                            target["current_expires"] = None
                        target["clear_retry"] = generation_text
                    else:
                        self._retire(target, generation_text)
                    return result
                raise self._refusal(
                    "Lease generations apply only to identify and clear actions."
                )
        finally:
            self._release_target(target)


def build_router() -> APIRouter:
    router = APIRouter()
    led_lease_generations = _LedLeaseGenerationGate()

    def route_service(
        system_id: str | None,
        *,
        exact_system_id: bool = False,
        **perf_metadata: Any,
    ) -> Any:
        registry = get_inventory_registry()
        if exact_system_id and (system_id is None or not registry.has_system(system_id)):
            raise HTTPException(status_code=404, detail=f'No system named "{system_id}" is configured.')
        service = registry.get_service(system_id)
        add_perf_metadata(
            system_id=service.system.id,
            platform=service.system.truenas.platform,
            **perf_metadata,
        )
        return service

    async def require_appliance_writes(service: InventoryService, *, led: bool = False) -> None:
        # Check current receipts, not the possibly cached snapshot the UI saw.
        try:
            await asyncio.to_thread(service.require_bootstrap_writes)
        except BootstrapWritesUnavailable as exc:
            raise HTTPException(status_code=409, detail=str(exc),
                                headers={"X-LED-Dispatch": "not-started"} if led else None) from exc

    def mapping_revision_conflict_response(exc: MappingRevisionConflict) -> JSONResponse:
        # A subclass names the cause, such as another disk in the bay (#1141).
        return JSONResponse(
            status_code=409,
            content={
                "ok": False,
                "error": exc.error_code,
                "detail": exc.public_detail,
                "current_revision": exc.current_revision,
            },
        )

    def mapping_scope_conflict_response() -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "ok": False,
                "error": "mapping_scope_conflict",
                "detail": MappingScopeConflict.public_detail,
            },
        )

    async def load_snapshot_export_sources(
        *,
        service: Any,
        payload: SnapshotExportRequest,
        enclosure_id: str | None,
        stage_prefix: str,
        settings: Any,
        preview: SnapshotExportPreview | None = None,
    ) -> tuple[Any, Any, Any, Any, Any, Any]:
        # The views this export reads share one wait bound behind a running
        # background refresh, then fall back to their cached views (#1144).
        notes: dict[int, str] = {}
        with shared_wait_budget():
            snapshot, smart_summary_cache = await _load_snapshot_export_source(
                service=service,
                payload=payload,
                enclosure_id=enclosure_id,
                stage_prefix=stage_prefix,
                settings=settings,
                preview=preview, notes=notes,
            )
            storage_view_runtime, storage_view_smart_summary_cache = await _load_storage_view_export_source(
                service=service,
                payload=payload,
                snapshot=snapshot,
                enclosure_id=enclosure_id,
                preview=preview,
            )
            live_enclosure_snapshots, live_enclosure_smart_summary_cache = await _load_live_enclosure_export_sources(
                service=service,
                payload=payload,
                snapshot=snapshot,
                smart_summary_cache=smart_summary_cache,
                enclosure_id=enclosure_id,
                stage_prefix=stage_prefix,
                settings=settings,
                preview=preview, notes=notes,
            )
        if preview is None:
            # Keep the original objects through view assembly. Only the rendered
            # download needs the warnings, including each secondary shelf's own.
            if live_enclosure_snapshots:
                live_enclosure_snapshots = {
                    key: inventory_reply(service, item, notes.get(id(item)))
                    for key, item in live_enclosure_snapshots.items()
                }
            snapshot = inventory_reply(service, snapshot, notes.get(id(snapshot)))
        return (
            snapshot,
            smart_summary_cache,
            storage_view_runtime,
            storage_view_smart_summary_cache,
            live_enclosure_snapshots,
            live_enclosure_smart_summary_cache,
        )

    @router.get("/", response_class=HTMLResponse)
    async def index(
        request: Request,
        system_id: str | None = None,
        enclosure_id: str | None = None,
    ) -> HTMLResponse:
        current_settings = get_settings()
        restore_notice = await asyncio.to_thread(interrupted_restore_notice)
        request.state.restore_notice = restore_notice
        if restore_notice and not Path(current_settings.config_file).exists():
            # Without its settings the page would look like a new installation (#1967).
            return HTMLResponse(restore_marker.page(restore_notice), status_code=503)
        configured_system_ids = {system.id for system in current_settings.systems}
        selected_system_id = (
            system_id
            if system_id in configured_system_ids
            else current_settings.default_system_id
        )
        system_notice = (
            None
            if system_id is None or system_id in configured_system_ids
            else _unknown_system_notice(system_id, current_settings)
        )
        service = route_service(selected_system_id, enclosure_id=enclosure_id)

        async def load_page_sources(page_enclosure_id: str | None) -> tuple[Any, Any]:
            return await asyncio.gather(
                asyncio.to_thread(resolve_admin_launch_url, request, current_settings),
                service.get_snapshot(
                    selected_enclosure_id=page_enclosure_id,
                    allow_stale_cache=True,
                    require_discovery=True,
                ),
            )

        try:
            admin_launch, snapshot = await load_page_sources(enclosure_id)
        except SplitEnclosureError as exc:
            # A saved link to a pre-#1000 combined shelf (#1006). The page is
            # read-only, so open the first separate shelf and say why, as an
            # unknown system id does. API routes keep the 404 that names the
            # shelves: a write or LED action must never land on another shelf.
            enclosure_id = exc.member_ids[0]
            system_notice = " ".join(
                filter(None, [system_notice, _split_enclosure_notice(exc)])
            )
            admin_launch, snapshot = await load_page_sources(enclosure_id)
        storage_view_runtime = await service.get_storage_view_runtime(
            selected_enclosure_id=enclosure_id,
            snapshot=snapshot,
        )
        explicit_storage_view_id = request.query_params.get("storage_view_id")
        default_selection = storage_view_runtime.default_selection or ""
        if (
            enclosure_id is None
            and not explicit_storage_view_id
            and default_selection.startswith("enclosure:")
        ):
            default_enclosure_id = default_selection.removeprefix("enclosure:")
            if default_enclosure_id and default_enclosure_id != snapshot.selected_enclosure_id:
                snapshot = await service.get_snapshot(
                    selected_enclosure_id=default_enclosure_id,
                    allow_stale_cache=True,
                    require_discovery=True,
                )
                storage_view_runtime = await service.get_storage_view_runtime(
                    selected_enclosure_id=default_enclosure_id,
                    snapshot=snapshot,
                )
        startup_problems = await asyncio.to_thread(runtime_warnings_for, request)
        if restore_notice:
            system_notice = " ".join(filter(None, [restore_notice, system_notice]))
            startup_problems = [restore_notice, *startup_problems]
        upgrade_notice_payload = await asyncio.to_thread(
            upgrade_notice.current_notice,
            upgrade_notice_data_dir(current_settings),
            auth_mode=resolve_read_ui_write_policy(request)["mode"],
        )
        snapshot = inventory_reply(service, snapshot)
        if startup_problems:
            snapshot = snapshot.model_copy(update={"warnings": [*startup_problems, *snapshot.warnings]})
        context = build_index_context(
            request=request,
            snapshot=snapshot,
            storage_view_runtime=storage_view_runtime,
            settings=current_settings,
            history_configured=bool(current_settings.history.service_url),
            read_ui_mutation_auth_mode=request.app.state.operator_auth_settings.auth_mode,
            admin_launch_url=admin_launch.url if admin_launch else None,
            admin_launch_stopped=bool(admin_launch and admin_launch.stopped),
            app_version=__version__,
            release_status=get_release_status_service().snapshot(),
            upgrade_notice_payload=upgrade_notice_payload,
            system_notice=system_notice,
        )
        context["system_notice_tone"] = "error" if restore_notice else "info"
        context["inventory_server_time"] = datetime.now(timezone.utc).isoformat()
        context["write_policy"] = live_write_policy(request)
        context["write_policy_json"] = json.dumps(context["write_policy"])
        return templates.TemplateResponse(request, "index.html", context)

    @router.get("/api/release-status")
    async def get_release_status() -> JSONResponse:
        # The header note is rendered once; the page polls this while the
        # first check is still running or has failed (for example DNS not
        # ready at boot) so it recovers without a reload.
        return JSONResponse(get_release_status_service().snapshot())

    @router.post(
        "/api/upgrade-notice/dismiss",
        dependencies=[Depends(require_read_ui_mutation_authorization)],
    )
    async def dismiss_upgrade_notice(
        payload: upgrade_notice.UpgradeNoticeDismissRequest,
    ) -> JSONResponse:
        try:
            cleared = await asyncio.to_thread(
                upgrade_notice.dismiss_notice,
                upgrade_notice_data_dir(get_settings()),
                notice_version=payload.version,
            )
        except upgrade_notice.UpgradeNoticeVersionConflict as exc:
            raise HTTPException(
                status_code=409,
                detail="A newer upgrade notice is pending. Reload the page before dismissing it.",
            ) from exc
        if not cleared:
            raise HTTPException(
                status_code=503,
                detail="The notice could not be saved as dismissed because the data directory is not writable.",
            )
        return JSONResponse({"ok": True})

    @router.get("/sas-fabric", response_class=HTMLResponse)
    async def sas_fabric_view(
        request: Request,
        system_id: str | None = None,
        enclosure_id: str | None = None,
    ) -> HTMLResponse:
        current_settings = get_settings()
        service = route_service(
            system_id,
            enclosure_id=enclosure_id,
            sas_fabric_view=True,
        )
        snapshot = await service.get_snapshot(
            selected_enclosure_id=enclosure_id,
            allow_stale_cache=True,
            require_discovery=True,
        )
        fabric = await service.get_sas_fabric_snapshot(
            selected_enclosure_id=snapshot.selected_enclosure_id or enclosure_id,
            copy_result=False,
        )
        snapshot = inventory_reply(service, snapshot)
        bootstrap = {
            "snapshot": snapshot.model_dump(mode="json"),
            "fabric": fabric.model_dump(mode="json"),
            "systemId": snapshot.selected_system_id or service.system.id,
            "enclosureId": snapshot.selected_enclosure_id or enclosure_id,
            "appVersion": __version__,
            "writePolicy": resolve_read_ui_write_policy(request),
            "healthWords": health_words(),
        }
        return templates.TemplateResponse(
            request,
            "sas_fabric.html",
            {
                "request": request,
                "snapshot": snapshot,
                "fabric": fabric,
                "settings": current_settings,
                "app_version": __version__,
                "bootstrap_json": json.dumps(bootstrap),
                "write_policy": bootstrap["writePolicy"],
            },
        )

    @router.get("/api/inventory", response_model=InventoryReadResponse)
    async def get_inventory(
        request: Request,
        force: bool = False,
        reuse_sources: bool = False,
        system_id: str | None = None,
        enclosure_id: str | None = None,
        retention_scope: Literal["enclosure", "system"] = "enclosure",
    ) -> Response:
        service = route_service(
            system_id,
            enclosure_id=enclosure_id,
            force_refresh=force,
        )
        if retention_scope == "system":
            # The upgrade helper's disk-retention check (#911): count a disk as
            # placed when any enclosure or storage view of the system shows it.
            # Older images ignore the parameter and keep enclosure totals. The
            # check is admitted before this request's snapshot is built, so a
            # busy refusal never forces a refresh, and a forced request
            # collects the sources once.
            snapshot, retention = await service.get_snapshot_with_system_retention(
                force_refresh=force,
                selected_enclosure_id=enclosure_id,
            )
        else:
            # A forced read is the user's Refresh: it joins a running
            # background refresh rather than answering busy (#1139).
            snapshot_kwargs: dict[str, Any] = {
                "force_refresh": force,
                "selected_enclosure_id": enclosure_id,
                "allow_stale_cache": not force,
                "require_discovery": True,
            }
            if force and reuse_sources:
                snapshot_kwargs["force_source_refresh"] = False
            with user_refresh(force):
                snapshot = await service.get_snapshot(**snapshot_kwargs)
            retention = None
        if storage_probe_is_fresh(request):
            runtime_warnings = runtime_warnings_for(request)
        else:
            runtime_warnings = await asyncio.to_thread(runtime_warnings_for, request)
        if restore_notice := await asyncio.to_thread(interrupted_restore_notice):
            runtime_warnings = [restore_notice, *runtime_warnings]
        # The browser re-syncs its write controls and its cached page from
        # every refresh, so a rejected write or a container upgrade never
        # leaves the page stuck on stale policy or stale JavaScript.
        return await cached_inventory_response(
            request,
            inventory_reply(service, snapshot),
            retention=retention,
            runtime_warnings=runtime_warnings,
            write_policy=live_write_policy(request),
            app_version=__version__,
        )

    @router.get(
        "/api/read-ui/auth/verify",
        dependencies=[Depends(require_read_ui_basic_credentials)],
    )
    async def verify_read_ui_credentials() -> JSONResponse:
        return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})

    @router.get("/api/sas-fabric", response_model=SasFabricSnapshot)
    async def get_sas_fabric(
        request: Request,
        force: bool = False,
        system_id: str | None = None,
        enclosure_id: str | None = None,
    ) -> Response:
        service = route_service(
            system_id,
            enclosure_id=enclosure_id,
            force_refresh=force,
            sas_fabric=True,
        )
        with user_refresh(force):
            fabric = await service.get_sas_fabric_snapshot(
                force_refresh=force,
                selected_enclosure_id=enclosure_id,
                copy_result=False,
            )
        return await model_etag_response(request, fabric)

    @router.post(
        "/api/sas-fabric/aliases",
        dependencies=[Depends(require_read_ui_mutation_authorization)],
    )
    async def save_sas_fabric_alias(
        payload: SasFabricAliasRequest,
        system_id: str | None = None,
        enclosure_id: str | None = None,
    ) -> JSONResponse:
        service = route_service(
            system_id,
            enclosure_id=enclosure_id,
            sas_fabric_alias=payload.object_id,
        )
        try:
            result = await service.save_sas_fabric_alias_async(
                object_id=payload.object_id,
                object_kind=payload.object_kind,
                label=payload.label,
                selected_enclosure_id=enclosure_id,
                scope=payload.scope,
            )
        except StorageDirectoryUnwritable as exc:
            return _storage_unwritable_response(exc)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(result)

    @router.get("/api/storage-views", response_model=StorageViewRuntimePayload)
    async def get_storage_views(
        request: Request,
        force: bool = False,
        reuse_sources: bool = False,
        system_id: str | None = None,
        enclosure_id: str | None = None,
    ) -> Response:
        service = route_service(
            system_id,
            enclosure_id=enclosure_id,
            force_refresh=force,
        )
        runtime_kwargs: dict[str, Any] = {
            "force_refresh": force,
            "selected_enclosure_id": enclosure_id,
            "require_discovery": True,
        }
        if force and reuse_sources:
            runtime_kwargs["force_source_refresh"] = False
        with user_refresh(force):
            runtime = await service.get_storage_view_runtime(**runtime_kwargs)
        return await model_etag_response(request, runtime)

    def require_canonical_led_target(service: Any, slot: int, enclosure_id: str | None) -> SlotView:
        # LED admission is cache-only. Never discover a shelf on demand or let
        # an omitted enclosure select a default/fallback shelf. A system+slot
        # identity is canonical only when the current enclosure-less snapshot
        # contains exactly one matching bay and that bay names no enclosure.
        snapshot = service.peek_cached_snapshot(
            selected_enclosure_id=enclosure_id,
            exact=True,
        )
        if snapshot is None or (
            enclosure_id is not None
            and snapshot.selected_enclosure_id != enclosure_id
        ):
            raise led_lease_generations._refusal(
                "Unknown locate-light enclosure or bay.",
                status_code=404,
            )
        matches = [bay for bay in snapshot.slots if bay.slot == slot]
        if len(matches) > 1:
            raise led_lease_generations._refusal(
                "Ambiguous locate-light bay.",
                status_code=409,
            )
        if not matches or (
            enclosure_id is None
            and (
                snapshot.selected_enclosure_id is not None
                or matches[0].enclosure_id is not None
            )
        ):
            raise led_lease_generations._refusal(
                "Unknown locate-light enclosure or bay.",
                status_code=404,
            )
        return matches[0]

    @router.post(
        "/api/slots/{slot}/led",
        dependencies=[Depends(require_read_ui_mutation_authorization)],
    )
    async def set_slot_led(
        slot: int,
        payload: LedRequest,
        request: Request,
        system_id: str | None = None,
        enclosure_id: str | None = None,
    ) -> JSONResponse:
        registry = get_inventory_registry()
        raw_generation = getattr(payload, "lease_generation", None)
        lease_generation = raw_generation if isinstance(raw_generation, UUID) else None
        raw_boot_epoch = getattr(payload, "lease_boot_epoch", None)
        lease_boot_epoch = raw_boot_epoch if isinstance(raw_boot_epoch, UUID) else None
        generation_bound = payload.action == LedAction.issue or lease_generation is not None
        if generation_bound and system_id is not None and not registry.has_system(system_id):
            raise led_lease_generations._refusal("Unknown locate-light system.", status_code=404)
        service = registry.get_service(system_id)
        if slot < 0:
            if generation_bound:
                raise led_lease_generations._refusal("Unknown locate-light bay.", status_code=404)
            logger.info(
                "Locate light refusal system=%s bay %s action=%s reason=%s",
                service.system.id,
                slot,
                payload.action.value,
                "slot number is negative",
            )
            raise HTTPException(status_code=404, detail=f"Slot {slot} is outside the configured layout.")

        if payload.action == LedAction.issue and lease_generation is None:
            raise led_lease_generations._refusal(
                "Issuing a locate-light lease requires a generation."
            )
        lease_key = (service.system.id, enclosure_id, slot)
        cache_miss_clear = False
        if generation_bound:
            try:
                target = require_canonical_led_target(service, slot, enclosure_id)
            except HTTPException:
                # ISSUE validated this exact target before the generation became
                # active. IDENTIFY invalidates the snapshot, so matching CLEAR
                # may need the retained LED target before refresh republishes it.
                if not (
                    payload.action == LedAction.clear
                    and lease_generation is not None
                    and led_lease_generations.matches_active_generation(
                        lease_key,
                        lease_generation,
                    )
                ):
                    raise
                cache_miss_clear = True
            else:
                if payload.action == LedAction.issue and target.led_backend in InventoryService.SUDO_LED_BACKENDS:
                    await require_appliance_writes(service, led=True)
        add_perf_metadata(system_id=service.system.id, platform=service.system.truenas.platform, slot=slot, enclosure_id=enclosure_id)

        async def apply_led_action() -> dict[str, Any]:
            return await service.set_slot_led(
                slot,
                payload.action,
                selected_enclosure_id=enclosure_id,
                invalidate_snapshot=False,
                **({"shown_serial": payload.shown_serial} if payload.shown_serial else {}),
            )

        caller = request.client.host if request.client else ""
        if payload.action == LedAction.issue:
            assert lease_generation is not None  # Refused above before target admission.
            issued_boot_epoch = await led_lease_generations.issue(
                key=lease_key,
                generation=lease_generation,
                caller=caller,
            )
            return JSONResponse({
                "ok": True,
                "system_id": service.system.id,
                "enclosure_id": enclosure_id,
                "slot": slot,
                "requested_active": False,
                "lease_generation": str(lease_generation),
                "lease_boot_epoch": str(issued_boot_epoch),
                "lease_issued": True,
            })
        try:
            result = await led_lease_generations.run(
                key=lease_key,
                generation=lease_generation,
                boot_epoch=lease_boot_epoch,
                action=payload.action,
                operation=apply_led_action,
                caller=caller,
                require_cleanup_eligible=cache_miss_clear,
            )
        except BootstrapWritesUnavailable as exc:
            raise HTTPException(status_code=409, detail=str(exc),
                                headers={"X-LED-Dispatch": "not-started"} if exc.not_dispatched else None) from exc
        except LedSessionBusyError as exc:
            logger.info(
                "Locate light busy system=%s bay %s action=%s",
                service.system.id,
                service.printed_bay(slot, enclosure_id, guess=True),
                payload.action.value,
            )
            headers = {"Retry-After": "2"}
            if exc.not_dispatched:
                headers["X-LED-Dispatch"] = "not-started"
            raise HTTPException(status_code=503, detail=str(exc), headers=headers) from exc
        except TrueNASAPIError as exc:
            # The message is this service's own sentence; the remote reason,
            # kept apart on the error, is not logged.
            logger.info(
                "Locate light refusal system=%s bay %s action=%s reason=%s (%s)",
                service.system.id,
                service.printed_bay(slot, enclosure_id, guess=True),
                payload.action.value,
                exc,
                failure_log_fields(exc),
            )
            raise HTTPException(
                status_code=400,
                detail=_authorized_action_failure_detail(exc, operation="Locate light action"),
                headers=(
                    {"X-LED-Dispatch": "not-started"}
                    if getattr(exc, "not_dispatched", False) is True
                    else None
                ),
            ) from exc
        service.schedule_led_snapshot_refresh(enclosure_id=enclosure_id)
        response = {
            "ok": True,
            "system_id": service.system.id,
            "enclosure_id": enclosure_id,
            **result,
        }
        if lease_generation is not None:
            response["lease_generation"] = str(lease_generation)
            response["lease_boot_epoch"] = str(led_lease_generations.boot_epoch)
        return JSONResponse(response)

    @router.post(
        "/api/systems/{system_id}/disk-inventory-sync",
        dependencies=[Depends(require_read_ui_mutation_authorization)],
    )
    async def sync_disk_inventory(
        system_id: str,
        payload: DiskInventorySyncRequest,
    ) -> JSONResponse:
        service = route_service(
            system_id,
            exact_system_id=True,
            disk_inventory_sync=payload.mode.value,
        )
        if not payload.confirm:
            raise HTTPException(
                status_code=400,
                detail="Confirm the TrueNAS disk inventory sync before running it.",
            )
        await require_appliance_writes(service)
        try:
            result = await service.sync_disk_inventory(payload.mode)
        except DiskInventorySyncBusy as exc:
            detail = exc.result.model_dump(mode="json") if exc.result is not None else str(exc)
            raise HTTPException(status_code=409, detail=detail) from exc
        except TrueNASAPIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(result.model_dump(mode="json"))

    @router.get(
        "/api/systems/{system_id}/disk-inventory-sync",
        dependencies=[Depends(require_read_ui_mutation_authorization)],
    )
    async def disk_inventory_sync_status(system_id: str, job_id: int | None = None) -> JSONResponse:
        # Job errors are operator-only, just like the authorized sync response.
        service = route_service(system_id, exact_system_id=True)
        try:
            result = await service.get_disk_inventory_sync_status(job_id)
        except TrueNASAPIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(result.model_dump(mode="json"))

    @router.get("/api/system-locator", response_model=SystemLocatorStatusView)
    async def get_system_locator(
        system_id: str | None = None,
    ) -> SystemLocatorStatusView:
        service = route_service(system_id)
        return await service.get_system_locator_status()

    @router.post(
        "/api/system-locator",
        response_model=SystemLocatorStatusView,
        dependencies=[Depends(require_read_ui_mutation_authorization)],
    )
    async def set_system_locator(
        payload: SystemLocatorRequest,
        system_id: str | None = None,
    ) -> SystemLocatorStatusView:
        service = route_service(
            system_id,
            locator_active=payload.active,
        )
        try:
            return await service.set_system_locator(payload.active)
        except TrueNASAPIError as exc:
            raise HTTPException(
                status_code=400,
                detail=_authorized_action_failure_detail(exc, operation="System locator action"),
            ) from exc

    @router.post(
        "/api/slots/{slot}/mapping",
        dependencies=[Depends(require_read_ui_mutation_authorization)],
    )
    async def save_mapping(
        slot: int,
        payload: MappingRequest,
        system_id: str | None = None,
        enclosure_id: str | None = None,
    ) -> JSONResponse:
        registry = get_inventory_registry()
        service = registry.get_service(system_id)
        refreshed_since_request = service.track_running_source_refresh()
        await ensure_slot_bounds(slot, service, enclosure_id)
        add_perf_metadata(system_id=service.system.id, platform=service.system.truenas.platform, slot=slot, enclosure_id=enclosure_id)
        mapping_payload = {
            "serial": payload.serial,
            "device_name": payload.device_name,
            "gptid": payload.gptid,
            "notes": payload.notes,
        }
        try:
            mapping = await service.save_mapping(
                slot,
                mapping_payload,
                selected_enclosure_id=enclosure_id,
                expected_revision=payload.expected_revision,
                invalidate_snapshot=False,
            )
        except MappingRevisionConflict as exc:
            return mapping_revision_conflict_response(exc)
        except MappingScopeConflict:
            return mapping_scope_conflict_response()
        except StorageDirectoryUnwritable as exc:
            return _storage_unwritable_response(exc)
        except TrueNASAPIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # The view before this change, in case the readback cannot finish (#1125).
        before_change = service.peek_cached_snapshot(selected_enclosure_id=enclosure_id, exact=True)
        led_warning = None
        # A dispatched clear needs fresh sources even if the pre-write read
        # joined a refresh. Only a confirmed pre-dispatch refusal is exempt.
        led_may_have_changed = payload.clear_identify_after_save
        if payload.clear_identify_after_save:
            try:
                led_result = await service.set_slot_led(
                    slot,
                    LedAction.clear,
                    selected_enclosure_id=enclosure_id,
                    invalidate_snapshot=False,
                )
                # A warning counts even without a readback, or when the bay's current light reads as off (#2217).
                if led_result.get("warning"):
                    led_warning = f"Saved mapping. {led_result['warning']}"
                elif led_lease_generations._clear_result_unconfirmed(led_result):
                    if led_result.get("partial"):
                        led_warning = (
                            "Saved mapping, but the identify LED clear was only partially confirmed; "
                            "another path failed and may still be lit."
                        )
                    else:
                        led_warning = "Saved mapping, but the locate light may still be on. Check the light at the bay."
            except Exception as exc:  # noqa: BLE001 - surface as non-fatal warning.
                led_may_have_changed = getattr(exc, "not_dispatched", False) is not True
                printed = service.printed_bay(slot, enclosure_id, guess=True)
                log_failure(logger, "Mapping identify-light clear", exc, identifiers={"bay": str(printed)})
                led_warning = "Saved mapping, but failed to clear the identify LED; see application logs."

        service.invalidate_physical_enclosure_snapshot_cache(
            reason="route.save_mapping",
            enclosure_id=mapping.enclosure_id,
            invalidate_source_bundle=led_may_have_changed,
        )
        snapshot, readback_warning = await readback_after_write(
            service,
            enclosure_id=enclosure_id,
            force_refresh=True,
            reuse_sources=not led_may_have_changed and refreshed_since_request(),
            fallback=before_change,
            change="Saved the bay assignment.",
        )
        return JSONResponse(
            {
                "ok": True,
                "mapping": mapping.model_dump(mode="json"),
                "snapshot": inventory_reply(service, snapshot).model_dump(mode="json"),
                "warning": " ".join(filter(None, [led_warning, readback_warning])) or None,
            }
        )

    @router.delete(
        "/api/slots/{slot}/mapping",
        dependencies=[Depends(require_read_ui_mutation_authorization)],
    )
    async def clear_mapping(
        slot: int,
        system_id: str | None = None,
        enclosure_id: str | None = None,
        expected_revision: str = Query(..., min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$"),
    ) -> JSONResponse:
        registry = get_inventory_registry()
        service = registry.get_service(system_id)
        refreshed_since_request = service.track_running_source_refresh()
        await ensure_slot_bounds(slot, service, enclosure_id)
        add_perf_metadata(system_id=service.system.id, platform=service.system.truenas.platform, slot=slot, enclosure_id=enclosure_id)
        try:
            cleared = await service.clear_mapping(
                slot,
                selected_enclosure_id=enclosure_id,
                expected_revision=expected_revision,
                invalidate_snapshot=False,
            )
        except MappingRevisionConflict as exc:
            return mapping_revision_conflict_response(exc)
        except MappingScopeConflict:
            return mapping_scope_conflict_response()
        except StorageDirectoryUnwritable as exc:
            return _storage_unwritable_response(exc)
        except TrueNASAPIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        before_change = service.peek_cached_snapshot(selected_enclosure_id=enclosure_id, exact=True)
        if cleared:
            clear_enclosure_id = enclosure_id
            if not clear_enclosure_id and isinstance(before_change, InventorySnapshot):
                slot_view = next((item for item in before_change.slots if item.slot == slot), None)
                clear_enclosure_id = (
                    (slot_view.enclosure_id if slot_view is not None else None)
                    or before_change.selected_enclosure_id
                )
            service.invalidate_physical_enclosure_snapshot_cache(
                reason="route.clear_mapping",
                enclosure_id=clear_enclosure_id,
            )
        snapshot, readback_warning = await readback_after_write(
            service,
            enclosure_id=enclosure_id,
            force_refresh=cleared,
            reuse_sources=cleared and refreshed_since_request(),
            fallback=before_change,
            change="Cleared the bay assignment." if cleared else "The bay assignment was already clear.",
        )
        response: dict[str, Any] = {
            "ok": True,
            "cleared": cleared,
            "snapshot": inventory_reply(service, snapshot).model_dump(mode="json"),
        }
        if readback_warning:
            response["warning"] = readback_warning
        return JSONResponse(response)

    @router.get("/api/mappings/export", response_model=MappingBundle)
    async def export_mappings(
        system_id: str | None = None,
        enclosure_id: str | None = None,
    ) -> MappingBundle:
        registry = get_inventory_registry()
        service = registry.get_service(system_id)
        return await service.export_mapping_bundle(selected_enclosure_id=enclosure_id)

    @router.post("/api/mappings/import/preview")
    async def preview_mapping_import(
        payload: ImportedMappingBundle,
        system_id: str | None = None,
        enclosure_id: str | None = None,
    ) -> JSONResponse:
        registry = get_inventory_registry()
        service = registry.get_service(system_id)
        try:
            preview = await service.preview_mapping_bundle(
                payload,
                selected_enclosure_id=enclosure_id,
            )
        except MappingScopeConflict:
            return mapping_scope_conflict_response()
        except TrueNASAPIError as exc:
            raise _read_failure_http_exception(
                exc,
                operation="Mapping import preview",
                detail=MAPPING_PREVIEW_FAILURE_DETAIL,
            ) from exc
        except ValueError:
            return JSONResponse(status_code=422, content={"detail": INVALID_MAPPING_BUNDLE_DETAIL})
        return JSONResponse(preview)

    @router.post(
        "/api/mappings/import",
        dependencies=[Depends(require_read_ui_mutation_authorization)],
    )
    async def import_mappings(
        payload: MappingImportConfirmation,
        system_id: str | None = None,
        enclosure_id: str | None = None,
    ) -> JSONResponse:
        registry = get_inventory_registry()
        service = registry.get_service(system_id)
        try:
            result = await service.import_mapping_bundle(
                payload.bundle,
                selected_enclosure_id=enclosure_id,
                expected_revision=payload.expected_revision,
                import_digest=payload.import_digest,
                invalidate_snapshot=False,
            )
        except MappingRevisionConflict as exc:
            return mapping_revision_conflict_response(exc)
        except MappingScopeConflict:
            return mapping_scope_conflict_response()
        except MappingImportDigestMismatch as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "ok": False,
                    "error": "mapping_import_digest_mismatch",
                    "detail": MappingImportDigestMismatch.public_detail,
                    "current_revision": exc.current_revision,
                    "current_import_digest": exc.current_import_digest,
                },
            )
        except StorageDirectoryUnwritable as exc:
            # The same named refusal as a single save, not a generic 500 (#1228).
            return _storage_unwritable_response(exc)
        except TrueNASAPIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError:
            return JSONResponse(status_code=422, content={"detail": INVALID_MAPPING_BUNDLE_DETAIL})
        before_change = service.peek_cached_snapshot(selected_enclosure_id=enclosure_id, exact=True)
        service.invalidate_snapshot_cache(reason="route.import_mappings")
        snapshot, readback_warning = await readback_after_write(
            service,
            enclosure_id=enclosure_id,
            force_refresh=None,
            fallback=before_change,
            change="Restored the bay assignments.",
        )
        response = {
            "ok": True,
            **result,
            "snapshot": inventory_reply(service, snapshot).model_dump(mode="json"),
        }
        if readback_warning:
            response["warning"] = readback_warning
        return JSONResponse(response)

    @router.get("/api/slots/{slot}/smart", response_model=SmartSummaryView)
    async def get_slot_smart_summary(
        slot: int,
        system_id: str | None = None,
        enclosure_id: str | None = None,
        fresh: bool = False,
        smart_pickup: Annotated[bool, Header()] = False,
    ) -> SmartSummaryView:
        registry = get_inventory_registry()
        service = registry.get_service(system_id)
        if smart_pickup:
            hits = await service.pick_up_smart([slot], enclosure_id)
            return hits[0].summary.live_reply() if hits else SmartSummaryView()
        if fresh:
            await ensure_slot_bounds(slot, service, enclosure_id)
            layout_bounds = "verified"
        else:
            layout_bounds = await ensure_read_slot_bounds(slot, service, enclosure_id)
        add_perf_metadata(system_id=service.system.id, platform=service.system.truenas.platform, slot=slot, enclosure_id=enclosure_id)
        try:
            if layout_bounds == "unavailable":
                summary = service.get_cached_slot_smart_summary_without_layout(
                    slot,
                    selected_enclosure_id=enclosure_id,
                ) or SmartSummaryView(
                    available=False,
                    message=(
                        "Cached SMART data is unavailable while the inventory "
                        "layout cannot be resolved."
                    ),
                )
            else:
                summary = await service.get_slot_smart_summary(
                    slot,
                    selected_enclosure_id=enclosure_id,
                    allow_stale_cache=not fresh,
                    bypass_negative_cache=fresh,
                )
            return SmartSummaryView.model_validate(summary).model_copy(
                update={"layout_bounds": layout_bounds}
            ).live_reply()
        except SMART_READ_FAILURES as exc:
            raise _smart_read_http_exception(
                exc, operation="SMART read", scope="bay", identifiers={"enclosure": enclosure_id},
            ) from exc

    @router.get("/api/storage-views/{view_id}/slots/{slot_index}/smart", response_model=SmartSummaryView)
    async def get_storage_view_slot_smart_summary(
        view_id: str,
        slot_index: int,
        system_id: str | None = None,
        enclosure_id: str | None = None,
        fresh: bool = False,
        smart_pickup: Annotated[bool, Header()] = False,
    ) -> SmartSummaryView:
        service = route_service(
            system_id,
            storage_view_id=view_id,
            slot=slot_index,
            enclosure_id=enclosure_id,
        )
        try:
            if smart_pickup:
                hits = await service.pick_up_smart([slot_index], enclosure_id, view_id)
                return hits[0].summary.live_reply() if hits else SmartSummaryView()
            summary = await service.get_storage_view_slot_smart_summary(
                view_id,
                slot_index,
                selected_enclosure_id=enclosure_id,
                allow_stale_cache=not fresh,
                bypass_negative_cache=fresh,
            )
            return summary.live_reply()
        except SMART_READ_FAILURES as exc:
            raise _smart_read_http_exception(
                exc, operation="Storage-view SMART read", scope="bay", identifiers={"view": view_id},
            ) from exc

    # The history routes live in app.history_routes and are added here, at
    # their place in the route table, reading their collaborators from this module.
    add_storage_view_slot_history_route(router, sys.modules[__name__])

    @router.post("/api/slots/smart-batch", response_model=SmartBatchResponse)
    async def get_slot_smart_summaries(
        payload: SmartBatchRequest,
        system_id: str | None = None,
        enclosure_id: str | None = None,
        fresh: bool = False,
        smart_pickup: Annotated[bool, Header()] = False,
    ) -> SmartBatchResponse:
        registry = get_inventory_registry()
        service = registry.get_service(system_id)
        if smart_pickup:
            return SmartBatchResponse(summaries=await service.pick_up_smart(payload.slots, enclosure_id))
        if fresh:
            layout_slots = await resolve_layout_slots(service, enclosure_id)
            layout_bounds = "verified"
        else:
            layout_slots, layout_bounds = await resolve_read_layout_slots(service, enclosure_id)
        for slot in payload.slots:
            if slot < 0:
                check_slot_bounds(slot, (), service, enclosure_id)
            if layout_slots is not None:
                check_slot_bounds(slot, layout_slots, service, enclosure_id)
        add_perf_metadata(
            system_id=service.system.id,
            platform=service.system.truenas.platform,
            enclosure_id=enclosure_id,
            slot_count=len(payload.slots),
            smart_batch_max_concurrency=payload.max_concurrency,
        )
        try:
            if layout_bounds == "unavailable":
                summaries = []
                seen_slots: set[int] = set()
                cached_summaries = service.get_cached_slot_smart_summaries_without_layout(
                    payload.slots,
                    selected_enclosure_id=enclosure_id,
                )
                for slot in payload.slots:
                    if slot in seen_slots:
                        continue
                    seen_slots.add(slot)
                    summary = cached_summaries.get(slot) or SmartSummaryView(
                        available=False,
                        message=(
                            "Cached SMART data is unavailable while the inventory "
                            "layout cannot be resolved."
                        ),
                    )
                    summaries.append(SmartBatchItem(slot=slot, summary=summary))
            else:
                summaries = await service.get_slot_smart_summaries(
                    payload.slots,
                    selected_enclosure_id=enclosure_id,
                    max_concurrency=payload.max_concurrency,
                    allow_stale_cache=not fresh,
                    bypass_negative_cache=fresh,
                )
        except SMART_READ_FAILURES as exc:
            raise _smart_read_http_exception(
                exc, operation="SMART batch", scope="enclosure", identifiers={"enclosure": enclosure_id},
            ) from exc
        return SmartBatchResponse(summaries=summaries, layout_bounds=layout_bounds)

    @router.post("/api/storage-views/{view_id}/slots/smart-batch", response_model=SmartBatchResponse)
    async def get_storage_view_slot_smart_summaries(
        view_id: str,
        payload: SmartBatchRequest,
        system_id: str | None = None,
        enclosure_id: str | None = None,
        fresh: bool = False,
    ) -> SmartBatchResponse:
        # The storage-view twin of /api/slots/smart-batch, so the history
        # collector asks for a view in chunks instead of one request per slot.
        # Slots are storage-view slot indexes; unknown ones are skipped, and
        # failures map to the same statuses as the enclosure batch.
        service = route_service(
            system_id,
            storage_view_id=view_id,
            enclosure_id=enclosure_id,
            slot_count=len(payload.slots),
            smart_batch_max_concurrency=payload.max_concurrency,
        )
        try:
            summaries = await service.get_storage_view_slot_smart_summaries(
                view_id,
                payload.slots,
                selected_enclosure_id=enclosure_id,
                max_concurrency=payload.max_concurrency,
                allow_stale_cache=not fresh,
                bypass_negative_cache=fresh,
            )
        except SMART_READ_FAILURES as exc:
            raise _smart_read_http_exception(
                exc, operation="Storage-view SMART batch", scope="storage view", identifiers={"view": view_id},
            ) from exc
        return SmartBatchResponse(summaries=summaries)

    # The other history routes, also from app.history_routes, at their place.
    add_history_routes(router, sys.modules[__name__])

    @router.post("/api/export/enclosure-snapshot")
    async def export_enclosure_snapshot(
        request: Request,
        payload: SnapshotExportRequest,
        system_id: str | None = None,
        enclosure_id: str | None = None,
    ) -> Response:
        settings = get_settings()
        service = route_service(system_id, enclosure_id=enclosure_id)
        (
            snapshot,
            smart_summary_cache,
            storage_view_runtime,
            storage_view_smart_summary_cache,
            live_enclosure_snapshots,
            live_enclosure_smart_summary_cache,
        ) = await load_snapshot_export_sources(
            service=service,
            payload=payload,
            enclosure_id=enclosure_id,
            stage_prefix="route.export_snapshot",
            settings=settings,
        )
        exporter = get_snapshot_export_service()
        try:
            with perf_stage("route.export_snapshot.build_artifact"):
                artifact = await exporter.build_enclosure_snapshot_export(
                    request=request,
                    snapshot=snapshot,
                    smart_summary_cache=smart_summary_cache,
                    live_enclosure_snapshots=live_enclosure_snapshots,
                    live_enclosure_smart_summary_cache=live_enclosure_smart_summary_cache,
                    storage_view_runtime=storage_view_runtime,
                    storage_view_smart_summary_cache=storage_view_smart_summary_cache,
                    selected_slot=payload.selected_slot,
                    selected_storage_view_id=payload.selected_storage_view_id,
                    history_window_hours=payload.history_window_hours,
                    history_panel_open=payload.history_panel_open,
                    io_chart_mode=payload.io_chart_mode,
                    redact_sensitive=payload.redact_sensitive,
                    configured_hostnames=collect_configured_hostnames(service.system.model_dump(mode="json")),
                    packaging=payload.packaging,
                    allow_oversize=payload.allow_oversize,
                )
        except SnapshotExportTooLargeError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        return Response(
            content=artifact.content,
            media_type=artifact.media_type,
            headers={
                "Content-Disposition": f'attachment; filename="{artifact.filename}"',
                "X-Export-Size-Bytes": str(artifact.size_bytes),
                "X-Export-HTML-Size-Bytes": str(artifact.html_size_bytes),
                "X-Export-Packaging": artifact.packaging,
                "X-Export-Redaction": artifact.redaction,
                "X-Export-Size-Limit-Bytes": str(artifact.size_limit_bytes),
            },
        )

    @router.post("/api/export/enclosure-snapshot/estimate")
    async def estimate_enclosure_snapshot(
        request: Request,
        payload: SnapshotExportRequest,
        system_id: str | None = None,
        enclosure_id: str | None = None,
    ) -> JSONResponse:
        settings = get_settings()
        service = route_service(system_id, enclosure_id=enclosure_id)
        preview = SnapshotExportPreview()
        (
            snapshot,
            smart_summary_cache,
            storage_view_runtime,
            storage_view_smart_summary_cache,
            live_enclosure_snapshots,
            live_enclosure_smart_summary_cache,
        ) = await load_snapshot_export_sources(
            service=service,
            payload=payload,
            enclosure_id=enclosure_id,
            stage_prefix="route.export_snapshot_estimate",
            settings=settings,
            preview=preview,
        )
        exporter = get_snapshot_export_service()
        partial = preview.incomplete_inventory or bool(preview.unread_smart_bays)
        with perf_stage("route.export_snapshot_estimate.build_estimate"):
            estimate = await exporter.estimate_enclosure_snapshot_export(
                partial_preview=partial,
                request=request,
                snapshot=snapshot,
                smart_summary_cache=smart_summary_cache,
                live_enclosure_snapshots=live_enclosure_snapshots,
                live_enclosure_smart_summary_cache=live_enclosure_smart_summary_cache,
                storage_view_runtime=storage_view_runtime,
                storage_view_smart_summary_cache=storage_view_smart_summary_cache,
                selected_slot=payload.selected_slot,
                selected_storage_view_id=payload.selected_storage_view_id,
                history_window_hours=payload.history_window_hours,
                history_panel_open=payload.history_panel_open,
                io_chart_mode=payload.io_chart_mode,
                redact_sensitive=payload.redact_sensitive,
                configured_hostnames=collect_configured_hostnames(service.system.model_dump(mode="json")),
                packaging=payload.packaging,
                allow_oversize=payload.allow_oversize,
            )
        return JSONResponse({
            **estimate,
            "partial": partial,
            "unread_smart_bays": preview.unread_smart_bays,
            "inventory_note": " ".join(preview.inventory_notes) or None,
            "inventory_read_at": preview.oldest_inventory.isoformat() if preview.oldest_inventory else None,
        })

    @router.get("/livez")
    async def livez() -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "version": __version__,
            },
            status_code=200,
        )

    @router.get("/healthz")
    async def healthz(request: Request) -> JSONResponse:
        # Status and HTTP code describe the default system only (#783); the
        # immutable update gate depends on that. ``systems`` adds one
        # informational row per configured system from cached inventory.
        registry = get_inventory_registry()
        service = registry.get_service(None)
        default_system = registry.get_system(None)
        restore_notice, storage_problems, history_problem, backup_problems = await asyncio.gather(
            asyncio.to_thread(interrupted_restore_notice),
            asyncio.to_thread(refresh_storage_problems, request),
            asyncio.to_thread(history_service_problem, get_settings()),
            asyncio.to_thread(backup_archive_problems),
        )
        default_snapshot = health_snapshot(service)
        payload = build_health_payload(
            default_snapshot,
            startup_problems=storage_problems,
            remote_problems=[
                *([restore_notice] if restore_notice else []),
                *known_hosts_warnings_for(request),
                *ssh_key_warnings_for(request),
                *config_reload_problems(request, include_restart_notice=False),
                *([history_problem] if history_problem and history_problem != HISTORY_OFF_DETAIL else []),
                *backup_problems,
            ],
        )
        systems = []
        for system in registry.settings.systems:
            is_default = system.id == default_system.id
            if is_default:
                snapshot = default_snapshot
            else:
                other = registry.peek_service(system.id)
                snapshot = health_snapshot(other) if other is not None else None
            systems.append(build_system_health_entry(system.id, system.label, snapshot, default=is_default))
        if history_problem == HISTORY_OFF_DETAIL:
            payload["history"] = history_problem
        payload["scope"] = "default_system"
        payload["systems"] = systems
        return JSONResponse(payload, status_code=health_status_code(payload))

    return router
