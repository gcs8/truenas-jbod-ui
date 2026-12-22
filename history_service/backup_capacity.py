"""Capacity policy for file-backed backups; no default ceiling on user data."""
from __future__ import annotations

import os
import shutil
from pathlib import Path


class NoSpaceError(ValueError):
    """Too little free disk space right now; it says nothing about the backup itself."""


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
        raise NoSpaceError(f"{operation} needs about {needed} bytes free in {folder}; {available} bytes is available.")
