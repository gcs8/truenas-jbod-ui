"""Capacity policy for file-backed backups; no default ceiling on user data."""
from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from pathlib import Path


class DiskBudgetExceeded(ValueError):
    """An optional copy would consume the operator's disk reserve."""


Prune = Callable[[int, Callable[[], bool]], None]


def disk_limit_percent() -> int:
    raw = os.getenv("BACKUP_DISK_LIMIT_PERCENT", "").strip() or "85"
    if not (raw.isascii() and raw.isdecimal() and len(raw) <= 2 and 1 <= int(raw) <= 99):
        raise DiskBudgetExceeded("Backup skipped: disk budget needs BACKUP_DISK_LIMIT_PERCENT from 1 to 99.")
    return int(raw)


def require_budget(*writes: tuple[Path, int], prune: Prune | None = None) -> None:
    """Sum concurrent staging and publication costs only on shared volumes."""
    limit = disk_limit_percent()
    volumes: dict[int, tuple[Path, int]] = {}
    try:
        for folder, size in writes:
            device = folder.stat().st_dev
            prior, total = volumes.get(device, (folder, 0))
            volumes[device] = prior, total + size
        for device, (folder, needed) in volumes.items():
            def fits() -> bool:
                usage = shutil.disk_usage(folder)
                return usage.total > 0 and needed <= usage.free and (usage.used + needed) * 100 <= usage.total * limit

            if fits():
                continue
            usage = shutil.disk_usage(folder)
            if prune and 0 < needed * 100 <= usage.total * limit:
                prune(device, fits)
                if fits():
                    continue
                usage = shutil.disk_usage(folder)
            if usage.total <= 0:
                raise DiskBudgetExceeded("Backup skipped: disk budget could not measure capacity.")
            raise DiskBudgetExceeded(
                f"Backup skipped: disk budget, {usage.used / usage.total:.1%} used, "
                f"needs {needed:,} bytes ({limit}% limit)."
            )
    except OSError as exc:
        raise DiskBudgetExceeded("Backup skipped: disk budget could not check available space.") from exc


def operator_limit() -> int | None:
    raw = os.environ.get("BACKUP_MAX_BYTES", "").strip()
    if not raw:
        return None
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 32 or int(raw) == 0:
        raise ValueError("BACKUP_MAX_BYTES must be a positive byte count or left blank.")
    return int(raw)


def check_operator_limit(size: int) -> None:
    limit = operator_limit()
    if limit is not None and size > limit:
        raise ValueError(f"Backup needs {size} bytes, above the configured BACKUP_MAX_BYTES of {limit}.")


def require_space(folder: Path, needed: int, operation: str) -> None:
    try:
        available = shutil.disk_usage(folder).free
    except OSError as exc:
        raise ValueError(f"{operation} could not check free disk space in {folder}.") from exc
    if available < needed:
        raise ValueError(f"{operation} needs about {needed} bytes free in {folder}; {available} bytes is available.")
