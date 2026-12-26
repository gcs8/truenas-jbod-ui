"""Backup archive health for the main UI ``/healthz`` (#578).

The backup scheduler writes a secret-free status file
(``BACKUP_ARCHIVE_STATUS_FILE``, default ``/app/backup-status/backup-archive.json``).
A failed last run for a class, or a failed last copy to a remote target, is a
*degraded* reason: the UI keeps serving and ``/healthz`` still answers 200.
So is a lost History, until someone restores it or starts over (#2059).
An unreadable status is advisory only when the UI expects that file.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from app.metrics import scheduled_backup_status

DEFAULT_STATUS_FILE = "/app/backup-status/backup-archive.json"
_MAX_DETAIL = 160


def _status_path() -> Path:
    return Path((os.getenv("BACKUP_ARCHIVE_STATUS_FILE") or "").strip() or DEFAULT_STATUS_FILE)


def _short(text: object) -> str:
    value = " ".join(str(text or "no details recorded").split())
    if len(value) > _MAX_DETAIL:
        value = value[: _MAX_DETAIL - 1] + "…"
    # JSON escapes can decode to lone surrogates that /healthz cannot encode.
    return re.sub(r"[\ud800-\udfff]", "\ufffd", value)


def _archive_expected() -> bool:
    # Compose can set the default path and enable backups before a report exists.
    return bool(os.getenv("BACKUP_SCHEDULER_SOCKET", "").strip()) or _status_path() != Path(DEFAULT_STATUS_FILE)


def _read_archive(path: str | Path | None = None) -> dict | None:
    try:
        from history_service.backup_scheduler.service import read_archive_status

        return read_archive_status(path or _status_path())
    except Exception:  # noqa: BLE001 - health must never fail on an advisory file
        return None


def _archive_available(archive: dict | None) -> bool:
    if archive is None:
        return False

    classes = archive.get("classes")
    targets = archive.get("targets", {})
    if not isinstance(classes, dict) or not isinstance(targets, dict):
        return False
    return all(isinstance(record, dict) for group in (classes, targets) for record in group.values())


def _availability(archive: dict | None, scheduled: dict | None) -> bool | None:
    archive_expected = _archive_expected()
    full_expected = bool(os.getenv("SCHEDULED_BACKUP_STATUS_FILE", "").strip())
    if not archive_expected and not full_expected:
        return None
    return (not archive_expected or _archive_available(archive)) and (not full_expected or scheduled is not None)


def backup_status_available(scheduled: dict | None) -> bool | None:
    """Report only configured files, reusing the scheduled status from this scrape."""
    return _availability(_read_archive() if _archive_expected() else None, scheduled)


def backup_archive_problems(path: str | Path | None = None) -> list[str]:
    # Even an optional archive can carry a failure worth reporting.
    payload = _read_archive(path)
    available = _availability(payload, scheduled_backup_status())
    problems = ["Backup status unavailable"] if available is False else []
    if not payload:
        return problems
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
    lost = payload.get("lost_history")
    if isinstance(lost, dict):
        from history_service import restore_marker

        if not restore_marker.has_marker(restore_marker.config_folder()):
            from history_service.lost_history import describe

            problems.append(describe(lost))
    return problems
