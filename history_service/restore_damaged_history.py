"""Set aside and roll back a damaged live history database during v1 restore.

Nothing in this module deletes a damaged file. Sidecars and the main database
are moved aside by non-replacing rename under the history write lock using a
``.damaged-before-restore-<timestamp>`` name (distinct from startup quarantine's
``.broken-<timestamp>`` evidence pattern so recovery status is not poisoned).
"""

from __future__ import annotations

import errno
import logging
import os
import secrets
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from history_service.migration_lock import history_write_lock
from history_service.rename_noreplace import rename_noreplace_in

if TYPE_CHECKING:
    from history_service.store import HistoryStore

logger = logging.getLogger(__name__)

DAMAGED_HISTORY_PREFIX = ".damaged-before-restore-"
_SIDECAR_SUFFIXES = ("-wal", "-shm")
_MAX_NAME_ATTEMPTS = 4096
_DISCARD_PREFIX = ".rollback-discard-"


def _open_parent_dir(parent: Path) -> int:
    return os.open(
        parent,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
    )


def _require_regular_file(path: Path, label: str) -> None:
    try:
        metadata = os.lstat(path)
    except FileNotFoundError as exc:
        raise ValueError(f"{label} changed after validation.") from exc
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"{label} must be a regular file.")


def _require_regular_in_dir(dir_fd: int, name: str, label: str) -> None:
    try:
        metadata = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError as exc:
        raise RuntimeError(f"{label} is missing: {name}.") from exc
    if not stat.S_ISREG(metadata.st_mode):
        raise RuntimeError(f"{label} is not a regular file: {name}.")


def _allocate_aside_stem(main_path: Path) -> str:
    candidate_time = datetime.now(timezone.utc)
    for _ in range(_MAX_NAME_ATTEMPTS):
        timestamp = candidate_time.strftime("%Y%m%dT%H%M%S.%fZ")
        stem = f"{main_path.name}{DAMAGED_HISTORY_PREFIX}{timestamp}"
        candidates = (
            main_path.with_name(stem),
            *(main_path.with_name(f"{stem}{suffix}") for suffix in _SIDECAR_SUFFIXES),
        )
        if not any(os.path.lexists(path) for path in candidates):
            return stem
        candidate_time += timedelta(microseconds=1)
    raise FileExistsError("Could not allocate a unique damaged history set-aside name.")


def _allocate_discard_name(dir_fd: int, base_name: str) -> str:
    for _ in range(_MAX_NAME_ATTEMPTS):
        candidate = f".{base_name}{_DISCARD_PREFIX}{secrets.token_hex(8)}"
        try:
            os.stat(candidate, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return candidate
    raise FileExistsError(errno.EEXIST, "Could not allocate a unique rollback discard name.")


def set_aside_damaged_history(store: HistoryStore) -> tuple[tuple[Path, Path], ...]:
    """Rename the live damaged history database and any ``-wal``/``-shm`` aside.

    Returns ``(live_path, aside_path)`` pairs in ``(main, -wal, -shm)`` order
    for the files that existed.
    """
    main_path = store.file_path
    with history_write_lock(main_path, blocking=False):
        with store._lock:
            store._require_unsegmented_operation("v1 restore")
            store._require_no_pending_quarantine_intent()
            store._require_no_pending_lifecycle_markers()
            _require_regular_file(main_path, "Live history database")
            present_sidecars: list[tuple[str, Path]] = []
            for suffix in _SIDECAR_SUFFIXES:
                sidecar_path = Path(f"{main_path}{suffix}")
                if os.path.lexists(sidecar_path):
                    _require_regular_file(sidecar_path, f"Live history sidecar {sidecar_path.name}")
                    present_sidecars.append((suffix, sidecar_path))

            aside_stem = _allocate_aside_stem(main_path)
            aside_main = main_path.with_name(aside_stem)
            # Move sidecars first (-shm, then -wal), then the main database.
            rename_plan: list[tuple[Path, Path]] = [
                (sidecar_path, main_path.with_name(f"{aside_stem}{suffix}"))
                for suffix, sidecar_path in reversed(present_sidecars)
            ]
            rename_plan.append((main_path, aside_main))

            dir_fd = _open_parent_dir(main_path.parent)
            moved_stack: list[tuple[Path, Path]] = []
            try:
                for live_path, aside_path in rename_plan:
                    rename_noreplace_in(dir_fd, live_path.name, aside_path.name)
                    moved_stack.append((live_path, aside_path))
                os.fsync(dir_fd)
            except BaseException as exc:
                for live_path, aside_path in reversed(moved_stack):
                    try:
                        rename_noreplace_in(dir_fd, aside_path.name, live_path.name)
                    except OSError as undo_exc:
                        exc.add_note(
                            f"Could not move {aside_path.name} back to {live_path.name}: {undo_exc}"
                        )
                try:
                    os.fsync(dir_fd)
                except OSError as sync_exc:
                    exc.add_note(f"Could not sync {main_path.parent} after rollback: {sync_exc}")
                raise
            finally:
                os.close(dir_fd)

            store._hot_summary_counts.clear()
            store._journal_mode_identity = None

    # Return in operator order: main database first, then -wal, then -shm.
    moved_map = dict(moved_stack)
    ordered: list[tuple[Path, Path]] = [(main_path, moved_map[main_path])]
    for _, sidecar_path in present_sidecars:
        ordered.append((sidecar_path, moved_map[sidecar_path]))
    result = tuple(ordered)
    logger.warning(
        "Live history database was damaged during restore; renamed %s to %s before restoring.",
        ", ".join(live.name for live, _ in result),
        ", ".join(aside.name for _, aside in result),
    )
    return result


def restore_damaged_history(
    store: HistoryStore,
    moved: tuple[tuple[Path, Path], ...],
) -> None:
    """Put every set-aside damaged file back after a failed restore.

    Any newly-restored live file or sidecar is moved aside first; it is only
    unlinked after every damaged file is back in place and the directory is
    fsynced. Damaged files are never deleted.
    """
    if not moved:
        return
    main_path = store.file_path
    live_targets = (
        Path(f"{main_path}-shm"),
        Path(f"{main_path}-wal"),
        main_path,
    )
    with history_write_lock(main_path, blocking=False):
        with store._lock:
            dir_fd = _open_parent_dir(main_path.parent)
            try:
                for _, aside_path in moved:
                    _require_regular_in_dir(dir_fd, aside_path.name, "Set-aside damaged history file")
                existing_live: list[Path] = []
                for live_path in live_targets:
                    try:
                        metadata = os.stat(live_path.name, dir_fd=dir_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISREG(metadata.st_mode):
                        raise RuntimeError(
                            f"Live history path {live_path.name} is not a regular file."
                        )
                    existing_live.append(live_path)

                displaced: list[tuple[str, str]] = []
                for live_path in existing_live:
                    temp_name = _allocate_discard_name(dir_fd, live_path.name)
                    rename_noreplace_in(dir_fd, live_path.name, temp_name)
                    displaced.append((live_path.name, temp_name))

                restored_back: list[tuple[Path, Path]] = []
                try:
                    for live_path, aside_path in moved:
                        rename_noreplace_in(dir_fd, aside_path.name, live_path.name)
                        restored_back.append((live_path, aside_path))
                    os.fsync(dir_fd)
                except Exception as exc:
                    for live_path, aside_path in reversed(restored_back):
                        try:
                            rename_noreplace_in(dir_fd, live_path.name, aside_path.name)
                        except OSError as undo_exc:
                            exc.add_note(
                                f"Could not move {live_path.name} back to {aside_path.name}: {undo_exc}"
                            )
                    raise RuntimeError(
                        "Failed to put set-aside damaged history files back; "
                        f"displaced restore files were left untouched: {exc}"
                    ) from exc

                for _, temp_name in displaced:
                    os.unlink(temp_name, dir_fd=dir_fd)
                if displaced:
                    os.fsync(dir_fd)
            finally:
                os.close(dir_fd)

            store._hot_summary_counts.clear()
            store._journal_mode_identity = None
