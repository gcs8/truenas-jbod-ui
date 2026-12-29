"""Read raw metrics by drive, without treating a partition key as a disk (#2052)."""
from __future__ import annotations

import heapq
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import timedelta
from time import monotonic
from typing import Any

from history_service.domain import history_utc_instant, slot_occupancy
from history_service.metric_observations import apply_observations


class _Uncertain(Exception):
    pass


def _drive(row: dict[str, Any]) -> str | None:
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
MAX_DRIVE_ROWS = 65_536
MAX_EVENTS = 250_000
DRIVE_SECONDS = 6.0


class DriveBudget:
    def __init__(self):
        self.deadline = monotonic() + DRIVE_SECONDS
        self.keys = MAX_DRIVE_KEYS
        self.raw = MAX_DRIVE_ROWS
        self.events = MAX_EVENTS
        self.states = 16_384
        self.failures = 16_384

    def check(self):
        if monotonic() >= self.deadline:
            raise _Uncertain

    @contextmanager
    def guard(self, db):
        self.check()
        db.set_progress_handler(lambda: monotonic() >= self.deadline, 1000)
        try:
            yield
            self.check()
        except sqlite3.OperationalError as exc:
            # Do not silently scan an old sealed database without the key index.
            if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT or str(exc).startswith("no such index:"):
                raise _Uncertain from exc
            raise
        finally:
            db.set_progress_handler(None, 0)


def _veto_rows(db, serial, bounds, budget):
    # A current slot can have a LUN but no display ID (hence no key).
    states = db.execute(
        "SELECT * FROM slot_state_current INDEXED BY idx_slot_state_disk_identity "
        "WHERE disk_identity_key IS NULL OR disk_identity_key = '' OR "
        "(disk_identity_key >= ? AND disk_identity_key < ?) LIMIT ?", (*bounds, budget.states + 1),
    )
    for row in states:
        budget.states -= 1
        if budget.states < 0:
            raise _Uncertain
        if row["serial"] == serial:
            yield dict(row)

    # Events are the only unindexed veto. Bound the entire table before
    # filtering, in this same snapshot. Unrelated events cost visits too.
    # Two PK seeks usually suffice. A sparse ID span is only an upper
    # bound; count up to the cap if the span alone would refuse a read.
    first, last = db.execute("SELECT (SELECT MIN(id) FROM slot_events), (SELECT MAX(id) FROM slot_events)").fetchone()
    span = 0 if first is None else last - first + 1
    if span > budget.events:
        span = db.execute(
            "SELECT count(*) FROM (SELECT id FROM slot_events LIMIT ?)", (budget.events + 1,),
        ).fetchone()[0]
    budget.events -= span
    if budget.events < 0:
        raise _Uncertain
    for row in db.execute(
        "SELECT DISTINCT serial, logical_unit_id, persistent_id_label, gptid FROM slot_events WHERE serial = ?", (serial,),
    ):
        yield dict(row)
    try:
        failed = db.execute(
            "SELECT name FROM history_maintenance_state WHERE name >= 'failed_disk:' AND name < 'failed_disk;' LIMIT ?",
            (budget.failures + 1,),
        )
    except sqlite3.OperationalError as exc:
        if str(exc) != "no such table: history_maintenance_state":
            raise
        failed = ()
    for name, in failed:
        budget.failures -= 1
        if budget.failures < 0:
            raise _Uncertain
        try:
            disk = json.loads(name.removeprefix("failed_disk:"))
        except (ValueError, RecursionError) as exc:
            raise _Uncertain from exc
        if not isinstance(disk, dict):
            raise _Uncertain
        if disk.get("serial") == serial:
            if disk.get("by_bay"):
                raise _Uncertain
            yield disk


def _keys(db, bounds, budget):
    # Jump to the next distinct key without walking all entries for this one.
    lower, upper = bounds
    while True:
        key = db.execute(
            "SELECT MIN(disk_identity_key) FROM metric_samples INDEXED BY idx_metric_samples_disk_identity "
            "WHERE disk_identity_key > ? AND disk_identity_key < ?", (lower, upper),
        ).fetchone()[0]
        if key is None:
            return
        budget.keys -= 1
        if budget.keys < 0:
            raise _Uncertain
        yield key
        lower = key


def _readings(db, serial, drive, limits, newest, budget):
    folded = serial.casefold()
    bounds = (folded + "|", folded + "}")
    for row in _veto_rows(db, serial, bounds, budget):
        budget.check()
        if (found := _drive(row)) and found != drive:
            raise _Uncertain

    eligible = []
    for key in _keys(db, bounds, budget):
        # Each file has its own endpoints. Neither the chart window nor a
        # full heap can excuse checking the oldest row in an earlier home.
        matched = False
        for order in ("ASC", "DESC"):
            row = db.execute(
                "SELECT * FROM metric_samples INDEXED BY idx_metric_samples_disk_chronological "
                f"WHERE disk_identity_key = ? ORDER BY julianday(observed_at) {order}, id {order} LIMIT 1",
                (key,),
            ).fetchone()
            budget.raw -= 1
            if budget.raw < 0 or row is None:
                raise _Uncertain
            if row["serial"] == serial and (found := _drive(dict(row))):
                if found != drive:
                    raise _Uncertain
                matched = True
                yield row, False
        if matched:
            latest = history_utc_instant(row["observed_at"])
            if latest is None:
                raise _Uncertain
            eligible.append((latest, key))

    for latest, key in sorted(eligible, reverse=True):
        for name, limit in limits.items():
            heap = newest[name]
            # Older keys cannot displace a full chart. Leave a margin for
            # SQLite's millisecond precision versus Python's exact ordering.
            if len(heap) == limit and heap[0][0] - latest > timedelta(seconds=1):
                continue
            rows = db.execute(
                "SELECT * FROM metric_samples INDEXED BY idx_metric_samples_disk_metric_chronological "
                "WHERE disk_identity_key = ? AND metric_name = ? "
                "ORDER BY julianday(observed_at) DESC, id DESC LIMIT ?", (key, name, min(limit, budget.raw + 1)),
            )
            for row in rows:
                budget.raw -= 1
                if budget.raw < 0:
                    raise _Uncertain
                # Endpoints don't prove the middle of a reused partition key.
                if row["serial"] != serial:
                    continue
                try:
                    point_drive = _drive(dict(row))
                except _Uncertain:
                    # One malformed point must not switch a proven chart back
                    # to a legacy series that includes that very point.
                    continue
                if point_drive == drive:
                    yield row, True


def drive_bundle(current, events, limits, since, sources, max_limit, budget: DriveBudget):
    """Opt-in raw read. Only keys in the folded serial range are reachable.

    Samples without a stored key can neither contribute nor veto. Rollups
    have no key index and are not read, even for a veto. A second drive
    visible only in those rows or between a key's endpoints can go undetected.
    Homes summarize sampled evidence, not counts of all retained readings.
    Each chart point still requires its own serial and drive ID.
    """
    if any(type(n) is not int or not 1 <= n <= max_limit for n in limits.values()):
        raise ValueError("History query limit is invalid.")
    start = history_utc_instant(since)
    if since is not None and start is None:
        raise ValueError("History start is invalid.")
    serial = current.get("serial")
    current_home = (current.get("system_id"), current.get("enclosure_key"), current.get("slot"))
    homes, newest = {}, {name: [] for name in limits}
    try:
        if slot_occupancy(current) != "present" or current.get("state") in ("unknown", "unmapped"):
            raise _Uncertain
        if not isinstance(serial, str) or not serial.isprintable() or not serial.strip(" 0") or serial != serial.strip():
            raise _Uncertain
        if serial.lower() in {"unknown", "none", "n/a", "null", "unavailable", "na", "invalid", "-", "unset", "default", "empty"}:
            raise _Uncertain
        if not (drive := _drive(current)):
            raise _Uncertain
        ordinal = 0
        for source in sources:
            budget.check()
            seen = set()
            with source as db, budget.guard(db):
                for row, point in _readings(db, serial, drive, limits, newest, budget):
                    budget.check()
                    at = history_utc_instant(row["observed_at"])
                    if at is None or (start and at < start):
                        continue
                    key = row["system_id"], row["enclosure_key"], row["slot"]
                    if key not in homes:
                        if len(homes) >= max_limit:
                            raise _Uncertain
                        homes[key] = {k: row[k] for k in ("system_id", "system_label", "enclosure_key", "enclosure_id",
                                                         "enclosure_label", "slot", "slot_label")}
                        homes[key].update(first_seen_at=at, last_seen_at=at, sample_count=0)
                    home = homes[key]
                    home["first_seen_at"] = min(home["first_seen_at"], at)
                    home["last_seen_at"] = max(home["last_seen_at"], at)
                    if row["id"] not in seen:
                        home["sample_count"] += 1
                        seen.add(row["id"])
                    name = row["metric_name"]
                    if point:
                        ordinal += 1
                        item = (at, row["id"], ordinal, row)
                        if len(newest[name]) < limits[name]:
                            heapq.heappush(newest[name], item)
                        else:
                            heapq.heappushpop(newest[name], item)
        for home in homes.values():
            for field in ("first_seen_at", "last_seen_at"):
                home[field] = home[field].isoformat()
        metrics = {k: [dict(item[-1]) for item in sorted(heap, reverse=True)] for k, heap in newest.items()}
        for samples in metrics.values():
            for row in samples:
                row["value"] = row["value_integer"] if row["value_integer"] is not None else row["value_real"]
        ordered = sorted(homes.values(), key=lambda h: h["first_seen_at"])
        budget.check()
        available = True
    except _Uncertain:
        available, homes, ordered, metrics = False, {}, [], {name: [] for name in limits}
    prior = len(homes) - int(current_home in homes)
    return apply_observations({
        "events": events, "metrics": metrics, "sample_counts": {k: len(v) for k, v in metrics.items()},
        "latest_values": {k: v[0]["value"] if v else None for k, v in metrics.items()},
        "disk_history": {"sampled": True, "serial": serial, "persistent_id": current.get("gptid"), "window_limited": since is not None,
                         "persistent_id_label": current.get("persistent_id_label"), "identity_available": available,
                         "homes": ordered, "current_home": homes.get(current_home),
                         "prior_home_count": prior, "followed": bool(prior)},
    }, current.get("metric_observations_json"))
