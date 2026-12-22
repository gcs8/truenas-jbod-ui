"""Read-only History backup helpers behind the ``HistoryStore`` compatibility methods.

``HistoryStore`` keeps ownership of paths, locks, and lifecycle checks. Helpers
here look up mutable module globals (``sqlite3``, ``history_write_lock``,
``time``, ``logger``, and constants) on ``store_module`` at call time, matching
``store_schema`` and ``store_retention_pass`` so existing replacements on
``history_service.store`` still apply.
"""

from __future__ import annotations

import errno
import os
import sqlite3
import stat
from contextlib import ExitStack, closing, contextmanager, nullcontext
from pathlib import Path
from types import ModuleType
from typing import Any, Iterator


def _is_lock_busy_error(exc: sqlite3.OperationalError) -> bool:
    cause = exc.__cause__
    return isinstance(cause, BlockingIOError) or getattr(cause, "errno", None) == errno.EADDRINUSE


@contextmanager
def backup_write_lock(store_module: ModuleType, store: Any) -> Iterator[None]:
    """Acquire the History write lock, bounded to the connect timeout for non-init stores."""

    if store._initialize_enabled:
        with store_module.history_write_lock(store.file_path, blocking=True):
            yield
        return

    deadline = store_module.time.monotonic() + store_module.SQLITE_CONNECT_TIMEOUT_SECONDS
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(store_module.history_write_lock(store.file_path, blocking=False))
                break
            except sqlite3.OperationalError as exc:
                if not _is_lock_busy_error(exc):
                    raise
                remaining = deadline - store_module.time.monotonic()
                if remaining <= 0:
                    raise
                store_module.time.sleep(min(0.05, remaining))
        yield


def has_history_source(store: Any) -> bool:
    """Return whether a non-initializing store has a database or segment catalog to back up."""

    if store._initialize_enabled:
        return True
    return store._database_file_identity() is not None or (
        store.segment_catalog_path is not None and store.segment_catalog_path.exists()
    )


def open_backup_source(
    store_module: ModuleType,
    store: Any,
    *,
    migration_lock_held: bool = False,
) -> sqlite3.Connection:
    """Open History for backup reading without creating, upgrading, repairing, or moving it."""

    if store._initialize_enabled:
        return store._connect(migration_lock_held=migration_lock_held)

    lock_context = nullcontext() if migration_lock_held else backup_write_lock(store_module, store)
    with lock_context:
        store._require_no_pending_quarantine_intent()
        store._require_no_pending_lifecycle_markers()
        metadata = os.lstat(store.file_path)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(f"History database path {store.file_path} is not a regular file.")
        if metadata.st_size == 0:
            raise sqlite3.DatabaseError("History database file is empty (0 bytes).")
        store._require_supported_schema_version()
        connection = store_module.sqlite3.connect(
            f"{store.file_path.absolute().as_uri()}?mode=ro",
            uri=True,
            timeout=store_module.SQLITE_CONNECT_TIMEOUT_SECONDS,
        )
        connection.row_factory = store_module.sqlite3.Row
        return connection


def write_backup(
    store_module: ModuleType,
    store: Any,
    backup_dir: str | Path,
    *,
    snapshot_label: str | None,
    retention_count: int,
    long_term_backup_dir: str | Path | None,
    weekly_retention_count: int,
    monthly_retention_count: int,
    count_oversized_timestamps: bool,
) -> tuple[Path | None, Any]:
    """Copy, publish and rotate one backup.

    With ``count_oversized_timestamps`` the over-long timestamp fields are
    counted on the private copy before it is published (#1292).
    """

    if not store._initialize_enabled:
        with backup_write_lock(store_module, store):
            store._require_no_pending_quarantine_intent()
            store._require_no_pending_lifecycle_markers()
            catalog_exists = (
                store.segment_catalog_path is not None and store.segment_catalog_path.exists()
            )
            if store._database_file_identity() is None and not catalog_exists:
                if store._quarantine_evidence_timestamps() or store.read_collection_pause()[0]:
                    raise sqlite3.OperationalError(
                        "History database is missing while history recovery or pause is active."
                    )
                return None, None
    store._require_unsegmented_operation("v1 backup")
    backup_root = Path(backup_dir)
    store._ensure_backup_directory(backup_root)
    store._normalize_shared_path_permissions(backup_root, is_dir=True)
    backup_name = f"{store.file_path.stem}-{store._backup_stamp(snapshot_label)}.sqlite3"
    final_path = backup_root / backup_name
    temp_fd, temp_path = store._create_private_replacement_file(
        backup_root,
        prefix=f".{backup_name}.",
        suffix=".tmp",
    )
    temp_metadata = os.fstat(temp_fd)

    try:
        # The copy is an ordinary WAL read: it needs neither the cross-process
        # lifecycle lock nor the in-process write lock, so readers in other
        # containers and this collector's own writes keep going while it runs.
        # A restore, quarantine or segmented lifecycle step may replace the
        # hot file meanwhile, so the source identity is recorded first and
        # re-checked under the publication lock; a copy of a replaced file is
        # discarded instead of published as a current backup.
        source_identity = store._database_file_identity()
        with closing(open_backup_source(store_module, store)) as source_connection, closing(
            store_module.sqlite3.connect(f"/proc/self/fd/{temp_fd}")
        ) as backup_connection:
            backup_connection.execute("PRAGMA journal_mode=MEMORY")
            source_connection.backup(backup_connection)
            backup_connection.commit()
            oversized_timestamps = (
                store_module.count_oversized_restored_timestamps(backup_connection)
                if count_oversized_timestamps
                else None
            )
        with backup_write_lock(store_module, store):
            with store._lock:
                if source_identity is None or store._database_file_identity() != source_identity:
                    raise store_module.HistoryBackupSourceReplacedError(
                        "The history database was replaced while the backup copy ran; "
                        "the copy was discarded and the next backup pass will retry."
                    )
                publish_descriptor = temp_fd
                temp_fd = None
                store._publish_replacement(
                    temp_path,
                    final_path,
                    temp_descriptor=publish_descriptor,
                )
                store._prune_backup_snapshots(backup_root, retention_count)
                try:
                    store._promote_long_term_backups(
                        final_path,
                        snapshot_label=snapshot_label,
                        long_term_backup_dir=long_term_backup_dir,
                        weekly_retention_count=weekly_retention_count,
                        monthly_retention_count=monthly_retention_count,
                    )
                except Exception as exc:  # noqa: BLE001 - best-effort archival path should not break local backup rotation.
                    store_module.logger.warning(
                        "History long-term backup promotion failed for %s: %s",
                        final_path,
                        exc,
                    )
    finally:
        if temp_fd is not None:
            os.close(temp_fd)
        store._discard_owned_path(temp_path, temp_metadata)

    return final_path, oversized_timestamps
