"""Backups and exports read the History that is there. They never start a new one."""

from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any

from history_service.segment_catalog import activation_pending_path, path_entry_exists

if TYPE_CHECKING:
    from history_service.store import HistoryStore

logger = logging.getLogger(__name__)

HISTORY_UNUSABLE = (
    "History is missing, empty or damaged. Restore a backup in Admin. "
    "If there is none, restart History to start a new one."
)
SEGMENTED_HISTORY_UNUSABLE = (
    "Segmented History is missing, empty or damaged. Restore a backup in Admin. A restart can't start a new one."
)
HISTORY_TOO_NEW = (
    "This version is too old for this History, which a newer release wrote. "
    "Run the newer release again, then make the backup."
)
# Short enough for the detail of a scheduled backup.
ACTIVATION_PENDING = (
    "A segmented History rotation or restore was interrupted, so History stays closed. "
    "Restart History, then look in its log for the recovery command."
)
MIGRATION_PENDING = (
    "A segmented History migration was interrupted, so History stays closed. "
    "Restart History to finish or undo the migration, then check its log."
)
RESTORE_PENDING = "A restore was interrupted, so History stays closed. Admin says how to repair it."
RESTORE_AGAIN = "A restore was interrupted, so History stays closed. Restore the backup again in Admin."


class HistoryBackupError(ValueError):
    """History, or the copy of it in the new archive, cannot be used."""


class HistoryUnusableError(HistoryBackupError):
    """The live History is missing, empty or damaged, so only a restore helps."""


class HistoryCheckError(ValueError):
    """The check of a History copy failed, which says nothing about the data (#2102)."""


def unusable(store: HistoryStore) -> HistoryBackupError:
    return HistoryUnusableError(HISTORY_UNUSABLE if store.segment_catalog_path is None else SEGMENTED_HISTORY_UNUSABLE)


def require_no_pending_recovery(store: HistoryStore) -> None:
    from history_service.restore_damaged_history import UNFINISHED
    from history_service.restore_marker import SUMMARY, has_marker
    from history_service.startup import HistoryStartupError

    try:
        store._require_no_pending_lifecycle_markers()
    except sqlite3.OperationalError as exc:
        activation = path_entry_exists(activation_pending_path(store.file_path))
        raise HistoryBackupError(ACTIVATION_PENDING if activation else MIGRATION_PENDING) from exc
    try:
        store._require_no_pending_quarantine_intent()
    except HistoryStartupError as exc:
        if not exc.reason.startswith((SUMMARY, UNFINISHED)):
            raise HistoryBackupError(exc.reason) from exc
        # A restore can leave two notes, read in any order, and both can name files and be too long here.
        # Admin shows the one it knows whole.
        raise HistoryBackupError(RESTORE_PENDING if has_marker(store.file_path.parent) else RESTORE_AGAIN) from exc


def is_damage(exc: BaseException | None) -> bool:
    """Whether reading segmented History failed because of its files, not because of a limit, a file beside them, the disk or a lock."""
    from history_service.segment_reader import SegmentFileStateError, SegmentLimitError

    damage = False
    while exc is not None:  # The readers wrap an error more than once.
        if type(exc) is sqlite3.DatabaseError or isinstance(exc, FileNotFoundError):
            return True
        if isinstance(exc, (SegmentFileStateError, SegmentLimitError, OSError, sqlite3.Error)):
            return False
        damage = damage or isinstance(exc, ValueError)
        exc = exc.__cause__
    return damage


def member_error(exc: Exception) -> ValueError:
    """The refusal for a History copy in an archive whose check raised ``exc``."""
    # sqlite3 raises exactly DatabaseError for a damaged file; its subclasses mean locked, full, unsupported and so on.
    if not isinstance(exc, sqlite3.Error) or type(exc) is sqlite3.DatabaseError:
        return HistoryBackupError("Backup bundle selected history_db member is invalid.")
    code = getattr(exc, "sqlite_errorname", None) or type(exc).__name__
    logger.error("The History copy in a backup could not be checked with SQLite %s.", sqlite3.sqlite_version, exc_info=exc)
    return HistoryCheckError(
        f"The History copy in this backup could not be checked ({code}, SQLite {sqlite3.sqlite_version}). "
        "This does not mean that it is damaged. Check the free disk space and the SQLite version, then try again."
    )


def has_history(store: HistoryStore) -> bool:
    """False only for a History folder that was never used; lost or empty History is an error."""
    # Imported here so that store.py still loads where fcntl does not exist.
    from history_service.migration_lock import history_write_lock

    db, catalog = store.file_path, store.segment_catalog_path

    def complete() -> bool:
        return all(path_entry_exists(path) and path.lstat().st_size for path in (db, catalog) if path is not None)

    if complete():
        return True  # The copy takes the lock itself, with its own wait.
    with history_write_lock(db, blocking=True):
        require_no_pending_recovery(store)
        if complete():
            return True  # Another process was replacing it.
        # Only used History is ever segmented, and a log, a set-aside copy or a
        # pause marker outlives a lost database.
        if catalog is not None or any(name.startswith(db.name) for name in os.listdir(db.parent)):
            raise unusable(store)
    return False


def copy_history(store: HistoryStore, target: str, *, count_oversized: bool) -> tuple[tuple[int, int] | None, Any]:
    """Copy for ``HistoryStore._write_backup``: the identity of the copied file and any over-long fields.

    History's own copies and the rollback copy of a restore (``count_oversized``)
    use the ordinary open, which folds the log into the database when it closes.
    """
    from history_service.store import count_oversized_restored_timestamps

    if not store._initialize_enabled and not count_oversized:
        return copy_snapshot(store, target), None
    identity = store._database_file_identity()
    with closing(store._connect()) as source, closing(sqlite3.connect(target)) as copy:
        copy.execute("PRAGMA journal_mode=MEMORY")
        source.backup(copy)
        copy.commit()
        return identity, count_oversized_restored_timestamps(copy) if count_oversized else None


def copy_snapshot(store: HistoryStore, target: str | Path, *, lock_held: bool = False) -> tuple[int, int] | None:
    """Copy the live database to ``target``; return the identity of the file that was copied."""
    from history_service.migration_lock import history_write_lock

    with nullcontext() if lock_held else history_write_lock(store.file_path, blocking=True):
        require_no_pending_recovery(store)
        identity = store._database_file_identity()
        # Unlike the ordinary open, mode=rw never creates a missing database.
        source = sqlite3.connect(f"{store.file_path.absolute().as_uri()}?mode=rw", uri=True)
    with closing(source), closing(sqlite3.connect(target)) as copy:
        try:
            # backup() retries a locked source for ever. Starting the read here
            # applies the connection's timeout, as the ordinary open does.
            source.execute("BEGIN")
            source.execute("SELECT 1 FROM sqlite_master").fetchone()
            copy.execute("PRAGMA journal_mode=MEMORY")
            source.backup(copy)
        except BaseException as exc:
            # Closing would fold the log into a damaged database and delete it.
            # An empty log holds nothing, and left behind it can lock History out.
            wal = Path(f"{store.file_path}-wal")
            if path_entry_exists(wal) and wal.lstat().st_size:
                source.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            # sqlite3 raises exactly DatabaseError for a damaged file; its subclasses mean locked, full and so on.
            if type(exc) is sqlite3.DatabaseError:
                raise unusable(store) from exc
            raise
    return identity
