"""The disks that SMART last reported as failed, across passes and restarts (#2063).

One row in ``history_maintenance_state`` is one failed disk: its identifiers and
where it was seen last in ``name``, the time of the reading in ``backup_at``. It
ends when that disk is read healthy anywhere, or when every place where it was
seen last was read and no longer holds it. Not reading something changes nothing.
A storage view is only a list of disks. A disk that only a view shows is not
saved if nothing tells which one it is.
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
from typing import Any

from history_service.domain import (
    SlotStateRecord,
    build_disk_identity_key,
    ends_smart_failure,
    history_utc_instant,
    normalize_text,
    slot_occupancy,
    smart_health_result,
)
from history_service.lost_history import _look
from history_service.scope_enumeration import STORAGE_VIEW_SCOPE_PREFIX, ScopeSnapshot

logger = logging.getLogger(__name__)

_STATE_PREFIX = "failed_disk:"
_STATE_RANGE = (_STATE_PREFIX, "failed_disk;")  # ";" follows ":", so this is every name with the prefix.
_ID_FIELDS = ("serial", "model", "persistent_id_label", "gptid", "logical_unit_id", "sas_address")
# These belong to the hardware, so a different one is a different disk. Partition IDs change with the disk's use.
_HARDWARE_IDS = {"LUN", "WWN", "EUI64", "Serial/LUN ID", "Disk ID"}
_BARE_WWN = re.compile(r"(?:wwn-|naa\.|eui\.)?(?:0x)?([0-9a-f]{16}(?:[0-9a-f]{16})?)")

Bay = tuple[str, str, int]  # System, enclosure or storage view, slot.


def smart_evidence_disk_key(record: Any) -> str:
    if record.disk_identity_key:
        return record.disk_identity_key
    serial, logical_unit_id, sas_address = map(_text, (record.serial, record.logical_unit_id, record.sas_address))
    if serial and logical_unit_id:
        return "\x1f".join(("logical-unit", serial, logical_unit_id))
    if serial and sas_address:
        return "\x1f".join(("sas", serial, sas_address))
    return "\x1f".join(("slot", record.system_id, record.enclosure_key, str(record.slot)))


def smart_summary_has_failure_health_evidence(summary: dict[str, Any]) -> bool:
    errors = summary.get("predictive_errors")
    counted = isinstance(errors, int | float) and not isinstance(errors, bool) and abs(errors) < math.inf
    return counted or bool(normalize_text(summary.get("smart_health_status")))


def smart_summary_indicates_failure(summary: dict[str, Any]) -> bool:
    errors = summary.get("predictive_errors")
    return smart_health_result(normalize_text(summary.get("smart_health_status"))) == "failed" or (
        isinstance(errors, int | float) and not isinstance(errors, bool) and errors > 0
    )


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
    # Two disks have this serial number, so it proves nothing (#987). Without a better ID the record is about its bay.
    by_bay: bool = False
    # A health word said so. A failure from the predictive error count alone also ends with a count of 0.
    by_word: bool = False

    system_id = property(lambda self: self.places[0][0])
    enclosure_key = property(lambda self: self.places[0][1])
    slot = property(lambda self: self.places[0][2])
    disk_identity_key = property(
        lambda self: build_disk_identity_key(self.serial, self.persistent_id_label, self.gptid))
    has_a_name = property(lambda self: bool(_numbers(self) or _ids(self)))


def _in_view(bay: Bay) -> bool:
    return bay[1].startswith(STORAGE_VIEW_SCOPE_PREFIX)


def _text(value: str | None) -> str:
    return (normalize_text(value) or "").casefold()


def _ids(disk: FailedDisk | SlotStateRecord) -> dict[str, str]:
    """The identifiers that can prove which disk it is, by kind."""
    serial, label, value = _text(disk.serial), disk.persistent_id_label, _text(disk.gptid)
    if label in (None, "WWN") and (wwn := _BARE_WWN.fullmatch(value)):  # Linux gives it without a label.
        label, value = None if wwn[1] in serial else "WWN", wwn[1]
    ids = {"LUN": _text(disk.logical_unit_id)}
    # ``ata-MODEL_SERIAL`` only repeats the serial number.
    if label and not (label == "Disk ID" and ("_" in value or serial and serial in value)):
        ids[label] = value
    if serial and _text(disk.sas_address):  # A SATA disk shows its bay's address, and the next disk there the same one.
        ids["SAS"] = _text(disk.sas_address)
    return {kind: value for kind, value in ids.items() if value}


def _link(disk: FailedDisk | SlotStateRecord) -> str:
    return _text(disk.gptid) if disk.persistent_id_label == "Disk ID" else ""


def _numbers(disk: FailedDisk | SlotStateRecord) -> set[str]:
    """What two disks can share: the serial number, and the link name that can stand in for it."""
    return {number for number in (_text(disk.serial), _link(disk)) if number}


def _compare(one: FailedDisk | SlotStateRecord, other: FailedDisk | SlotStateRecord) -> str | None:
    """"same" disk, "other" disk, or "serial" if only serial number and model match. None: that can't be told."""
    serial, other_serial = _text(one.serial), _text(other.serial)
    if not (serial and other_serial) and _link(one) and _link(other):
        serial, other_serial = _link(one), _link(other)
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


def _are_two_disks(bays: Iterable[Bay], records: Mapping[Bay, FailedDisk | SlotStateRecord]) -> bool:
    """Two shelves can show the same hardware. A view can repeat a bay without a hardware ID."""
    for one, two in combinations(bays, 2):
        if one[:2] == two[:2]:
            return True
        if _in_view(one) or _in_view(two):
            continue
        a, b = records[one], records[two]
        if not (_ids(a).keys() & _ids(b).keys() & _HARDWARE_IDS) or _compare(a, b) != "same":
            return True
    return False


@dataclass(slots=True)
class PassReading:
    """What one collection pass really read, and which failed disks are left after it."""

    observed_at: str
    shared: set[tuple[str, str]]  # A system and a serial number that two of its disks have, as one pass read both.
    listed: set[tuple[str, str]] = field(default_factory=set)  # The enclosures and views that exist now.
    bays: dict[Bay, SlotStateRecord] = field(default_factory=dict)
    # True: a health word said so. False: only the predictive error count did.
    failed: dict[Bay, bool] = field(default_factory=dict)
    healthy: dict[Bay, bool] = field(default_factory=dict)
    whole_systems: set[str] = field(default_factory=set)  # Everything in them was read.
    by_key: dict[tuple[str, str], list[Bay]] = field(default_factory=dict)  # By identifier, or system and number.
    claimed: set[Bay] = field(default_factory=set)  # The disk in this bay is one of the failed disks.

    def add_bays(self, records: Iterable[SlotStateRecord]) -> None:
        self.bays.update({(record.system_id, record.enclosure_key, record.slot): record for record in records})

    def add_smart(self, record: SlotStateRecord, summary: dict[str, Any]) -> None:
        bay = (record.system_id, record.enclosure_key, record.slot)
        status, errors = normalize_text(summary.get("smart_health_status")), summary.get("predictive_errors")
        if smart_summary_indicates_failure(summary):  # It outweighs a healthy reading of the same pass.
            self.failed[bay] = self.failed.get(bay, False) or smart_health_result(status) == "failed"
            self.healthy.pop(bay, None)
        elif bay in self.failed:
            return
        elif ends_smart_failure(status) or errors == 0 and not isinstance(errors, bool):
            self.healthy[bay] = ends_smart_failure(status)

    def apply(self, disks: list[FailedDisk]) -> tuple[list[FailedDisk], list[FailedDisk]]:
        """The failed disks after this pass, and those that only a view shows and nothing tells apart."""
        for bay, record in self.bays.items():
            if slot_occupancy(record) == "present":
                for key in (*_ids(record).items(), *((bay[0], number) for number in _numbers(record))):
                    self.by_key.setdefault(key, []).append(bay)
        self.shared |= {key for key, bays in self.by_key.items() if _are_two_disks(bays, self.bays)}
        self.shared |= {(disk.system_id, number) for disk in disks if disk.by_bay for number in _numbers(disk)}
        disks = [self._reread(disk) for disk in sorted(disks, key=lambda disk: not disk.has_a_name)]
        disks += [self._reread(self._first_reading(bay)) for bay in self.failed if bay not in self.claimed]
        known, unnamed = [], []
        for disk in sorted(filter(None, disks), key=lambda disk: _in_view(disk.places[0])):
            in_view = _in_view(disk.places[0])
            if in_view and any(_numbers(disk) & _numbers(other) and disk.system_id == other.system_id
                               and _compare(disk, other) in ("same", "serial") for other in known):
                continue  # A view can list a disk that already counts.
            usable = _ids(disk) or _numbers(disk) and not disk.by_bay
            (known if usable or not in_view else unnamed).append(disk)
        return known, unnamed

    def _first_reading(self, bay: Bay) -> FailedDisk:
        ids = (getattr(self.bays[bay], name) for name in _ID_FIELDS)
        return FailedDisk((bay,), self.observed_at, *ids, by_word=self.failed[bay])

    def _reread(self, disk: FailedDisk) -> FailedDisk | None:
        """One failed disk after this pass, or None if its failure ended."""
        numbers = [(place[0], number) for place in disk.places for number in sorted(_numbers(disk))]
        disk = replace(disk, by_bay=not self.shared.isdisjoint(numbers))
        can_be = [bay for key in _ids(disk).items() for bay in self.by_key.get(key, ())]
        # With a shared serial number, that number only speaks for its own bay, unless another bay shows its better ID.
        own = disk.places if all(map(_in_view, can_be)) else ()
        can_be += [bay for key in numbers for bay in self.by_key.get(key, ()) if bay not in self.claimed
                   and (not disk.by_bay or bay in own and not _in_view(bay))]
        seen = [bay for bay in dict.fromkeys(can_be) if _compare(disk, self.bays[bay]) in ("same", "serial")]
        if not seen:
            # A failed disk that could be this one, in its bay or anywhere in the views of its system, is this one.
            in_view = _in_view(disk.places[0])
            seen = [bay for bay in self.failed if bay not in self.claimed and _compare(disk, self.bays[bay]) != "other"
                    and (bay in disk.places or in_view and _in_view(bay) and bay[0] == disk.system_id)][:1]
            if seen and not disk.has_a_name and disk.read_at != self.observed_at:
                self.failed[seen[0]] |= disk.by_word
                return self._reread(self._first_reading(seen[0]))  # It can have a name now.
        left = tuple(bay for bay in disk.places if not self._gone(disk, bay))
        if not seen:
            return replace(disk, places=left) if left else None
        self.claimed.update(seen)
        if failed := [self.failed[bay] for bay in seen if bay in self.failed]:
            disk = replace(disk, read_at=self.observed_at, by_word=disk.by_word or any(failed))
        elif any(self._ends(disk, bay) for bay in seen):
            return None
        # A disk that only a view shows can still be in its unread bay.
        places = [bay for bay in seen if not _in_view(bay)] or [
            bay for bay in left if not _in_view(bay) and bay[0] in {place[0] for place in seen}] or seen
        return replace(disk, places=tuple(places))

    def _gone(self, disk: FailedDisk, bay: Bay) -> bool:
        """Whether this pass proves that the failed disk is not in this place. A view stands for its whole system."""
        if _in_view(bay):
            return bay[0] in self.whole_systems and all(
                self._answers(disk, other) or not disk.has_a_name and other in self.claimed
                for other in self.bays if other[0] == bay[0])
        return self._answers(disk, bay) or bay in self.claimed

    def _answers(self, disk: FailedDisk, bay: Bay) -> bool:
        """Whether this bay is empty, holds another disk or reads healthy, or left its enclosure's complete list."""
        if bay not in self.bays:
            return bay[0] in self.whole_systems and bay[:2] in self.listed
        occupancy = slot_occupancy(self.bays[bay])
        return occupancy == "empty" or occupancy == "present" and (
            self._ends(disk, bay) or _compare(disk, self.bays[bay]) == "other")

    def _ends(self, disk: FailedDisk, bay: Bay) -> bool:
        return bay in self.healthy and (self.healthy[bay] or not disk.by_word)


def _age(disk: FailedDisk) -> tuple[datetime, tuple[Bay, ...]]:
    return history_utc_instant(disk.read_at) or datetime.min.replace(tzinfo=timezone.utc), disk.places


def _from_row(name: str, read_at: object) -> FailedDisk | None:
    try:
        fields = json.loads(name[len(_STATE_PREFIX):])
        places = tuple((str(system), str(scope), int(slot)) for system, scope, slot in fields.pop("places"))
        return FailedDisk(places, str(read_at), **fields) if places else None
    except (AttributeError, KeyError, TypeError, ValueError):
        return None  # Not written by this code; the next save removes it.


def _count_key(disk: FailedDisk) -> FailedDisk | str:
    """One serial number with one persistent ID counts once."""
    key = smart_evidence_disk_key(disk)
    return disk if key.startswith("slot\x1f") else key


LIST_LIMIT, PLACES_LIMIT, TEXT_LIMIT = 500, 8, 80


def list_failed_disks(store: Any) -> tuple[list[dict[str, Any]], bool]:
    """For Admin: the saved failed disks, newest reading first, and whether there are older rows.

    The database can come from a restored backup, so what is read, looked up and sent for each disk has a limit.
    """
    listed: dict[FailedDisk | str, tuple[FailedDisk, dict[Bay, None]]] = {}
    with _look(store.file_path) as connection:
        connection.text_factory = lambda raw: raw.decode(errors="replace")
        connection.execute("BEGIN")
        rows = connection.execute(
            "SELECT name, backup_at FROM history_maintenance_state WHERE name >= ? AND name < ? "
            "AND length(name) <= 4096 AND length(backup_at) <= 64 ORDER BY backup_at DESC LIMIT ?",
            (*_STATE_RANGE, LIST_LIMIT + 1)).fetchall()
        for key, disk in filter(None, (_to_list(*row) for row in rows[:LIST_LIMIT])):
            listed.setdefault(key, (disk, {}))[1].update(dict.fromkeys(disk.places))
        shown = {key: list(bays)[:PLACES_LIMIT] for key, (_disk, bays) in listed.items()}
        names = _place_names(connection, {bay for bays in shown.values() for bay in bays})
        return [{
            "serial": _short(disk.serial), "model": _short(disk.model), "read_at": disk.read_at,
            "places": [names[bay] for bay in shown[key]],
            "more_places": max(0, len(bays) - PLACES_LIMIT),
        } for key, (disk, bays) in listed.items()], len(rows) > LIST_LIMIT


def _short(text: str | None) -> str | None:
    return text if text is None or len(text) <= TEXT_LIMIT else text[:TEXT_LIMIT] + "…"


def _to_list(name: str, read_at: str) -> tuple[FailedDisk | str, FailedDisk] | None:
    """A saved row as its count key and its disk, or None if it is broken or its text can't be sent."""
    try:
        disk = _from_row(name, read_at)
        if disk is None or any(bay[2].bit_length() > 63 for bay in disk.places):
            return None
        shown = replace(disk, **{field: value if isinstance(value := getattr(disk, field), str) else None
                                 for field in ("serial", "model")})
        json.dumps([shown.places, shown.serial, shown.model], ensure_ascii=False).encode()
        key = _count_key(disk)
        hash(key)
        return key, shown
    except (AttributeError, OverflowError, RecursionError, TypeError, ValueError):
        return None


def _place_names(connection: sqlite3.Connection, places: set[Bay]) -> dict[Bay, dict[str, str | None]]:
    """One query for all, so that a restored table without its key is read once, not once for each place."""
    found: dict[Bay, list[str | None]] = {}
    for system_id, scope, slot, *labels in connection.execute(
        "SELECT system_id, enclosure_key, slot, substr(CAST(system_label AS TEXT), 1, 81), "
        "substr(CAST(enclosure_label AS TEXT), 1, 81), substr(CAST(slot_label AS TEXT), 1, 81) "  # See ``_short``.
        "FROM slot_state_current WHERE (system_id, enclosure_key, slot) IN "
        "(SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]'), json_extract(value, '$[2]') FROM json_each(?))",
        (json.dumps(list(places)),)):
        found.setdefault((system_id, scope, slot), labels)
    names = {}
    for place in places:
        system, enclosure, bay = found.get(place) or (None, None, None)
        names[place] = {"system": _short(system or place[0]), "enclosure": _short(enclosure or place[1]),
                        "bay": _short(bay or f"{place[2]:02d}")}
    return names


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
        known = [_from_row(name, read_at) for name, read_at in rows] if isinstance(rows, list) else []
        self._known = sorted(filter(None, known), key=_age)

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
        together: dict[tuple[str, str, str], list[Bay]] = {}  # By system, serial number and time.
        records: dict[Bay, FailedDisk] = {}
        with self._store._read_connection() as connection:
            # A bay that a pass could not read keeps its disk and gets the new time, but its state says so.
            for system, shelf, slot, read_at, *ids in connection.execute(
                "SELECT system_id, enclosure_key, slot, last_seen_at, serial, model, persistent_id_label, gptid, "
                "logical_unit_id, sas_address FROM slot_state_current "
                "WHERE present AND state NOT IN ('unknown', 'unmapped')",
            ).fetchall():
                bay = (system, shelf, slot)
                records[bay] = FailedDisk((bay,), read_at, *ids)
                for number in _numbers(records[bay]):
                    together.setdefault((system, number, read_at), []).append(bay)
        # Two disks of a shelf that is gone still count: a shelf can also be missing for a moment, or get a new ID,
        # and a failed disk must not end with the healthy reading of its twin.
        return PassReading(observed_at, {key[:2] for key, bays in together.items() if _are_two_disks(bays, records)})

    def end_pass(self, reading: PassReading, scopes: list[ScopeSnapshot], skip_reasons: list[str | None],
                 unreadable: list[dict[str, Any]], *, configured: set[str | None] | None, root_only: bool) -> None:
        """Apply what the pass read, and end the failures it answers."""
        self.load()  # A pass can take minutes, and a restore does not wait for it.
        self._current.add(reading.observed_at)
        if not self.disks and not reading.failed:
            return
        unread = [(entry["system_id"], entry["enclosure_id"] or "") for entry in unreadable]
        reading.listed = {(scope.system_id, scope.enclosure_id or "") for scope in scopes}.union(unread)
        if not root_only:
            reading.whole_systems = {scope.system_id for scope in scopes} - {system_id for system_id, _ in unread} - {
                scope.system_id for scope, reason in zip(scopes, skip_reasons, strict=True)
                if reason or not _sources_answered(scope)
            }
        known, self._unnamed = reading.apply([
            replace(disk, places=places) for disk in self.disks
            if (places := tuple(bay for bay in disk.places if configured is None or bay[0] in configured))
        ])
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
        """Failed disks, how many are old results, and when the oldest was read. None: the database was not read."""
        if self._known is None:
            return None, 0, None
        disks = {_count_key(disk): disk for disk in sorted(self.disks, key=_age)}  # With the newest reading.
        old = [disk for disk in disks.values() if disk.read_at not in self._current]
        return len(disks), len(old), min(old, key=_age).read_at if old else None
