from __future__ import annotations

import asyncio
import http.client
import json
import logging
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Collection, Literal

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict

from app import __version__
from app.config import (
    Settings,
    get_settings as load_current_settings,
    is_placeholder_known_hosts_path,
    known_hosts_placeholder_paths,
)
from app.settings_reload import SettingsGeneration, SettingsRuntime, config_reload_problems
from app.services.profile_registry import build_profile_reference_warnings
from app.services.ssh_key_manager import configured_key_paths, configured_platform_keys, private_key_warnings
from app.error_replies import error_reply
from app.http_auth import (
    basic_auth_matches,
    browser_write_origin_decision,
    configured_origin_identity,
    unlisted_host_rejection_detail,
)
from app.logging_config import configure_logging
from app.request_context import request_id_headers
from app.models.domain import (
    InventorySnapshot,
    SnapshotExportRequest,
    StorageViewRuntimePayload,
    slot_occupancy,
)
from app.perf import add_perf_metadata, perf_stage
from app.script_json import register_script_json_filters
from app.compose_profiles import HISTORY_OFF_DETAIL, history_profile_off, kubernetes_runtime, profile_selected
from app.services.history_backend import HistoryBackendClient
from app.services.inventory import (
    SYSTEM_RETENTION_MAX_ENCLOSURES,
    ExportInventoryUnavailable,
    InventoryDiscoveryUnavailable,
    SnapshotRefreshWaitTimeout,
    SnapshotStateBusyError,
    SystemRetentionBusyError,
    SplitEnclosureError,
    StorageViewHistoryTargetNotFound,
    SystemRetentionTooLargeError,
    UnknownEnclosureError,
    public_smart_failure_message,
)
from app.services.inventory_refresh_waits import SnapshotRefreshJoinTimeout, SnapshotRefreshResultUnavailable
from app.services.inventory_registry import InventoryRegistry, SystemNotConfiguredError
from app.services.ssh_probe import SSH_CONNECTION_IDLE_SECONDS
from app.services.mapping_store import (
    MappingDurabilityError,
    MappingReadBusy,
    MappingScopeConflict,
)
from app.services.release_status import ReleaseStatusService
from app.services.snapshot_export import (
    SnapshotExportBusyError,
    SnapshotExportService,
)
from app.services.storage_views import storage_view_is_shown
from app.services.storage_writability import (
    KnownHostsFile,
    check_known_hosts_files,
    merge_known_hosts_files,
    probe_known_hosts_files,
    probe_read_only_known_hosts_files,
    probe_writable_directories,
)
from app.services.truenas_ws import TrueNASAPIError, is_local_failure_message, log_failure

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
register_script_json_filters(templates.env)

# Keeps the "app.main" logger name that operators' log filters already match.
logger = logging.getLogger("app.main")
INVALID_MAPPING_BUNDLE_DETAIL = "Mapping bundle is invalid."


class HistoryRefreshProxyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["fast", "full"]


class HistoryScopeProxyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    system_id: str
    enclosure_id: str | None = None
    slots: list[int]


class HistoryScopesProxyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scopes: list[HistoryScopeProxyRequest]
    metrics: list[str]
    since: str
    event_limit: int
    metric_limit: int


@dataclass(frozen=True)
class ErrorResponseSpec:
    """How one service exception reaches the browser: status, wording, and retry hint."""

    status_code: int
    detail: str | None = None
    retry_after_seconds: int | None = None

    def headers_for(self, exc: Exception) -> dict[str, str] | None:
        seconds = exc.retry_after_seconds if isinstance(exc, InventoryDiscoveryUnavailable) else self.retry_after_seconds
        if seconds is None:
            return None
        return {"Retry-After": str(seconds)}

    def detail_for(self, exc: Exception) -> str:
        return self.detail if self.detail is not None else str(exc)


UNKNOWN_ENCLOSURE_DETAIL = "Requested enclosure is not available for this system."
ENCLOSURE_LAYOUT_UNAVAILABLE_DETAIL = "Unable to resolve selected enclosure layout."

EXCEPTION_RESPONSES: dict[type[Exception], ErrorResponseSpec] = {
    SystemNotConfiguredError: ErrorResponseSpec(status_code=404),
    StorageViewHistoryTargetNotFound: ErrorResponseSpec(status_code=404),
    UnknownEnclosureError: ErrorResponseSpec(status_code=404, detail=UNKNOWN_ENCLOSURE_DETAIL),
    # A pre-#1000 combined shelf id: still 404, but the detail names the
    # separate shelves instead of calling the id unknown (#1006).
    SplitEnclosureError: ErrorResponseSpec(status_code=404),
    SnapshotStateBusyError: ErrorResponseSpec(status_code=503, retry_after_seconds=1),
    # A request stopped waiting on a background refresh that is still running (#1125).
    SnapshotRefreshWaitTimeout: ErrorResponseSpec(status_code=503, retry_after_seconds=2),
    SnapshotRefreshResultUnavailable: ErrorResponseSpec(status_code=503, retry_after_seconds=2),
    InventoryDiscoveryUnavailable: ErrorResponseSpec(status_code=503),
    ExportInventoryUnavailable: ErrorResponseSpec(
        status_code=503, detail="The inventory refresh did not provide the data needed for this estimate. "
                                "Check the appliance connection and refresh inventory.",
    ),
    SnapshotExportBusyError: ErrorResponseSpec(status_code=503, retry_after_seconds=5),
    SystemRetentionBusyError: ErrorResponseSpec(status_code=503, retry_after_seconds=5),
    SystemRetentionTooLargeError: ErrorResponseSpec(status_code=503),
}


def error_response_spec(exc: Exception) -> ErrorResponseSpec:
    for exc_type in type(exc).__mro__:
        spec = EXCEPTION_RESPONSES.get(exc_type)
        if spec is not None:
            return spec
    raise KeyError(type(exc).__name__)


def http_exception_for(exc: Exception) -> HTTPException:
    spec = error_response_spec(exc)
    return HTTPException(
        status_code=spec.status_code,
        detail=spec.detail_for(exc),
        headers=spec.headers_for(exc),
    )


async def mapped_exception_handler(
    request: Request,
    exc: Exception,
) -> JSONResponse | HTMLResponse:
    spec = error_response_spec(exc)
    if (isinstance(exc, InventoryDiscoveryUnavailable)
            and getattr(request.scope.get("route"), "name", None) in {"index", "sas_fabric_view"}):
        return templates.TemplateResponse(request, "inventory_unavailable.html", {
            "detail": str(exc), "snapshot": exc.snapshot, "app_version": __version__,
            "restore_notice": getattr(request.state, "restore_notice", None),
            "retry_seconds": max(2, int(exc.retry_after_seconds or 0) + 1),
        }, status_code=spec.status_code, headers=spec.headers_for(exc))
    payload: dict[str, object] = {}
    if isinstance(exc, InventoryDiscoveryUnavailable):
        payload.update(
            error="inventory_discovery_unavailable", selected_system_id=exc.snapshot.selected_system_id,
            systems=[option.model_dump(mode="json") for option in exc.snapshot.systems],
        )
    if isinstance(exc, SystemRetentionTooLargeError):
        # This exception proves only that the cap was exceeded, not the exact
        # option count. Publish a bounded lower bound rather than invent one.
        payload.update(
            error="retention_scope_too_large",
            enclosure_count_minimum=SYSTEM_RETENTION_MAX_ENCLOSURES + 1,
            enclosure_cap=SYSTEM_RETENTION_MAX_ENCLOSURES,
        )
    if isinstance(exc, SplitEnclosureError):
        payload.update(
            error="enclosure_split",
            enclosure_id=exc.enclosure_id,
            member_enclosure_ids=list(exc.member_ids),
        )
    return error_reply(spec.detail_for(exc), spec.status_code, headers=spec.headers_for(exc), **payload)


async def mapping_scope_conflict_exception_handler(
    _: Request,
    _exc: Exception,
) -> JSONResponse:
    return error_reply(MappingScopeConflict.public_detail, 409, error="mapping_scope_conflict")


async def mapping_read_busy_exception_handler(
    _: Request,
    exc: Exception,
) -> JSONResponse:
    # A read met a newer mapping file on every reread (#1228). Readers never
    # wait for a writer, so this is a prompt, retryable refusal; the log line
    # carries the configured file, the response does not.
    logger.warning("%s", getattr(exc, "operator_message", MappingReadBusy.public_detail))
    return error_reply(
        MappingReadBusy.public_detail, 503, headers={"Retry-After": "1"}, error=MappingReadBusy.error_code
    )


async def mapping_durability_exception_handler(
    _: Request,
    _exc: Exception,
) -> JSONResponse:
    return error_reply(MappingDurabilityError.public_detail, 503, error="mapping_durability_indeterminate")


@dataclass(slots=True)
class SnapshotExportPreview:
    incomplete_inventory: bool = False
    unread_smart_bays: int = 0
    oldest_inventory: datetime | None = None
    inventory_notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class SnapshotExportSourceCacheEntry:
    generation: SettingsGeneration
    stored_at_monotonic: float
    snapshot: InventorySnapshot
    smart_summary_cache: dict[str, dict[str, Any]]


SNAPSHOT_EXPORT_SOURCE_CACHE: OrderedDict[str, SnapshotExportSourceCacheEntry] = OrderedDict()
SNAPSHOT_EXPORT_SOURCE_CACHE_LOCK = threading.RLock()


# One settings generation per validated load of the config files (#432). A
# request is pinned to the generation current when it arrived, and everything
# below is built once per generation, so one request never mixes old and new
# settings. See app/settings_reload.py.
SETTINGS_RUNTIME = SettingsRuntime(lambda: load_current_settings())


def get_settings() -> Settings:
    """Settings for the running request (or the newest, outside a request)."""
    return SETTINGS_RUNTIME.active().settings


get_settings.cache_clear = load_current_settings.cache_clear  # type: ignore[attr-defined]


def _build_inventory_registry(generation: SettingsGeneration) -> InventoryRegistry:
    configure_logging(generation.settings)
    return InventoryRegistry(
        generation.settings,
        previous=generation.inherited("inventory_registry"),
        ssh_idle_seconds=SSH_CONNECTION_IDLE_SECONDS,
    )


def _build_history_backend(generation: SettingsGeneration) -> HistoryBackendClient:
    configure_logging(generation.settings)
    return HistoryBackendClient(generation.settings.history)


def _build_snapshot_export_service(generation: SettingsGeneration) -> SnapshotExportService:
    configure_logging(generation.settings)
    return SnapshotExportService(
        generation.settings,
        generation.component("history_backend", _build_history_backend),
        templates,
        printed_bay=generation.component("inventory_registry", _build_inventory_registry).printed_bay,
    )


def get_inventory_registry() -> InventoryRegistry:
    return SETTINGS_RUNTIME.active().component("inventory_registry", _build_inventory_registry)


def get_history_backend() -> HistoryBackendClient:
    return SETTINGS_RUNTIME.active().component("history_backend", _build_history_backend)


def get_snapshot_export_service() -> SnapshotExportService:
    return SETTINGS_RUNTIME.active().component("snapshot_export_service", _build_snapshot_export_service)


def after_config_reload(app: Any, _before: Settings, after: Settings) -> None:
    """Follow-up after the reloader swapped settings (#432).

    Drop export sources built from the old names and re-probe the folders and
    known-hosts files the new settings name on the next health check.
    """
    with SNAPSHOT_EXPORT_SOURCE_CACHE_LOCK:
        SNAPSHOT_EXPORT_SOURCE_CACHE.clear()
    app.state.writable_directories = tuple(ui_writable_directories(after))
    app.state.known_hosts_files = tuple(split_known_hosts_paths(after)[1])
    app.state.ssh_key_paths = configured_key_paths(after)
    app.state.platform_keys = configured_platform_keys(after)
    app.state.known_hosts_warnings = tuple(startup_known_hosts_warnings(after))
    app.state.storage_checked_at_monotonic = 0.0
    for warning in build_profile_reference_warnings(after):
        logger.warning("Configuration warning: %s", warning["message"])


@lru_cache
def get_release_status_service() -> ReleaseStatusService:
    settings = get_settings()
    configure_logging(settings)
    return ReleaseStatusService(
        current_version=__version__,
        enabled=settings.app.release_check_enabled,
        repo_full_name=settings.app.release_check_repo,
        interval_seconds=settings.app.release_check_interval_seconds,
        timeout_seconds=settings.app.release_check_timeout_seconds,
    )


def _snapshot_export_source_cache_key(
    *,
    system_id: str,
    enclosure_id: str | None,
    payload: SnapshotExportRequest,
) -> str:
    request_basis = payload.model_dump(mode="json")
    request_basis.pop("packaging", None)
    request_basis.pop("allow_oversize", None)
    request_basis["system_id"] = system_id
    request_basis["enclosure_id"] = enclosure_id
    return json.dumps(request_basis, sort_keys=True, separators=(",", ":"))


def _get_snapshot_export_source_cache_entry(
    cache_key: str,
    settings: Settings,
    generation: SettingsGeneration,
) -> SnapshotExportSourceCacheEntry | None:
    ttl_seconds = max(0, int(settings.app.export_cache_ttl_seconds))
    if ttl_seconds <= 0:
        return None
    with SNAPSHOT_EXPORT_SOURCE_CACHE_LOCK:
        # A request pinned before a reload may keep running, but it must not
        # consume or publish process-global cache state after its generation is
        # no longer current. The reload clear uses this same lock, so either an
        # old write lands first and is cleared, or it observes the successor and
        # is refused.
        if SETTINGS_RUNTIME.current() is not generation:
            return None
        entry = SNAPSHOT_EXPORT_SOURCE_CACHE.get(cache_key)
        if entry is None:
            return None
        if entry.generation is not generation:
            SNAPSHOT_EXPORT_SOURCE_CACHE.pop(cache_key, None)
            return None
        if time.monotonic() - entry.stored_at_monotonic > ttl_seconds:
            SNAPSHOT_EXPORT_SOURCE_CACHE.pop(cache_key, None)
            return None
        SNAPSHOT_EXPORT_SOURCE_CACHE.move_to_end(cache_key)
        return entry


def _store_snapshot_export_source_cache_entry(
    cache_key: str,
    *,
    snapshot: InventorySnapshot,
    smart_summary_cache: dict[str, dict[str, Any]],
    settings: Settings,
    generation: SettingsGeneration,
) -> None:
    ttl_seconds = max(0, int(settings.app.export_cache_ttl_seconds))
    max_entries = max(0, int(settings.app.export_cache_max_entries))
    if ttl_seconds <= 0 or max_entries <= 0:
        return
    with SNAPSHOT_EXPORT_SOURCE_CACHE_LOCK:
        if SETTINGS_RUNTIME.current() is not generation:
            return
        SNAPSHOT_EXPORT_SOURCE_CACHE[cache_key] = SnapshotExportSourceCacheEntry(
            generation=generation,
            stored_at_monotonic=time.monotonic(),
            snapshot=snapshot,
            smart_summary_cache=smart_summary_cache,
        )
        SNAPSHOT_EXPORT_SOURCE_CACHE.move_to_end(cache_key)
        while len(SNAPSHOT_EXPORT_SOURCE_CACHE) > max_entries:
            SNAPSHOT_EXPORT_SOURCE_CACHE.popitem(last=False)


async def _load_snapshot_export_source(
    *,
    service: Any,
    payload: SnapshotExportRequest,
    enclosure_id: str | None,
    stage_prefix: str,
    settings: Settings,
    preview: SnapshotExportPreview | None = None,
    notes: dict[int, str] | None = None,
) -> tuple[InventorySnapshot, dict[str, dict[str, Any]]]:
    if preview is not None:
        snapshot, note = await service.cached_export_inventory(enclosure_id, view_inputs=payload.include_storage_views)
        if not service._snapshot_has_trusted_topology(snapshot):
            preview.incomplete_inventory = True
            # The first read during an outage has no older trusted view to retain.
            # Explain this layout using its own source status, not unrelated warnings.
            if not note:
                api = snapshot.sources.get("api")
                note = (api.message if api and api.enabled and not api.ok else None) or "Inventory discovery was incomplete."
        if note and note not in preview.inventory_notes:
            preview.inventory_notes.append(note)
        if snapshot.last_updated:
            preview.oldest_inventory = min(preview.oldest_inventory or snapshot.last_updated, snapshot.last_updated)
        summaries = await service.cached_export_smart({slot.slot: slot for slot in snapshot.slots})
        preview.unread_smart_bays += len(snapshot.slots) - len(summaries)
        return snapshot, summaries

    generation = SETTINGS_RUNTIME.active()
    cache_key = _snapshot_export_source_cache_key(
        system_id=service.system.id,
        enclosure_id=enclosure_id,
        payload=payload,
    )
    cached_entry = _get_snapshot_export_source_cache_entry(cache_key, settings, generation)
    if cached_entry is not None:
        add_perf_metadata(snapshot_export_source_cache="hit")
        return cached_entry.snapshot, cached_entry.smart_summary_cache

    add_perf_metadata(snapshot_export_source_cache="miss")
    with perf_stage(f"{stage_prefix}.load_snapshot"):
        # A running background refresh must not turn the export or its size
        # estimate into a dead end (#1144): past the user wait bound the
        # cached view is used, with a warning that says when it was read.
        snapshot, inventory_note = await service.get_current_or_cached_snapshot(selected_enclosure_id=enclosure_id)
    with perf_stage(f"{stage_prefix}.load_smart_summaries", slot_count=len(snapshot.slots)):
        smart_summaries = await service.get_slot_smart_summaries(
            [slot.slot for slot in snapshot.slots],
            selected_enclosure_id=enclosure_id,
            allow_stale_cache=True,
        )
    smart_summary_cache = {
        str(item.slot): item.summary.model_dump(mode="json")
        for item in smart_summaries
    }
    if inventory_note is not None:
        if notes is not None:
            notes[id(snapshot)] = inventory_note
        # Not kept for reuse: the next export reads the refreshed view.
        return snapshot, smart_summary_cache
    _store_snapshot_export_source_cache_entry(
        cache_key,
        snapshot=snapshot,
        smart_summary_cache=smart_summary_cache,
        settings=settings,
        generation=generation,
    )
    return snapshot, smart_summary_cache


def _filter_storage_view_runtime(
    runtime: StorageViewRuntimePayload,
    selected_view_ids: list[str],
) -> StorageViewRuntimePayload:
    selected_ids = {view_id for view_id in selected_view_ids if view_id}
    views = [
        view
        for view in runtime.views
        if storage_view_is_shown(view)
        and (not selected_ids or view.id in selected_ids)
    ]
    exported_view_ids = {view.id for view in views}
    view_order = [
        item
        for item in runtime.view_order
        if not item.startswith("view:") or item.removeprefix("view:") in exported_view_ids
    ]
    default_selection = runtime.default_selection
    if (
        default_selection
        and default_selection.startswith("view:")
        and default_selection.removeprefix("view:") not in exported_view_ids
    ):
        default_selection = None
    return StorageViewRuntimePayload(
        system_id=runtime.system_id,
        system_label=runtime.system_label,
        views=views,
        view_order=view_order,
        default_selection=default_selection,
        warnings=list(runtime.warnings),
    )


async def _load_storage_view_export_source(
    *,
    service: Any,
    payload: SnapshotExportRequest,
    snapshot: InventorySnapshot,
    enclosure_id: str | None,
    preview: SnapshotExportPreview | None = None,
) -> tuple[StorageViewRuntimePayload | None, dict[str, dict[str, dict[str, Any]]]]:
    if not payload.include_storage_views:
        return None, {}
    runtime = await service.get_storage_view_runtime(
        selected_enclosure_id=enclosure_id,
        snapshot=snapshot,
        cache_only=preview is not None,
    )
    filtered_runtime = _filter_storage_view_runtime(runtime, payload.storage_view_ids)
    if not filtered_runtime.views:
        return filtered_runtime, {}

    smart_summary_cache: dict[str, dict[str, dict[str, Any]]] = {}
    slot_semaphore = asyncio.Semaphore(8)

    async def _fetch_view_slot_smart(
        view_id: str,
        slot_index: int,
    ) -> tuple[str, dict[str, Any]]:
        async with slot_semaphore:
            try:
                summary = await service.get_storage_view_slot_smart_summary(
                    view_id,
                    slot_index,
                    selected_enclosure_id=enclosure_id,
                    allow_stale_cache=True,
                )
            except TrueNASAPIError as exc:
                if not is_local_failure_message(exc):
                    log_failure(logger, "Snapshot export storage-view SMART read", exc)
                return str(slot_index), {
                    "available": False,
                    "message": public_smart_failure_message(exc),
                }
            return str(slot_index), summary.model_dump(mode="json")

    for view in filtered_runtime.views:
        if preview is not None:
            occupied = [slot for slot in view.slots if slot_occupancy(slot) == "present"]
            summaries = await service.cached_storage_view_export_smart(view, occupied, snapshot)
            smart_summary_cache[view.id] = summaries
            preview.unread_smart_bays += len(occupied) - len(summaries)
            continue
        occupied_indices = [
            runtime_slot.slot_index
            for runtime_slot in view.slots
            if slot_occupancy(runtime_slot) == "present"
        ]
        if not occupied_indices:
            smart_summary_cache[view.id] = {}
            continue
        results = await asyncio.gather(
            *(_fetch_view_slot_smart(view.id, slot_index) for slot_index in occupied_indices)
        )
        smart_summary_cache[view.id] = dict(results)
    return filtered_runtime, smart_summary_cache


def _selected_snapshot_export_enclosure_ids(
    *,
    payload: SnapshotExportRequest,
    snapshot: InventorySnapshot,
    current_enclosure_id: str | None,
) -> list[str]:
    primary_enclosure_id = snapshot.selected_enclosure_id or current_enclosure_id
    available_ids: list[str] = []
    seen_available: set[str] = set()
    for enclosure in snapshot.enclosures:
        if enclosure.id and enclosure.id not in seen_available:
            seen_available.add(enclosure.id)
            available_ids.append(enclosure.id)

    requested_ids = payload.enclosure_ids or available_ids
    selected_ids: list[str] = []
    seen_selected: set[str] = set()
    if primary_enclosure_id:
        selected_ids.append(primary_enclosure_id)
        seen_selected.add(primary_enclosure_id)
    if not payload.include_live_enclosures:
        return selected_ids

    for enclosure_id in requested_ids:
        if enclosure_id not in seen_available or enclosure_id in seen_selected:
            continue
        seen_selected.add(enclosure_id)
        selected_ids.append(enclosure_id)
    return selected_ids


async def _load_live_enclosure_export_sources(
    *,
    service: Any,
    payload: SnapshotExportRequest,
    snapshot: InventorySnapshot,
    smart_summary_cache: dict[str, dict[str, Any]],
    enclosure_id: str | None,
    stage_prefix: str,
    settings: Settings,
    preview: SnapshotExportPreview | None = None,
    notes: dict[int, str] | None = None,
) -> tuple[dict[str, InventorySnapshot] | None, dict[str, dict[str, dict[str, Any]]] | None]:
    selected_enclosure_ids = _selected_snapshot_export_enclosure_ids(
        payload=payload,
        snapshot=snapshot,
        current_enclosure_id=enclosure_id,
    )
    if not payload.include_live_enclosures or len(selected_enclosure_ids) <= 1:
        return None, None

    snapshots_by_enclosure: dict[str, InventorySnapshot] = {}
    smart_summaries_by_enclosure: dict[str, dict[str, dict[str, Any]]] = {}
    primary_enclosure_id = snapshot.selected_enclosure_id or enclosure_id
    if primary_enclosure_id:
        snapshots_by_enclosure[primary_enclosure_id] = snapshot
        smart_summaries_by_enclosure[primary_enclosure_id] = {
            str(slot_number): summary
            for slot_number, summary in smart_summary_cache.items()
        }

    remaining_enclosure_ids = [
        selected_enclosure_id
        for selected_enclosure_id in selected_enclosure_ids
        if selected_enclosure_id not in snapshots_by_enclosure
    ]
    if remaining_enclosure_ids:
        enclosure_semaphore = asyncio.Semaphore(4)

        async def _load_one_enclosure(
            selected_enclosure_id: str,
        ) -> tuple[str, InventorySnapshot, dict[str, dict[str, Any]]]:
            async with enclosure_semaphore:
                next_snapshot, next_smart_summary_cache = await _load_snapshot_export_source(
                    service=service,
                    payload=payload,
                    enclosure_id=selected_enclosure_id,
                    stage_prefix=stage_prefix,
                    settings=settings,
                    preview=preview, notes=notes,
                )
                return selected_enclosure_id, next_snapshot, next_smart_summary_cache

        loaded = await asyncio.gather(
            *(_load_one_enclosure(selected_enclosure_id) for selected_enclosure_id in remaining_enclosure_ids)
        )
        for selected_enclosure_id, next_snapshot, next_smart_summary_cache in loaded:
            resolved_enclosure_id = next_snapshot.selected_enclosure_id or selected_enclosure_id
            if not resolved_enclosure_id:
                continue
            snapshots_by_enclosure[resolved_enclosure_id] = next_snapshot
            smart_summaries_by_enclosure[resolved_enclosure_id] = {
                str(slot_number): summary
                for slot_number, summary in next_smart_summary_cache.items()
            }

    add_perf_metadata(snapshot_export_live_enclosure_count=len(snapshots_by_enclosure))
    return snapshots_by_enclosure, smart_summaries_by_enclosure


READ_UI_READ_ONLY_REASON = "This display is read-only. Ask the person who runs it to make changes, or to turn off UI_READ_ONLY."
READ_UI_SIGN_IN_REQUIRED_REASON = "Sign in to make changes."
READ_UI_WRITE_POLICY_UNAVAILABLE_REASON = "Changes are disabled because the sign-in settings could not be read."


def build_read_ui_write_policy(auth_settings: Any | None) -> dict[str, object]:
    """Describe whether the main UI's write controls can succeed (#273).

    Network mode is the no-auth default. Basic mode keeps writes disabled until
    the operator signs in. Missing or unknown settings fail closed.
    """

    if getattr(auth_settings, "ui_read_only", False) is True:
        return {
            "enabled": False,
            "mode": "read_only",
            "reason": READ_UI_READ_ONLY_REASON,
        }
    auth_mode = getattr(auth_settings, "auth_mode", None)
    if auth_mode == "basic":
        return {
            "enabled": False,
            "mode": "basic",
            "reason": READ_UI_SIGN_IN_REQUIRED_REASON,
        }
    if auth_mode == "network":
        return {
            "enabled": True,
            "mode": "network",
            "reason": "",
        }
    return {
        "enabled": False,
        "mode": "",
        "reason": READ_UI_WRITE_POLICY_UNAVAILABLE_REASON,
    }


def resolve_read_ui_write_policy(request: Request) -> dict[str, object]:
    try:
        app_state = getattr(request.app, "state", None)
    except (KeyError, AttributeError):
        app_state = None
    return build_read_ui_write_policy(getattr(app_state, "operator_auth_settings", None))


def require_read_ui_basic_credentials(request: Request) -> None:
    auth_settings = request.app.state.operator_auth_settings
    if auth_settings.auth_mode != "basic":
        raise HTTPException(
            status_code=403,
            detail="Sign-in is not enabled on this server.",
        )
    if not basic_auth_matches(
        request.headers.get("authorization"),
        auth_settings.auth_username,
        auth_settings.auth_password,
    ):
        raise HTTPException(
            status_code=401,
            detail="Main UI authentication required.",
            headers={"WWW-Authenticate": 'Basic realm="truenas-jbod-ui"'},
        )


def require_read_ui_mutation_authorization(request: Request) -> None:
    """Sign-in and origin first, then read-only, in the same order as Admin."""
    _require_read_ui_sign_in_and_origin(request)
    if getattr(request.app.state.operator_auth_settings, "ui_read_only", False) is True:
        raise HTTPException(status_code=403, detail=READ_UI_READ_ONLY_REASON)


def _require_read_ui_sign_in_and_origin(request: Request) -> None:
    auth_settings = request.app.state.operator_auth_settings
    if auth_settings.auth_mode == "network":
        # #779, #737: the Host-derived origin is only trusted for IPs, localhost and listed names.
        decision = browser_write_origin_decision(
            request,
            request.app.state.read_ui_public_origin,
            getattr(auth_settings, "allowed_host_names", frozenset()),
            allow_host_fallback=True,
        )
        if decision == "unlisted_host":
            raise HTTPException(
                status_code=403,
                detail=unlisted_host_rejection_detail(
                    request,
                    service="The main UI",
                    origin_setting="APP_PUBLIC_ORIGIN",
                    container="main UI",
                ),
            )
        if decision != "allow":
            raise HTTPException(
                status_code=403,
                detail="This request came from a different site and was blocked.",
            )
        return
    if auth_settings.auth_mode != "basic":
        raise HTTPException(
            status_code=403,
            detail="Changes are disabled because the sign-in settings could not be read.",
        )
    require_read_ui_basic_credentials(request)
    # Basic mode never trusts the request's own Host: only the configured origin.
    if (
        browser_write_origin_decision(
            request,
            request.app.state.read_ui_public_origin,
            frozenset(),
            allow_host_fallback=False,
        )
        != "allow"
    ):
        raise HTTPException(
            status_code=403,
            detail="This request came from a different site and was blocked.",
        )


def upgrade_notice_data_dir(settings: Settings) -> Path:
    """The data directory that holds the saved bay assignments and the version record."""
    return Path(settings.paths.mapping_file).parent


def build_index_context(
    *,
    request: Request,
    snapshot: InventorySnapshot,
    storage_view_runtime: StorageViewRuntimePayload,
    settings: Settings,
    history_configured: bool,
    read_ui_mutation_auth_mode: str = "network",
    admin_launch_url: str | None = None,
    admin_launch_stopped: bool = False,
    app_version: str = __version__,
    release_status: dict[str, object] | None = None,
    upgrade_notice_payload: dict[str, str] | None = None,
    snapshot_mode: bool = False,
    snapshot_export_meta: dict[str, object] | None = None,
    snapshot_export_meta_json: str = "null",
    preloaded_history_json: str = "{}",
    preloaded_smart_summary_json: str = "{}",
    preloaded_snapshots_json: str = "{}",
    preloaded_snapshot_smart_summary_json: str = "{}",
    preloaded_storage_view_smart_summary_json: str = "{}",
    preloaded_history_summary_json: str = "{\"counts\": {}, \"collector\": {}}",
    initial_selected_slot_json: str = "null",
    initial_selected_storage_view_id_json: str = "null",
    initial_history_timeframe_hours_json: str = "24",
    initial_history_panel_open_json: str = "false",
    initial_history_io_chart_mode_json: str = '"total"',
    system_notice: str | None = None,
) -> dict[str, object]:
    sas_fabric_view_url = (
        "#sas-fabric-panel"
        if snapshot_mode
        else request.url_for("sas_fabric_view").path
    )
    write_policy = resolve_read_ui_write_policy(request)
    if storage_view_runtime.warnings:
        snapshot = snapshot.model_copy(
            update={"warnings": list(dict.fromkeys([*snapshot.warnings, *storage_view_runtime.warnings]))}
        )
    return {
        "request": request,
        "snapshot": snapshot,
        "storage_view_runtime": storage_view_runtime,
        "settings": settings,
        "initial_snapshot_json": json.dumps(snapshot.model_dump(mode="json")),
        "initial_storage_view_runtime_json": json.dumps(storage_view_runtime.model_dump(mode="json")),
        "history_configured": history_configured,
        "read_ui_mutation_auth_mode": read_ui_mutation_auth_mode,
        "app_version": app_version,
        "release_status": release_status or {},
        "upgrade_notice": upgrade_notice_payload if not snapshot_mode else None,
        "snapshot_mode": snapshot_mode,
        "sas_fabric_view_url": sas_fabric_view_url,
        "snapshot_export_meta": snapshot_export_meta or {},
        "snapshot_export_meta_json": snapshot_export_meta_json,
        "preloaded_history_json": preloaded_history_json,
        "preloaded_smart_summary_json": preloaded_smart_summary_json,
        "preloaded_snapshots_json": preloaded_snapshots_json,
        "preloaded_snapshot_smart_summary_json": preloaded_snapshot_smart_summary_json,
        "preloaded_storage_view_smart_summary_json": preloaded_storage_view_smart_summary_json,
        "preloaded_history_summary_json": preloaded_history_summary_json,
        "initial_selected_slot_json": initial_selected_slot_json,
        "initial_selected_storage_view_id_json": initial_selected_storage_view_id_json,
        "initial_history_timeframe_hours_json": initial_history_timeframe_hours_json,
        "initial_history_panel_open_json": initial_history_panel_open_json,
        "initial_history_io_chart_mode_json": initial_history_io_chart_mode_json,
        "admin_launch_url": admin_launch_url,
        "system_notice": system_notice,
        "admin_launch_stopped": admin_launch_stopped,
        "admin_kubernetes": admin_launch_stopped and kubernetes_runtime(),
        "admin_profile_omitted": admin_launch_stopped and profile_selected("admin", settings.admin.service_url or "") is False,
        "write_policy": write_policy,
        "write_policy_json": json.dumps(write_policy),
    }


def check_slot_bounds(
    slot: int, layout_slots: Collection[int], service: Any, selected_enclosure_id: str | None,
) -> None:
    if slot >= 0 and slot in layout_slots:
        return
    # A bay the layout doesn't have is named by the number it would print (#2061).
    number = slot if slot < 0 else int(service.printed_bay(slot, selected_enclosure_id, guess=True))
    raise HTTPException(status_code=404, detail=f"Slot {number} is not part of this enclosure.")


def snapshot_layout_slots(snapshot: Any) -> frozenset[int]:
    """Return the set of slot numbers the snapshot actually renders.

    ``layout_slot_count`` only says how many bays a view shows; a drawer
    sub-view such as the MD1280 bottom drawer shows 42 bays numbered 42-83,
    and operator profiles may use absolute or noncontiguous bay ids (#275).
    The rendered ``SlotView`` numbers are authoritative; the layout rows stand
    in before any bay has been rendered, and a bare count is only trusted when
    the snapshot carries neither (a zero-based ``range``).
    """
    rendered = {int(view.slot) for view in (getattr(snapshot, "slots", None) or [])}
    if rendered:
        return frozenset(rendered)
    layout_rows = getattr(snapshot, "layout_rows", None) or []
    positioned = {int(slot) for row in layout_rows for slot in (row or []) if slot is not None}
    if positioned:
        return frozenset(positioned)
    layout_slot_count = int(getattr(snapshot, "layout_slot_count", 0) or 0)
    return frozenset(range(max(layout_slot_count, 0)))


async def resolve_layout_slots(
    service: Any | None = None,
    selected_enclosure_id: str | None = None,
) -> frozenset[int]:
    """Return the slot numbers the selected enclosure view actually renders.

    A global ``LAYOUT_SLOT_COUNT`` cannot represent mixed shelves or systems
    with large disk inventories (#168, #213), and a bay *count* cannot
    represent a view whose bays do not start at zero (#275). Missing, empty,
    or mismatched snapshot evidence therefore fails closed instead of
    permitting a mutation against an unrelated bound.
    """
    if service is None:
        raise HTTPException(status_code=503, detail=ENCLOSURE_LAYOUT_UNAVAILABLE_DETAIL)
    try:
        snapshot = await service.get_snapshot(
            selected_enclosure_id=selected_enclosure_id,
            allow_stale_cache=True,
        )
    except (UnknownEnclosureError, SnapshotStateBusyError) as exc:
        raise http_exception_for(exc) from exc
    except Exception as exc:  # noqa: BLE001 - expose a stable route error, not source details
        # DEBUG for a remote failure as before; an internal error is ERROR with frames.
        log_failure(logger, "Slot bounds layout read", exc, level=logging.DEBUG)
        raise HTTPException(
            status_code=503,
            detail=ENCLOSURE_LAYOUT_UNAVAILABLE_DETAIL,
        ) from exc
    if selected_enclosure_id and snapshot.selected_enclosure_id != selected_enclosure_id:
        if snapshot.selected_enclosure_id is None and not snapshot.enclosures:
            # Discovery found no enclosures (source unreachable), so the ID is
            # unknown rather than wrong: report the layout as unavailable.
            raise HTTPException(status_code=503, detail=ENCLOSURE_LAYOUT_UNAVAILABLE_DETAIL)
        raise HTTPException(status_code=404, detail=UNKNOWN_ENCLOSURE_DETAIL)
    layout_slots = snapshot_layout_slots(snapshot)
    if not layout_slots:
        raise HTTPException(status_code=503, detail=ENCLOSURE_LAYOUT_UNAVAILABLE_DETAIL)
    return layout_slots


async def readback_after_write(
    service: Any,
    *,
    enclosure_id: str | None,
    force_refresh: bool | None,
    reuse_sources: bool = False,
    fallback: Any | None,
    change: str,
) -> tuple[Any, str | None]:
    """Return the snapshot to answer a stored change with, and a warning if it is not current.

    The change is already stored when this runs. If the readback waits on a
    background refresh past its bound (#1125), answer with the view from
    before the change and say so, rather than report the stored change as
    failed. Without such a view, answer a retryable 503 that says it was stored.
    The same goes for a refresh that did not find the enclosure. If that was a
    reused one, the appliance is read again first.
    """
    options: dict[str, Any] = {} if force_refresh is None else {"force_refresh": force_refresh}
    if reuse_sources:
        options["force_source_refresh"] = False
    try:
        try:
            snapshot = await service.get_snapshot(**options, selected_enclosure_id=enclosure_id)
            enclosure_missing = snapshot is fallback or bool(enclosure_id and snapshot.selected_enclosure_id != enclosure_id)
        except (UnknownEnclosureError, InventoryDiscoveryUnavailable):
            if not reuse_sources:
                raise
            enclosure_missing = True
        if reuse_sources and enclosure_missing:
            # Without an ID: a refresh that missed the enclosure may have dropped it, which would refuse the read.
            await service.get_snapshot(force_refresh=True)
            snapshot = await service.get_snapshot(**options, selected_enclosure_id=enclosure_id)
        # A failed read can also answer with a generic layout instead of an error.
        if fallback is not None and enclosure_id and snapshot.selected_enclosure_id != enclosure_id:
            raise UnknownEnclosureError()
    except (
        SnapshotRefreshWaitTimeout, SnapshotRefreshResultUnavailable, UnknownEnclosureError, InventoryDiscoveryUnavailable,
    ) as exc:
        if isinstance(exc, SnapshotRefreshResultUnavailable):
            problem = exc.summary
        elif isinstance(exc, SnapshotRefreshWaitTimeout):
            problem = "The inventory refresh has not finished."
        else:
            problem = "The inventory refresh did not find this enclosure."
        if fallback is None:
            raise HTTPException(
                status_code=503,
                detail=f"{change} {problem} Reload the page in a moment to see it.",
                headers={"Retry-After": "2"},
            ) from exc
        warning = (
            f"{change} {problem} The bays shown are from before "
            "this change. Reload the page in a moment to see it."
        )
        return fallback.model_copy(update={"warnings": [warning, *fallback.warnings]}), warning
    return snapshot, None


async def ensure_slot_bounds(
    slot: int,
    service: Any | None = None,
    selected_enclosure_id: str | None = None,
) -> None:
    if slot < 0:
        raise HTTPException(status_code=404, detail=f"Slot {slot} is not part of this enclosure.")
    layout_slots = await resolve_layout_slots(service, selected_enclosure_id)
    check_slot_bounds(slot, layout_slots, service, selected_enclosure_id)


async def resolve_read_layout_slots(
    service: Any | None = None,
    selected_enclosure_id: str | None = None,
) -> tuple[frozenset[int] | None, str]:
    try:
        return await resolve_layout_slots(service, selected_enclosure_id), "verified"
    except HTTPException as exc:
        # A joined read with no result is retryable, not an unknown layout.
        if exc.status_code != 503 or isinstance(
            exc.__cause__, (SnapshotRefreshJoinTimeout, SnapshotRefreshResultUnavailable),
        ):
            raise
        return None, "unavailable"


async def ensure_read_slot_bounds(
    slot: int,
    service: Any | None = None,
    selected_enclosure_id: str | None = None,
) -> str:
    if slot < 0:
        raise HTTPException(status_code=404, detail=f"Slot {slot} is not part of this enclosure.")
    layout_slots, layout_bounds = await resolve_read_layout_slots(service, selected_enclosure_id)
    if layout_slots is not None:
        check_slot_bounds(slot, layout_slots, service, selected_enclosure_id)
    return layout_bounds


@dataclass(frozen=True, slots=True)
class AdminLaunchState:
    """What the System Setup button shows.

    ``url`` is set when admin answered its health probe; ``stopped`` is set when
    admin is configured but did not answer.
    """

    url: str | None
    stopped: bool


@dataclass(slots=True)
class AdminProbeCacheEntry:
    reachable: bool
    expires_at_monotonic: float


ADMIN_PROBE_SUCCESS_TTL_SECONDS = 30.0
ADMIN_PROBE_FAILURE_TTL_SECONDS = 10.0
ADMIN_PROBE_CACHE: dict[str, AdminProbeCacheEntry] = {}


def _probe_admin_service(service_url: str, timeout_seconds: float) -> bool:
    health_url = f"{service_url.rstrip('/')}/healthz"
    health_request = urllib.request.Request(
        health_url,
        headers=request_id_headers({"Accept": "application/json"}),
    )
    try:
        with urllib.request.urlopen(health_request, timeout=timeout_seconds) as response:
            return getattr(response, "status", 200) < 400
    except (OSError, http.client.HTTPException, ValueError):
        # OSError covers URLError, timeouts, refusals and resets.
        return False


_ADMIN_PROBE_REFRESHING: set[str] = set()
_ADMIN_PROBE_LOCK = threading.Lock()


def _refresh_admin_probe(service_url: str, timeout_seconds: float) -> bool:
    try:
        reachable = _probe_admin_service(service_url, timeout_seconds)
        ttl_seconds = ADMIN_PROBE_SUCCESS_TTL_SECONDS if reachable else ADMIN_PROBE_FAILURE_TTL_SECONDS
        ADMIN_PROBE_CACHE[service_url] = AdminProbeCacheEntry(
            reachable=reachable,
            expires_at_monotonic=time.monotonic() + ttl_seconds,
        )
        return reachable
    finally:
        with _ADMIN_PROBE_LOCK:
            _ADMIN_PROBE_REFRESHING.discard(service_url)


def _start_admin_probe_refresh(service_url: str, timeout_seconds: float) -> None:
    threading.Thread(
        target=_refresh_admin_probe,
        args=(service_url, timeout_seconds),
        name="admin-probe-refresh",
        daemon=True,
    ).start()


def admin_service_reachable(service_url: str, timeout_seconds: float) -> bool:
    """Answer from the last admin health probe; never wait for a new one if there is an answer.

    Admin is optional, and a probe of an admin that isn't there costs a
    refused connection, a timeout or a DNS miss. A fresh answer
    is used as is. An expired answer is still returned at once, and one
    background probe per URL replaces it, so the next page load sees the new
    state. Only the very first lookup for a URL, before startup has warmed it,
    waits for the probe.
    """

    cached = ADMIN_PROBE_CACHE.get(service_url)
    if cached is not None and cached.expires_at_monotonic > time.monotonic():
        return cached.reachable
    with _ADMIN_PROBE_LOCK:
        # Re-read under the lock: a refresh may have landed (and cleared its
        # marker) between the unlocked read above and taking the lock.
        cached = ADMIN_PROBE_CACHE.get(service_url)
        if cached is not None and cached.expires_at_monotonic > time.monotonic():
            return cached.reachable
        already_refreshing = service_url in _ADMIN_PROBE_REFRESHING
        _ADMIN_PROBE_REFRESHING.add(service_url)
    if cached is None and not already_refreshing:
        return _refresh_admin_probe(service_url, timeout_seconds)
    if not already_refreshing:
        _start_admin_probe_refresh(service_url, timeout_seconds)
    # A cold lookup racing another cold lookup has nothing to serve yet; the
    # admin button's stopped state is the safe answer until the probe lands.
    return cached.reachable if cached is not None else False


# Compose starts admin beside the main UI, so it often isn't up yet at the first try.
ADMIN_PROBE_WARM_RETRY_SECONDS = (5, 10, 20, 40)


def warm_admin_probe(settings: Settings, stopping: threading.Event) -> None:
    """Probe admin at startup so the first page load has an answer ready; end when the app stops."""

    service_url = str(settings.admin.service_url or "").strip()
    if not service_url:
        return
    reachable = admin_service_reachable(service_url, settings.admin.timeout_seconds)
    for delay_seconds in ADMIN_PROBE_WARM_RETRY_SECONDS:
        if reachable or stopping.wait(delay_seconds):
            return
        reachable = _refresh_admin_probe(service_url, settings.admin.timeout_seconds)


def resolve_admin_launch_url(request: Request, settings: Settings) -> AdminLaunchState | None:
    service_url = str(settings.admin.service_url or "").strip()
    if not service_url:
        return None
    if not admin_service_reachable(service_url, settings.admin.timeout_seconds):
        return AdminLaunchState(url=None, stopped=True)

    public_url = str(settings.admin.public_url or "").strip()
    hostname = request.url.hostname
    if not public_url and hostname and hostname == (configured_origin_identity(settings.app.public_origin) or ("", ""))[1]:
        # Opened at the main UI's public address: Admin's is the one that goes with it (#2021).
        origin = getattr(getattr(request.app.state, "operator_auth_settings", None), "public_origin", None)
        public_url = origin if configured_origin_identity(origin) else ""
    if public_url:
        return AdminLaunchState(url=public_url.rstrip("/"), stopped=False)
    # URL.hostname strips the brackets required around an IPv6 authority.
    authority_host = f"[{hostname}]" if hostname and ":" in hostname else hostname
    return AdminLaunchState(
        url=f"{request.url.scheme}://{authority_host}:{settings.admin.port}",
        stopped=False,
    )


def ui_writable_directories(settings: Settings) -> list[str]:
    """Directories the main UI writes: data files, logs and the known-hosts file.

    The config directory is left out on purpose: the UI only reads it, and the
    default Compose file mounts it read-only.
    """

    paths = settings.paths
    derived_known_hosts, _ = split_known_hosts_paths(settings)
    candidates = [
        paths.mapping_file,
        paths.sas_fabric_alias_file,
        paths.slot_detail_cache_file,
        paths.log_file,
        *derived_known_hosts,
    ]
    return [str(Path(candidate).parent) for candidate in candidates if candidate]


def split_known_hosts_paths(settings: Settings) -> tuple[list[str], list[KnownHostsFile]]:
    """Return paths needing a writable data folder and all files to probe.

    A writable data folder does not imply an existing pin file is writable.
    Only derived paths contribute a folder: a missing operator mount must
    still be reported rather than created.
    """
    placeholders = known_hosts_placeholder_paths(settings.config_file)
    files: list[KnownHostsFile] = []
    for system in settings.systems:
        ssh = system.ssh
        if ssh.known_hosts_path:
            auto_pin = ssh.enabled and not ssh.strict_host_key_checking
            files.append(KnownHostsFile(ssh.known_hosts_path, auto_pin=auto_pin))
    # The top-level setting is a fallback, not a separate SSH client. Check
    # readability if its path isn't already covered by a system.
    if settings.ssh.known_hosts_path:
        files.append(KnownHostsFile(settings.ssh.known_hosts_path, auto_pin=False))

    merged = [
        replace(file, derived=is_placeholder_known_hosts_path(file.path, placeholders))
        for file in merge_known_hosts_files(files)
    ]
    return [file.path for file in merged if file.derived], merged


def startup_storage_problems(settings: Settings) -> list[str]:
    _, known_hosts_files = split_known_hosts_paths(settings)
    return [
        *probe_writable_directories(ui_writable_directories(settings)),
        *probe_known_hosts_files(known_hosts_files),
    ]


def startup_known_hosts_warnings(settings: Settings) -> list[str]:
    _, known_hosts_files = split_known_hosts_paths(settings)
    return probe_read_only_known_hosts_files(known_hosts_files)


def known_hosts_warnings_for(request: Request) -> list[str]:
    """Read-only pinned known-hosts lines; health reports them as degraded."""

    app_state = getattr(getattr(request, "app", None), "state", None)
    return [str(line) for line in (getattr(app_state, "known_hosts_warnings", None) or ())]


def ssh_key_warnings_for(request: Request) -> list[str]:
    app_state = getattr(getattr(request, "app", None), "state", None)
    return list(getattr(app_state, "ssh_key_warnings", ()) or ())


def startup_problems_for(request: Request) -> list[str]:
    app_state = getattr(getattr(request, "app", None), "state", None)
    return [str(problem) for problem in (getattr(app_state, "startup_problems", None) or ())]


STORAGE_REPROBE_SECONDS = 30.0
# Single-flight: concurrent requests after expiry share one probe run.
_STORAGE_PROBE_LOCK = threading.Lock()


def refresh_storage_problems(request: Request) -> list[str]:
    """Re-run the writability probe at most every 30 seconds and return its lines.

    A chown on the Docker host then clears the red health state without a
    container restart, and a bind mount that turns read-only while the app runs
    is noticed. Only the startup lines are returned when the app state carries
    no probe directories (tests, or an app built without ``create_app``).
    """

    app_state = getattr(getattr(request, "app", None), "state", None)
    directories = tuple(getattr(app_state, "writable_directories", None) or ())
    previous = tuple(str(problem) for problem in (getattr(app_state, "startup_problems", None) or ()))
    if app_state is None or not directories:
        return list(previous)
    with _STORAGE_PROBE_LOCK:
        # Re-read under the lock so a request that waited reuses the fresh result.
        previous = tuple(str(problem) for problem in (getattr(app_state, "startup_problems", None) or ()))
        now = time.monotonic()
        checked_at = getattr(app_state, "storage_checked_at_monotonic", None)
        if isinstance(checked_at, (int, float)) and now - checked_at < STORAGE_REPROBE_SECONDS:
            return list(previous)
        known_hosts_files = tuple(getattr(app_state, "known_hosts_files", None) or ())
        directory_problems = probe_writable_directories(directories)
        known_hosts_problems, known_hosts_read_only = check_known_hosts_files(known_hosts_files)
        current = tuple([*directory_problems, *known_hosts_problems])
        for problem in current:
            if problem not in previous:
                logger.error("%s", problem)
        previous_warnings = tuple(getattr(app_state, "known_hosts_warnings", None) or ())
        for warning in known_hosts_read_only:
            if warning not in previous_warnings:
                logger.warning("%s", warning)
        app_state.known_hosts_warnings = tuple(known_hosts_read_only)
        if previous and not current and not known_hosts_read_only:
            logger.info("Data, log and known-hosts folders are writable again.")
        elif previous_warnings and not known_hosts_read_only:
            logger.info("Pinned known-hosts files are writable again.")
        key_warnings = private_key_warnings(getattr(app_state, "ssh_key_paths", ()), getattr(app_state, "platform_keys", ()))
        for warning in key_warnings:
            if warning not in getattr(app_state, "ssh_key_warnings", ()):
                logger.warning("%s", warning)
        app_state.ssh_key_warnings = tuple(key_warnings)
        app_state.startup_problems = current
        app_state.storage_checked_at_monotonic = now
        return list(current)


def storage_probe_is_fresh(request: Request) -> bool:
    """True when ``runtime_warnings_for`` will not touch disk on this call."""
    app_state = getattr(getattr(request, "app", None), "state", None)
    if app_state is None:
        return True
    directories = getattr(app_state, "writable_directories", None)
    if not directories:
        return True
    checked_at = getattr(app_state, "storage_checked_at_monotonic", None)
    return isinstance(checked_at, (int, float)) and (time.monotonic() - checked_at) < STORAGE_REPROBE_SECONDS


def runtime_warnings_for(request: Request) -> list[str]:
    """Startup, known-hosts and reload lines shown above the inventory warnings.

    The page and every ``/api/inventory`` refresh prepend the same list, so a
    refresh does not drop them. The storage probe behind the first two is
    re-run at most every ``STORAGE_REPROBE_SECONDS``.
    """

    refresh_storage_problems(request)
    return [
        *startup_problems_for(request),
        *known_hosts_warnings_for(request),
        *ssh_key_warnings_for(request),
        *config_reload_problems(request),
    ]


@dataclass(slots=True)
class HistoryProbeCacheEntry:
    problem: str | None
    expires_at_monotonic: float


HISTORY_PROBE_SUCCESS_TTL_SECONDS = 30.0
HISTORY_PROBE_FAILURE_TTL_SECONDS = 10.0
HISTORY_PROBE_MAX_TIMEOUT_SECONDS = 2.0
HISTORY_PROBE_CACHE: dict[str, HistoryProbeCacheEntry] = {}
HISTORY_UNAVAILABLE_PROBLEM = "History service unavailable"
HISTORY_COMPOSE_SERVICE_HOST = "enclosure-history"


def _probe_history_service(service_url: str, timeout_seconds: float) -> str | None:
    """Return one plain problem line for the history sidecar, or None.

    A missing Compose service name is informational when its profile is off,
    and a problem when selected. Preserve the legacy default for deployments
    that supply no profile information. A reachable service always wins.
    Everything that fails is outside this container, so it can only ever
    degrade health, never take it down.
    """

    health_url = f"{service_url.rstrip('/')}/healthz"
    health_request = urllib.request.Request(
        health_url,
        headers=request_id_headers({"Accept": "application/json"}),
    )
    try:
        with urllib.request.urlopen(health_request, timeout=timeout_seconds) as response:
            payload = json.loads(response.read(64 * 1024) or b"{}")
    except urllib.error.HTTPError as exc:
        if exc.code == 503:
            return f"{HISTORY_UNAVAILABLE_PROBLEM}: it reports a local storage fault; see the history service log."
        return f"{HISTORY_UNAVAILABLE_PROBLEM}: it answered HTTP {exc.code}."
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, socket.gaierror):
            host = (urllib.parse.urlsplit(service_url).hostname or "").lower()
            if history_profile_off(service_url, exc.reason):
                return HISTORY_OFF_DETAIL
            if host == HISTORY_COMPOSE_SERVICE_HOST and profile_selected("history", service_url) is None:
                return None
            return f"{HISTORY_UNAVAILABLE_PROBLEM}: its host name does not resolve."
        if isinstance(exc.reason, ConnectionRefusedError):
            return f"{HISTORY_UNAVAILABLE_PROBLEM}: connection refused."
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            return f"{HISTORY_UNAVAILABLE_PROBLEM}: no answer within {timeout_seconds:g} seconds."
        return f"{HISTORY_UNAVAILABLE_PROBLEM}: it could not be reached."
    except (TimeoutError, socket.timeout):
        return f"{HISTORY_UNAVAILABLE_PROBLEM}: no answer within {timeout_seconds:g} seconds."
    except (OSError, ValueError):
        return f"{HISTORY_UNAVAILABLE_PROBLEM}: it returned an unreadable answer."
    if not isinstance(payload, dict):
        return f"{HISTORY_UNAVAILABLE_PROBLEM}: it returned an unreadable answer."
    if payload.get("status") == "degraded":
        detail = str(payload.get("detail") or "").strip() or "see the history service log."
        return f"History service degraded: {detail}"
    return None


def history_service_problem(settings: Settings) -> str | None:
    """Probe the configured history sidecar, remembering the answer briefly."""

    service_url = str(settings.history.service_url or "").strip()
    if not service_url:
        return None
    now = time.monotonic()
    cached = HISTORY_PROBE_CACHE.get(service_url)
    if cached is not None and cached.expires_at_monotonic > now:
        return cached.problem
    timeout_seconds = min(float(settings.history.timeout_seconds), HISTORY_PROBE_MAX_TIMEOUT_SECONDS)
    problem = _probe_history_service(service_url, timeout_seconds)
    ttl_seconds = HISTORY_PROBE_FAILURE_TTL_SECONDS if problem else HISTORY_PROBE_SUCCESS_TTL_SECONDS
    HISTORY_PROBE_CACHE[service_url] = HistoryProbeCacheEntry(
        problem=problem,
        expires_at_monotonic=now + ttl_seconds,
    )
    return problem


HEALTH_SUMMARY_ALL_OK = "All sources OK"
HEALTH_SUMMARY_WAITING = "Waiting for the first inventory"
HEALTH_SOURCE_LABELS = {"api": "TrueNAS API", "ssh": "SSH", "bmc": "BMC/IPMI"}
HEALTH_API_LABELS = {"quantastor": "QuantaStor API", "esxi": "ESXi API"}


def health_api_label(platform: str | None) -> str:
    """The platform's API by name; TrueNAS when unknown, as before (#1066)."""

    return HEALTH_API_LABELS.get(str(platform or "").lower(), HEALTH_SOURCE_LABELS["api"])


def build_health_payload(
    snapshot: InventorySnapshot | None,
    *,
    startup_problems: Collection[str] = (),
    remote_problems: Collection[str] = (),
) -> dict[str, object]:
    """Describe main-UI health in three levels (#429).

    - ``ok``: nothing to act on. Waiting for the first inventory is not a problem.
    - ``degraded``: something the app can work around is unhealthy: the TrueNAS
      API, SSH, the BMC, the history sidecar, or an unwritable known-hosts
      file needed for automatic pinning. Strict checking only needs read access.
      The app keeps serving what it has, so the route still answers HTTP 200.
    - ``down``: a local fault the container cannot operate through, such as
      unwritable data or logs or an unusable known-hosts path
      (``startup_problems``). The route answers HTTP 503.

    ``summary`` is one sentence; ``problems`` lists every reason, local first.
    """

    unwritable = [str(problem) for problem in startup_problems]
    remote: list[str] = []
    capability_note = None
    if snapshot is None:
        dependency_status = "unknown"
        last_updated = None
        sources: dict[str, object] = {}
        warnings: list[str] = []
        cache_state = "empty"
    else:
        api_status = snapshot.sources.get("api")
        dependency_status = "ok" if api_status and api_status.ok else "degraded"
        last_updated = snapshot.last_updated.isoformat() if snapshot.last_updated else None
        sources = {name: status.model_dump(mode="json") for name, status in snapshot.sources.items()}
        warnings = list(snapshot.warnings)
        cache_state = "cached" if last_updated else "empty"
        if dependency_status == "degraded":
            # ok=False covers both a failed API and one that answers with degraded
            # enclosure data, so name the state neutrally and keep the recorded cause.
            api_message = (api_status.message if api_status else None) or "no details recorded"
            remote.append(f"{health_api_label(snapshot.selected_system_platform)} degraded: {api_message}")
        for name in ("ssh", "bmc"):
            status = snapshot.sources.get(name)
            if status is not None and status.enabled and not status.ok:
                if (name == "ssh" and snapshot.selected_system_platform == "esxi"
                        and status.required_ok is False and status.unavailable_reason == "storcli_missing"):
                    capability_note = "ESXi bay map unavailable because StorCLI is not installed."
                    continue
                message = status.message or "no details recorded"
                remote.append(f"{HEALTH_SOURCE_LABELS[name]} degraded: {message}")
        # An incomplete refresh that no source above explains still degrades
        # health, unless the host only lacks a tool such as StorCLI (#1941).
        lacks_tool = any(getattr(status, "unavailable_reason", None) for status in snapshot.sources.values())
        if snapshot.stale_notice and not remote and not lacks_tool:
            remote.append(snapshot.stale_notice)
    remote.extend(str(problem) for problem in remote_problems if problem)

    problems = [*unwritable, *remote]
    if unwritable:
        status_text = "down"
        summary = "Data folder not writable: " + "; ".join(unwritable)
    elif remote:
        status_text = "degraded"
        summary = remote[0] if len(remote) == 1 else f"{remote[0]} (and {len(remote) - 1} more)"
    else:
        status_text = "ok"
        summary = HEALTH_SUMMARY_WAITING if snapshot is None else capability_note or HEALTH_SUMMARY_ALL_OK
    return {
        "status": status_text,
        "summary": summary,
        "problems": problems,
        "dependency_status": dependency_status,
        "last_updated": last_updated,
        "sources": sources,
        "warnings": warnings,
        "cache_state": cache_state,
    }


def build_system_health_entry(
    system_id: str,
    label: str | None,
    snapshot: InventorySnapshot | None,
    *,
    default: bool,
) -> dict[str, object]:
    """One informational per-system row for ``/healthz`` (#783).

    Only the default system decides the top-level status and HTTP code. These
    rows let operators see every other configured system from cached inventory
    alone; they never trigger collection and carry no per-source dumps.
    """

    if snapshot is None:
        status_text, summary, last_updated = "unknown", HEALTH_SUMMARY_WAITING, None
    else:
        inventory = build_health_payload(snapshot)
        status_text = str(inventory["status"])
        summary = inventory["summary"]
        last_updated = inventory["last_updated"]
    return {
        "id": system_id,
        "label": label or system_id,
        "default": default,
        "status": status_text,
        "summary": summary,
        "last_updated": last_updated,
    }


def health_status_code(payload: dict[str, object]) -> int:
    """HTTP status for a health payload: 503 only when the container itself is down."""

    return 503 if payload.get("status") == "down" else 200
