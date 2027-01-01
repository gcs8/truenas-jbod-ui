"""Add proven earlier readings without replacing the ordinary slot result (#2052)."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
from contextlib import ExitStack
from datetime import timedelta
from time import monotonic

from history_service.domain import history_utc_instant, slot_occupancy

logger = logging.getLogger(__name__)
_LOOKUPS = threading.BoundedSemaphore(2)


class _Uncertain(Exception):
    pass


def not_luns(luns: tuple[str, ...]) -> str:
    return f"COALESCE(logical_unit_id, '') NOT IN ({', '.join('?' * len(luns))})"


def own_homes(current, read_homes) -> tuple[list[dict], tuple[str, ...]]:
    """The bays stored under this disk's key, and the LUN IDs there that are another disk's.

    The key connects the bays. If it is only the serial number or a device name, two disks can have it:
    readings with the WWN of another disk are then left out. A missing or unclear WWN leaves nothing out.
    """
    def disk(lun):  # Ports of one disk differ in the last digit. With a blank number it names no disk.
        found = re.fullmatch(r"(?:3|naa\.|(?:wwn-)?0x)?(5(?!.*0{8})[0-9a-f]{14})[0-9a-f]", (lun or "").strip().lower())
        return found and found[1]

    serial, name = re.escape((current["serial"] or "").lower()), (current["gptid"] or "").lower()
    own = disk(current["logical_unit_id"]) if current["persistent_id_label"] in (None, "Disk ID") else None
    # The serial number alone, as {serial}X, or at the end of a disk name such as ata-Model_X.
    if not own or not serial or not re.fullmatch(rf"/dev/[^/]+|(?:\{{serial\}}\s*|[^{{]*_)?{serial}", name):
        return read_homes(), ()
    homes = read_homes(include_luns=True)
    luns = {lun for home in homes for lun in (home.pop("luns") or "").split(",")}
    others = tuple(lun for lun in luns if disk(lun) not in (None, own))
    return (read_homes(other_luns=others), others) if others else (homes, ())


def _drive(row) -> str | None:
    # The display ID can describe the partition, or repeat the serial (StorCLI).
    # Only explicit hardware forms qualify. A second, incompatible ID vetoes a join.
    label, value = row.get("persistent_id_label"), row.get("gptid")
    candidates = [row.get("logical_unit_id"), row.get("multipath_lunid")]
    if label in ("WWN", "EUI64", "LUN"):
        if value and label == "EUI64" and not str(value).lower().startswith("eui."):
            raise _Uncertain
        candidates.append(value)
    elif not label and value and re.fullmatch(r"(?:naa\.|wwn-|0x|eui\.)?[0-9a-f]{16,32}", str(value), re.I):
        # A bare string could be a partition. Check contradictions, never use it alone.
        if not any(candidates):
            raise _Uncertain
        candidates.append(value)
    elif label == "Serial/LUN ID" and value:
        prefix = row["serial"] + "_"
        if not isinstance(value, str) or not value.startswith(prefix):
            raise _Uncertain
        candidates.append(value[len(prefix):])
    ids = set()
    for candidate in candidates:
        if candidate in (None, ""):
            continue
        if not isinstance(candidate, str) or not candidate.isascii():
            raise _Uncertain
        text = candidate.lower()
        if re.fullmatch(r"eui\.[0-9a-f]{16}", text):
            device = text
        elif re.fullmatch(r"(?:naa\.|(?:wwn-)?(?:0x)?)(?:[25][0-9a-f]{15}|6[0-9a-f]{31})", text):
            device = text.removeprefix("naa.").removeprefix("wwn-").removeprefix("0x")
        else:
            raise _Uncertain
        digits = device.removeprefix("eui.")
        if not digits.strip("0") or not digits.strip("f") or digits in row["serial"].lower():
            raise _Uncertain
        ids.add(device)
    if len(ids) > 1:
        raise _Uncertain
    return next(iter(ids), None)


# Shared by all sources. Count rows examined, not just points returned.
MAX_DRIVE_KEYS = 64
MAX_DRIVE_ROWS = 8_192
EVENT_HOME_INDEX = "idx_slot_events_disk_home"
EVENT_HOME_SQL = (
    f"CREATE INDEX IF NOT EXISTS {EVENT_HOME_INDEX} ON slot_events "
    "(disk_identity_key, system_id, enclosure_key, slot, serial, logical_unit_id, persistent_id_label, gptid)"
)
MAX_EVENTS = 250_000
DRIVE_SECONDS = 2.0


class _Budget:
    def __init__(self):
        self.deadline = monotonic() + DRIVE_SECONDS
        self.keys, self.raw, self.events = MAX_DRIVE_KEYS, MAX_DRIVE_ROWS, MAX_EVENTS

    def check(self):
        if monotonic() >= self.deadline or self.raw < 0 or self.events < 0:
            raise _Uncertain

    def visit(self):
        self.raw -= 1
        self.check()


def _veto_rows(db, serial, bounds, budget):
    # A current slot can have a LUN but no display ID (hence no key).
    states = db.execute(
        "SELECT * FROM slot_state_current INDEXED BY idx_slot_state_disk_identity "
        "WHERE disk_identity_key IS NULL OR disk_identity_key = '' OR "
        "(disk_identity_key >= ? AND disk_identity_key < ?) LIMIT ?", (*bounds, budget.raw + 1),
    )
    for row in states:
        budget.visit()
        if row["serial"] == serial:
            yield dict(row)

    for name, in db.execute(
        "SELECT name FROM history_maintenance_state WHERE name >= 'failed_disk:' AND name < 'failed_disk;' LIMIT ?",
        (budget.raw + 1,),
    ):
        budget.visit()
        disk = json.loads(name.removeprefix("failed_disk:"))
        if not isinstance(disk, dict):
            raise _Uncertain
        if disk.get("serial") == serial:
            if disk.get("by_bay"):
                raise _Uncertain
            yield disk


def _events(db, serial, bounds, indexed, budget):
    # Legacy sealed files stay immutable. Scan them only to check a candidate
    # discovered elsewhere, as in the raw-only reader.
    source, args = "slot_events", (serial,)
    if indexed:
        # Keyless observations can still veto a join but cannot prove a home.
        source += (
            f" INDEXED BY {EVENT_HOME_INDEX} WHERE (disk_identity_key IS NULL OR disk_identity_key='' OR "
            "(disk_identity_key >= ? AND disk_identity_key < ?)) AND serial=?"
        )
        args = (*bounds, serial)
    else:
        budget.events -= db.execute(
            "SELECT count(*) FROM (SELECT id FROM slot_events LIMIT ?)", (budget.events + 1,),
        ).fetchone()[0]
        budget.check()
        source += " WHERE serial=?"
    for row in db.execute(
        "SELECT DISTINCT disk_identity_key, system_id, enclosure_key, slot, serial, logical_unit_id, "
        f"persistent_id_label, gptid FROM {source} LIMIT ?", (*args, budget.raw + 1),
    ):
        budget.visit()
        yield row


def _keys(db, bounds, budget, *, events=False):
    # Jump to the next distinct key without walking all entries for this one.
    lower, upper = bounds
    source = (f"slot_events INDEXED BY {EVENT_HOME_INDEX}" if events
              else "metric_samples INDEXED BY idx_metric_samples_disk_identity")
    while True:
        key = db.execute(
            f"SELECT MIN(disk_identity_key) FROM {source} "
            "WHERE disk_identity_key > ? AND disk_identity_key < ?", (lower, upper),
        ).fetchone()[0]
        if key is None:
            return
        budget.keys -= 1
        if budget.keys < 0:
            raise _Uncertain
        yield key
        lower = key


def _home(row):
    return row["system_id"], row["enclosure_key"], row["slot"]


def _provable(current):
    """The drive ID to look for, or None if this disk has no serial number or no drive ID of a known form."""
    serial = current["serial"]
    if not isinstance(serial, str) or not serial.isprintable() or not serial.strip(" 0") or serial != serial.strip():
        return None
    if serial.lower() in {"unknown", "none", "n/a", "null", "unavailable", "na", "invalid", "-", "unset", "default", "empty"}:
        return None
    return _drive(current)


def _previous(dbs, current, drive, limits, budget):
    serial, key = current["serial"], current["disk_identity_key"]
    bounds = serial.casefold() + "|", serial.casefold() + "}"
    keys = [(db, k) for db in dbs for k in _keys(db, bounds, budget)]
    indexed = {db for db in dbs if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name=? AND sql=?",
        (EVENT_HOME_INDEX, EVENT_HOME_SQL.replace(" IF NOT EXISTS", "")),
    ).fetchone()}
    if not any(k != key for _, k in keys) and not any(
        k != key for db in indexed for k in _keys(db, bounds, budget, events=True)
    ):
        return []  # No other key: no veto scan or summary lookup.
    return _proven_points(dbs, indexed, keys, serial, key, drive, bounds, limits, budget)


def _proven_points(dbs, indexed, keys, serial, key, drive, bounds, limits, budget):
    # Use the same rollup projection as the slot reader (last for counters).
    from history_service.segment_reader import SegmentedHistoryReader
    from history_service.store import ROLLUP_TO_SAMPLE_PROJECTION

    def matches(row):
        if row["serial"] != serial:
            return False
        found = _drive(dict(row))
        if found and found != drive:
            raise _Uncertain
        return bool(found)

    points, places = [], set()
    for db in dbs:
        for row in _veto_rows(db, serial, bounds, budget):
            matches(row)
        for row in _events(db, serial, bounds, db in indexed, budget):
            k = row["disk_identity_key"]
            if matches(row) and isinstance(k, str) and k != key and bounds[0] < k < bounds[1]:
                places.add((_home(row), k))
                if len(places) > MAX_DRIVE_KEYS:
                    raise _Uncertain
    for db, k in keys:
        matched = False
        for order in ("ASC", "DESC"):
            budget.visit()
            edge = db.execute(
                "SELECT * FROM metric_samples INDEXED BY idx_metric_samples_disk_chronological "
                f"WHERE disk_identity_key = ? ORDER BY julianday(observed_at) {order}, id {order} LIMIT 1", (k,),
            ).fetchone()
            if matches(edge):
                matched = True
                if k != key:
                    places.add((_home(edge), k))
        if not matched or k == key:
            continue
        for name, limit in limits.items():
            for row in db.execute(
                "SELECT * FROM metric_samples INDEXED BY idx_metric_samples_disk_metric_chronological "
                "WHERE disk_identity_key = ? AND metric_name = ? "
                "ORDER BY julianday(observed_at) DESC, id DESC LIMIT ?", (k, name, min(limit, budget.raw + 1)),
            ):
                budget.visit()
                if matches(row):
                    places.add((_home(row), k))
                    points.append(dict(row))

    # Prove each fragment before combining a bucket split across files. Only
    # the resulting whole bucket competes with existing points for overlap.
    parts = []
    for home, k in sorted(places):
        for db in dbs:
            for name, limit in limits.items():
                for interval in (3600, 86400):
                    for row in db.execute(
                        "SELECT bucket_start AS _bucket_start, value_sum AS _value_sum, "
                        "last_value AS _last_value, last_observed_at AS _last_observed_at, "
                        f"{ROLLUP_TO_SAMPLE_PROJECTION} FROM metric_rollups "
                        "INDEXED BY idx_metric_rollups_scope WHERE system_id=? AND enclosure_key=? AND slot=? "
                        "AND metric_name=? AND bucket_seconds=? AND disk_identity_key=? AND serial=? "
                        "ORDER BY bucket_start DESC LIMIT ?", (*home, name, interval, k, serial, min(limit, budget.raw + 1)),
                    ):
                        budget.visit()
                        if matches(row):
                            parts.append(dict(row))
    for row in SegmentedHistoryReader._merge_rollup_rows(parts):
        row["bucket_start"] = row.pop("_bucket_start")
        points.append(row)
    return points


def _merge(bundle, current, extra, limits, since, budget):
    start = history_utc_instant(since)
    history = bundle["disk_history"]
    homes = {_home(h): dict(h) for h in history["homes"]}
    if not all(history_utc_instant(h.get(name)) for h in homes.values() for name in ("first_seen_at", "last_seen_at")):
        raise _Uncertain
    changes = {}
    for name, limit in limits.items():
        original = bundle["metrics"][name]
        # Preserve the slot series first, then prefer raw to hourly to daily.
        rows = list(original)
        existing = {id(row) for row in original}
        intervals = []
        additions = sorted((r for r in extra if r["metric_name"] == name), key=lambda r: r.get("rollup_seconds", 0))
        for row in original + additions:
            budget.check()
            at = history_utc_instant(row.get("bucket_start") or row["observed_at"])
            if at is None or history_utc_instant(row["observed_at"]) is None:
                raise _Uncertain
            end = at + timedelta(seconds=row["rollup_seconds"]) if row.get("rollup_seconds") else at + timedelta(microseconds=1)
            if id(row) not in existing:
                if (start and at < start) or any(a < end and b > at for a, b in intervals):
                    continue
                rows.append(row)
            intervals.append((at, end))
        rows.sort(key=lambda r: history_utc_instant(r["observed_at"]), reverse=True)
        for row in rows[:limit]:
            if id(row) in existing:
                continue
            row["value"] = row["value_integer"] if row["value_integer"] is not None else row["value_real"]
            changes[name] = rows[:limit]
            place = _home(row)
            if place not in homes:
                homes[place] = {k: row[k] for k in ("system_id", "system_label", "enclosure_key", "enclosure_id",
                                                      "enclosure_label", "slot", "slot_label")}
            h = homes[place]
            t = row["observed_at"]
            h["first_seen_at"] = min(t, h.get("first_seen_at", t), key=history_utc_instant)
            h["last_seen_at"] = max(t, h.get("last_seen_at", t), key=history_utc_instant)
            h["sample_count"] = h.get("sample_count", 0) + row.get("sample_count", 1)
    if not changes:
        return
    ordered = sorted(homes.values(), key=lambda h: history_utc_instant(h["first_seen_at"]))
    budget.check()
    for name, rows in changes.items():
        bundle["metrics"][name] = rows
        bundle["sample_counts"][name] = len(rows)
        bundle["latest_values"][name] = rows[0]["value"]
    here = homes.get(_home(current))
    prior = len(homes) - int(here is not None)
    history.update(homes=ordered, current_home=here, prior_home_count=prior, followed=bool(prior))


def add_previous(bundle, current, limits, since, sources):
    if not limits or slot_occupancy(current) != "present" or current.get("state") in ("unknown", "unmapped"):
        return
    try:
        if not (drive := _provable(current)):
            return
        budget = _Budget()
        with ExitStack() as stack:
            # The usual result is complete. Do not queue readers or open
            # additional files unless we can hold a permit through cleanup.
            if not _LOOKUPS.acquire(blocking=False):
                return
            stack.callback(_LOOKUPS.release)
            dbs = []
            for source in sources:
                budget.check()
                db = stack.enter_context(source)
                dbs.append(db)
                db.set_progress_handler(lambda: monotonic() >= budget.deadline, 1000)
                stack.callback(db.set_progress_handler, None, 0)
            extra = _previous(dbs, current, drive, limits, budget)
        if extra:
            _merge(bundle, current, extra, limits, since, budget)
    except (_Uncertain, OverflowError, RecursionError):
        return
    except (sqlite3.Error, OSError, ValueError) as exc:
        # An interrupted query, a file without an optional index, an old file that is gone. The usual answer is complete.
        logger.info("Earlier readings of a disk could not be added (%s).", type(exc).__name__)
