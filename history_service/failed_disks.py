"""Which disks SMART last reported as failed, across passes and restarts (#2063).

A disk stays failed until it is read healthy, or its bay is read and is empty
or holds another disk. Not reading the bay, the shelf or the host says nothing.

Each failed bay is one row in ``history_maintenance_state``: the bay and the
disk's identifiers in ``name``, the time of the reading in ``backup_at``. The
bay rows cannot hold it, because a bay that loses its disk's serial number
overwrites them. Older releases ignore rows whose name they do not know.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from history_service.domain import (
    SlotStateRecord,
    build_disk_identity_key,
    history_utc_instant,
    normalize_text,
    slot_occupancy,
)
from history_service.scope_enumeration import STORAGE_VIEW_SCOPE_PREFIX, ScopeSnapshot

SMART_FAILURE_STATUSES = {
    "BAD",
    "CRITICAL",
    "FAIL",
    "FAILED",
    "FAILING",
    "FAULT",
    "OFFLINE",
}
# An answer that names no result does not make a failed disk healthy.
_NO_RESULT_STATUSES = {"UNKNOWN", "N/A", "NONE", "NOT AVAILABLE", "UNAVAILABLE", "DISABLED", "SMART DISABLED"}
_STATE_PREFIX = "failed_disk:"
_STATE_RANGE = (_STATE_PREFIX, "failed_disk;")  # ";" follows ":", so this is every name with the prefix.
_TEXT_FIELDS = ("serial", "model", "persistent_id_label", "gptid", "logical_unit_id", "sas_address")

Enclosure = tuple[str, str]
Bay = tuple[str, str, int]


def smart_evidence_disk_key(record: Any) -> str:
    if record.disk_identity_key:
        return record.disk_identity_key
    serial = (normalize_text(record.serial) or "").casefold()
    logical_unit_id = (normalize_text(record.logical_unit_id) or "").casefold()
    sas_address = (normalize_text(record.sas_address) or "").casefold()
    if serial and logical_unit_id:
        return "\x1f".join(("logical-unit", serial, logical_unit_id))
    if serial and sas_address:
        return "\x1f".join(("sas", serial, sas_address))
    return "\x1f".join(("slot", record.system_id, record.enclosure_key, str(record.slot)))


def smart_summary_has_failure_health_evidence(summary: dict[str, Any]) -> bool:
    if normalize_text(summary.get("smart_health_status")):
        return True
    predictive_errors = summary.get("predictive_errors")
    if isinstance(predictive_errors, bool):
        return False
    # An integer is always finite; converting a huge one to float would raise.
    return isinstance(predictive_errors, int) or (
        isinstance(predictive_errors, float) and math.isfinite(predictive_errors)
    )


def smart_summary_indicates_failure(summary: dict[str, Any]) -> bool:
    health_status = (normalize_text(summary.get("smart_health_status")) or "").upper()
    predictive_errors = summary.get("predictive_errors")
    has_predictive_errors = (
        isinstance(predictive_errors, int | float)
        and not isinstance(predictive_errors, bool)
        and predictive_errors > 0
    )
    return health_status in SMART_FAILURE_STATUSES or has_predictive_errors


def old_failures_notice(count: object, read_at: object) -> str | None:
    """Say that failed disks were not read again, worded like the inventory's own notice."""
    if not isinstance(count, int) or count < 1:
        return None
    instant = history_utc_instant(read_at)
    stamp = instant.strftime("%Y-%m-%d %H:%M:%S UTC") if instant else "an unknown time"
    if count == 1:
        return f"1 failed disk has not been read again. This view keeps the result read at {stamp}."
    return f"{count} failed disks have not been read again. This view keeps the results, the oldest read at {stamp}."


@dataclass(frozen=True, slots=True)
class FailedDisk:
    system_id: str
    enclosure_key: str
    slot: int
    read_at: str
    serial: str | None = None
    model: str | None = None
    persistent_id_label: str | None = None
    gptid: str | None = None
    logical_unit_id: str | None = None
    sas_address: str | None = None

    @property
    def bay(self) -> Bay:
        return (self.system_id, self.enclosure_key, self.slot)

    @property
    def enclosure(self) -> Enclosure:
        return (self.system_id, self.enclosure_key)

    @property
    def in_storage_view(self) -> bool:
        return self.enclosure_key.startswith(STORAGE_VIEW_SCOPE_PREFIX)

    @property
    def disk_identity_key(self) -> str | None:
        return build_disk_identity_key(self.serial, self.persistent_id_label, self.gptid)


def _disk_ids(disk: FailedDisk | SlotStateRecord) -> frozenset[str]:
    """What proves two bays hold one disk: its serial number together with a second identifier."""
    serial = (normalize_text(disk.serial) or "").casefold()
    if not serial:
        return frozenset()
    return frozenset(
        f"{name}\x1f{serial}\x1f{value.casefold()}"
        for name in ("model", "gptid", "logical_unit_id", "sas_address")
        if (value := normalize_text(getattr(disk, name)))
    )


def _holds_another_disk(disk: FailedDisk, record: SlotStateRecord) -> bool:
    """Whether the identifiers contradict each other. A missing one contradicts nothing."""
    for name in ("serial", "logical_unit_id", "gptid"):
        if name == "gptid" and disk.persistent_id_label != record.persistent_id_label:
            continue
        old = (normalize_text(getattr(disk, name)) or "").casefold()
        new = (normalize_text(getattr(record, name)) or "").casefold()
        if old and old == new:
            return False
        # Two tools can cut or pad one serial number differently (#987): ask the next identifier then.
        if old and new and not old.startswith(new) and not new.startswith(old):
            return True
    return False


@dataclass(slots=True)
class PassReading:
    """What one collection pass really read."""

    failed: dict[Bay, FailedDisk] = field(default_factory=dict)
    healthy_bays: set[Bay] = field(default_factory=set)
    healthy_ids: set[str] = field(default_factory=set)
    bays: dict[Enclosure, dict[int, SlotStateRecord]] = field(default_factory=dict)
    # Enclosures of a host with a source that did not answer: a bay missing from the list proves nothing.
    partial: set[Enclosure] = field(default_factory=set)

    def add_bays(self, scope: ScopeSnapshot, records: Iterable[SlotStateRecord]) -> None:
        sources = scope.snapshot.get("sources")
        complete = not isinstance(sources, Mapping) or all(
            source.get("ok") or not source.get("enabled") or source.get("required_ok") is True
            for source in sources.values() if isinstance(source, Mapping)
        )
        for record in records:
            enclosure = (record.system_id, record.enclosure_key)
            self.bays.setdefault(enclosure, {})[record.slot] = record
            if not complete:
                self.partial.add(enclosure)

    def add_smart(self, record: SlotStateRecord, summary: dict[str, Any], observed_at: str) -> None:
        bay = (record.system_id, record.enclosure_key, record.slot)
        if smart_summary_indicates_failure(summary):
            self.failed[bay] = FailedDisk(*bay, observed_at, *(getattr(record, name) for name in _TEXT_FIELDS))
        elif (smart_summary_has_failure_health_evidence(summary)
              and (normalize_text(summary.get("smart_health_status")) or "").upper() not in _NO_RESULT_STATUSES):
            self.healthy_bays.add(bay)
            self.healthy_ids |= _disk_ids(record)


class FailedDiskMemory:
    """The failed disks of this database. ``load`` reads them once; every change is saved."""

    def __init__(self, store: Any) -> None:
        self._store = store
        self._known: list[FailedDisk] | None = None
        # Bays read as failed by the last full SMART pass or since. Every other one is an old result.
        self._current: set[Bay] = set()

    @property
    def disks(self) -> list[FailedDisk]:
        return list(self._known or ())

    def forget(self) -> None:
        """Another copy of History collects now: read the database again before the next pass."""
        self._known = None

    def load(self) -> None:
        if self._known is not None:
            return
        with self._store._read_connection() as connection:
            rows = connection.execute(
                "SELECT name, backup_at FROM history_maintenance_state WHERE name >= ? AND name < ?", _STATE_RANGE,
            ).fetchall()
        known: dict[Bay, FailedDisk] = {}
        for name, read_at in rows if isinstance(rows, list) else ():
            try:
                disk = FailedDisk(read_at=str(read_at), **json.loads(name[len(_STATE_PREFIX):]))
                known[disk.system_id, disk.enclosure_key, int(disk.slot)] = disk
            except (TypeError, ValueError):
                continue  # Not written by this code; the next save removes it.
        self._known, self._current = list(known.values()), set()

    def begin_pass(self, *, full: bool) -> PassReading:
        self.load()
        if full:
            self._current = set()
        return PassReading()

    def end_pass(
        self,
        reading: PassReading,
        scopes: list[ScopeSnapshot],
        skip_reasons: list[str | None],
        unreadable: list[dict[str, Any]],
        *,
        configured: set[str | None] | None,
        root_only: bool,
    ) -> None:
        """Apply what the pass read, and end the failures it answers."""
        listed = {(scope.system_id, scope.enclosure_id or "") for scope in scopes}
        listed |= {(entry["system_id"], entry["enclosure_id"] or "") for entry in unreadable}
        # Storage views are read when StorCLI is missing, but not after any other failure.
        unread_systems = {entry["system_id"] for entry in unreadable} | {
            scope.system_id for scope, reason in zip(scopes, skip_reasons, strict=True)
            if reason not in (None, "storcli_missing")
        }
        gone: set[str] = set()
        left: list[FailedDisk] = []
        renamed: dict[Enclosure, Enclosure] = {}
        for disk in self._known or ():
            if configured is not None and disk.system_id not in configured:
                continue
            enclosure = disk.enclosure
            if enclosure not in reading.bays and not root_only and enclosure not in listed:
                if disk.in_storage_view:
                    if disk.system_id not in unread_systems:
                        continue  # The view was removed from the configuration.
                else:
                    if enclosure not in renamed:
                        renamed[enclosure] = self._new_name(enclosure, reading)
                    enclosure = renamed[enclosure]
            if enclosure in reading.bays:
                record = reading.bays[enclosure].get(disk.slot)
                if record is None:
                    ended = enclosure not in reading.partial
                else:
                    occupancy = slot_occupancy(record)
                    ended = (
                        occupancy == "empty"
                        or (*enclosure, disk.slot) in reading.healthy_bays
                        or occupancy == "present" and _holds_another_disk(disk, record)
                    )
                if ended:
                    # Another system that shares the shelf need not answer. A view is only a list of disks.
                    if not disk.in_storage_view:
                        gone |= _disk_ids(disk)
                    continue
            if disk.bay not in reading.failed:
                left.append(disk)
        # A healthy reading in another bay, shelf or system is the newer reading of the same disk.
        gone |= reading.healthy_ids
        known = [*reading.failed.values(), *(disk for disk in left if gone.isdisjoint(_disk_ids(disk)))]
        if known != self._known:
            self._store._execute_write(lambda connection: self._save(connection, known))
        self._known = known
        self._current |= reading.failed.keys()

    def _new_name(self, enclosure: Enclosure, reading: PassReading) -> Enclosure:
        """The new ID of an enclosure, if most of its other disks are in the same bays there.

        One disk is not enough. It can have been moved out of a shelf that is off.
        """
        failed = {disk.slot for disk in self._known or () if disk.enclosure == enclosure}
        recorded = {
            slot: ids for slot, record in self._store.get_slot_states(enclosure[0], enclosure[1] or None).items()
            if slot not in failed and slot_occupancy(record) == "present" and (ids := _disk_ids(record))
        }
        for (system_id, enclosure_key), bays in reading.bays.items():
            if system_id != enclosure[0] or enclosure_key.startswith(STORAGE_VIEW_SCOPE_PREFIX):
                continue
            same = sum(slot in bays and not ids.isdisjoint(_disk_ids(bays[slot])) for slot, ids in recorded.items())
            if same > 1 and 2 * same > len(recorded):
                return system_id, enclosure_key
        return enclosure

    @staticmethod
    def _save(connection: sqlite3.Connection, disks: list[FailedDisk]) -> None:
        connection.execute("DELETE FROM history_maintenance_state WHERE name >= ? AND name < ?", _STATE_RANGE)
        fields = ("system_id", "enclosure_key", "slot", *_TEXT_FIELDS)
        connection.executemany(
            "INSERT INTO history_maintenance_state (name, backup_at, state) VALUES (?, ?, 'ready')",
            [(_STATE_PREFIX + json.dumps({name: getattr(disk, name) for name in fields}), disk.read_at)
             for disk in disks],
        )

    def summary(self) -> tuple[int, int, str | None] | None:
        """Failed disks, how many of them are old results, and when the oldest was read.

        A disk that two systems or a storage view also show counts once. None
        while the database was not read.
        """
        if self._known is None:
            return None
        seen: set[str] = set()
        old: list[str] = []
        count = 0
        for disk in sorted(self._known, key=lambda disk: disk.bay not in self._current):
            ids = _disk_ids(disk)
            if seen.isdisjoint(ids):
                count += 1
                if disk.bay not in self._current:
                    old.append(disk.read_at)
            seen |= ids
        epoch = datetime.min.replace(tzinfo=timezone.utc)
        return count, len(old), min(old, key=lambda at: history_utc_instant(at) or epoch, default=None)
