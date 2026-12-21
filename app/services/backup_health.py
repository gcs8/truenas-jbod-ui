"""Backup archive health for the main UI ``/healthz`` (#578).

The backup scheduler writes a secret-free status file
(``BACKUP_ARCHIVE_STATUS_FILE``, default ``/app/backup-status/backup-archive.json``).
A failed last run for a class, or a failed last copy to a remote target, is a
*degraded* reason: the UI keeps serving and ``/healthz`` still answers 200.
A missing status file means backups are not in use and is not a problem.
"""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_STATUS_FILE = "/app/backup-status/backup-archive.json"
_MAX_DETAIL = 160


def _status_path() -> Path:
    return Path((os.getenv("BACKUP_ARCHIVE_STATUS_FILE") or "").strip() or DEFAULT_STATUS_FILE)


def _short(text: object) -> str:
    value = " ".join(str(text or "no details recorded").split())
    return value if len(value) <= _MAX_DETAIL else value[: _MAX_DETAIL - 1] + "…"


def _public_budget(value: object) -> dict:
    """Only numeric measurements and known roles may leave the shared file."""
    if not isinstance(value, dict) or value.get("available") is not True:
        return {"available": False}
    classes = ("config", "full", "snapshots", "weekly", "monthly")
    roles = (*classes, "history", "segments", "workspace")
    limit, sizes, volumes = value.get("threshold_percent"), value.get("class_bytes"), value.get("volumes")
    if not (type(limit) is int and 1 <= limit <= 99 and isinstance(sizes, dict)
            and isinstance(volumes, list) and 0 < len(volumes) <= len(roles)):
        return {"available": False}
    measured = []
    for volume in volumes:
        names = volume.get("roles") if isinstance(volume, dict) else None
        if not isinstance(names, list) or not names or len(names) > len(roles) or any(name not in roles for name in names):
            return {"available": False}
        usage = {key: volume.get(key) for key in ("used_bytes", "total_bytes", "free_bytes")}
        if not all(type(n) is int and 0 <= n < 2**64 for n in usage.values()) or not usage["total_bytes"]:
            return {"available": False}
        measured.append({"roles": names, **usage})
    return {
        "available": True, "threshold_percent": limit, "volumes": measured,
        "class_bytes": {k: sizes[k] for k in classes if type(sizes.get(k)) is int and 0 <= sizes[k] < 2**64},
    }


def backup_archive_problems(path: str | Path | None = None, *, disk_budget: dict | None = None) -> list[str]:
    from history_service.backup_scheduler.service import read_archive_status

    try:
        payload = read_archive_status(path or _status_path())
    except Exception:  # noqa: BLE001 - health must never fail on an advisory file
        return []
    if not payload:
        return []
    problems: list[str] = []
    if "disk_budget" in payload:
        budget = _public_budget(payload["disk_budget"])
        if disk_budget is not None:
            disk_budget.update(budget)
        if not budget["available"]:
            problems.append("Backup disk usage unavailable. Check the backup volumes and disk limit.")
        elif any(v["used_bytes"] * 100 > v["total_bytes"] * budget["threshold_percent"] for v in budget["volumes"]):
            problems.append("Backup disk budget exceeded. Check volume usage in Admin Backups.")
    classes = payload.get("classes") or {}
    classes = classes if isinstance(classes, dict) else {}
    for backup_class in ("config", "full"):
        run = classes.get(backup_class)
        if isinstance(run, dict) and run.get("ok") is False:
            problems.append(f"{backup_class.capitalize()} backup failed: {_short(run.get('detail'))}")
    targets = payload.get("targets") or {}
    targets = targets if isinstance(targets, dict) else {}
    for target_id in sorted(targets):
        run = targets[target_id]
        if isinstance(run, dict) and run.get("ok") is False:
            label = _short(run.get("label") or target_id)
            problems.append(f"Backup target {label} degraded: {_short(run.get('detail'))}")
    grooming = payload.get("grooming")
    if isinstance(grooming, dict) and grooming.get("ok") is False:
        problems.append(f"Backup grooming stopped: {_short(grooming.get('detail'))}")
    return problems
