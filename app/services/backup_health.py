"""Backup archive health for the main UI ``/healthz`` (#578)."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from app.metrics import scheduled_backup_cleanup_problem, scheduled_backup_status

DEFAULT_STATUS_FILE = "/app/backup-status/backup-archive.json"


def _status_path() -> Path:
    return Path((os.getenv("BACKUP_ARCHIVE_STATUS_FILE") or "").strip() or DEFAULT_STATUS_FILE)


def _archive_expected() -> bool:
    return bool(os.getenv("BACKUP_SCHEDULER_SOCKET", "").strip()) or _status_path() != Path(DEFAULT_STATUS_FILE)


def _read_archive(path: str | Path | None = None) -> dict | None:
    try:
        from history_service.backup_scheduler.service import read_archive_status

        return read_archive_status(path or _status_path())
    except Exception:  # noqa: BLE001 - health must never fail on an advisory file
        return None


def backup_status_available(scheduled: dict | None) -> bool | None:
    """Report only configured files, reusing the scheduled status from this scrape."""
    archive_expected = _archive_expected()
    full_expected = bool(os.getenv("SCHEDULED_BACKUP_STATUS_FILE", "").strip())
    if not archive_expected and not full_expected:
        return None
    from history_service.backup_health import archive_status_valid

    return (not archive_expected or archive_status_valid(_read_archive())) and (not full_expected or scheduled is not None)


def backup_archive_problems(path: str | Path | None = None, *, now: datetime | None = None) -> list[str]:
    from history_service import restore_marker
    from history_service.backup_health import evaluate_backup_health

    scheduled = scheduled_backup_status()
    return [
        finding.message
        for finding in evaluate_backup_health(
            archive=_read_archive(path),
            scheduled=scheduled,
            archive_expected=_archive_expected(),
            scheduled_expected=bool(os.getenv("SCHEDULED_BACKUP_STATUS_FILE", "").strip()),
            now=now,
            restore_paused=restore_marker.has_marker(restore_marker.config_folder()),
            cleanup_problem=scheduled_backup_cleanup_problem(scheduled),
        )
    ]
