"""Read raw metrics by drive, without treating a partition key as a disk (#2052)."""
from __future__ import annotations

import heapq
import json
import re
from typing import Any

from history_service.domain import history_utc_instant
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


def _evidence(db, serial):
    # No time or home restriction here: a conflicting observation can be older
    # than the chart or exist only in a sealed segment. Never infer a pair from MAX.
    for table in ("slot_state_current", "slot_events", "metric_rollups", "metric_samples"):
        for row in db.execute(f"SELECT * FROM {table} WHERE serial = ?", (serial,)):
            yield dict(row), table == "metric_samples"
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='history_maintenance_state'").fetchone():
        return
    for name, in db.execute("SELECT name FROM history_maintenance_state WHERE name >= 'failed_disk:' AND name < 'failed_disk;'"):
        try:
            disk = json.loads(name.removeprefix("failed_disk:"))
        except (ValueError, RecursionError) as exc:
            raise _Uncertain from exc
        if not isinstance(disk, dict):
            raise _Uncertain
        if disk.get("serial") == serial:
            if disk.get("by_bay"):
                raise _Uncertain
            yield disk, False


def drive_bundle(current, events, limits, since, sources, max_limit):
    """An opt-in store read. Hold results until all sources have passed the veto."""
    if any(type(n) is not int or not 1 <= n <= max_limit for n in limits.values()):
        raise ValueError("History query limit is invalid.")
    start = history_utc_instant(since)
    if since is not None and start is None:
        raise ValueError("History start is invalid.")
    serial = current.get("serial")
    current_home = (current.get("system_id"), current.get("enclosure_key"), current.get("slot"))
    homes, newest = {}, {name: [] for name in limits}
    try:
        if current.get("present") != 1 or current.get("state") in ("unknown", "unmapped"):
            raise _Uncertain
        if not isinstance(serial, str) or not serial.isprintable() or not serial.strip(" 0") or serial != serial.strip():
            raise _Uncertain
        if serial.lower() in {"unknown", "none", "n/a", "null", "unavailable", "na", "invalid", "-", "unset", "default", "empty"}:
            raise _Uncertain
        if not (drive := _drive(current)):
            raise _Uncertain
        ordinal = 0
        for source in sources:
            with source as db:
                for row, raw in _evidence(db, serial):
                    found = _drive(row)
                    if found and found != drive:
                        raise _Uncertain
                    if not raw or not found:
                        continue
                    at = history_utc_instant(row["observed_at"])
                    if at is None or (start and at < start):
                        continue
                    key = row["system_id"], row["enclosure_key"], row["slot"]
                    if key not in homes:
                        if len(homes) >= max_limit:
                            raise _Uncertain
                        homes[key] = {k: row[k] for k in ("system_id", "system_label", "enclosure_key", "enclosure_id",
                                                         "enclosure_label", "slot", "slot_label")}
                        homes[key].update(first_seen_at=at.isoformat(), last_seen_at=at.isoformat(), sample_count=0)
                    home = homes[key]
                    home["first_seen_at"] = min(home["first_seen_at"], at.isoformat())
                    home["last_seen_at"] = max(home["last_seen_at"], at.isoformat())
                    home["sample_count"] += 1
                    name = row["metric_name"]
                    if name in newest:
                        ordinal += 1
                        row["value"] = row["value_integer"] if row["value_integer"] is not None else row["value_real"]
                        heapq.heappush(newest[name], (at, row["id"], ordinal, row))
                        if len(newest[name]) > limits[name]:
                            heapq.heappop(newest[name])
        available = True
    except _Uncertain:
        available, homes, newest = False, {}, {name: [] for name in limits}
    metrics = {k: [item[-1] for item in sorted(heap, reverse=True)] for k, heap in newest.items()}
    prior = len(homes) - int(current_home in homes)
    return apply_observations({
        "events": events, "metrics": metrics, "sample_counts": {k: len(v) for k, v in metrics.items()},
        "latest_values": {k: v[0]["value"] if v else None for k, v in metrics.items()},
        "disk_history": {"serial": serial, "persistent_id": current.get("gptid"), "window_limited": since is not None,
                         "persistent_id_label": current.get("persistent_id_label"), "identity_available": available,
                         "homes": sorted(homes.values(), key=lambda h: h["first_seen_at"]), "current_home": homes.get(current_home),
                         "prior_home_count": prior, "followed": bool(prior)},
    }, current.get("metric_observations_json"))
