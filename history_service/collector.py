from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from history_service import store_retention_pass
from history_service.collection_schedule import interval_due, seconds_until_next_pass
from history_service.config import HistorySettings
from history_service.event_index import EventIndexMixin
from history_service.operation_bounds import MAX_RESPONSE_BYTES
from history_service.metric_observations import DISK_IDENTITY_FIELDS, build_metric_samples
from history_service.scope_enumeration import (
    SCOPE_SKIP_REASONS,
    EnumerationRead as _EnumerationRead,
    ScopeSnapshot,
    SystemEnumerationResult as _SystemEnumerationResult,
    build_storage_view_scopes,
    can_reuse_root_snapshot,
    fresh_read_key,
    scope_activity_label,
    scope_skip_reason,
    skip_entry,
    skipped_scope_entry,
)
from history_service.failed_disks import (
    FailedDiskMemory,
    old_failures_notice,
    smart_evidence_disk_key,
    smart_summary_has_failure_health_evidence,
    smart_summary_indicates_failure,
)
from history_service.diagnostics import (
    COLLECTION_FAILURE_CONTEXT_ATTRIBUTE,
    COLLECTION_FAILURE_EVENT,  # noqa: F401
    COLLECTION_FAILURE_STAGES,  # noqa: F401
    HISTORY_METRICS_SERVICE_NAME,
    RETENTION_FAILURE_SENTENCES,
    RETENTION_RAN_WITHOUT_BACKUP,
    RETENTION_SKIP_ANCHOR_UNAVAILABLE,
    RETENTION_SKIP_WAITING_FOR_BACKUP,
    HistorySourceError,
    classify_backup_failure,
    classify_collection_failure,
    classify_retention_failure,
    collection_failure_log_fields,
)
from app.models.domain import slot_occupancy
from app.request_context import request_id_headers
from app.services.file_lock import HeldFileLock
from app.metrics import (
    observe_history_collection_run,
    observe_history_retention_run,
    set_history_collection_schedule_overrun,
    set_history_collection_status,
    set_history_collector_running,
)
from history_service.domain import (
    MetricSample,
    SlotStateRecord,
    build_slot_events,
    history_utc_instant,
    isoformat_utc,
    normalize_text,
    utcnow,
)
from history_service.backup_scheduler.service import read_archive_status
from history_service.migration_lock import HistoryWriteLockBusy
from history_service.scheduled_backup import read_scheduled_backup_status
from history_service.storcli_unread import storcli_unread_text
from history_service.store import (
    HistoryIndexBuildCancelled,
    HistoryIndexBuildSpaceError,
    HistoryStore,
    SlotStateUpdate,
    is_database_corruption_error,
)

logger = logging.getLogger(__name__)
STORAGE_VIEW_SCOPE_PREFIX = "storage-view:"

FAST_METRIC_FIELDS = ("temperature_c",)
CACHED_SMART_REQUEST_TIMEOUT_SECONDS = 5
INVENTORY_BUSY_MAX_WAIT_SECONDS = 5
DEFAULT_MAX_CONCURRENT_SYSTEMS = 4
SLOW_METRIC_FIELDS = (
    "bytes_read",
    "bytes_written",
    "annualized_bytes_read",
    "annualized_bytes_written",
    "power_on_hours",
)
EXTENDED_STATE_FIELDS = (
    "persistent_id_label",
    "logical_unit_id",
    "sas_address",
    "topology_label",
    "multipath_device",
    "multipath_mode",
    "multipath_state",
    "multipath_lunid",
    "multipath_primary_path",
    "multipath_alternate_path",
    "multipath_active_paths",
    "multipath_passive_paths",
    "multipath_failed_paths",
    "multipath_other_paths",
    "multipath_active_controllers",
    "multipath_passive_controllers",
    "multipath_failed_controllers",
)
TOPOLOGY_FIELDS = ("pool_name", "vdev_name", "topology_label")
TOPOLOGY_CHANGE_CONFIRMATION_COUNT = 2
MASS_TOPOLOGY_DEGRADATION_MIN_SLOTS = 4
MASS_TOPOLOGY_DEGRADATION_RATIO = 0.25


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read_source_body(response, method: str, url: str) -> bytes:
    try:
        length = int(response.headers.get("Content-Length", ""))
    except ValueError:
        length = -1
    if length > MAX_RESPONSE_BYTES:
        raise HistorySourceError.bad_payload(f"{method} {url} exceeded {MAX_RESPONSE_BYTES} bytes.")
    data = response.read(MAX_RESPONSE_BYTES + 1)
    if len(data) > MAX_RESPONSE_BYTES:
        raise HistorySourceError.bad_payload(f"{method} {url} exceeded {MAX_RESPONSE_BYTES} bytes.")
    if len(data) < length:
        raise HistorySourceError.bad_payload(f"{method} {url} returned a truncated response.")
    return data


class HistoryCollectionAlreadyRunning(RuntimeError):
    pass


HISTORY_COLLECTOR_STANDBY_NOTICE = (
    "This copy of History is not collecting because another one is."
)
HISTORY_NOT_COLLECTED_REASON = (
    "Another copy of History should be collecting, but has not finished a collection for too long."
)
# What a waiting copy repeats from the copy that collects, so that its status,
# its metrics and the alerts on them follow the readings in the database.
SHARED_PASS_FIELDS = (
    "shared_degraded_reason",
    "last_success_at",
    "last_inventory_at",
    "last_fast_metrics_at",
    "last_slow_metrics_at",
    "last_smart_failure_evidence_disks",
    "last_smart_failure_evidence_at",
    "last_smart_failure_unread_disks",
    "last_smart_failure_unread_at",
    "last_max_temperature_celsius",
    "last_temperature_evidence_at",
    "last_smart_evidence_at",
    "last_scope_count",
    "last_backup_at",
)


class HistoryCollectionStopping(RuntimeError):
    pass


class HistoryCollectionPaused(RuntimeError):
    """Collection refuses to write because the database was found damaged (#417)."""


COLLECTION_PAUSED_REASON = "History found its database damaged and paused collection. Restore a backup with History in Admin."
# A metric pass that read no SMART data is not a successful collection (#1205).
SMART_METRICS_UNAVAILABLE_REASON = "No history SMART metrics could be collected; every SMART request failed."
SMART_METRICS_PARTIAL_REASON = "Some history SMART metric requests failed; metric collection was partial."
# Deferred chronological index builds (#910). Scheduled collection never
# writes a pass to a database that has just refused an index build. The first
# INDEX_BUILD_QUICK_RETRIES retries are INDEX_BUILD_RETRY_SECONDS apart, for a
# transient lock or I/O error; after that the build is retried every
# INDEX_BUILD_SLOW_RETRY_SECONDS and collection stays paused, reported as
# degraded, until one succeeds.
INDEX_BUILD_RETRY_SECONDS = 60.0
INDEX_BUILD_QUICK_RETRIES = 3
INDEX_BUILD_SLOW_RETRY_SECONDS = 300.0
INDEX_BUILD_DEGRADED_REASON = "History indexes could not be built yet; retrying before collecting."
# Running out of disk space is not damage (#1093), whether the store's
# pre-flight refused the build or SQLite hit SQLITE_FULL mid-build and rolled
# it back: collection continues, so a volume that stays short never stops
# history, and the build is retried every INDEX_BUILD_SPACE_RETRY_SECONDS
# until it fits.
INDEX_BUILD_SPACE_RETRY_SECONDS = INDEX_BUILD_SLOW_RETRY_SECONDS
INDEX_BUILD_SPACE_DEGRADED_REASON = (
    "History indexes are waiting for free disk space; collection continues "
    "and the build is retried."
)
INDEX_BUILD_PAUSED_REASON = (
    "History indexes keep failing to build; scheduled collection is paused until they do."
)


def _is_missing_route(exc: HistorySourceError) -> bool:
    """True when the main UI answered that it has no such route (an older build)."""

    return exc.kind == "source_rejected" and exc.status_code in {404, 405}


class HistoryCollector(EventIndexMixin):
    def __init__(self, settings: HistorySettings, store: HistoryStore) -> None:
        self.settings = settings
        self.store = store
        self._paused_in_memory_at: datetime | None = None
        self._readiness_busy_since: float | None = None
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        # Native SQLite progress runs in the retained index worker thread.
        self._index_build_stopping = threading.Event()
        self.started_at = isoformat_utc()
        self.last_inventory_at: str | None = None
        self.last_fast_metrics_at: str | None = None
        self._core_temperatures_at: dict[tuple[str, str | None], datetime] = {}
        self.last_slow_metrics_at: str | None = None
        self.last_success_at: str | None = None
        self._startup_collection_attempted = False
        # perf_counter() where the last scheduled pass took its start time.
        self._background_pass_started = 0.0
        self.last_backup_at: str | None = None
        # Only shown: another copy's word is no proof of a backup this copy can use.
        self._shared_backup_at = ""
        self.last_retention_at: str | None = None
        self.last_retention_backup_at: str | None = None
        self.last_retention_attempt_at: str | None = None
        self.last_retention_duration_seconds: float | None = None
        self.last_retention_rows_removed: int = 0
        self.last_retention_metric_samples_removed: int = 0
        self.last_retention_events_removed: int = 0
        self.last_retention_hourly_rollups_removed: int = 0
        self.last_retention_daily_rollups_removed: int = 0
        self.last_retention_has_more: bool = False
        self.last_retention_error: str | None = None
        self.last_retention_error_kind: str | None = None
        self.retention_consecutive_failures: int = 0
        self.last_retention_skip_reason: str | None = None
        self.last_retention_skip_until: str | None = None
        self.last_retention_ran_without_backup: bool = False
        self.last_backup_error: str | None = None
        self.last_backup_error_kind: str | None = None
        self._retention_skip_warned_at: datetime | None = None
        self.last_error: str | None = None
        self.last_error_kind: str | None = None
        self.last_error_summary: str | None = None
        self._starting = False
        self.last_scope_count: int = 0
        self.current_collection_started_at: str | None = None
        self.current_collection_kind: str | None = None
        self.current_collection_activity: str | None = None
        self.current_collection_inventory_forced: bool | None = None
        self.current_collection_stage_timings: list[dict[str, Any]] = []
        self._failure_stage: str | None = None
        self._failure_scope_id: str | None = None
        self.last_collection_inventory_forced: bool | None = None
        self.last_collection_duration_seconds: float | None = None
        self.last_background_overrun_seconds: float = 0.0
        self.last_collection_stage_timings: list[dict[str, Any]] = []
        self.invalid_power_on_hours_count = 0
        self.background_consecutive_failures: int = 0
        self.background_backoff_delay_seconds: int = 0
        self.background_backoff_until: datetime | None = None
        # None: the lookup at the start failed, so nobody knows.
        self.last_smart_failure_evidence_disks: int | None = 0
        # Failed disks the last full SMART pass could not read again, and the
        # time of the oldest of those readings (#2063).
        self.last_smart_failure_unread_disks: int = 0
        self.last_smart_failure_unread_at: str | None = None
        self._failed_disks = FailedDiskMemory(store)
        self._configured_system_ids: set[str | None] | None = None
        self.last_max_temperature_celsius: float | None = None
        self.last_smart_failure_evidence_at: str | None = None
        self.last_temperature_evidence_at: str | None = None
        self.last_smart_evidence_at: str | None = None
        # When each disk's SMART result was read, and its temperature with that
        # time, keyed like smart_evidence_expected. A disk in an unread bay
        # keeps only its own entry; a disk in no current scope is dropped when
        # the aggregate is next replaced (#1218). Failed disks stay longer.
        self._smart_failure_by_disk: dict[str, str] = {}
        self._smart_temperature_by_disk: dict[str, tuple[float, str]] = {}
        self._scope_enumeration_complete = True
        self._trusted_fleet_scopes: set[tuple[str, str | None]] = set()
        self._scope_collection_degraded_reason: str | None = None
        # Bays whose SMART metric read failed, by scope and then bay, with the
        # metric kinds ("fast", "slow") each still owes. They are retried on
        # the next pass even when the shared cadence is not due, and keep the
        # collector degraded (#1205). Debt is per bay so that reading one bay
        # never pays a sibling that was not read (#1401).
        self._pending_smart_metric_bays: dict[tuple[str, str | None], dict[int, frozenset[str]]] = {}
        self._smart_metric_degraded_reason: str | None = None
        # Scopes the last scan read but did not record, with why (#927). None
        # until a scan has looked; a root-only scan updates only its own scope.
        self.last_skipped_scopes: list[dict[str, Any]] | None = None
        # Systems, enclosures and storage views this enumeration could not read.
        self._unreadable_scopes: list[dict[str, Any]] = []
        self.next_collection_at: datetime | None = None
        self._pending_topology_changes: dict[
            tuple[str, str, int],
            tuple[tuple[str | None, str | None, str | None], int],
        ] = {}
        self._run_lock = threading.Lock()
        collector_lock_path = (
            None
            if self.settings.sqlite_path == ":memory:"
            else Path(self.settings.sqlite_path).with_name(f".{Path(self.settings.sqlite_path).name}.collector.lock")
        )
        self._collector_lock = HeldFileLock(collector_lock_path)
        # Why the copy that collects reported a problem after its last pass.
        self.shared_degraded_reason: str | None = None
        # The collecting copy's note this copy last took over; see _follow_collecting_copy.
        self._collector_note = ""
        self._collection_yielded_logged = False
        # Fresh/forced reads that timed out here but that the main UI may still
        # be working on, keyed by request scope: (abandoned_at, hold_until) on
        # time.monotonic(). No second fresh read of a scope starts before then
        # (#1168).
        self._abandoned_fresh_reads: dict[tuple[Any, ...], tuple[float, float]] = {}
        self._abandoned_fresh_reads_lock = threading.Lock()
        # (st_dev, st_ino) of the hot database whose indexes are complete. An
        # online restore publishes a new file, so its indexes are checked again.
        self._chronological_indexes_identity: tuple[int, int] | None = None
        self._index_build_failures = 0
        # Set by a refusal for lack of disk space (#1093); collection goes on
        # and the run loop retries the build at _index_build_space_retry_at.
        self._index_build_waiting_for_space = False
        self._index_build_space_retry_at = 0.0
        self._opener = urllib.request.build_opener(_NoRedirectHandler())
        self._max_concurrent_systems: int = DEFAULT_MAX_CONCURRENT_SYSTEMS
        set_history_collector_running(HISTORY_METRICS_SERVICE_NAME, False)

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stopping.clear()
        self._index_build_stopping.clear()
        if not await asyncio.to_thread(self._failed_disks.try_load):
            self.last_smart_failure_evidence_disks = None
        self._publish_failed_disks()
        set_history_collection_status(HISTORY_METRICS_SERVICE_NAME, await asyncio.to_thread(self.status))
        self._task = asyncio.create_task(self._run_loop(), name="history-collector")
        set_history_collector_running(HISTORY_METRICS_SERVICE_NAME, True)

    async def stop(self) -> None:
        task = self._task
        self._stopping.set()
        self._index_build_stopping.set()
        if task:
            try:
                await task
            except asyncio.CancelledError:
                pass
        await asyncio.to_thread(self._wait_for_collection_quiescence)
        if task:
            if self._task is task:
                self._task = None
        set_history_collector_running(HISTORY_METRICS_SERVICE_NAME, False)

    async def run_once(
        self,
        *,
        force_fast: bool = False,
        force_slow: bool = False,
        include_due_intervals: bool = True,
        cached_root_only: bool = False,
        collection_kind: str = "manual",
    ) -> None:
        await asyncio.to_thread(
            self._run_once_blocking,
            force_fast,
            force_slow,
            include_due_intervals,
            cached_root_only,
            collection_kind,
        )

    def _run_once_blocking(
        self,
        force_fast: bool,
        force_slow: bool,
        include_due_intervals: bool,
        cached_root_only: bool,
        collection_kind: str,
    ) -> None:
        if not self._run_lock.acquire(blocking=False):
            raise HistoryCollectionAlreadyRunning("History collection already running.")
        if self.collection_pause()[0]:
            self._run_lock.release()
            raise HistoryCollectionPaused(COLLECTION_PAUSED_REASON)
        collection_started_monotonic = time.perf_counter()
        self.current_collection_started_at = isoformat_utc()
        self.current_collection_kind = collection_kind
        self.current_collection_activity = "starting collection"
        self.current_collection_inventory_forced = None
        self.current_collection_stage_timings = []
        self._enter_failure_stage("pass_start")
        try:
            asyncio.run(
                self._run_once_unlocked(
                    force_fast=force_fast,
                    force_slow=force_slow,
                    include_due_intervals=include_due_intervals,
                    cached_root_only=cached_root_only,
                )
            )
        except Exception as exc:
            self._attach_failure_context(exc)
            if is_database_corruption_error(exc):
                self._pause_for_damage(exc)
            raise
        finally:
            self._publish_failed_disks()
            self.last_collection_duration_seconds = round(time.perf_counter() - collection_started_monotonic, 3)
            self.last_collection_inventory_forced = self.current_collection_inventory_forced
            self.last_collection_stage_timings = list(self.current_collection_stage_timings)
            self.current_collection_started_at = None
            self.current_collection_kind = None
            self.current_collection_activity = None
            self.current_collection_inventory_forced = None
            self.current_collection_stage_timings = []
            self._run_lock.release()

    def _publish_failed_disks(self) -> None:
        count, unread, unread_at = self._failed_disks.summary()
        if count is not None:
            self.last_smart_failure_evidence_disks = count
            self.last_smart_failure_unread_disks, self.last_smart_failure_unread_at = unread, unread_at

    async def _run_once_unlocked(
        self,
        *,
        force_fast: bool = False,
        force_slow: bool = False,
        include_due_intervals: bool = True,
        cached_root_only: bool = False,
    ) -> None:
        self._raise_if_stopping()
        if self.current_collection_kind == "background":
            # Spend the startup shortcut only on an admitted background attempt.
            # Failure must not trap healthy siblings behind an untrusted root.
            self._startup_collection_attempted = True
            self._background_pass_started = time.perf_counter()
        run_started = utcnow()
        observed_at = isoformat_utc(run_started)
        collect_fast = force_fast or (
            include_due_intervals
            and self._interval_due(
                self.last_fast_metrics_at,
                self.settings.fast_interval_seconds,
                run_started,
            )
        )
        collect_slow = force_slow or (
            include_due_intervals
            and self._interval_due(
                self.last_slow_metrics_at,
                self.settings.slow_interval_seconds,
                run_started,
            )
        )
        smart_evidence_expected: set[str] = set()
        smart_failure_health_observed: set[str] = set()
        smart_temperature_observed: set[str] = set()
        smart_temperatures: dict[str, float] = {}
        smart_evidence_unread: set[str] = set()
        storcli_unread: set[str] = set()
        smart_scopes_succeeded = 0
        smart_scopes_failed = 0
        force_inventory = self._should_force_inventory_for_collection(
            collect_fast=collect_fast,
            collect_slow=collect_slow,
        )
        self.current_collection_inventory_forced = force_inventory
        inventory_mode = "forced" if force_inventory else "cached"
        self._set_collection_activity(f"enumerating systems and enclosures ({inventory_mode} inventory)")
        enumerate_started = time.perf_counter()
        enumerate_kwargs: dict[str, bool] = {"force_inventory": force_inventory}
        if cached_root_only and not force_inventory:
            enumerate_kwargs["cached_root_only"] = True
        self._scope_enumeration_complete = True
        root_only = bool(enumerate_kwargs.get("cached_root_only"))
        reading = self._failed_disks.begin_pass(observed_at, full=(collect_fast or collect_slow) and not root_only)
        self._enter_failure_stage("inventory_read")
        scopes = await self._enumerate_scopes(**enumerate_kwargs)
        self._enter_failure_stage("scope_enumeration")
        # Resolve eligibility once, before any durable writes. Command warning
        # tiers alone cannot prove that a degraded SSH bay map kept its disks.
        skip_reasons = [self._scope_history_skip_reason(scope) for scope in scopes]
        untrusted_scopes = [scope for scope, reason in zip(scopes, skip_reasons, strict=True) if reason is not None]
        self._publish_skipped_scopes(scopes, skip_reasons, root_only=root_only)
        for scope in untrusted_scopes:
            self._clear_pending_topology_changes_for_scope(scope.system_id, scope.enclosure_id)
        # Missing StorCLI leaves a known scope unread. Other failures and
        # root-only scans still cannot establish fleet-wide SMART evidence.
        enumeration_failed = any(reason not in (None, "storcli_missing") for reason in skip_reasons) or (
            not self._scope_enumeration_complete and not root_only
        )
        has_trusted_scopes = len(untrusted_scopes) < len(scopes)
        update_smart_evidence = (
            (collect_fast or collect_slow) and has_trusted_scopes and not enumeration_failed and not root_only
        )
        if untrusted_scopes:
            self._scope_enumeration_complete = False
        self._raise_if_stopping()
        self._record_collection_stage(
            "enumerate.scopes",
            time.perf_counter() - enumerate_started,
            inventory_forced=force_inventory,
            scope_count=len(scopes),
        )
        self.last_scope_count = len(scopes)
        if enumeration_failed:
            if not has_trusted_scopes:
                self._scope_collection_degraded_reason = "No trusted history inventory scopes were available."
                raise HistorySourceError.error_reply(self._scope_collection_degraded_reason)
            self._scope_collection_degraded_reason = (
                "Some history inventory scopes were unavailable; collection was partial."
            )
        self.last_inventory_at = observed_at

        for scope_index, scope in enumerate(scopes, start=1):
            self._raise_if_stopping()
            self._enter_failure_stage("slot_state_write", scope.system_id)
            scope_label = scope_activity_label(scope)
            self._set_collection_activity(f"recording {scope_label} ({scope_index}/{len(scopes)})")
            skip_reason = skip_reasons[scope_index - 1]
            if skip_reason is not None:
                if skip_reason == "storcli_missing":
                    recorded = self.store.get_slot_states(scope.system_id, scope.enclosure_id)
                    storcli_unread.update(
                        self._smart_evidence_disk_key(disk)
                        for disk in recorded.values() if slot_occupancy(disk) == "present"
                    )
                logger.log(
                    logging.INFO if skip_reason == "storcli_missing" else logging.WARNING,
                    "Skipping history capture for %s%s: %s",
                    scope.system_id,
                    f" enclosure {scope.enclosure_id}" if scope.enclosure_id else "",
                    SCOPE_SKIP_REASONS[skip_reason],
                )
                self._record_collection_stage(
                    "scope.skipped",
                    0.0,
                    system_id=scope.system_id,
                    system_label=scope.system_label,
                    enclosure_id=scope.enclosure_id,
                    enclosure_label=scope.enclosure_label,
                    scope_index=scope_index,
                    reason=skip_reason,
                )
                continue
            slot_records = [
                SlotStateRecord.from_snapshot_slot(scope.snapshot, slot_payload)
                for slot_payload in scope.snapshot.get("slots", [])
            ]
            slot_state_started = time.perf_counter()
            self._raise_if_stopping()
            self._record_slot_changes(slot_records, observed_at)
            reading.add_bays(slot_records)
            self._record_collection_stage(
                "db.slot_state",
                time.perf_counter() - slot_state_started,
                system_id=scope.system_id,
                system_label=scope.system_label,
                enclosure_id=scope.enclosure_id,
                enclosure_label=scope.enclosure_label,
                scope_index=scope_index,
                slot_count=len(slot_records),
            )

            scope_key = (scope.system_id, scope.enclosure_id)
            occupancy_by_slot = {record.slot: slot_occupancy(record) for record in slot_records}
            bay_debts = self._pending_smart_metric_bays.get(scope_key, {})
            if bay_debts:
                # Only a bay read as empty settles its own debt. A bay whose
                # occupancy was not read hides a disk that still owes the
                # failed read, so its debt and degradation stay (#1295, #1401).
                bay_debts = {
                    slot: kinds for slot, kinds in bay_debts.items() if occupancy_by_slot.get(slot) != "empty"
                }
                self._set_pending_smart_metric_bays(scope_key, bay_debts)
            # A pass can pay only the debt of bays it reads: those read present.
            pending_kinds: frozenset[str] = frozenset().union(
                *(kinds for slot, kinds in bay_debts.items() if occupancy_by_slot.get(slot) == "present")
            )
            # Only a scheduled pass pays a retry debt. A manual refresh reads
            # just what it asked for, so a Quick refresh never turns into a
            # fresh SMART read; an unpaid debt waits for the next scheduled pass.
            scope_collect_fast = collect_fast or (include_due_intervals and "fast" in pending_kinds)
            scope_collect_slow = collect_slow or (include_due_intervals and "slow" in pending_kinds)
            if not scope_collect_fast and not scope_collect_slow:
                continue

            # A disk recorded in a bay whose occupancy this pass did not read
            # was not read either: it keeps its own earlier SMART evidence
            # until a real read, and nothing else's (#1218).
            for recorded in self._unread_bay_recorded_disks(slot_records):
                smart_evidence_unread.add(self._smart_evidence_disk_key(recorded))
            present_slots = [record.slot for record in slot_records if slot_occupancy(record) == "present"]
            if not present_slots:
                continue
            records_by_slot = {record.slot: record for record in slot_records if slot_occupancy(record) == "present"}
            for record in records_by_slot.values():
                smart_evidence_expected.add(self._smart_evidence_disk_key(record))
            self._set_collection_activity(f"collecting SMART metrics for {scope_label} ({scope_index}/{len(scopes)})")
            smart_started = time.perf_counter()
            self._enter_failure_stage("smart_read", scope.system_id)
            batch_failure_reason = None
            try:
                summaries = await self._fetch_smart_summaries(scope, present_slots, force_fresh=scope_collect_slow)
            except HistoryCollectionStopping:
                raise
            except Exception as exc:  # noqa: BLE001 - one slow scope should not fail the whole fleet pass.
                logger.warning(
                    "Skipping history SMART metrics for %s: %s",
                    scope_label,
                    exc,
                )
                self._record_collection_stage(
                    "smart.failed",
                    time.perf_counter() - smart_started,
                    system_id=scope.system_id,
                    system_label=scope.system_label,
                    enclosure_id=scope.enclosure_id,
                    enclosure_label=scope.enclosure_label,
                    scope_index=scope_index,
                    slot_count=len(present_slots),
                    force_fresh=scope_collect_slow,
                    error=str(exc),
                )
                smart_scopes_failed += 1
                attempted_kinds = {
                    kind
                    for kind, attempted in (("fast", scope_collect_fast), ("slow", scope_collect_slow))
                    if attempted
                }
                failed_debts = dict(bay_debts)
                for slot in present_slots:
                    failed_debts[slot] = bay_debts.get(slot, frozenset()) | attempted_kinds
                self._set_pending_smart_metric_bays(scope_key, failed_debts)
                # This credential belongs to History. A UI rejection says nothing about the disks.
                batch_failure_reason = ("ui_api_auth_failed" if isinstance(exc, HistorySourceError)
                                        and exc.status_code in (401, 403) else "smart_batch_failed")
                summaries = {}
            else:
                self._record_collection_stage(
                    "smart.fresh" if scope_collect_slow else "smart.cached",
                    time.perf_counter() - smart_started,
                    system_id=scope.system_id,
                    system_label=scope.system_label,
                    enclosure_id=scope.enclosure_id,
                    enclosure_label=scope.enclosure_label,
                    scope_index=scope_index,
                    slot_count=len(present_slots),
                    summary_count=len(summaries),
                    force_fresh=scope_collect_slow,
                )
            self._raise_if_stopping()
            self._enter_failure_stage("metric_write", scope.system_id)
            metric_samples: list[MetricSample] = []
            observation_updates = []
            fields = (FAST_METRIC_FIELDS if scope_collect_fast else ()) + (SLOW_METRIC_FIELDS if scope_collect_slow else ())
            # Only a bay whose own summary came back usable was read. A present
            # bay the batch omitted or marked unavailable keeps its debt (#1401).
            # CORE reads disk.temperatures apart from SMART. A current one counts even if SMART
            # failed; without one the SMART answer decides, as on every other platform.
            temperatures: dict[int, int] = {}
            if scope.snapshot.get("selected_system_platform") == "core" and not scope.snapshot.get("stale_notice"):
                at = history_utc_instant(scope.snapshot.get("disk_temperatures_at"))
                # An ordinary pass gets the inventory that the pass before it had refreshed. So one read counts
                # once per scope, up to two intervals old, and after a restart only a read from after the start.
                if (at and at != self._core_temperatures_at.get(scope_key) and at > history_utc_instant(self.started_at)
                        # A later system is read minutes into the pass: only a time after now is in the future.
                        and at < utcnow() + timedelta(seconds=60)
                        and (run_started - at).total_seconds() < 2 * self.settings.fast_interval_seconds):
                    temperatures = {bay.get("slot"): bay["temperature_c"] for bay in scope.snapshot["slots"]
                                    if type(bay.get("temperature_c")) is int and -(2**63) <= bay["temperature_c"] < 2**63}
            read_slots: set[int] = set()
            for record in records_by_slot.values():
                summary = summaries.get(record.slot)
                if not isinstance(summary, dict):
                    summary = {"available": False, "unavailable_reason": "unavailable"}
                if summary.get("available") is not False and not summary.get("unavailable_reason") and not summary.get("unavailable_since"):
                    read_slots.add(record.slot)
                if summary.get("unavailable_since"):
                    # A retained value neither clears a SMART alert nor dates a new one.
                    summary = {**summary, "temperature_c": None, "smart_health_status": None, "predictive_errors": None}
                inventory_temp = temperatures.get(record.slot)
                if inventory_temp is not None:
                    summary = {**summary, "temperature_c": inventory_temp}
                reading.add_smart(record, summary)
                evidence_key = self._smart_evidence_disk_key(record)
                if self._smart_summary_has_failure_health_evidence(summary):
                    smart_failure_health_observed.add(evidence_key)
                temperature = self._smart_summary_temperature(summary)
                if temperature is not None:
                    smart_temperature_observed.add(evidence_key)
                    previous_temperature = smart_temperatures.get(evidence_key)
                    if previous_temperature is None or temperature > previous_temperature:
                        smart_temperatures[evidence_key] = temperature
                states = {}
                smart_fields = fields
                if inventory_temp is not None and scope_collect_fast:
                    metric_samples.extend(self._build_metric_samples(
                        record, {"temperature_c": inventory_temp}, observed_at, FAST_METRIC_FIELDS, states=states))
                    smart_fields = SLOW_METRIC_FIELDS if scope_collect_slow else ()
                metric_samples.extend(self._build_metric_samples(record, summary, observed_at, smart_fields,
                                                                 states=states, reason_code=batch_failure_reason))
                if (states.get("power_on_hours") or {}).get("state") == "invalid":
                    self.invalid_power_on_hours_count += 1
                observation_updates.append((json.dumps(states), record.system_id, record.enclosure_key, record.slot))
            if observation_updates:
                metrics_started = time.perf_counter()
                self._raise_if_stopping()
                self.store.insert_metric_samples(metric_samples, observation_updates=observation_updates)
                if temperatures and scope_collect_fast:
                    self._core_temperatures_at[scope_key] = at
                self._record_collection_stage(
                    "db.metrics",
                    time.perf_counter() - metrics_started,
                    system_id=scope.system_id,
                    system_label=scope.system_label,
                    enclosure_id=scope.enclosure_id,
                    enclosure_label=scope.enclosure_label,
                    scope_index=scope_index,
                    sample_count=len(metric_samples),
                )
            if batch_failure_reason:
                continue
            smart_scopes_succeeded += 1
            collected_kinds = {
                kind
                for kind, collected in (("fast", scope_collect_fast), ("slow", scope_collect_slow))
                if collected
            }
            # The read paid only the bays it read; an unread sibling keeps its debt.
            self._set_pending_smart_metric_bays(
                scope_key,
                {
                    slot: kinds - collected_kinds if slot in read_slots else kinds
                    for slot, kinds in bay_debts.items()
                },
            )

        self._failed_disks.end_pass(
            reading, scopes, skip_reasons, self._unreadable_scopes,
            configured=self._configured_system_ids, root_only=root_only,
        )
        self._publish_failed_disks()
        if self._scope_enumeration_complete and not root_only:
            # A complete census is authoritative: a scope that left it owes nothing.
            census_keys = {(scope.system_id, scope.enclosure_id) for scope in scopes}
            for pending_key in list(self._pending_smart_metric_bays):
                if pending_key not in census_keys:
                    del self._pending_smart_metric_bays[pending_key]
            self._core_temperatures_at = {key: at for key, at in self._core_temperatures_at.items() if key in census_keys}
        if smart_scopes_failed and not smart_scopes_succeeded:
            # Every SMART read this pass attempted failed, whether a due cadence
            # or only a retry debt asked for it: nothing was collected, so the
            # cadences stay where they were and the pass fails instead of succeeding.
            self._enter_failure_stage("smart_read")
            self._smart_metric_degraded_reason = SMART_METRICS_UNAVAILABLE_REASON
            raise HistorySourceError.error_reply(SMART_METRICS_UNAVAILABLE_REASON)
        if not self._pending_smart_metric_bays:
            self._smart_metric_degraded_reason = None
        elif smart_scopes_succeeded or collect_fast or collect_slow:
            self._smart_metric_degraded_reason = SMART_METRICS_PARTIAL_REASON

        failed_at = {self._smart_evidence_disk_key(disk): disk.read_at for disk in self._failed_disks.disks}
        if update_smart_evidence:
            # Failure and temperature are separate readings with their own
            # times: a summary may carry one without the other.
            failure_at = dict.fromkeys(smart_failure_health_observed, observed_at)
            temperature_at = dict.fromkeys(smart_temperature_observed, observed_at)
            for key in (smart_evidence_unread | storcli_unread) - smart_evidence_expected:
                if (failure_read_at := self._smart_failure_by_disk.get(key)) is not None:
                    smart_failure_health_observed.add(key)
                    failure_at[key] = failure_read_at
                if (temperature := self._smart_temperature_by_disk.get(key)) is not None:
                    smart_temperature_observed.add(key)
                    smart_temperatures[key] = temperature[0]
                    temperature_at[key] = temperature[1]
            smart_failure_health_observed.update(failed_at)
            failure_at.update(failed_at)
            evidence_disks = smart_evidence_expected | storcli_unread
            if evidence_disks.issubset(smart_failure_health_observed):
                self._smart_failure_by_disk = failure_at
                self.last_smart_failure_evidence_at = min([observed_at, *failure_at.values()])
            if evidence_disks.issubset(smart_temperature_observed):
                self._smart_temperature_by_disk = {
                    key: (value, temperature_at[key])
                    for key, value in smart_temperatures.items()
                }
                self.last_max_temperature_celsius = (
                    max(smart_temperatures.values()) if smart_temperatures else None
                )
                self.last_temperature_evidence_at = min(
                    [observed_at, *(at for _value, at in self._smart_temperature_by_disk.values())]
                )
            if self.last_smart_failure_evidence_at and self.last_temperature_evidence_at:
                self.last_smart_evidence_at = min(
                    self.last_smart_failure_evidence_at,
                    self.last_temperature_evidence_at,
                )

        self._enter_failure_stage("backup")
        backup_succeeded = False
        retention_backup_at: datetime | None = None
        if collect_fast:
            self.last_fast_metrics_at = observed_at
        if collect_slow:
            self.last_slow_metrics_at = observed_at
            self._raise_if_stopping()
            if self.settings.segment_catalog_path is not None:
                retention_backup_at = self._segmented_backup_at_for_retention(run_started)
                backup_succeeded = retention_backup_at is not None
                if retention_backup_at is not None:
                    self.last_backup_at = isoformat_utc(retention_backup_at)
                self._record_collection_stage(
                    "db.backup.skipped",
                    0.0,
                    reason="segmented_history_uses_scheduled_full_backup",
                    scheduled_full_backup_ready=backup_succeeded,
                )
            else:
                try:
                    latest_sidecar_backup_at = self._latest_backup_at(run_started)
                    verified_full_at = self._verified_scheduler_full_backup_at(
                        run_started,
                        max_age=timedelta(
                            seconds=max(0, int(self.settings.backup_interval_seconds or 0))
                        ),
                    )
                    backup_times = [
                        value
                        for value in (latest_sidecar_backup_at, verified_full_at)
                        if value is not None
                    ]
                    latest_backup_at = max(backup_times) if backup_times else None
                    if not self._backup_due(run_started, latest_backup_at=latest_backup_at):
                        reason = (
                            "verified_scheduler_full_backup"
                            if verified_full_at is not None
                            and (
                                latest_sidecar_backup_at is None
                                or verified_full_at >= latest_sidecar_backup_at
                            )
                            else "recent_backup"
                        )
                        self._record_collection_stage(
                            "db.backup.skipped",
                            0.0,
                            reason=reason,
                            interval_seconds=max(0, int(self.settings.backup_interval_seconds or 0)),
                            latest_backup_at=isoformat_utc(latest_backup_at) if latest_backup_at else None,
                        )
                        if latest_backup_at:
                            self.last_backup_at = isoformat_utc(latest_backup_at)
                    else:
                        self._set_collection_activity("creating history database backup")
                        backup_started = time.perf_counter()
                        self._raise_if_stopping()
                        backup_path = self.store.create_backup(
                            self.settings.backup_dir,
                            snapshot_label=observed_at,
                            retention_count=self.settings.backup_retention_count,
                            long_term_backup_dir=self.settings.long_term_backup_dir,
                            weekly_retention_count=self.settings.weekly_backup_retention_count,
                            monthly_retention_count=self.settings.monthly_backup_retention_count,
                        )
                        self._record_collection_stage(
                            "db.backup",
                            time.perf_counter() - backup_started,
                            backup_created=bool(backup_path),
                        )
                        if backup_path:
                            self.last_backup_at = observed_at
                            retention_backup_at = run_started
                            backup_succeeded = True
                            self.last_backup_error = None
                            self.last_backup_error_kind = None
                except Exception as exc:  # noqa: BLE001 - collection continues after backup failure.
                    if is_database_corruption_error(exc):
                        self._pause_for_damage(exc)
                        raise
                    backup_kind, backup_summary = classify_backup_failure(exc)
                    self.last_backup_error_kind = backup_kind
                    self.last_backup_error = backup_summary
                    logger.warning(
                        "History backup snapshot failed: %s Cause: %s",
                        backup_summary,
                        exc,
                    )
        self._raise_if_stopping()
        self._enter_failure_stage("retention")
        # Only slow passes check the segmented FULL status. A fast pass has
        # no new evidence and must not start a missing-backup warning.
        if collect_slow or self.settings.segment_catalog_path is None:
            self._run_retention_if_due(
                run_started,
                backup_succeeded=backup_succeeded,
                backup_at=retention_backup_at,
            )
        self._enter_failure_stage("completion")
        remembered = self._smart_failure_by_disk.keys() & self._smart_temperature_by_disk.keys()
        # A quick refresh can add evidence of a gap, but cannot clear a fleet warning
        # or conclude that no other system was readable.
        skipped = {(scope.system_id, scope.enclosure_id) for scope in untrusted_scopes}
        newly_skipped = skipped & self._trusted_fleet_scopes
        if root_only:
            self._trusted_fleet_scopes -= skipped
        else:
            self._trusted_fleet_scopes = {(scope.system_id, scope.enclosure_id) for scope in scopes} - skipped
        previous = self._scope_collection_degraded_reason if root_only or enumeration_failed else None
        # Only hosts with a failed disk, or with one whose last result isn't known, are named.
        named = storcli_unread & failed_at.keys() | storcli_unread - remembered
        unread = storcli_unread if storcli_unread & failed_at.keys() else named
        if not root_only and not has_trusted_scopes and untrusted_scopes:
            self._scope_collection_degraded_reason = "No bays could be read because StorCLI is not installed on ESXi."
        elif unread and (not root_only or not previous or newly_skipped):
            self._scope_collection_degraded_reason = storcli_unread_text(
                self.store, zip(scopes, skip_reasons, strict=True), unread, self._smart_evidence_disk_key, run_started,
                named=named, previous=previous,
            )
        elif root_only and not previous and not self._trusted_fleet_scopes and "storcli_missing" in skip_reasons:
            self._scope_collection_degraded_reason = "The quick refresh could not read the ESXi bay map without StorCLI."
        else:
            self._scope_collection_degraded_reason = previous
        self.last_success_at = observed_at
        self.clear_failure_diagnostics()
        self._set_collection_activity("collection completed")
        self._clear_background_failure_backoff()
        self.shared_degraded_reason = self.degraded_reason()
        self._collector_lock.write_note(json.dumps({name: getattr(self, name) for name in SHARED_PASS_FIELDS}))

    @property
    def _pending_smart_metric_scopes(self) -> dict[tuple[str, str | None], frozenset[str]]:
        """Read-only view: each indebted scope with every kind any of its bays owes."""

        return {
            scope_key: frozenset().union(*bays.values())
            for scope_key, bays in self._pending_smart_metric_bays.items()
            if bays
        }

    def degraded_reason(self) -> str | None:
        """Why /healthz reports ``degraded``, or None when the service is healthy.

        Degraded means one of: the last background collection pass failed, an
        inventory sweep had unavailable scopes, SMART metrics could not be read
        for some or all scopes, the history database is read-only, cleanup
        failed twice in a row, or segmented cleanup is overdue for a FULL
        backup. Other manual refresh failures alone do not count;
        they are shown in "Last error" and cleared by the next successful pass.
        Inventory degradation clears after a complete sweep; SMART degradation
        clears once every failed scope has been read again or left the census.
        """

        if self.collection_pause()[0]:
            return COLLECTION_PAUSED_REASON
        if self.background_consecutive_failures > 0:
            return "The last background collection failed."
        waiting_since = self._collector_lock.waiting_since
        # Two missed intervals plus the longest pause after failures.
        limit = 2 * self.settings.poll_interval_seconds + self.settings.failure_backoff_max_seconds
        if waiting_since is not None and time.monotonic() - waiting_since > limit:
            return HISTORY_NOT_COLLECTED_REASON
        if self.last_retention_error_kind == "database_read_only":
            return "The history database is read-only."
        if self.retention_consecutive_failures >= 2:
            return "History cleanup has failed twice in a row."
        deadline = self.last_retention_skip_until
        if (
            self.settings.segment_catalog_path is not None
            and deadline is not None
            and utcnow() >= datetime.fromisoformat(deadline)
        ):
            return self.last_retention_skip_reason
        if self._index_build_failures > 0 and self._index_build_waiting_for_space:
            return INDEX_BUILD_SPACE_DEGRADED_REASON
        if self._index_build_failures > INDEX_BUILD_QUICK_RETRIES:
            return INDEX_BUILD_PAUSED_REASON
        if self._index_build_failures > 0:
            return INDEX_BUILD_DEGRADED_REASON
        return (
            self._scope_collection_degraded_reason
            or self._smart_metric_degraded_reason
            or (self._failed_disks.not_read if self.last_smart_failure_evidence_disks is None else None)
            or old_failures_notice(self.last_smart_failure_unread_disks, self.last_smart_failure_unread_at)
            or (self.shared_degraded_reason if self._collector_lock.held_elsewhere else None)
        )

    def begin_manual_turn(self) -> bool:
        """Take the collector lock for a manual refresh. False while another copy collects."""
        return self._collector_lock.acquire()

    def end_manual_turn(self) -> None:
        """Let another copy collect if this one still pauses after a failure."""
        if self.background_backoff_seconds_remaining > 0 and not self.collection_running:
            self._collector_lock.release()

    def readiness_busy_expired(self, *, busy: bool, now: float) -> bool:
        """Called on the event loop only, once per completed probe read."""
        if not busy:
            self._readiness_busy_since = None
            return False
        if self._readiness_busy_since is None:
            self._readiness_busy_since = now
        return now - self._readiness_busy_since >= self.settings.readiness_busy_grace_seconds

    def status(self, *, probe: bool = False) -> dict[str, Any]:
        collection_started_at = self.current_collection_started_at
        collector_running = bool(self._task and not self._task.done())
        return {
            "collector_running": collector_running,
            "collector_starting": collector_running and self._starting,
            "collection_running": self.collection_running,
            "collection_started_at": collection_started_at,
            "collection_kind": self.current_collection_kind,
            "invalid_power_on_hours_count": self.invalid_power_on_hours_count,
            "collection_activity": self.current_collection_activity,
            "collection_elapsed_seconds": self._elapsed_seconds_since(collection_started_at),
            "collection_inventory_forced": self.current_collection_inventory_forced,
            "collection_stage_timings": list(self.current_collection_stage_timings)
            if collection_started_at
            else list(self.last_collection_stage_timings),
            "last_collection_inventory_forced": self.last_collection_inventory_forced,
            "last_collection_duration_seconds": self.last_collection_duration_seconds,
            "last_background_overrun_seconds": self.last_background_overrun_seconds,
            "poll_interval_seconds": max(1, int(self.settings.poll_interval_seconds)),
            "background_consecutive_failures": self.background_consecutive_failures,
            "background_backoff_delay_seconds": self.background_backoff_delay_seconds,
            "failure_backoff_max_seconds": max(1, int(self.settings.failure_backoff_max_seconds)),
            "background_backoff_until": isoformat_utc(self.background_backoff_until)
            if self.background_backoff_until
            else None,
            "background_backoff_seconds_remaining": self.background_backoff_seconds_remaining,
            "next_collection_at": isoformat_utc(self.next_collection_at) if self.next_collection_at else None,
            "started_at": self.started_at,
            "last_inventory_at": self.last_inventory_at,
            "last_fast_metrics_at": self.last_fast_metrics_at,
            "last_slow_metrics_at": self.last_slow_metrics_at,
            "last_smart_failure_evidence_disks": self.last_smart_failure_evidence_disks,
            "last_smart_failure_unread_disks": self.last_smart_failure_unread_disks,
            "last_smart_failure_unread_at": self.last_smart_failure_unread_at,
            "last_max_temperature_celsius": self.last_max_temperature_celsius,
            "last_smart_failure_evidence_at": self.last_smart_failure_evidence_at,
            "last_temperature_evidence_at": self.last_temperature_evidence_at,
            "last_smart_evidence_at": self.last_smart_evidence_at,
            "last_success_at": self.last_success_at,
            "last_backup_at": max(self.last_backup_at or "", self._shared_backup_at) or None,
            "last_retention_at": self.last_retention_at,
            "last_retention_backup_at": self.last_retention_backup_at,
            "last_retention_attempt_at": self.last_retention_attempt_at,
            "last_retention_duration_seconds": self.last_retention_duration_seconds,
            "last_retention_rows_removed": self.last_retention_rows_removed,
            "last_retention_metric_samples_removed": self.last_retention_metric_samples_removed,
            "last_retention_events_removed": self.last_retention_events_removed,
            "last_retention_hourly_rollups_removed": self.last_retention_hourly_rollups_removed,
            "last_retention_daily_rollups_removed": self.last_retention_daily_rollups_removed,
            "last_retention_has_more": self.last_retention_has_more,
            "last_retention_error": self.last_retention_error,
            "last_retention_error_kind": self.last_retention_error_kind,
            "retention_consecutive_failures": self.retention_consecutive_failures,
            "last_retention_skip_reason": self.last_retention_skip_reason,
            "last_retention_skip_until": self.last_retention_skip_until,
            "last_retention_ran_without_backup": self.last_retention_ran_without_backup,
            "last_backup_error": self.last_backup_error,
            "last_backup_error_kind": self.last_backup_error_kind,
            "last_error": self.last_error,
            "last_error_kind": self.last_error_kind,
            "last_error_summary": self.last_error_summary,
            "last_scope_count": self.last_scope_count,
            "last_skipped_scopes": None if self.last_skipped_scopes is None else list(self.last_skipped_scopes),
            "source_base_url": self.settings.source_base_url,
            "sqlite_path": self.settings.sqlite_path,
            "collector_standby_notice": (
                HISTORY_COLLECTOR_STANDBY_NOTICE
                if self._collector_lock.held_elsewhere
                else None
            ),
            # Quarantine recovery is durable state, not collector state: a fresh
            # database created by recovery has to keep saying so after a restart
            # instead of looking like a first installation (#417).
            **self._quarantine_recovery_status(probe=probe),
            **self._collection_pause_status(),
        }

    def collection_pause(self) -> tuple[bool, datetime | None]:
        """Whether damage paused collection, and since when (#417).

        The marker file is the source of truth, so the pause survives a
        restart and lifts as soon as a restore or `recovery acknowledge`
        removes it. If writing the marker failed, this process stays paused
        in memory until it restarts.
        """

        reader = getattr(self.store, "read_collection_pause", None)
        state = reader() if callable(reader) else None
        if isinstance(state, tuple) and len(state) == 2 and state[0] is True:
            paused_at = state[1] if isinstance(state[1], datetime) else None
            return True, paused_at or self._paused_in_memory_at
        if self._paused_in_memory_at is not None:
            return True, self._paused_in_memory_at
        return False, None

    def _collection_pause_status(self) -> dict[str, Any]:
        paused, paused_at = self.collection_pause()
        return {
            "history_collection_paused": paused,
            "history_collection_paused_at": isoformat_utc(paused_at) if paused_at else None,
        }

    def _pause_for_damage(self, exc: BaseException) -> None:
        """Stop scheduled and manual writes after SQLite reports a damaged file."""

        if self.collection_pause()[0]:
            return
        now = utcnow()
        try:
            self.store.record_collection_pause(now)
        except Exception:  # noqa: BLE001 - the in-memory pause still protects this process.
            logger.exception("Could not record the history collection pause marker; pausing in memory only.")
            self._paused_in_memory_at = now
        logger.error(
            "History database is damaged (%s); collection is paused and nothing more is "
            "written until a backup with History is restored in Admin. After replacing it by hand, run "
            "`python -m history_service.recovery acknowledge`. Reads stay available.",
            type(exc).__name__,
        )

    def _quarantine_recovery_status(self, *, probe: bool) -> dict[str, Any]:
        """Durable recovery fields from the store, tolerant of a store stub.

        A store that does not implement the marker at all - a unit-test double,
        or a future store shim - reports no pending recovery rather than
        breaking every status surface.
        """

        reader = getattr(self.store, "quarantine_recovery_status", None)
        status = None
        if callable(reader):
            status = reader(probe=True) if probe else reader()
        if isinstance(status, Mapping):
            return dict(status)
        return {"history_recovery_required": False, "history_quarantined_at": None}

    @property
    def collection_running(self) -> bool:
        return self._run_lock.locked()

    @property
    def background_backoff_seconds_remaining(self) -> int:
        if not self.background_backoff_until:
            return 0
        remaining = (self.background_backoff_until - utcnow()).total_seconds()
        return max(0, int(remaining + 0.999))

    def _history_database_identity(self) -> tuple[int, int] | None:
        file_path = getattr(self.store, "file_path", None)
        if not isinstance(file_path, (str, os.PathLike)):
            return None
        try:
            metadata = os.stat(file_path)
        except OSError:
            return None
        return int(metadata.st_dev), int(metadata.st_ino)

    async def _build_pending_indexes(self) -> bool:
        """Build the chronological indexes a large upgraded database deferred (#910).

        Returns whether the hot database has all of them. Holds the collection
        lock so no pass writes while SQLite's write lock is taken; reads and
        /healthz keep answering. A failure is logged, reported as degraded, and
        retried; reads use the older path until the build succeeds.
        """

        identity = self._history_database_identity()
        if identity is not None and identity == self._chronological_indexes_identity:
            return True
        reader = getattr(self.store, "pending_chronological_indexes", None)
        try:
            pending = await asyncio.to_thread(reader) if callable(reader) else ()
        except Exception as exc:  # noqa: BLE001 - retried like a failed build.
            self._index_build_failures += 1
            self._index_build_waiting_for_space = False
            logger.warning(
                "Could not list the history indexes still to build (%s, attempt %d); it will be retried.",
                type(exc).__name__,
                self._index_build_failures,
            )
            if is_database_corruption_error(exc):
                self._pause_for_damage(exc)
            return False
        if not isinstance(pending, tuple) or not pending:
            self._chronological_indexes_identity = identity
            self._index_build_failures = 0
            self._index_build_waiting_for_space = False
            return True
        if self.collection_pause()[0]:
            return False
        # Exact-count overview scans stay deferred for the whole run, not just
        # while each index builds, so none starts in the gap between two (#1092).
        maintenance = getattr(self.store, "index_maintenance", None)
        maintenance_context = maintenance() if callable(maintenance) else None
        if not isinstance(maintenance_context, AbstractContextManager):
            maintenance_context = nullcontext()
        with maintenance_context:
            for position, name in enumerate(pending, start=1):
                if self._stopping.is_set():
                    return False
                try:
                    await asyncio.to_thread(self._build_index_blocking, name, position, len(pending))
                except HistoryCollectionAlreadyRunning:
                    return False
                except HistoryIndexBuildCancelled:
                    # An intentional stop is neither damage nor a retry failure.
                    return False
                except HistoryIndexBuildSpaceError:
                    # Not damage: keep collecting and retry later (#1093).
                    # The store logged how much space the build needs.
                    self._index_build_failures += 1
                    self._index_build_waiting_for_space = True
                    self._index_build_space_retry_at = time.monotonic() + INDEX_BUILD_SPACE_RETRY_SECONDS
                    logger.warning(
                        "History index %s is waiting for free disk space (attempt %d); collection "
                        "continues and the build is retried in %.0f seconds.",
                        name,
                        self._index_build_failures,
                        INDEX_BUILD_SPACE_RETRY_SECONDS,
                    )
                    return False
                except Exception as exc:  # noqa: BLE001 - retried; see INDEX_BUILD_QUICK_RETRIES.
                    self._index_build_failures += 1
                    self._index_build_waiting_for_space = False
                    logger.warning(
                        "Could not build history index %s (%s, attempt %d); it will be retried.",
                        name,
                        type(exc).__name__,
                        self._index_build_failures,
                    )
                    if is_database_corruption_error(exc):
                        self._pause_for_damage(exc)
                    return False
        if self._stopping.is_set():
            return False
        self._chronological_indexes_identity = identity
        self._index_build_failures = 0
        self._index_build_waiting_for_space = False
        return True

    def _index_build_due(self) -> bool:
        """False only while a space-refused build waits for its next retry (#1093)."""

        return not self._index_build_waiting_for_space or time.monotonic() >= self._index_build_space_retry_at

    def _build_index_blocking(self, name: str, position: int, total: int) -> None:
        if not self._run_lock.acquire(blocking=False):
            raise HistoryCollectionAlreadyRunning("History collection already running.")
        self.current_collection_started_at = isoformat_utc()
        self.current_collection_kind = "maintenance"
        self.current_collection_activity = f"building history index {position} of {total}"
        try:
            self.store.build_chronological_index(
                name, should_continue=lambda: not self._index_build_stopping.is_set()
            )
        finally:
            self.current_collection_started_at = None
            self.current_collection_kind = None
            self.current_collection_activity = None
            self._run_lock.release()

    def _poll_interval(self) -> float:
        base = min(self.settings.poll_interval_seconds, 30) if self.last_success_at is None else self.settings.poll_interval_seconds
        return max(1.0, float(base))

    async def _wait_stopping(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self._stopping.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass

    async def _run_loop(self) -> None:
        try:
            await self._run_loop_body()
        finally:
            self._collector_lock.release()

    def _follow_collecting_copy(self) -> None:
        """Repeat what the collecting copy last read, and drop this copy's own old failures.

        Only once another copy has finished a pass since: while none of them can
        collect, each keeps its failure, so health and the alerts still say so.
        """
        if self._collector_lock.held_elsewhere and self.collection_pause()[0]:
            # Nobody collects during a pause, so the wait for news starts when it ends.
            self._collector_lock.waiting_since = time.monotonic()
        counts = None
        note = self._collector_lock.read_note()
        if note not in ("", self._collector_note) and not self.collection_running:
            try:
                values = {name: json.loads(note).get(name) for name in SHARED_PASS_FIELDS}
            except (ValueError, AttributeError):
                return  # Half written; the next check reads it again.
            self._collector_note = note
            backup_at = values.pop("last_backup_at")
            if isinstance(backup_at, str):  # None until the collecting copy looked for a backup.
                self._shared_backup_at = max(backup_at, self._shared_backup_at)
            if self._collector_lock.held_elsewhere:
                self._collector_lock.waiting_since = time.monotonic()
            for name, value in values.items():
                setattr(self, name, value)
            self.clear_failure_diagnostics()
            self._clear_background_failure_backoff()
            self.next_collection_at = None
            self._trusted_fleet_scopes.clear()
            self._scope_collection_degraded_reason = self._smart_metric_degraded_reason = None
            self._pending_smart_metric_bays = {}
            self.last_retention_error = self.last_retention_error_kind = self.last_retention_skip_until = None
            self.retention_consecutive_failures = self._index_build_failures = 0
            self._index_build_waiting_for_space = False
            try:
                counts = self.store.estimated_counts()
            except Exception:  # noqa: BLE001 - only metrics; the next note reads them again.
                logger.debug("Could not count the stored readings for the metrics.", exc_info=True)
        elif not self._collector_lock.held_elsewhere:
            return
        set_history_collection_status(HISTORY_METRICS_SERVICE_NAME, self.status(), counts)

    async def _run_loop_body(self) -> None:
        if self.settings.startup_grace_seconds > 0:
            self._starting = True
            try:
                await self._wait_stopping(self.settings.startup_grace_seconds)
            finally:
                self._starting = False

        while not self._stopping.is_set():
            if self.background_backoff_seconds_remaining > 0:
                await asyncio.to_thread(self._follow_collecting_copy)
                await self._wait_stopping(min(max(1.0, self.background_backoff_seconds_remaining), 30.0))
                continue
            if not await asyncio.to_thread(self._collector_lock.acquire):
                if not self._collection_yielded_logged:
                    logger.info("%s", HISTORY_COLLECTOR_STANDBY_NOTICE)
                    self._collection_yielded_logged = True
                await asyncio.to_thread(self._follow_collecting_copy)
                await self._wait_stopping(min(self._poll_interval(), 30.0))
                continue
            if self._collection_yielded_logged:
                logger.info("Acquired the history collector lock; starting collection.")
                self._collection_yielded_logged = False
                set_history_collection_status(HISTORY_METRICS_SERVICE_NAME, await asyncio.to_thread(self.status))
            # A space-refused build is retried on its own slower schedule while
            # collection continues (#1093); _index_build_due() says when.
            if not (self._index_build_due() and await self._build_pending_indexes()):
                if self._stopping.is_set():
                    break
                if self._index_build_failures > 0 and not self._index_build_waiting_for_space:
                    # Never write a scheduled pass to a database that just
                    # failed an index build (#910); retry the build instead.
                    # A refusal for lack of disk space is not a failure of the
                    # database, so collection goes on after one (#1093).
                    retry_in = (
                        INDEX_BUILD_RETRY_SECONDS
                        if self._index_build_failures <= INDEX_BUILD_QUICK_RETRIES
                        else INDEX_BUILD_SLOW_RETRY_SECONDS
                    )
                    await self._wait_stopping(retry_in)
                    continue
            if self.collection_running:
                logger.info("Skipping scheduled history collection because another collection pass is already running.")
                await self._wait_stopping(self._poll_interval())
                continue
            started_monotonic = time.perf_counter()
            pass_finished = False
            try:
                force_startup_collection = (
                    self.last_success_at is None and not self._startup_collection_attempted
                )
                self.next_collection_at = None
                run_kwargs = (
                    {
                        "force_fast": True,
                        "force_slow": False,
                        "include_due_intervals": False,
                        "cached_root_only": True,
                    }
                    if force_startup_collection
                    else {
                        "force_fast": False,
                        "force_slow": False,
                        "include_due_intervals": True,
                        "cached_root_only": False,
                    }
                )
                await self.run_once(
                    **run_kwargs,
                    collection_kind="background",
                )
                pass_finished = True
                observe_history_collection_run(
                    service_name=HISTORY_METRICS_SERVICE_NAME,
                    result="success",
                    duration_seconds=time.perf_counter() - started_monotonic,
                    status=await asyncio.to_thread(self.status),
                    counts=await asyncio.to_thread(self.store.estimated_counts),
                )
                if not self._stopping.is_set() and not self._index_build_failures:
                    await asyncio.to_thread(self._build_event_index)
            except HistoryCollectionAlreadyRunning:
                logger.info("Skipping scheduled history collection because another collection pass is already running.")
            except HistoryCollectionPaused:
                logger.debug("Skipping scheduled history collection: the database is damaged and collection is paused.")
            except HistoryCollectionStopping:
                logger.info("Stopping the scheduled history collection at a safe stage boundary.")
                break
            except Exception as exc:  # noqa: BLE001 - keep the collector alive across transient appliance errors.
                logger.exception(
                    "History collection pass failed",
                    extra=self._collection_failure_log_fields(exc, pass_finished=pass_finished),
                )
                self.last_error = str(exc)
                self.record_failure_diagnostics(exc)
                self._record_background_failure(utcnow())
                self._collector_note = self._collector_lock.read_note()
                self._collector_lock.release()
                observe_history_collection_run(
                    service_name=HISTORY_METRICS_SERVICE_NAME,
                    result="error",
                    duration_seconds=time.perf_counter() - started_monotonic,
                    status=await asyncio.to_thread(self.status),
                    counts=None,
                )

            if self.background_backoff_seconds_remaining > 0:
                sleep_for = min(max(1.0, self.background_backoff_seconds_remaining), 30.0)
            else:
                # Count from where the pass took its start time, not from this
                # tick. Otherwise a next pass that starts a little faster finds
                # its readings not due yet and skips them all (#2044).
                sleep_for = self._schedule_next_background_collection(
                    started_monotonic=max(started_monotonic, self._background_pass_started),
                    target_interval=self._poll_interval(),
                )
            await self._wait_stopping(sleep_for)

    @staticmethod
    def _collection_failure_log_fields(exc: BaseException, *, pass_finished: bool) -> dict[str, str | int]:
        context = getattr(exc, COLLECTION_FAILURE_CONTEXT_ATTRIBUTE, None)
        stage: str | None = None
        scope_id: str | None = None
        if isinstance(context, tuple) and len(context) == 2:
            stage, scope_id = context
        elif pass_finished:
            # The pass itself completed; reading status or counts afterwards failed.
            stage = "post_pass_status"
        return collection_failure_log_fields(exc, stage=stage, scope_id=scope_id)

    def _record_background_failure(self, now: datetime) -> None:
        self.background_consecutive_failures += 1
        delay_seconds = self._background_failure_delay_seconds()
        self.background_backoff_delay_seconds = delay_seconds
        self.background_backoff_until = now + timedelta(seconds=delay_seconds)
        self.next_collection_at = self.background_backoff_until
        logger.warning(
            "History background collection failure count=%s; backing off for %s seconds until %s.",
            self.background_consecutive_failures,
            delay_seconds,
            isoformat_utc(self.background_backoff_until),
        )

    def _clear_background_failure_backoff(self) -> None:
        if self.background_consecutive_failures or self.background_backoff_until:
            logger.info("History background collection recovered; clearing failure backoff.")
        self.background_consecutive_failures = 0
        self.background_backoff_delay_seconds = 0
        self.background_backoff_until = None

    def _background_failure_delay_seconds(self) -> int:
        initial = max(1, int(self.settings.failure_backoff_initial_seconds or 1))
        maximum = max(initial, int(self.settings.failure_backoff_max_seconds or initial))
        exponent = min(max(0, self.background_consecutive_failures - 1), 20)
        return min(maximum, initial * (2**exponent))

    def _raise_if_stopping(self) -> None:
        if self._stopping.is_set():
            raise HistoryCollectionStopping("History collection is stopping.")

    def _wait_for_collection_quiescence(self) -> None:
        self._run_lock.acquire()
        self._run_lock.release()

    def _schedule_next_background_collection(
        self,
        *,
        started_monotonic: float,
        target_interval: float,
    ) -> float:
        elapsed = max(0.0, time.perf_counter() - started_monotonic)
        sleep_for, overrun = seconds_until_next_pass(elapsed, target_interval)
        self.last_background_overrun_seconds = round(overrun, 3)
        set_history_collection_schedule_overrun(
            HISTORY_METRICS_SERVICE_NAME,
            self.last_background_overrun_seconds,
        )
        self.next_collection_at = utcnow() + timedelta(seconds=sleep_for)
        if overrun > 0:
            logger.warning(
                "History background collection overran its %.1f-second interval by %.1f seconds.",
                target_interval,
                overrun,
            )
        return sleep_for

    def _set_collection_activity(self, message: str) -> None:
        self.current_collection_activity = message

    def _enter_failure_stage(self, stage: str, scope_id: str | None = None) -> None:
        """Remember which stage a failure would interrupt, for the failure log (#1170)."""

        self._failure_stage = stage
        self._failure_scope_id = scope_id

    def _attach_failure_context(self, exc: BaseException) -> None:
        # Bind the stage to this exception so the scheduler logs it even if
        # another pass starts before it does. Attribute-less objects keep none.
        if getattr(exc, COLLECTION_FAILURE_CONTEXT_ATTRIBUTE, None) is not None:
            return
        try:
            setattr(
                exc,
                COLLECTION_FAILURE_CONTEXT_ATTRIBUTE,
                (self._failure_stage, self._failure_scope_id),
            )
        except (AttributeError, TypeError):
            pass

    def _record_collection_stage(self, stage: str, duration_seconds: float, **metadata: Any) -> None:
        entry: dict[str, Any] = {
            "stage": stage,
            "duration_ms": round(max(0.0, duration_seconds) * 1000, 1),
        }
        for key, value in metadata.items():
            if value is None or value == "":
                continue
            entry[key] = value
        self.current_collection_stage_timings.append(entry)
        if len(self.current_collection_stage_timings) > 120:
            del self.current_collection_stage_timings[: len(self.current_collection_stage_timings) - 120]

    def _should_force_inventory_for_collection(
        self,
        *,
        collect_fast: bool,
        collect_slow: bool,
    ) -> bool:
        if collect_slow:
            return True
        if collect_fast and self.settings.force_inventory_on_fast_collection:
            return True
        return False

    def _report_unsafe_backup_status_mode(self, status_path: str) -> None:
        """Name the status-file problem the reader hides behind "no backup".

        read_scheduled_backup_status treats a group- or world-writable file like a
        missing one, which is the right safety call but left cleanup saying
        "never" with no reason. This only reports; the reader stays the gate.
        """

        try:
            metadata = os.lstat(status_path)
        except OSError:
            return
        if not stat.S_ISREG(metadata.st_mode):
            return
        mode = stat.S_IMODE(metadata.st_mode)
        if not mode & 0o022:
            if self.last_retention_error_kind == "backup_status_mode":
                self.last_retention_error_kind = None
                self.last_retention_error = None
            return
        if self.last_retention_error_kind != "backup_status_mode":
            logger.warning(
                "Scheduled backup status file %s has unsafe permissions (mode %04o, expected 0640); "
                "segmented history cleanup waits until the mode is fixed.",
                status_path,
                mode,
            )
        self.last_retention_error_kind = "backup_status_mode"
        self.last_retention_error = RETENTION_FAILURE_SENTENCES["backup_status_mode"]

    def _segmented_backup_at_for_retention(self, now: datetime) -> datetime | None:
        status_path = self.settings.scheduled_backup_status_file
        if status_path:
            # Segmented cleanup depends on this file alone, so an unsafe mode is
            # reported there; on a v1 install an untrusted file simply does not
            # count as a backup and the ordinary bounded wait applies.
            self._report_unsafe_backup_status_mode(status_path)
        return self._scheduled_full_backup_at(
            now,
            max_age=timedelta(seconds=self.settings.segmented_backup_max_age_seconds),
        )

    def _verified_scheduler_full_backup_at(
        self,
        now: datetime,
        *,
        max_age: timedelta,
    ) -> datetime | None:
        """Return the scheduler's current catalog-verified FULL receipt time.

        Unlike ``SCHEDULED_BACKUP_STATUS_FILE``, this receipt is published only
        after the long-running scheduler has catalogued the local archive as a
        verified FULL artifact. It is therefore strong enough to replace, not
        merely gate retention on, the history sidecar's own SQLite copy (#455).
        """

        status_path = self.settings.backup_archive_status_file
        if not status_path or max_age <= timedelta(0):
            return None
        status = read_archive_status(status_path)
        if status is None:
            return None
        receipt = status.get("verified_full")
        classes = status.get("classes")
        full_run = classes.get("full") if isinstance(classes, dict) else None
        if not isinstance(receipt, dict) or not isinstance(full_run, dict):
            return None
        artifact_id = receipt.get("artifact_id")
        raw_created_at = receipt.get("created_at")
        included_groups = receipt.get("included_groups")
        if (
            not isinstance(artifact_id, str)
            or not artifact_id
            or len(artifact_id) > 128
            or not isinstance(raw_created_at, str)
            or not isinstance(included_groups, list)
            or "history_db" not in included_groups
            or any(not isinstance(group, str) or not group for group in included_groups)
            or len(included_groups) != len(set(included_groups))
            or full_run.get("ok") is not True
            or full_run.get("artifact_id") != artifact_id
            or full_run.get("at") != raw_created_at
        ):
            return None
        try:
            created_at = datetime.fromisoformat(raw_created_at)
        except ValueError:
            return None
        if created_at.tzinfo is None:
            return None
        created_at = created_at.astimezone(timezone.utc)
        age = now.astimezone(timezone.utc) - created_at
        if age < timedelta(0) or age >= max_age:
            return None
        return created_at

    def _scheduled_full_backup_at(self, now: datetime, *, max_age: timedelta) -> datetime | None:
        """When the scheduled full backup last saved the history database, if recent.

        Reads the secret-free status the scheduled full backup (and the #580
        backup scheduler's full class) writes to SCHEDULED_BACKUP_STATUS_FILE.
        Only a successful run that included the history database counts.
        """

        status_path = self.settings.scheduled_backup_status_file
        if not status_path:
            return None
        status = read_scheduled_backup_status(status_path)
        if (
            status is None
            or status.get("last_error_code") is not None
            or "history_db" not in status.get("included_groups", [])
            or "history_db" in status.get("last_absent_groups", [])
        ):
            return None
        raw_success_at = status.get("last_success_at")
        if not isinstance(raw_success_at, str):
            return None
        try:
            success_at = datetime.fromisoformat(raw_success_at)
        except ValueError:
            return None
        if success_at.tzinfo is None:
            return None
        success_at = success_at.astimezone(timezone.utc)
        normalized_now = now.astimezone(timezone.utc)
        age = normalized_now - success_at
        if age < timedelta(0) or age > max_age:
            return None
        return success_at

    def _run_retention_if_due(
        self,
        now: datetime,
        *,
        backup_succeeded: bool,
        backup_at: datetime | None = None,
    ) -> None:
        if not self._retention_due(now):
            return
        segmented = self.settings.segment_catalog_path is not None
        if segmented:
            # Segmented retention consumes a sealed scheduled backup; without one
            # there is nothing to claim, so that gate stays.
            if not backup_succeeded or backup_at is None:
                # This deadline grades health only. Unlike the unsegmented
                # guard, expiry never permits pruning without a backup.
                self.last_retention_skip_reason = (
                    "No recent FULL backup of history_db verified. Check SCHEDULED_BACKUP_STATUS_FILE."
                    if self.settings.scheduled_backup_status_file
                    else "History cleanup needs a FULL backup. SCHEDULED_BACKUP_STATUS_FILE is not set."
                )
                first_skip = self.last_retention_skip_until is None
                self.last_retention_skip_until = store_retention_pass.segmented_wait_deadline(
                    self.store,
                    now,
                    current=self.last_retention_skip_until,
                    window=timedelta(seconds=2 * self.settings.retention_interval_seconds),
                )
                if first_skip:
                    logger.warning(
                        "%s Health degrades at %s.", self.last_retention_skip_reason, self.last_retention_skip_until
                    )
                self._record_collection_stage("db.retention.skipped", 0.0, reason="waiting_for_full_backup")
                return
            # The deadline goes first: health reads both from another thread, and
            # a passed deadline without its reason would look healthy.
            prior_deadline = self.last_retention_skip_until
            self.last_retention_skip_until = None
            self.last_retention_skip_reason = None
            self.last_retention_ran_without_backup = False
        elif not self._retention_backup_guard_allows(now, backup_succeeded=backup_succeeded):
            return
        started = time.perf_counter()
        attempted_at = isoformat_utc(now)

        def maintain_retention() -> dict[str, Any]:
            self.last_retention_attempt_at = attempted_at
            if backup_at is not None:
                self.last_retention_backup_at = isoformat_utc(backup_at)
            self._set_collection_activity("pruning and rolling up history")
            return self.store.maintain_retention(
                now=now,
                raw_metric_retention_days=self.settings.raw_metric_retention_days,
                event_retention_days=self.settings.event_retention_days,
                hourly_rollup_retention_days=self.settings.hourly_rollup_retention_days,
                daily_rollup_retention_days=self.settings.daily_rollup_retention_days,
                batch_size=self.settings.retention_batch_size,
                max_batches=self.settings.retention_max_batches_per_run,
                should_continue=lambda: not self._stopping.is_set(),
                migration_lock_held=segmented,
            )

        try:
            if segmented:
                assert backup_at is not None
                try:
                    result = self.store.run_segmented_retention(backup_at, maintain_retention)
                except HistoryWriteLockBusy:
                    self.last_retention_skip_reason = "History write lock busy. Retrying on the next slow collection."
                    deadline = now + timedelta(seconds=2 * self.settings.retention_interval_seconds)
                    self.last_retention_skip_until = prior_deadline or isoformat_utc(deadline)
                    self._record_collection_stage("db.retention.skipped", 0.0, reason="history_lock_busy")
                    return
                if result is None:
                    return
            else:
                result = maintain_retention()
        except Exception as exc:  # noqa: BLE001 - retention failure must not stop collection.
            if is_database_corruption_error(exc):
                # Damage is the one retention failure that must stop writes (#417).
                self._pause_for_damage(exc)
            duration = time.perf_counter() - started
            self.last_retention_duration_seconds = round(duration, 3)
            retention_kind, retention_summary = classify_retention_failure(exc)
            self.last_retention_error_kind = retention_kind
            self.last_retention_error = retention_summary
            self.retention_consecutive_failures += 1
            partial_result = getattr(exc, "retention_summary", None)
            if not isinstance(partial_result, dict):
                partial_result = {}
            removed_rows = self._apply_retention_result(
                {**partial_result, "has_more": True}
            )
            logger.warning(
                "History retention pass failed: %s; collection will continue. Cause: %s",
                retention_summary,
                exc,
            )
            observe_history_retention_run(
                service_name=HISTORY_METRICS_SERVICE_NAME,
                result="error",
                duration_seconds=duration,
                removed_rows=removed_rows,
                completed_at=attempted_at,
            )
            self._record_collection_stage(
                "db.retention.failed",
                duration,
                error_type=type(exc).__name__,
                error_kind=retention_kind,
            )
            return

        duration = time.perf_counter() - started
        self.last_retention_at = attempted_at
        self.last_retention_duration_seconds = round(duration, 3)
        self.last_retention_error = None
        self.last_retention_error_kind = None
        self.retention_consecutive_failures = 0
        removed_rows = self._apply_retention_result(result)
        observe_history_retention_run(
            service_name=HISTORY_METRICS_SERVICE_NAME,
            result="success",
            duration_seconds=duration,
            removed_rows=removed_rows,
            completed_at=attempted_at,
        )
        self._record_collection_stage(
            "db.retention",
            duration,
            rows_removed=self.last_retention_rows_removed,
            batches_completed=int(result.get("batches_completed") or 0),
            has_more=self.last_retention_has_more,
            interrupted=bool(result.get("interrupted")),
        )
        if self.last_retention_rows_removed:
            logger.info(
                "History retention removed %s rows in %.3f seconds; has_more=%s.",
                self.last_retention_rows_removed,
                duration,
                self.last_retention_has_more,
            )

    def _apply_retention_result(self, result: dict[str, Any]) -> dict[str, int]:
        self.last_retention_rows_removed = int(result.get("total_rows_removed") or 0)
        self.last_retention_metric_samples_removed = int(result.get("metric_samples_removed") or 0)
        self.last_retention_events_removed = int(result.get("events_removed") or 0)
        self.last_retention_hourly_rollups_removed = int(result.get("hourly_rollups_removed") or 0)
        self.last_retention_daily_rollups_removed = int(result.get("daily_rollups_removed") or 0)
        self.last_retention_has_more = bool(result.get("has_more"))
        return {
            "metric_samples": self.last_retention_metric_samples_removed,
            "events": self.last_retention_events_removed,
            "hourly_rollups": self.last_retention_hourly_rollups_removed,
            "daily_rollups": self.last_retention_daily_rollups_removed,
        }

    def _usable_backup_max_age(self) -> timedelta:
        """Return how old a backup may be and still cover what retention prunes."""

        retention_days = max(0, int(self.settings.raw_metric_retention_days))
        return timedelta(days=retention_days) if retention_days > 0 else timedelta(days=1)

    def _retention_backup_guard_allows(self, now: datetime, *, backup_succeeded: bool) -> bool:
        """Decide whether unsegmented retention may run in this pass.

        Retention is not part of the backup: gating it on the hourly snapshot
        means one unwritable backup directory stops pruning forever and the
        database grows until the disk is full (#455). A usable backup lets
        retention run silently; an absent one delays it for a bounded window
        with a published deadline, after which retention runs anyway and says
        so.
        """

        normalized_now = now.astimezone(timezone.utc)
        latest_backup_at = None if backup_succeeded else self._latest_backup_at(normalized_now)
        sidecar_backup_usable = latest_backup_at is not None and (
            timedelta(0) <= normalized_now - latest_backup_at <= self._usable_backup_max_age()
        )
        # A full backup from the backup scheduler (#580) or the scheduled full
        # backup also holds the history database. When the sidecar's own
        # snapshot directory fails but those backups work, pruning must not
        # wait on the sidecar copy.
        full_backup_usable = (
            not backup_succeeded
            and not sidecar_backup_usable
            and self._scheduled_full_backup_at(
                normalized_now,
                max_age=self._usable_backup_max_age(),
            )
            is not None
        )
        if backup_succeeded or sidecar_backup_usable or full_backup_usable:
            try:
                self.store.clear_retention_wait()
            except Exception:
                # The wait record outlives this process; a stale one would make
                # the next missing backup prune immediately. Fail closed.
                logger.exception("History retention wait record could not be cleared.")
                return self._refuse_retention_without_anchor()
            self._retention_skip_warned_at = None
            self.last_retention_skip_until = None
            self.last_retention_skip_reason = None
            self.last_retention_ran_without_backup = False
            return True

        skip_window = timedelta(
            seconds=max(0, int(self.settings.retention_backup_skip_max_seconds))
        )
        try:
            anchor = self.store.read_retention_wait_anchor()
            if anchor is None:
                anchor = self.store.start_retention_wait(
                    self._retention_wait_started_at(normalized_now, latest_backup_at)
                )
        except Exception:
            # A missing or unreadable anchor means the bound on this wait is
            # unknown: pruning now could be far too early, so nothing is pruned.
            logger.exception("History retention wait anchor is unusable.")
            return self._refuse_retention_without_anchor()
        deadline = anchor + skip_window
        if normalized_now < deadline:
            self.last_retention_skip_reason = RETENTION_SKIP_WAITING_FOR_BACKUP
            self.last_retention_skip_until = isoformat_utc(deadline)
            self.last_retention_ran_without_backup = False
            self._warn_retention_skipped(normalized_now, deadline)
            self._record_collection_stage(
                "db.retention.skipped",
                0.0,
                reason="waiting_for_backup",
                retry_after=isoformat_utc(deadline),
            )
            return False

        self.last_retention_skip_reason = RETENTION_RAN_WITHOUT_BACKUP
        self.last_retention_skip_until = None
        self.last_retention_ran_without_backup = True
        logger.warning(
            "History retention is pruning without a usable database backup after %s seconds: %s",
            int(skip_window.total_seconds()),
            self.last_backup_error or "no backup snapshot was found",
        )
        return True

    def _refuse_retention_without_anchor(self) -> bool:
        """Skip this pass because the durable wait record cannot be trusted."""

        self.last_retention_skip_reason = RETENTION_SKIP_ANCHOR_UNAVAILABLE
        self.last_retention_skip_until = None
        self.last_retention_ran_without_backup = False
        self._record_collection_stage(
            "db.retention.skipped",
            0.0,
            reason="wait_anchor_unavailable",
        )
        return False

    def _retention_wait_started_at(
        self,
        now: datetime,
        latest_backup_at: datetime | None,
    ) -> datetime:
        """Return when the usable-backup window closed.

        Anchoring on the current pass restarted the wait on every container
        restart, so a service that restarts more often than the skip window
        never pruned. The newest backup survives a restart, so derive the
        anchor from it and clamp it to now; with no backup at all there is
        nothing to derive from, so the wait starts here and is written to the
        maintenance-state table, which is what makes it survive the restart.
        """
        if latest_backup_at is None:
            return now
        went_stale_at = latest_backup_at + self._usable_backup_max_age()
        return min(went_stale_at, now)

    def _warn_retention_skipped(self, now: datetime, deadline: datetime) -> None:
        if (
            self._retention_skip_warned_at is not None
            and now - self._retention_skip_warned_at < timedelta(hours=1)
        ):
            return
        self._retention_skip_warned_at = now
        logger.warning(
            "History retention is waiting for a usable database backup until %s: %s",
            isoformat_utc(deadline),
            self.last_backup_error or "no backup snapshot was found",
        )

    def record_failure_diagnostics(self, exc: BaseException) -> None:
        """Record the fixed kind and sentence for a failed collection pass."""

        self.last_error_kind, self.last_error_summary = classify_collection_failure(exc)

    def clear_failure_diagnostics(self) -> None:
        self.last_error = None
        self.last_error_kind = None
        self.last_error_summary = None

    def _retention_due(self, now: datetime) -> bool:
        if self.last_retention_has_more:
            return True
        return interval_due(self.last_retention_attempt_at, self.settings.retention_interval_seconds, now)

    def _latest_backup_at(self, now: datetime | None = None) -> datetime | None:
        cutoff = (now or utcnow()).astimezone(timezone.utc) + timedelta(minutes=5)
        if self.last_backup_at:
            try:
                latest = datetime.fromisoformat(self.last_backup_at)
                if latest.tzinfo is None:
                    latest = latest.replace(tzinfo=timezone.utc)
                latest = latest.astimezone(timezone.utc)
                if latest <= cutoff:
                    return latest
            except ValueError:
                pass
        latest = self.store.latest_backup_snapshot_at(self.settings.backup_dir, now=now)
        if not isinstance(latest, datetime):
            return None
        latest = latest if latest.tzinfo else latest.replace(tzinfo=timezone.utc)
        return latest if latest <= cutoff else None

    def _backup_due(self, now: datetime, *, latest_backup_at: datetime | None = None) -> bool:
        interval_seconds = max(0, int(self.settings.backup_interval_seconds or 0))
        if interval_seconds <= 0:
            return True
        latest = latest_backup_at or self._latest_backup_at(now)
        return interval_due(latest.isoformat() if latest else None, interval_seconds, now)

    @staticmethod
    def _elapsed_seconds_since(value: str | None) -> int | None:
        if not value:
            return None
        try:
            started_at = datetime.fromisoformat(value)
        except ValueError:
            return None
        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=timezone.utc)
        return max(0, int((utcnow() - started_at.astimezone(timezone.utc)).total_seconds()))

    def _record_slot_changes(self, slot_records: list[SlotStateRecord], observed_at: str) -> None:
        suppressed_topology_degradations = 0
        pending_topology_changes = 0
        # One read per scope and one write transaction per pass instead of three
        # connection open/PRAGMA/commit cycles per slot.
        previous_by_scope: dict[tuple[str, str], dict[int, SlotStateRecord]] = {}
        previous_records: list[SlotStateRecord | None] = []
        for record in slot_records:
            scope_key = (record.system_id, record.enclosure_key)
            if scope_key not in previous_by_scope:
                previous_by_scope[scope_key] = self.store.get_slot_states(record.system_id, record.enclosure_id)
            previous_records.append(previous_by_scope[scope_key].get(record.slot))

        degraded_pairs = [
            (previous, record)
            for previous, record in zip(previous_records, slot_records, strict=True)
            if previous is not None and self._is_topology_degradation(previous, record)
        ]
        mass_topology_degradation = self._is_mass_topology_degradation(len(degraded_pairs), len(slot_records))
        if mass_topology_degradation:
            for _previous, record in degraded_pairs:
                self._pending_topology_changes.pop(self._slot_state_key(record), None)

        cutover_fn = getattr(self.store, "health_truth_upgrade_cutover", None)
        upgrade_cutover = cutover_fn(observed_at) if any(previous_records) and callable(cutover_fn) else None
        updates: list[SlotStateUpdate] = []
        for previous, record in zip(previous_records, slot_records, strict=True):
            if slot_occupancy(record) == "unknown":
                # Nothing was read about this bay's occupancy (#1218). Keep the
                # recorded occupancy and disk and take only the new state, so an
                # unread bay is never written as a removal or an insertion. A
                # bay with no recorded row stays unrecorded until a real read.
                if previous is None:
                    continue
                record = replace(previous, state=record.state, identify_active=record.identify_active)
            if self._should_backfill_extended_state(previous, record):
                updates.append(SlotStateUpdate(record=record, observed_at=observed_at))
                continue
            raw_topology_changed = previous is not None and self._topology_changed(previous, record)
            record, topology_degraded, topology_pending = self._prepare_slot_record_for_history(
                previous,
                record,
                suppress_topology_degradation=mass_topology_degradation,
            )
            if topology_degraded:
                suppressed_topology_degradations += 1
            if topology_pending:
                pending_topology_changes += 1
            events = build_slot_events(
                previous,
                record,
                observed_at,
                upgrade_cutover=None if raw_topology_changed else upgrade_cutover,
            )
            updates.append(SlotStateUpdate(record=record, observed_at=observed_at, events=list(events)))
        self.store.record_slot_updates(updates)
        if suppressed_topology_degradations:
            if mass_topology_degradation:
                logger.warning(
                    "Suppressed mass topology-detail degradation for %s/%s slots; keeping last trusted topology until the source stabilizes.",
                    suppressed_topology_degradations,
                    len(slot_records),
                )
            else:
                logger.info(
                    "Suppressed topology-detail degradation for %s/%s slots; keeping last trusted topology.",
                    suppressed_topology_degradations,
                    len(slot_records),
                )
        if pending_topology_changes:
            logger.info(
                "Holding %s topology changes pending a second consecutive observation before writing durable history events.",
                pending_topology_changes,
            )

    def _prepare_slot_record_for_history(
        self,
        previous: SlotStateRecord | None,
        current: SlotStateRecord,
        *,
        suppress_topology_degradation: bool = False,
    ) -> tuple[SlotStateRecord, bool, bool]:
        if previous is None:
            return current, False, False
        key = self._slot_state_key(current)
        topology_degraded = self._is_topology_degradation(previous, current)
        if topology_degraded and suppress_topology_degradation:
            return self._with_previous_topology(previous, current), True, False
        if not self._topology_changed(previous, current):
            self._pending_topology_changes.pop(key, None)
            return current, False, False
        if not self._has_stable_disk_identity(previous, current):
            self._pending_topology_changes.pop(key, None)
            return current, False, False

        signature = self._topology_signature(current)
        pending_signature, pending_count = self._pending_topology_changes.get(key, ((None, None, None), 0))
        pending_count = pending_count + 1 if pending_signature == signature else 1
        if pending_count < TOPOLOGY_CHANGE_CONFIRMATION_COUNT:
            self._pending_topology_changes[key] = (signature, pending_count)
            return self._with_previous_topology(previous, current), topology_degraded, True
        self._pending_topology_changes.pop(key, None)
        return current, False, False

    @staticmethod
    def _slot_state_key(record: SlotStateRecord) -> tuple[str, str, int]:
        return (record.system_id, record.enclosure_id or "", record.slot)

    def _clear_pending_topology_changes_for_scope(self, system_id: str, enclosure_id: str | None) -> None:
        scope_key = (system_id, enclosure_id or "")
        for key in tuple(self._pending_topology_changes):
            if key[:2] == scope_key:
                self._pending_topology_changes.pop(key, None)

    def _clear_pending_topology_changes_for_system(self, system_id: str) -> None:
        for key in tuple(self._pending_topology_changes):
            if key[0] == system_id:
                self._pending_topology_changes.pop(key, None)

    def _clear_pending_topology_changes_for_storage_views(self, system_id: str) -> None:
        for key in tuple(self._pending_topology_changes):
            if key[0] == system_id and key[1].startswith(STORAGE_VIEW_SCOPE_PREFIX):
                self._pending_topology_changes.pop(key, None)

    @staticmethod
    def _topology_signature(record: SlotStateRecord) -> tuple[str | None, str | None, str | None]:
        return (record.pool_name, record.vdev_name, record.topology_label)

    @staticmethod
    def _topology_changed(previous: SlotStateRecord, current: SlotStateRecord) -> bool:
        return any(getattr(previous, field_name) != getattr(current, field_name) for field_name in TOPOLOGY_FIELDS)

    @staticmethod
    def _topology_detail_score(record: SlotStateRecord) -> int:
        score = 0
        if record.pool_name:
            score += 1
        if record.vdev_name:
            score += 4
        if record.topology_label:
            score += len([part for part in record.topology_label.split(">") if part.strip()])
        return score

    @staticmethod
    def _has_stable_disk_identity(previous: SlotStateRecord, current: SlotStateRecord) -> bool:
        if previous.present != current.present:
            return False
        for field_name in DISK_IDENTITY_FIELDS:
            if getattr(previous, field_name) != getattr(current, field_name):
                return False
        return True

    @classmethod
    def _is_topology_degradation(cls, previous: SlotStateRecord, current: SlotStateRecord) -> bool:
        if not cls._topology_changed(previous, current):
            return False
        if not cls._has_stable_disk_identity(previous, current):
            return False
        if previous.pool_name != current.pool_name:
            return False
        return cls._topology_detail_score(current) < cls._topology_detail_score(previous)

    @staticmethod
    def _with_previous_topology(previous: SlotStateRecord, current: SlotStateRecord) -> SlotStateRecord:
        return replace(
            current,
            pool_name=previous.pool_name,
            vdev_name=previous.vdev_name,
            topology_label=previous.topology_label,
        )

    @staticmethod
    def _is_mass_topology_degradation(degraded_slots: int, total_slots: int) -> bool:
        if total_slots <= 0:
            return False
        return (
            degraded_slots >= MASS_TOPOLOGY_DEGRADATION_MIN_SLOTS
            and degraded_slots / total_slots >= MASS_TOPOLOGY_DEGRADATION_RATIO
        )

    @staticmethod
    def _should_backfill_extended_state(
        previous: SlotStateRecord | None,
        current: SlotStateRecord,
    ) -> bool:
        if previous is None:
            return False
        if any(getattr(previous, field_name) is not None for field_name in EXTENDED_STATE_FIELDS):
            return False
        if not any(getattr(current, field_name) is not None for field_name in EXTENDED_STATE_FIELDS):
            return False
        stable_fields = (
            "present",
            "state",
            "identify_active",
            "device_name",
            "serial",
            "model",
            "gptid",
            "pool_name",
            "vdev_name",
            "health",
        )
        return all(getattr(previous, field_name) == getattr(current, field_name) for field_name in stable_fields)

    @classmethod
    def _should_record_scope_snapshot(cls, snapshot: dict[str, Any]) -> bool:
        return cls._scope_skip_reason(snapshot) is None

    _scope_skip_reason = staticmethod(scope_skip_reason)

    def _scope_history_skip_reason(self, scope: ScopeSnapshot) -> str | None:
        reason = self._scope_skip_reason(scope.snapshot)
        if reason is not None:
            return reason
        if normalize_text(scope.snapshot.get("selected_system_platform")) not in {"linux", "esxi"}:
            return None
        sources = scope.snapshot.get("sources")
        ssh = sources.get("ssh") if isinstance(sources, dict) else None
        if not isinstance(ssh, dict) or not ssh.get("enabled") or ssh.get("ok"):
            return None

        # required_ok describes command criticality, not resolved bay identity
        # (#989). A failed optional join can leave AES bays with no disks. Do
        # not let even repeated failed scans replace the last durable map. A
        # healthy source can establish a real removal/replacement immediately.
        previous = self.store.get_slot_states(scope.system_id, scope.enclosure_id)
        current_records = [
            SlotStateRecord.from_snapshot_slot(scope.snapshot, slot)
            for slot in scope.snapshot.get("slots", [])
        ]
        current = {record.slot: record for record in current_records}
        for slot, old in previous.items():
            new = current.get(slot)
            if new is None:
                if old.present:
                    return "ssh_required_failed"
                continue
            if old.present != new.present:
                return "ssh_required_failed"
            if not old.present:
                continue
            # Additional identity detail is harmless. Losing or contradicting
            # a known identifier is not evidence of a physical disk change.
            identity_fields = ("serial", "model", "gptid", "logical_unit_id", "disk_identity_key")
            if not any(getattr(old, name) for name in ("serial", "gptid", "logical_unit_id", "disk_identity_key")):
                identity_fields += ("device_name", "sas_address")
            if any(getattr(old, name) and getattr(old, name) != getattr(new, name) for name in identity_fields):
                return "ssh_required_failed"
        return None

    def _publish_skipped_scopes(
        self,
        scopes: list[ScopeSnapshot],
        skip_reasons: list[str | None],
        *,
        root_only: bool,
    ) -> None:
        """Name the scopes this scan read but will not record (#927).

        A fleet scan replaces the list. A root-only scan looked at one scope,
        so it replaces only that scope's entry and keeps the rest of the fleet.
        It never reads storage views, so a storage-view failure stays listed
        even when it shares the root scope's key (a system with no enclosure).
        """
        skipped = [*self._unreadable_scopes] + [
            self._skipped_scope_entry(scope, reason)
            for scope, reason in zip(scopes, skip_reasons, strict=True)
            if reason is not None
        ]
        if not root_only:
            self.last_skipped_scopes = skipped
            return
        if self.last_skipped_scopes is None and not skipped:
            return
        scanned = {(scope.system_id, scope.enclosure_id) for scope in scopes}
        kept = [
            entry
            for entry in self.last_skipped_scopes or []
            if entry["reason"] == "storage_views_unavailable"
            or (entry["system_id"], entry["enclosure_id"]) not in scanned
        ]
        self.last_skipped_scopes = [*kept, *skipped]

    _skipped_scope_entry = staticmethod(skipped_scope_entry)
    _skip_entry = staticmethod(skip_entry)

    def _unread_bay_recorded_disks(self, slot_records: list[SlotStateRecord]) -> list[SlotStateRecord]:
        """Recorded occupied rows for the bays whose occupancy was not read."""

        recorded_by_scope: dict[tuple[str, str], dict[int, SlotStateRecord]] = {}
        disks: list[SlotStateRecord] = []
        for record in slot_records:
            if slot_occupancy(record) != "unknown":
                continue
            scope_key = (record.system_id, record.enclosure_key)
            if scope_key not in recorded_by_scope:
                recorded_by_scope[scope_key] = self.store.get_slot_states(record.system_id, record.enclosure_id)
            recorded = recorded_by_scope[scope_key].get(record.slot)
            if recorded is not None and slot_occupancy(recorded) == "present":
                disks.append(recorded)
        return disks

    def _set_pending_smart_metric_bays(
        self, scope_key: tuple[str, str | None], bay_debts: dict[int, frozenset[str]]
    ) -> None:
        """Store a scope's per-bay SMART debt, dropping bays that owe nothing."""

        owed = {slot: frozenset(kinds) for slot, kinds in bay_debts.items() if kinds}
        if owed:
            self._pending_smart_metric_bays[scope_key] = owed
        else:
            self._pending_smart_metric_bays.pop(scope_key, None)

    _smart_evidence_disk_key = staticmethod(smart_evidence_disk_key)
    _smart_summary_has_failure_health_evidence = staticmethod(smart_summary_has_failure_health_evidence)
    _smart_summary_indicates_failure = staticmethod(smart_summary_indicates_failure)

    @staticmethod
    def _smart_summary_has_alert_evidence(summary: dict[str, Any]) -> bool:
        return (
            HistoryCollector._smart_summary_has_failure_health_evidence(summary)
            or HistoryCollector._smart_summary_temperature(summary) is not None
        )

    @staticmethod
    def _smart_summary_temperature(summary: dict[str, Any]) -> float | None:
        value = summary.get("temperature_c")
        if not isinstance(value, int | float) or isinstance(value, bool):
            return None
        try:
            temperature = float(value)
        except OverflowError:
            # One value too large for a float is no reading, not a failed pass.
            return None
        return temperature if math.isfinite(temperature) else None

    def _build_metric_samples(self, slot_record: SlotStateRecord, summary: dict[str, Any], observed_at: str,
                              field_names: tuple[str, ...], *, states: dict | None = None,
                              reason_code: str | None = None) -> list[MetricSample]:
        return build_metric_samples(slot_record, summary, observed_at, field_names, states=states,
                                    reason_code=reason_code, logger=logger)

    _can_reuse_root_snapshot = staticmethod(can_reuse_root_snapshot)

    async def _enumerate_scopes(
        self,
        *,
        force_inventory: bool = True,
        cached_root_only: bool = False,
    ) -> list[ScopeSnapshot]:
        # A selected root is not a fleet census, even when its sources are healthy.
        self._scope_enumeration_complete = not cached_root_only
        self._unreadable_scopes = []
        root_started = time.perf_counter()
        root_snapshot = None
        root_forced_succeeded = False
        try:
            root_read = await self._fetch_inventory(force=force_inventory)
            root_snapshot = root_read.payload
            root_forced_succeeded = root_read.forced_succeeded
        except HistorySourceError as exc:
            if cached_root_only or exc.unavailable_system is None:
                raise
            system_id = exc.unavailable_system
            self._scope_enumeration_complete = False
            self._clear_pending_topology_changes_for_system(system_id)
            self._unreadable_scopes.append(self._skip_entry("inventory_unavailable", system_id=system_id))
            systems = exc.other_systems
        else:
            systems = root_snapshot.get("systems") or [{
                "id": root_snapshot.get("selected_system_id") or "default",
                "label": root_snapshot.get("selected_system_label"),
            }]
        self._configured_system_ids = None
        if root_snapshot is None or root_snapshot.get("systems"):
            self._configured_system_ids = {normalize_text(system.get("id")) for system in systems if isinstance(system, dict)}
            self._configured_system_ids.update(entry["system_id"] for entry in self._unreadable_scopes)
        self._record_collection_stage(
            "inventory.root",
            time.perf_counter() - root_started,
            inventory_forced=force_inventory,
            cached_root_only=cached_root_only,
        )
        scopes: list[ScopeSnapshot] = []
        seen: set[tuple[str, str | None]] = set()
        if cached_root_only:
            assert root_snapshot is not None  # A failed root-only read propagated above.
            root_system_id = normalize_text(root_snapshot.get("selected_system_id"))
            if not root_system_id and systems:
                root_system_id = normalize_text(systems[0].get("id"))
            root_system_id = root_system_id or "default"
            selected_enclosure_id = normalize_text(root_snapshot.get("selected_enclosure_id"))
            root_enclosure_label = normalize_text(root_snapshot.get("selected_enclosure_label"))
            scopes.append(ScopeSnapshot(
                system_id=root_system_id, system_label=normalize_text(root_snapshot.get("selected_system_label")),
                enclosure_id=selected_enclosure_id,
                enclosure_label=root_enclosure_label if selected_enclosure_id else None,
                snapshot=root_snapshot,
            ))
            self._record_collection_stage(
                "inventory.cached_root_scope",
                0.0,
                system_id=root_system_id,
                system_label=normalize_text(root_snapshot.get("selected_system_label")),
                enclosure_id=selected_enclosure_id,
                enclosure_label=root_enclosure_label,
                scope_count=len(scopes),
            )
            return scopes

        system_ids = list(dict.fromkeys(
            sid for system in systems
            if isinstance(system, dict) and (sid := normalize_text(system.get("id")))
        ))
        max_concurrency = self._max_concurrent_systems
        if len(system_ids) <= 1 or max_concurrency <= 1:
            results = [
                await self._enumerate_single_system(
                    sid,
                    root_snapshot=root_snapshot,
                    force_inventory=force_inventory,
                    root_forced_succeeded=root_forced_succeeded,
                )
                for sid in system_ids
            ]
        else:
            semaphore = asyncio.Semaphore(max_concurrency)

            async def _run_system(sid: str) -> _SystemEnumerationResult:
                async with semaphore:
                    self._raise_if_stopping()
                    return await self._enumerate_single_system(
                        sid,
                        root_snapshot=root_snapshot,
                        force_inventory=force_inventory,
                        root_forced_succeeded=root_forced_succeeded,
                    )

            tasks = [asyncio.create_task(_run_system(sid)) for sid in system_ids]
            try:
                results = await asyncio.gather(*tasks)
            except BaseException:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

        for result in results:
            if not result.complete:
                self._scope_enumeration_complete = False
            if result.clear_system_topology:
                self._clear_pending_topology_changes_for_system(result.system_id)
            for enclosure_id in result.clear_enclosure_topologies:
                self._clear_pending_topology_changes_for_scope(result.system_id, enclosure_id)
            if result.clear_storage_view_topology:
                self._clear_pending_topology_changes_for_storage_views(result.system_id)
            self._unreadable_scopes.extend(result.unreadable_scopes)
            for stage, duration, metadata in result.stage_timings:
                self._record_collection_stage(stage, duration, **metadata)
            for scope in result.scopes:
                scope_key = (scope.system_id, scope.enclosure_id)
                if scope_key not in seen:
                    seen.add(scope_key)
                    scopes.append(scope)
        return scopes

    async def _enumerate_single_system(
        self,
        system_id: str,
        *,
        root_snapshot: dict[str, Any] | None,
        force_inventory: bool,
        root_forced_succeeded: bool = False,
    ) -> _SystemEnumerationResult:
        system_started = time.perf_counter()
        result = _SystemEnumerationResult(system_id=system_id)
        seen: set[tuple[str, str | None]] = set()
        if self._can_reuse_root_snapshot(
            root_snapshot,
            system_id,
            force_inventory=force_inventory,
            root_forced_succeeded=root_forced_succeeded,
        ):
            assert root_snapshot is not None
            system_snapshot = root_snapshot
            system_forced_succeeded = root_forced_succeeded
        else:
            try:
                system_read = await self._fetch_inventory(system_id=system_id, force=force_inventory)
                system_snapshot = system_read.payload
                system_forced_succeeded = system_read.forced_succeeded
            except HistoryCollectionStopping:
                raise
            except Exception as exc:  # noqa: BLE001 - keep broad saved-fleet sweeps moving.
                result.complete = False
                result.clear_system_topology = True
                result.unreadable_scopes.append(self._skip_entry("inventory_unavailable", system_id=system_id))
                logger.warning("Skipping history scope enumeration for %s: %s", system_id, exc)
                result.stage_timings.append(("inventory.system_failed", time.perf_counter() - system_started, {
                    "system_id": system_id, "inventory_forced": force_inventory, "error": str(exc),
                }))
                return result

        system_label = normalize_text(system_snapshot.get("selected_system_label"))
        primary_skip_reason = self._scope_skip_reason(system_snapshot)
        if primary_skip_reason == "storcli_missing":  # Assess sibling views on their own evidence.
            primary_skip_reason = None
        enclosures = system_snapshot.get("enclosures") or []
        if not enclosures:
            seen.add((system_id, None))
            result.scopes.append(ScopeSnapshot(
                system_id=system_id, system_label=system_label,
                enclosure_id=None, enclosure_label=None, snapshot=system_snapshot,
            ))
        else:
            selected_enclosure_id = normalize_text(system_snapshot.get("selected_enclosure_id"))
            for enclosure in enclosures:
                enclosure_id = normalize_text(enclosure.get("id"))
                if not enclosure_id or (system_id, enclosure_id) in seen:
                    continue
                seen.add((system_id, enclosure_id))
                if enclosure_id == selected_enclosure_id:
                    snapshot = system_snapshot
                elif primary_skip_reason is not None:
                    # Do not trust or read cached sibling shelves when the system's primary refresh is degraded.
                    result.complete = False
                    result.clear_enclosure_topologies.append(enclosure_id)
                    result.unreadable_scopes.append(self._skip_entry(
                        primary_skip_reason,
                        system_id=system_id,
                        system_label=system_label,
                        enclosure_id=enclosure_id,
                        enclosure_label=normalize_text(enclosure.get("label")),
                    ))
                    continue
                else:
                    enclosure_started = time.perf_counter()
                    try:
                        # Rebuild sibling shelves with force=true&reuse_sources=true so they reuse the
                        # cached source bundle while unexpired within its TTL (or refresh if expired).
                        sibling_read = await self._fetch_inventory(
                            system_id=system_id,
                            enclosure_id=enclosure_id,
                            force=system_forced_succeeded,
                            reuse_sources=system_forced_succeeded,
                        )
                        if system_forced_succeeded and not sibling_read.forced_succeeded:
                            raise HistorySourceError.timeout(
                                f"Forced inventory read for {system_id} enclosure {enclosure_id} fell back to cached during timeout hold",
                                timeout_seconds=self._fresh_request_timeout_seconds(),
                            )
                        snapshot = sibling_read.payload
                    except HistoryCollectionStopping:
                        raise
                    except Exception as exc:  # noqa: BLE001 - preserve the rest of the full-fleet pass.
                        result.complete = False
                        result.clear_enclosure_topologies.append(enclosure_id)
                        result.unreadable_scopes.append(self._skip_entry(
                            "inventory_unavailable",
                            system_id=system_id, system_label=system_label, enclosure_id=enclosure_id,
                        ))
                        logger.warning("Skipping history scope enumeration for %s enclosure %s: %s", system_id, enclosure_id, exc)
                        result.stage_timings.append(("inventory.enclosure_failed", time.perf_counter() - enclosure_started, {
                            "system_id": system_id, "enclosure_id": enclosure_id,
                            "inventory_forced": system_forced_succeeded, "error": str(exc),
                        }))
                        continue
                result.scopes.append(ScopeSnapshot(
                    system_id=system_id,
                    system_label=normalize_text(snapshot.get("selected_system_label")),
                    enclosure_id=enclosure_id,
                    enclosure_label=normalize_text(snapshot.get("selected_enclosure_label")),
                    snapshot=snapshot,
                ))

        if primary_skip_reason is not None:
            result.complete = False
            result.clear_storage_view_topology = True
        else:
            await self._collect_storage_view_scopes_into_result(
                result,
                seen,
                system_id=system_id,
                system_snapshot=system_snapshot,
                system_started=system_started,
                force_inventory=system_forced_succeeded,
                reuse_sources=system_forced_succeeded,
            )
        result.stage_timings.append(("inventory.system", time.perf_counter() - system_started, {
            "system_id": system_id, "system_label": system_label,
            "inventory_forced": force_inventory, "enclosure_count": len(enclosures), "scope_count": len(result.scopes),
        }))
        return result

    async def _collect_storage_view_scopes_into_result(
        self,
        result: _SystemEnumerationResult,
        seen: set[tuple[str, str | None]],
        *,
        system_id: str,
        system_snapshot: dict[str, Any],
        system_started: float,
        force_inventory: bool = False,
        reuse_sources: bool = False,
    ) -> None:
        try:
            # Rebuild storage views reusing the cached source bundle while unexpired within its TTL.
            storage_view_scopes = await self._enumerate_storage_view_scopes(
                system_id,
                system_snapshot,
                force_inventory=force_inventory,
                reuse_sources=reuse_sources,
            )
        except HistoryCollectionStopping:
            raise
        except Exception as exc:  # noqa: BLE001 - storage views should not kill the whole sweep.
            result.complete = False
            result.clear_storage_view_topology = True
            result.unreadable_scopes.append(self._skip_entry(
                "storage_views_unavailable",
                system_id=system_id, system_label=normalize_text(system_snapshot.get("selected_system_label")),
            ))
            logger.warning("Skipping history storage-view enumeration for %s: %s", system_id, exc)
            result.stage_timings.append(("storage_views.failed", time.perf_counter() - system_started, {
                "system_id": system_id, "inventory_forced": force_inventory, "error": str(exc),
            }))
            return

        for scope in storage_view_scopes:
            scope_key = (scope.system_id, scope.enclosure_id)
            if scope_key not in seen:
                seen.add(scope_key)
                result.scopes.append(scope)

    async def _fetch_inventory(
        self,
        system_id: str | None = None,
        enclosure_id: str | None = None,
        *,
        force: bool = True,
        reuse_sources: bool = False,
    ) -> _EnumerationRead:
        params: dict[str, Any] = {}
        if system_id:
            params["system_id"] = system_id
        if enclosure_id:
            params["enclosure_id"] = enclosure_id
        return await self._fetch_enumeration_result(
            "/api/inventory", params, force=force, reuse_sources=reuse_sources,
        )

    async def _fetch_storage_views(
        self,
        system_id: str,
        enclosure_id: str | None = None,
        *,
        force: bool = False,
        reuse_sources: bool = False,
    ) -> _EnumerationRead:
        params: dict[str, Any] = {"system_id": system_id}
        if enclosure_id:
            params["enclosure_id"] = enclosure_id
        return await self._fetch_enumeration_result(
            "/api/storage-views", params, force=force, reuse_sources=reuse_sources,
        )

    async def _fetch_enumeration_result(
        self,
        path: str,
        params: dict[str, Any],
        *,
        force: bool,
        reuse_sources: bool = False,
    ) -> _EnumerationRead:
        if force:
            held_for = self._abandoned_fresh_read_age(self._fresh_read_key(path, params))
            if held_for is None:
                fresh_params = {**params, "force": "true"}
                if reuse_sources:
                    fresh_params["reuse_sources"] = "true"
                payload = await self._fetch_json(
                    path,
                    params=fresh_params,
                    timeout_seconds=self._fresh_request_timeout_seconds(),
                    fresh_read=True,
                )
                return _EnumerationRead(payload=payload, forced_succeeded=True)
            # The main UI may still be enumerating for the read that timed out;
            # a second forced read would only queue behind it (#1168).
            logger.info(
                "Reading cached %s for %s: the previous forced read timed out %.0fs ago and may still be running.",
                path,
                params.get("enclosure_id") or params.get("system_id") or "the default system",
                held_for,
            )
        payload = await self._fetch_json(path, params=params)
        return _EnumerationRead(payload=payload, forced_succeeded=False)

    async def _enumerate_storage_view_scopes(
        self,
        system_id: str,
        system_snapshot: dict[str, Any],
        *,
        force_inventory: bool = False,
        reuse_sources: bool = False,
    ) -> list[ScopeSnapshot]:
        storage_views_read = await self._fetch_storage_views(
            system_id=system_id,
            force=force_inventory,
            reuse_sources=reuse_sources,
        )
        if force_inventory and not storage_views_read.forced_succeeded:
            raise HistorySourceError.timeout(
                f"Forced storage-view read for {system_id} fell back to cached during timeout hold",
                timeout_seconds=self._fresh_request_timeout_seconds(),
            )
        return build_storage_view_scopes(
            system_id,
            system_snapshot,
            storage_views_read.payload,
            slot_occupancy_fn=slot_occupancy,
        )

    async def _fetch_smart_summaries(
        self,
        scope: ScopeSnapshot,
        slot_numbers: list[int],
        *,
        force_fresh: bool = False,
    ) -> dict[int, dict[str, Any]]:
        summaries: dict[int, dict[str, Any]] = {}
        storage_view_id = normalize_text(scope.snapshot.get("storage_view_id"))
        if storage_view_id:
            backing_enclosure_id = normalize_text(scope.snapshot.get("storage_view_backing_enclosure_id"))
            quoted_view_id = urllib.parse.quote(storage_view_id)
            try:
                # #457: one request per chunk, as enclosure scopes already do.
                return await self._fetch_smart_summary_batches(
                    f"/api/storage-views/{quoted_view_id}/slots/smart-batch",
                    slot_numbers,
                    system_id=scope.system_id,
                    enclosure_id=backing_enclosure_id,
                    force_fresh=force_fresh,
                )
            except HistorySourceError as exc:
                # A main UI older than this history service has no batch route
                # for storage views; keep collecting through the per-slot route.
                if not _is_missing_route(exc):
                    raise
            for slot_number in slot_numbers:
                params: dict[str, Any] = {
                    "system_id": scope.system_id,
                    "enclosure_id": backing_enclosure_id,
                }
                if force_fresh:
                    params["fresh"] = "true"
                payload = await self._fetch_json(
                    f"/api/storage-views/{quoted_view_id}/slots/{slot_number}/smart",
                    params=params,
                    timeout_seconds=self._smart_request_timeout_seconds(force_fresh=force_fresh),
                    fresh_read=force_fresh,
                )
                if isinstance(payload, dict):
                    summaries[slot_number] = payload
            return summaries

        return await self._fetch_smart_summary_batches(
            "/api/slots/smart-batch",
            slot_numbers,
            system_id=scope.system_id,
            enclosure_id=scope.enclosure_id,
            force_fresh=force_fresh,
        )

    async def _fetch_smart_summary_batches(
        self,
        path: str,
        slot_numbers: list[int],
        *,
        system_id: str,
        enclosure_id: str | None,
        force_fresh: bool,
    ) -> dict[int, dict[str, Any]]:
        summaries: dict[int, dict[str, Any]] = {}
        batch_size = max(1, self.settings.smart_batch_size)
        for offset in range(0, len(slot_numbers), batch_size):
            chunk = slot_numbers[offset : offset + batch_size]
            params: dict[str, Any] = {
                "system_id": system_id,
                "enclosure_id": enclosure_id,
            }
            if force_fresh:
                params["fresh"] = "true"
            payload = await self._fetch_json(
                path,
                params=params,
                method="POST",
                body=json.dumps({"slots": chunk}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                timeout_seconds=self._smart_request_timeout_seconds(force_fresh=force_fresh),
                fresh_read=force_fresh,
            )
            for item in payload.get("summaries", []):
                try:
                    slot_number = int(item.get("slot"))
                except (TypeError, ValueError):
                    continue
                summary = item.get("summary")
                if isinstance(summary, dict):
                    summaries[slot_number] = summary
        return summaries

    def _smart_request_timeout_seconds(self, *, force_fresh: bool) -> int:
        if force_fresh:
            return self._fresh_request_timeout_seconds()
        if self.current_collection_kind == "background" and self.last_success_at is None:
            # After a restart the main UI may have no SMART readings saved yet
            # and must ask the disks. The short limit then failed the first pass.
            return self.settings.request_timeout_seconds
        return min(self.settings.request_timeout_seconds, CACHED_SMART_REQUEST_TIMEOUT_SECONDS)

    def _fresh_request_timeout_seconds(self) -> int:
        # Fresh SMART batches and forced enumeration wait on the appliance
        # itself; a large CORE system can take over a minute (#1168). The
        # generic timeout only ever raises this deadline, never lowers it.
        return max(self.settings.fresh_request_timeout_seconds, self.settings.request_timeout_seconds)

    _fresh_read_key = staticmethod(fresh_read_key)

    def _abandoned_fresh_read_age(self, key: tuple[Any, ...]) -> float | None:
        """Seconds since a fresh read of this scope timed out, while it is held."""
        now = time.monotonic()
        with self._abandoned_fresh_reads_lock:
            entry = self._abandoned_fresh_reads.get(key)
            if entry is None:
                return None
            abandoned_at, hold_until = entry
            if now >= hold_until:
                del self._abandoned_fresh_reads[key]
                return None
            return max(0.0, now - abandoned_at)

    def _note_fresh_read_outcome(self, key: tuple[Any, ...], *, timed_out: bool) -> None:
        with self._abandoned_fresh_reads_lock:
            if timed_out:
                # The main UI keeps working after we stop waiting. Give it one
                # more fresh deadline before asking the same scope again.
                now = time.monotonic()
                self._abandoned_fresh_reads[key] = (now, now + self._fresh_request_timeout_seconds())
            else:
                self._abandoned_fresh_reads.pop(key, None)

    async def _fetch_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        method: str = "GET",
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout_seconds: int | None = None,
        fresh_read: bool = False,
    ) -> dict[str, Any]:
        self._raise_if_stopping()
        fresh_key = self._fresh_read_key(path, params or {}) if fresh_read else None
        if fresh_key is not None:
            held_for = self._abandoned_fresh_read_age(fresh_key)
            if held_for is not None:
                raise HistorySourceError.timeout(
                    f"{method} {path} skipped: the previous fresh read for this scope timed out "
                    f"{held_for:.0f}s ago and may still be running",
                    timeout_seconds=timeout_seconds or self._fresh_request_timeout_seconds(),
                )
        retried_busy = False
        while True:
            try:
                payload = await asyncio.to_thread(
                    self._fetch_json_sync, path, params or {}, method, body, headers or {}, timeout_seconds,
                )
                break
            except HistorySourceError as exc:
                if fresh_key is not None and exc.kind == "source_timeout":
                    self._note_fresh_read_outcome(fresh_key, timed_out=True)
                delay = exc.retry_after_seconds
                if retried_busy or delay is None or delay > INVENTORY_BUSY_MAX_WAIT_SECONDS:
                    raise
            finally:
                # Finish the in-flight request, but do not treat shutdown as a source failure.
                self._raise_if_stopping()
            retried_busy = True
            await asyncio.sleep(delay)
        if fresh_key is not None:
            self._note_fresh_read_outcome(fresh_key, timed_out=False)
        return payload

    def _fetch_json_sync(
        self,
        path: str,
        params: dict[str, Any],
        method: str,
        body: bytes | None,
        headers: dict[str, str],
        timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
        self._raise_if_stopping()
        filtered_params = {key: value for key, value in params.items() if value not in {None, ""}}
        query = urllib.parse.urlencode(filtered_params, doseq=True)
        url = f"{self.settings.source_base_url.rstrip('/')}{path}"
        if query:
            url = f"{url}?{query}"

        request = urllib.request.Request(
            url,
            data=body,
            method=method,
            headers=request_id_headers(headers),
        )
        request_timeout_seconds = timeout_seconds or self.settings.request_timeout_seconds
        try:
            with self._opener.open(request, timeout=request_timeout_seconds) as response:
                payload = json.loads(_read_source_body(response, method, url))
        except urllib.error.HTTPError as exc:
            with exc:
                detail = _read_source_body(exc, method, url).decode("utf-8", errors="replace")
            failure = HistorySourceError.rejected(
                f"{method} {url} failed with HTTP {exc.code}: {detail}",
                status_code=exc.code,
                retry_after=exc.headers.get("Retry-After") if method == "GET" and path == "/api/inventory" else None,
            )
            if method == "GET" and path == "/api/inventory" and not (params.get("system_id") or params.get("enclosure_id")):
                failure.read_unavailable_registry(detail)
            raise failure from exc
        except urllib.error.URLError as exc:
            raise HistorySourceError.unreachable(f"{method} {url} failed: {exc.reason}") from exc
        except TimeoutError as exc:
            raise HistorySourceError.timeout(
                f"{method} {url} timed out after {request_timeout_seconds}s",
                timeout_seconds=request_timeout_seconds,
            ) from exc
        except json.JSONDecodeError as exc:
            raise HistorySourceError.bad_payload(
                f"{method} {url} returned invalid JSON: {exc}"
            ) from exc

        if isinstance(payload, dict) and payload.get("ok") is False:
            raise HistorySourceError.error_reply(
                str(payload.get("detail") or f"{method} {url} returned an application error.")
            )
        if not isinstance(payload, dict):
            raise HistorySourceError.bad_payload(f"{method} {url} returned a non-object JSON payload.")
        return payload

    _interval_due = staticmethod(interval_due)
