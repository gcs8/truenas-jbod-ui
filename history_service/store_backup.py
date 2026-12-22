"""History exports: read an existing generation without running store startup."""

from __future__ import annotations

import os
import sqlite3
import stat
import time
from contextlib import closing, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING

from history_service import migration_lock
from history_service.segment_catalog import path_entry_exists

if TYPE_CHECKING:
    from history_service.store import HistoryStore


def _sidecar_size(path: Path, suffix: str) -> int:
    try:
        info = Path(f"{path}{suffix}").lstat()
    except FileNotFoundError:
        return 0
    if not stat.S_ISREG(info.st_mode):
        raise sqlite3.OperationalError("History sidecar is not a regular file.")
    return info.st_size


def has_history_source(store: HistoryStore) -> bool:
    """Only an unused History directory can give a reduced backup."""
    if store._initialize_enabled or store._database_file_identity() is not None:
        return True
    with migration_lock.history_snapshot_lock(store.file_path):
        store._require_no_pending_quarantine_intent()
        store._require_no_pending_lifecycle_markers()
        if store._database_file_identity() is not None:
            return True
        if (
            (store.segment_catalog_path is not None and path_entry_exists(store.segment_catalog_path))
            or any(_sidecar_size(store.file_path, suffix) for suffix in ("-wal", "-journal", "-shm"))
            or store._quarantine_evidence_timestamps()
            or store.read_collection_pause()[0]
        ):
            raise sqlite3.OperationalError("History database is missing but History recovery evidence remains.")
        return False


def open_source(store: HistoryStore, *, lock_held: bool = False) -> sqlite3.Connection:
    from history_service.store import require_restorable_schema_version

    path = store.file_path
    with nullcontext() if lock_held else migration_lock.history_snapshot_lock(path):
        store._require_no_pending_quarantine_intent()
        store._require_no_pending_lifecycle_markers()
        if not path.lstat().st_size:
            raise sqlite3.DatabaseError("History database file is empty.")
        # Do not let a read-write SQLite open roll back a hot journal.
        if _sidecar_size(path, "-journal"):
            raise sqlite3.OperationalError("History rollback journal requires recovery.")
        header = store._read_schema_version_from_header(path)
        if header is not None:
            require_restorable_schema_version(header)
        wal = _sidecar_size(path, "-wal")
        shm = path_entry_exists(f"{path}-shm")
        # SQLite can silently downgrade mode=rw to read-only. Such an open
        # can create WAL sidecars in a writable directory but cannot retire them.
        if not os.access(path, os.W_OK) and not (wal and shm) and os.access(path.parent, os.W_OK):
            raise sqlite3.OperationalError("Cannot safely create History sidecars for a read-only database.")
        # Unlike mode=ro, rw never creates the main file but lets the last
        # connection retire its empty WAL and SHM. Never unlink them ourselves.
        source = sqlite3.connect(f"{path.absolute().as_uri()}?mode=rw", uri=True, timeout=0)
        try:
            source.execute("PRAGMA query_only=ON")
            if wal:
                # A byte copy can succeed even when later archive validation
                # finds damage. Protect the old log on both success and failure.
                source.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
                if not shm:
                    # A stopped writer left a WAL without its index. Rebuild
                    # the index in memory, not as a backup-user-owned SHM.
                    source.execute("PRAGMA locking_mode=EXCLUSIVE")
            return source
        except BaseException:
            source.close()
            raise


def copy_snapshot(store: HistoryStore, target: str | Path, *, lock_held: bool = False) -> None:
    from history_service.store import require_restorable_schema_version

    # Connection.backup retries BUSY/LOCKED indefinitely even with timeout=0.
    # Time only a continuous stall, never the duration of a healthy copy.
    stalled_since: float | None = None

    def progress(status: int, remaining: int, total: int) -> None:
        nonlocal stalled_since
        if status not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            stalled_since = None
        elif stalled_since is None:
            stalled_since = time.monotonic()
        elif time.monotonic() - stalled_since >= migration_lock.SNAPSHOT_WAIT_SECONDS:
            raise sqlite3.OperationalError("History SQLite backup stalled for five minutes.")

    with closing(open_source(store, lock_held=lock_held)) as source, closing(sqlite3.connect(target)) as copy:
        copy.execute("PRAGMA journal_mode=MEMORY")
        source.backup(copy, progress=progress)
        # Check the WAL-inclusive version on the snapshot, not a second live
        # mode=ro connection that could leave its own shared-memory file.
        require_restorable_schema_version(copy.execute("PRAGMA user_version").fetchone()[0])
