"""Single-writer SQLite WAL connection pool for HistoryStore.

Keeps one write connection open per ``HistoryStore`` instance across serialized
``_execute_write`` calls while closing and invalidating it whenever the database
file identity changes, lifecycle/quarantine/backup/reclaim boundaries run, or
an error occurs. Cross-thread invalidation waits for any active write operation
to finish before closing the connection so concurrent backups or reclamation
never close a connection out from under an in-flight transaction.
"""

from __future__ import annotations

import sqlite3
import threading
import weakref
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

SQLITE_MMAP_SIZE_BYTES = 0
SQLITE_WAL_AUTOCHECKPOINT_PAGES = 4000


def _close_connection_holder(holder: list[sqlite3.Connection | None]) -> None:
    conn = holder[0]
    holder[0] = None
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def configure_wal_connection(connection: sqlite3.Connection) -> None:
    """Apply safe WAL performance PRAGMAs while respecting the 24 MiB RSS cap."""
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute(f"PRAGMA wal_autocheckpoint={SQLITE_WAL_AUTOCHECKPOINT_PAGES}")
    if SQLITE_MMAP_SIZE_BYTES > 0:
        connection.execute(f"PRAGMA mmap_size={SQLITE_MMAP_SIZE_BYTES}")


class WriteConnectionPool:
    """Identity-checked single-connection pool owned by a HistoryStore."""

    def __init__(self, file_path: Path) -> None:
        self._file_path = file_path
        self._cond = threading.Condition()
        self._conn: sqlite3.Connection | None = None
        self._identity: tuple[int, int] | None = None
        self._holder: list[sqlite3.Connection | None] = [None]
        self._owner_thread_id: int | None = None
        self._close_requested = False
        weakref.finalize(self, _close_connection_holder, self._holder)

    def _current_identity(self) -> tuple[int, int] | None:
        try:
            st = self._file_path.stat()
            return (int(st.st_dev), int(st.st_ino))
        except OSError:
            return None

    def _pop_connection_locked(self) -> sqlite3.Connection | None:
        conn = self._conn
        self._conn = None
        self._identity = None
        self._holder[0] = None
        return conn

    @staticmethod
    def _close_quietly(conn: sqlite3.Connection | None) -> None:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def close(self) -> None:
        current_tid = threading.get_ident()
        conn_to_close: sqlite3.Connection | None = None
        with self._cond:
            if self._owner_thread_id is not None and self._owner_thread_id != current_tid:
                self._close_requested = True
                while self._owner_thread_id is not None:
                    self._cond.wait()
            if self._owner_thread_id == current_tid:
                self._close_requested = True
                return
            self._close_requested = False
            conn_to_close = self._pop_connection_locked()
        self._close_quietly(conn_to_close)

    def acquire(
        self,
        *,
        connect: Callable[[], sqlite3.Connection],
        check_quarantine: Callable[[], None],
    ) -> sqlite3.Connection:
        current_identity = self._current_identity()
        stale_conn: sqlite3.Connection | None = None
        with self._cond:
            if (
                self._conn is not None
                and current_identity is not None
                and current_identity == self._identity
            ):
                existing = self._conn
            else:
                existing = None
                stale_conn = self._pop_connection_locked()
        if stale_conn is not None:
            self._close_quietly(stale_conn)
        if existing is not None:
            try:
                check_quarantine()
                return existing
            except BaseException:
                self._discard_locked(existing)
                raise
        conn = connect()
        with self._cond:
            self._conn = conn
            self._identity = self._current_identity()
            self._holder[0] = conn
        return conn

    def _discard_locked(self, conn: sqlite3.Connection | None) -> None:
        if conn is None:
            return
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        with self._cond:
            if self._conn is conn:
                self._pop_connection_locked()
        self._close_quietly(conn)

    def discard_after_error(self, conn: sqlite3.Connection | None) -> None:
        self._discard_locked(conn)

    def execute_write(
        self,
        store: object,
        operation: Callable[[sqlite3.Connection], object],
        *,
        retry_attempts: int,
        retry_delay_seconds: float,
        sleep: Callable[[float], None],
    ) -> object:
        try:
            store._require_no_pending_lifecycle_markers()  # type: ignore[attr-defined]
        except BaseException:
            self.close()
            raise
        readonly_repair_attempted = False
        lock_retry_count = 0
        current_tid = threading.get_ident()
        while True:
            use_pool = "_connect" not in store.__dict__ and "_connect_locked" not in store.__dict__
            pooled_conn: sqlite3.Connection | None = None
            if not use_pool:
                self.close()
            with self._cond:
                self._owner_thread_id = current_tid
            try:
                if use_pool:
                    pooled_conn = self.acquire(
                        connect=lambda: store._connect(migration_lock_held=True),  # type: ignore[attr-defined]
                        check_quarantine=store._require_no_pending_quarantine_intent,  # type: ignore[attr-defined]
                    )
                    result = operation(pooled_conn)
                    pooled_conn.commit()
                    return result
                with closing(store._connect(migration_lock_held=True)) as connection:  # type: ignore[attr-defined]
                    result = operation(connection)
                    connection.commit()
                    return result
            except sqlite3.OperationalError as exc:
                self.discard_after_error(pooled_conn)
                if not readonly_repair_attempted and store._is_readonly_database_error(exc):  # type: ignore[attr-defined]
                    readonly_repair_attempted = True
                    if store._attempt_readonly_database_repair(exc):  # type: ignore[attr-defined]
                        continue
                if store._is_database_locked_error(exc) and lock_retry_count < retry_attempts:  # type: ignore[attr-defined]
                    lock_retry_count += 1
                    sleep(retry_delay_seconds * lock_retry_count)
                    continue
                raise
            except BaseException:
                self.discard_after_error(pooled_conn)
                raise
            finally:
                deferred_close: sqlite3.Connection | None = None
                with self._cond:
                    self._owner_thread_id = None
                    if self._close_requested:
                        self._close_requested = False
                        deferred_close = self._pop_connection_locked()
                    self._cond.notify_all()
                self._close_quietly(deferred_close)
