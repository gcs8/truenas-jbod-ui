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
import logging
import math
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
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

logger = logging.getLogger(__name__)

SMART_FAILURE_STATUSES = {
    "BAD",
    "CRITICAL",
    "FAIL",
    "FAILED",
    "FAILING",
    "FAULT",
    "OFFLINE",
}
# The healthy words of the main page (app.js). Every other word is no result.
SMART_HEALTHY_STATUSES = {"PASSED", "PASS", "OK", "HEALTHY"}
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
    # Only the predictive error count said so; then a count of 0 ends it, too.
    predictive_only: bool = False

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


def _strong_ids(disk: FailedDisk | SlotStateRecord) -> dict[str, str]:
    """The identifiers that can prove which disk it is, by kind.

    An ID without a known kind can be a device name, and one that contains the
    serial number (``ata-MODEL_SERIAL``) proves no more than the serial number.
    """
    serial = (normalize_text(disk.serial) or "").casefold()
    ids = {"lun": disk.logical_unit_id, "sas": disk.sas_address}
    if disk.persistent_id_label:
        ids[f"id {disk.persistent_id_label}"] = disk.gptid
    return {
        kind: value.casefold() for kind, text in ids.items()
        if (value := normalize_text(text)) and not (serial and serial in value.casefold())
    }


def _same_disk(one: FailedDisk | SlotStateRecord, other: FailedDisk | SlotStateRecord) -> bool | None:
    """True if a strong identifier matches, False if one contradicts, None if that can't be told.

    Serial number and model alone never prove it (docs/DESIGN_RULES.md, #987).
    """
    old, new = ((normalize_text(disk.serial) or "").casefold() for disk in (one, other))
    # Two tools can cut or pad one serial number differently.
    if old and new and not old.startswith(new) and not new.startswith(old):
        return False
    ids, others = _strong_ids(one), _strong_ids(other)
    # A SATA disk shows its bay's SAS address, and a SAS disk has one for each port: only a match counts.
    answers = {ids[kind] == others[kind] for kind in ids.keys() & others.keys() - {"sas"}}
    if not answers and "sas" in ids and ids["sas"] == others.get("sas"):
        return True
    return answers.pop() if len(answers) == 1 else None


class _DiskIndex:
    """Finds the records that hold the same disk without comparing every pair."""

    def __init__(self) -> None:
        self._by_id: dict[tuple[str, str], list[tuple[Any, bool]]] = {}

    def add(self, disk: FailedDisk | SlotStateRecord, conclusive: bool = True) -> None:
        for key in _strong_ids(disk).items():
            self._by_id.setdefault(key, []).append((disk, conclusive))

    def knows(self, disk: FailedDisk) -> bool:
        return any(
            (conclusive or disk.predictive_only) and _same_disk(disk, other)
            for key in _strong_ids(disk).items() for other, conclusive in self._by_id.get(key, ())
        )


@dataclass(slots=True)
class PassReading:
    """What one collection pass really read."""

    failed: dict[Bay, FailedDisk] = field(default_factory=dict)
    # False: only the predictive error count was read, and it is 0.
    healthy: dict[Bay, tuple[SlotStateRecord, bool]] = field(default_factory=dict)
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
        status = (normalize_text(summary.get("smart_health_status")) or "").upper()
        errors = summary.get("predictive_errors")
        if smart_summary_indicates_failure(summary):
            self.failed[bay] = FailedDisk(*bay, observed_at, *(getattr(record, name) for name in _TEXT_FIELDS),
                                          predictive_only=status not in SMART_FAILURE_STATUSES)
        elif status in SMART_HEALTHY_STATUSES or errors == 0 and not isinstance(errors, bool):
            self.healthy[bay] = record, status in SMART_HEALTHY_STATUSES


def _age(disk: FailedDisk) -> tuple[datetime, Bay]:
    return history_utc_instant(disk.read_at) or datetime.min.replace(tzinfo=timezone.utc), disk.bay


class FailedDiskMemory:
    """The failed disks of this database, oldest reading first. Every pass reads and saves them."""

    def __init__(self, store: Any) -> None:
        self._store = store
        self._known: list[FailedDisk] | None = None
        self.not_read: str | None = None  # Why the lookup at the start gave nothing.
        # What the last full SMART pass or a later one read as failed. Every other row is an old result.
        self._current: set[FailedDisk] = set()

    @property
    def disks(self) -> list[FailedDisk]:
        return list(self._known or ())

    def load(self) -> None:
        """Read the rows again: another copy of History or a restore can have changed them."""
        self._known = None
        with self._store._read_connection() as connection:
            rows = connection.execute(
                "SELECT name, backup_at FROM history_maintenance_state WHERE name >= ? AND name < ?", _STATE_RANGE,
            ).fetchall()
        known: list[FailedDisk] = []
        for name, read_at in rows if isinstance(rows, list) else ():
            try:
                disk = FailedDisk(read_at=str(read_at), **json.loads(name[len(_STATE_PREFIX):]))
                known.append(replace(disk, slot=int(disk.slot)))
            except (TypeError, ValueError):
                continue  # Not written by this code; the next save removes it.
        self._known = sorted(known, key=_age)

    def try_load(self) -> bool:
        """The lookup at the start. It must not stop History; the next pass repeats it."""
        try:
            self.load()
        except Exception:  # noqa: BLE001 - whatever failed, the disks were not read.
            logger.warning("Could not look up the failed disks yet.", exc_info=True)
            self.not_read = "Failed disks: not read. History could not look them up in its database."
            return False
        return True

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
        self.load()  # A pass can take minutes, and a restore does not wait for it.
        listed = {(scope.system_id, scope.enclosure_id or "") for scope in scopes}
        listed |= {(entry["system_id"], entry["enclosure_id"] or "") for entry in unreadable}
        # Storage views are read when StorCLI is missing, but not after any other failure.
        unread_systems = {entry["system_id"] for entry in unreadable} | {
            scope.system_id for scope, reason in zip(scopes, skip_reasons, strict=True)
            if reason not in (None, "storcli_missing")
        }
        # What this pass knows about a disk replaces its rows from other bays, shelves and systems.
        news = _DiskIndex()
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
            bay = (*enclosure, disk.slot)
            if enclosure in reading.bays:
                record = reading.bays[enclosure].get(disk.slot)
                if record is None:
                    ended = enclosure not in reading.partial
                else:
                    occupancy = slot_occupancy(record)
                    ended = (
                        occupancy == "empty"
                        or bay in reading.healthy and (reading.healthy[bay][1] or disk.predictive_only)
                        or occupancy == "present" and _same_disk(disk, record) is False
                    )
                if ended:
                    # Another system that shares the shelf need not answer. A view is only a list of disks.
                    if not disk.in_storage_view:
                        news.add(disk)
                    continue
            if bay not in reading.failed:
                left.append(disk)
            elif not disk.predictive_only:
                # Predictive errors now don't take back what SMART said before.
                reading.failed[bay] = replace(reading.failed[bay], predictive_only=False)
        for record, conclusive in reading.healthy.values():
            news.add(record, conclusive)
        for disk in reading.failed.values():
            if not disk.in_storage_view:
                news.add(disk, not disk.predictive_only)
        known = sorted([*reading.failed.values(), *(disk for disk in left if not news.knows(disk))], key=_age)
        if known != self._known:
            self._store._execute_write(lambda connection: self._save(connection, known))
        self._known = known
        self._current.update(reading.failed.values())

    def _new_name(self, enclosure: Enclosure, reading: PassReading) -> Enclosure:
        """The new ID of an enclosure, if most of its other disks are in the same bays there.

        One disk is not enough. It can have been moved out of a shelf that is off.
        """
        failed = {disk.slot for disk in self._known or () if disk.enclosure == enclosure}
        recorded = {
            slot: record for slot, record in self._store.get_slot_states(enclosure[0], enclosure[1] or None).items()
            if slot not in failed and slot_occupancy(record) == "present" and _strong_ids(record)
        }
        for (system_id, enclosure_key), bays in reading.bays.items():
            if system_id != enclosure[0] or enclosure_key.startswith(STORAGE_VIEW_SCOPE_PREFIX):
                continue
            same = sum(slot in bays and _same_disk(record, bays[slot]) is True for slot, record in recorded.items())
            if same > 1 and 2 * same > len(recorded):
                return system_id, enclosure_key
        return enclosure

    @staticmethod
    def _save(connection: sqlite3.Connection, disks: list[FailedDisk]) -> None:
        connection.execute("DELETE FROM history_maintenance_state WHERE name >= ? AND name < ?", _STATE_RANGE)
        fields = ("system_id", "enclosure_key", "slot", *_TEXT_FIELDS, "predictive_only")
        connection.executemany(
            "INSERT INTO history_maintenance_state (name, backup_at, state) VALUES (?, ?, 'ready')",
            [(_STATE_PREFIX + json.dumps({name: getattr(disk, name) for name in fields}), disk.read_at)
             for disk in disks],
        )

    def summary(self) -> tuple[int | None, int, str | None]:
        """Failed disks, how many of them are old results, and when the oldest was read.

        A disk that two bays show counts once, with its newest reading. The
        count is None while the database was not read.
        """
        if self._known is None:
            return None, 0, None
        seen = _DiskIndex()
        count, old = 0, []
        for disk in reversed(self._known):
            if not seen.knows(disk):
                count += 1
                if disk not in self._current:
                    old.append(disk.read_at)
            seen.add(disk)
        return count, len(old), old[-1] if old else None
