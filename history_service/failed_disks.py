"""The disks that SMART last reported as failed, across passes and restarts (#2063).

One row in ``history_maintenance_state`` is one failed disk: its identifiers and
where it was seen last in ``name``, the time of the reading in ``backup_at``. It
ends when that disk is read healthy anywhere, or when every place where it was
seen last was read and no longer holds it. Not reading something changes nothing.

A storage view is only a list of disks, never a place. A disk without a usable
identity belongs to its bay; if only a view shows it, it is not saved.
Older releases ignore rows whose name they do not know.
"""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from itertools import combinations
from typing import Any, Literal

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
# The healthy words of the main page (app.js), and StorCLI's for a disk that its
# controller calls good. Every other word is no clear result and ends no failure.
SMART_HEALTHY_STATUSES = {"PASSED", "PASS", "OK", "HEALTHY"}
SMART_ENDING_STATUSES = SMART_HEALTHY_STATUSES | {"UGOOD", "GHS", "DHS"}
_STATE_PREFIX = "failed_disk:"
_STATE_RANGE = (_STATE_PREFIX, "failed_disk;")  # ";" follows ":", so this is every name with the prefix.
_ID_FIELDS = ("serial", "model", "persistent_id_label", "gptid", "logical_unit_id", "sas_address")
# These belong to the hardware, so a different one is a different disk. Partition IDs change with the disk's use.
_HARDWARE_IDS = {"LUN", "WWN", "EUI64", "Serial/LUN ID"}
_BARE_WWN = re.compile(r"(?:wwn-|naa\.|eui\.)?(?:0x)?([0-9a-f]{16}(?:[0-9a-f]{16})?)")

Bay = tuple[str, str, int]  # System, enclosure or storage view, slot.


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
    places: tuple[Bay, ...]  # Where the last pass that saw it saw it.
    read_at: str
    serial: str | None = None
    model: str | None = None
    persistent_id_label: str | None = None
    gptid: str | None = None
    logical_unit_id: str | None = None
    sas_address: str | None = None
    # Only the predictive error count said so; then a count of 0 ends it, too.
    predictive_only: bool = True

    system_id = property(lambda self: self.places[0][0])
    enclosure_key = property(lambda self: self.places[0][1])
    slot = property(lambda self: self.places[0][2])
    disk_identity_key = property(lambda self: build_disk_identity_key(self.serial, self.persistent_id_label, self.gptid))

    @property
    def has_a_name(self) -> bool:
        return bool(self.serial or _ids(self))


def _in_view(bay: Bay) -> bool:
    return bay[1].startswith(STORAGE_VIEW_SCOPE_PREFIX)


def _text(value: str | None) -> str:
    return (normalize_text(value) or "").casefold()


def _ids(disk: FailedDisk | SlotStateRecord) -> dict[str, str]:
    """The identifiers that can prove which disk it is, by kind."""
    serial, label, value = _text(disk.serial), disk.persistent_id_label, _text(disk.gptid)
    if label in (None, "WWN") and value != serial and (wwn := _BARE_WWN.fullmatch(value)):
        label, value = "WWN", wwn[1]  # Linux gives it without a label.
    ids = {"LUN": _text(disk.logical_unit_id)}
    if label and not (label == "Disk ID" and serial in value):  # ``ata-MODEL_SERIAL`` only repeats the serial number.
        ids[label] = value
    if serial and _text(disk.sas_address):  # A SATA disk shows its bay's address, and the next disk there the same one.
        ids["SAS"] = f"{serial} {_text(disk.sas_address)}"
    return {kind: value for kind, value in ids.items() if value}


def _compare(one: FailedDisk | SlotStateRecord,
             other: FailedDisk | SlotStateRecord) -> Literal["same", "serial", "other"] | None:
    """Whether two records are one disk. None: that can't be told.

    ``serial``: only serial number and model match. That proves it only within a
    system without a second disk of that serial number (#987).
    """
    serial, other_serial = _text(one.serial), _text(other.serial)
    ids, others = _ids(one), _ids(other)
    equal = {kind for kind in ids.keys() & others.keys() if ids[kind] == others[kind]}
    contradicted = (ids.keys() & others.keys() & _HARDWARE_IDS) - equal
    if contradicted or serial and other_serial and serial != other_serial:
        return None if equal & _HARDWARE_IDS else "other"
    if equal:
        return "same"
    return "serial" if serial and serial == other_serial and _text(one.model) == _text(other.model) else None


def _sources_answered(scope: ScopeSnapshot) -> bool:
    sources = scope.snapshot.get("sources")
    return not isinstance(sources, Mapping) or all(
        source.get("ok") or not source.get("enabled") or source.get("required_ok") is True
        for source in sources.values() if isinstance(source, Mapping)
    )


def _two_places(one: Bay, two: Bay) -> bool:
    """Whether they can't be one disk. A bay and a view's entry can, and so can the entries of two views."""
    return one != two and (not _in_view(one) and not _in_view(two) or one[:2] == two[:2])


@dataclass(slots=True)
class PassReading:
    """What one collection pass really read, and which failed disks are left after it."""

    observed_at: str
    recorded: dict[tuple[str, str], set[Bay]]  # The bays of a system and serial number before this pass.
    listed: set[tuple[str, str]] = field(default_factory=set)  # The enclosures and views that exist now.
    bays: dict[Bay, SlotStateRecord] = field(default_factory=dict)
    # True: only the predictive error count said so, and no health word.
    failed: dict[Bay, bool] = field(default_factory=dict)
    healthy: dict[Bay, bool] = field(default_factory=dict)
    whole_systems: set[str] = field(default_factory=set)  # Everything in them was read.
    by_id: dict[tuple[str, str], list[Bay]] = field(default_factory=dict)
    by_serial: dict[tuple[str, str], list[Bay]] = field(default_factory=dict)
    claimed: set[Bay] = field(default_factory=set)  # The disk in this bay is one of the failed disks.

    def add_bays(self, records: Iterable[SlotStateRecord]) -> None:
        self.bays.update({(record.system_id, record.enclosure_key, record.slot): record for record in records})

    def add_smart(self, record: SlotStateRecord, summary: dict[str, Any]) -> None:
        bay = (record.system_id, record.enclosure_key, record.slot)
        status = (normalize_text(summary.get("smart_health_status")) or "").upper()
        errors = summary.get("predictive_errors")
        if smart_summary_indicates_failure(summary):
            self.failed[bay] = status not in SMART_FAILURE_STATUSES
        elif status in SMART_ENDING_STATUSES or errors == 0 and not isinstance(errors, bool):
            self.healthy[bay] = status not in SMART_ENDING_STATUSES

    def apply(self, known: list[FailedDisk], unnamed: list[FailedDisk]) -> tuple[list[FailedDisk], list[FailedDisk]]:
        """Both lists after this pass. ``unnamed``: only a view shows the disk, and nothing tells which one it is."""
        for bay, record in self.bays.items():
            if slot_occupancy(record) == "present":
                for key in _ids(record).items():
                    self.by_id.setdefault(key, []).append(bay)
                self.by_serial.setdefault((bay[0], _text(record.serial)), []).append(bay)
        left = [self._reread(disk) for disk in sorted(known, key=lambda disk: not disk.has_a_name)]
        unnamed_now = []
        for bay in sorted(self.failed, key=_in_view):
            if bay not in self.claimed:
                disk = FailedDisk((bay,), self.observed_at, *(getattr(self.bays[bay], name) for name in _ID_FIELDS),
                                  predictive_only=self.failed[bay])
                usable = _ids(disk) or disk.serial and not self._has_a_twin(disk, bay[0])
                if usable or not _in_view(bay):
                    left.append(self._reread(disk))
                else:
                    unnamed_now.append(disk)
        left = [disk for disk in left if disk]
        # They stay until such a disk is read again, or everything in their system gave a result.
        settled = {disk.system_id for disk in unnamed_now} | self.whole_systems - {
            bay[0] for bay, record in self.bays.items()
            if slot_occupancy(record) != "empty" and bay not in self.failed and bay not in self.healthy
        }
        unnamed_now = [disk for disk in unnamed_now if not any(  # The view can list a disk that already counts.
            disk.system_id == other.system_id and _compare(disk, other) in ("same", "serial") for other in left)]
        return left, unnamed_now + [disk for disk in unnamed if disk.system_id not in settled]

    def _reread(self, disk: FailedDisk) -> FailedDisk | None:
        """One failed disk after this pass, or None if its failure ended."""
        serial, systems = _text(disk.serial), {bay[0] for bay in disk.places}
        candidates = [bay for key in _ids(disk).items() for bay in self.by_id.get(key, ())]
        if serial:
            candidates += [bay for system in systems if not self._has_a_twin(disk, system)
                           for bay in self.by_serial.get((system, serial), ())]
        seen = [bay for bay in dict.fromkeys(candidates) if _compare(disk, self.bays[bay]) in ("same", "serial")]
        if not seen:
            # A failed disk that could be this one, in its bay or anywhere in the views of its system, is this one.
            seen = [bay for bay in self.failed if (bay in disk.places or bay[0] == disk.system_id and _in_view(bay)
                                                   and _in_view(disk.places[0]))
                    and bay not in self.claimed and _compare(disk, self.bays[bay]) != "other"][:1]
            if seen and not disk.has_a_name and disk.read_at != self.observed_at:
                self.failed[seen[0]] = self.failed[seen[0]] and disk.predictive_only
                return None  # The new reading takes its place. It can have a name.
        left = tuple(bay for bay in disk.places if not self._gone(disk, bay))
        if not seen:
            return replace(disk, places=left) if left else None
        self.claimed.update(seen)
        if failed := [self.failed[bay] for bay in seen if bay in self.failed]:
            disk = replace(disk, read_at=self.observed_at, predictive_only=disk.predictive_only and all(failed))
        elif any(self._ends(disk, bay) for bay in seen):
            return None
        # A disk that only a view shows can still be in its unread bay.
        places = [bay for bay in seen if not _in_view(bay)] or [
            bay for bay in left if not _in_view(bay) and bay[0] in {place[0] for place in seen}] or seen
        return replace(disk, places=tuple(places))

    def _has_a_twin(self, disk: FailedDisk, system: str) -> bool:
        """Whether two disks with this serial number are known in the system. Then it proves nothing (#987)."""
        before = self.recorded.get((system, _text(disk.serial)), set())
        # A bay that lost its disk's serial number still held it.
        before = before | (self.recorded.get((system, ""), set()) & set(disk.places))
        return any(_two_places(one, two) for bays in (
            self.by_serial.get((system, _text(disk.serial)), ()), [bay for bay in before if bay[:2] in self.listed],
        ) for one, two in combinations(bays, 2))

    def _gone(self, disk: FailedDisk, bay: Bay) -> bool:
        """Whether this pass proves that the failed disk is not in this place. A view stands for its whole system."""
        if _in_view(bay):
            return bay[0] in self.whole_systems and all(
                self._answers(disk, other) for other in self.bays if other[0] == bay[0])
        if bay not in self.bays:
            return bay[0] in self.whole_systems and any(bay[:2] == other[:2] for other in self.bays)
        return self._answers(disk, bay) or bay in self.claimed

    def _answers(self, disk: FailedDisk, bay: Bay) -> bool:
        occupancy = slot_occupancy(self.bays[bay])
        return occupancy == "empty" or occupancy == "present" and (
            self._ends(disk, bay) or _compare(disk, self.bays[bay]) == "other")

    def _ends(self, disk: FailedDisk, bay: Bay) -> bool:
        return bay in self.healthy and (disk.predictive_only or not self.healthy[bay])


def _age(disk: FailedDisk) -> tuple[datetime, tuple[Bay, ...]]:
    return history_utc_instant(disk.read_at) or datetime.min.replace(tzinfo=timezone.utc), disk.places


class FailedDiskMemory:
    """The failed disks of this database, oldest reading first. Every pass reads and saves them."""

    def __init__(self, store: Any) -> None:
        self._store = store
        self._known: list[FailedDisk] | None = None
        self._unnamed: list[FailedDisk] = []  # See ``PassReading.apply``. They are not saved.
        self.not_read: str | None = None  # Why the lookup at the start gave nothing.
        # The times of the last full SMART pass and later ones. Every other result is old.
        self._current: set[str] = set()

    @property
    def disks(self) -> list[FailedDisk]:
        return [*(self._known or ()), *self._unnamed]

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
                fields = json.loads(name[len(_STATE_PREFIX):])
                places = tuple((str(system), str(enclosure), int(slot)) for system, enclosure, slot in fields.pop("places"))
                if places:
                    known.append(FailedDisk(places, str(read_at), **fields))
            except (AttributeError, KeyError, TypeError, ValueError):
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

    def begin_pass(self, observed_at: str, *, full: bool) -> PassReading:
        self.load()
        if full:
            self._current = set()
        recorded: dict[tuple[str, str], set[Bay]] = {}
        with self._store._read_connection() as connection:
            for system_id, enclosure_key, slot, serial in connection.execute(
                "SELECT system_id, enclosure_key, slot, serial FROM slot_state_current WHERE present",
            ).fetchall():
                recorded.setdefault((system_id, _text(serial)), set()).add((system_id, enclosure_key, slot))
        return PassReading(observed_at, recorded)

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
        self._current.add(reading.observed_at)
        if not self.disks and not reading.failed:
            return
        reading.listed = {(scope.system_id, scope.enclosure_id or "") for scope in scopes} | {
            (entry["system_id"], entry["enclosure_id"] or "") for entry in unreadable}
        if not root_only:
            reading.whole_systems = {scope.system_id for scope in scopes} - {entry["system_id"] for entry in unreadable} - {
                scope.system_id for scope, reason in zip(scopes, skip_reasons, strict=True)
                if reason or not _sources_answered(scope)
            }
        known, unnamed = ([
            replace(disk, places=places) for disk in disks
            if (places := tuple(bay for bay in disk.places if configured is None or bay[0] in configured))
        ] for disks in (self._known or [], self._unnamed))
        known, self._unnamed = reading.apply(known, unnamed)
        known.sort(key=_age)
        if known != self._known:
            self._store._execute_write(lambda connection: self._save(connection, known))
        self._known = known

    @staticmethod
    def _save(connection: sqlite3.Connection, disks: list[FailedDisk]) -> None:
        connection.execute("DELETE FROM history_maintenance_state WHERE name >= ? AND name < ?", _STATE_RANGE)
        connection.executemany(
            "INSERT OR REPLACE INTO history_maintenance_state (name, backup_at, state) VALUES (?, ?, 'ready')",
            [(_STATE_PREFIX + json.dumps({name: value for name, value in asdict(disk).items() if name != "read_at"}),
              disk.read_at) for disk in disks],
        )

    def summary(self) -> tuple[int | None, int, str | None]:
        """Failed disks, how many of them are old results, and when the oldest was read.

        Records that main counted as one disk, by serial number and persistent ID,
        count once with the newest reading. None: the database was not read.
        """
        if self._known is None:
            return None, 0, None
        disks = {}
        for disk in sorted(self.disks, key=_age):
            key = smart_evidence_disk_key(disk)
            disks[disk if key.startswith("slot\x1f") else key] = disk
        old = [disk for disk in disks.values() if disk.read_at not in self._current]
        return len(disks), len(old), min(old, key=_age).read_at if old else None
