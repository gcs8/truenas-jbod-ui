"""Let a FULL restore replace a history database that cannot be snapshotted.

A healthy database, or one SQLite can recover, never gets here. Anything else is
renamed, never copied or deleted, and the incoming database takes its place.
"""

from __future__ import annotations

import errno
import logging
import os
import re
import shutil
import sqlite3
import stat
from contextlib import ExitStack, closing, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from history_service import restore_marker
from history_service.segment_catalog import path_entry_exists
from history_service.startup import HistoryStartupError

if TYPE_CHECKING:
    from history_service.store import HistoryStore


_PREFIX = ".damaged-before-restore-"
_SUFFIXES = ("", "-journal", "-wal", "-shm")
# These say that the check could not run, not that the database is damaged.
_NOT_DAMAGE = frozenset({
    sqlite3.SQLITE_PERM, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_NOMEM,
    sqlite3.SQLITE_READONLY, sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_FULL,
    sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_PROTOCOL, sqlite3.SQLITE_AUTH,
})


def _is_record(main: Path, name: str) -> bool:
    stamp = r"[0-9]{8}T[0-9]{6}\.[0-9]{6}Z"
    return re.fullmatch(re.escape(main.name + _PREFIX) + stamp + r"\.pending", name) is not None


def pending_restore(main: Path) -> bool:
    return main.parent.exists() and any(_is_record(main, name) for name in os.listdir(main.parent))


def check_restore_intent(main: Path, name: str) -> None:
    # The name alone stops startup, including after a short write. History
    # need not be able to read a private record created by a different UID.
    if name == restore_marker.NAME and (interrupted := restore_marker.notice("history", main.parent)):
        raise HistoryStartupError(interrupted)
    if _is_record(main, name):
        raise HistoryStartupError(
            "History recovery required: a FULL restore was interrupted. Restore the backup again in Admin. "
            f"The earlier files are kept as {name.removesuffix('.pending')}*."
        )


def _present(main: Path) -> list[Path]:
    return [path for suffix in _SUFFIXES if path_entry_exists(path := Path(f"{main}{suffix}"))]


def _is_special(path: Path) -> bool:
    return not stat.S_ISREG(path.lstat().st_mode)


def _same(path: Path, expected: os.stat_result | None) -> bool:
    """Whether ``path`` is still the file seen earlier, or still absent."""
    try:
        found = path.lstat()
    except FileNotFoundError:
        return expected is None
    return expected is not None and os.path.samestat(found, expected)


def _code(error: sqlite3.Error) -> int:
    return (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF


def _reports_damage(connection: sqlite3.Connection, *, snapshot: bool = True) -> bool:
    from history_service.store import count_oversized_restored_timestamps

    try:
        result = str(connection.execute("PRAGMA quick_check(1)").fetchone()[0])
        # The rollback snapshot scans these. quick_check can miss what stops it.
        if snapshot:
            count_oversized_restored_timestamps(connection)
    except UnicodeDecodeError:
        return True
    except sqlite3.Error as error:
        if _code(error) in _NOT_DAMAGE:
            raise
        return True
    if any(int(code) & 0xFF in _NOT_DAMAGE for code in re.findall(r"error code[ =](\d+)", result)):
        raise sqlite3.OperationalError(result)
    return result != "ok"


def _has_open_log(main: Path) -> bool:
    """Whether opening the database could make SQLite replay and delete a file.

    A finished journal is empty or starts with a zero byte.
    """
    for suffix in ("-journal", "-wal"):
        try:
            with open(f"{main}{suffix}", "rb") as stream:
                if stream.read(1) not in (b"", b"\0"):
                    return True
        except OSError:
            continue
    return False


def _is_damaged(main: Path, scratch: Path, *, strict: bool = False) -> bool:
    """Check a private copy, where SQLite can replay a log or journal.

    History itself is only read, and no file appears next to it. The copy is
    opened like the snapshot's source: SQLite checks less on a read-only file.
    If the check cannot run, a database with an open journal or log counts as
    damaged: it is set aside unopened, so nothing in it can be lost. Otherwise,
    or if a running writer changes the files each time, the snapshot decides.
    """
    def state() -> dict[Path, tuple[int, int, int]]:
        found = {path: path.stat() for path in _present(main) if not path.name.endswith("-shm")}
        return {path: (info.st_ino, info.st_size, info.st_mtime_ns) for path, info in found.items()}

    for _ in range(3):
        try:
            before = state()
            with TemporaryDirectory(dir=scratch, ignore_cleanup_errors=True) as folder:
                for path in before:
                    shutil.copyfile(path, Path(folder, path.name))
                with closing(sqlite3.connect(Path(folder, main.name))) as connection:
                    damaged = _reports_damage(connection)
            if not damaged and not strict:
                return False
            if state() == before:
                return damaged
        except FileNotFoundError:
            continue  # A running writer finished with its journal.
        except (OSError, sqlite3.Error):
            if strict:
                raise  # Segmented restore has no rollback snapshot to check instead.
            return _has_open_log(main)
    if strict:
        raise ValueError("History changed during the check. Stop History and retry the restore.")
    return False


def _segmented_check(main: Path, scratch: Path, present: list[Path]) -> bool:
    wal = Path(f"{main}-wal")
    if Path(f"{main}-journal") not in present and (wal not in present or not wal.stat().st_size):
        # Nothing to replay. No rollback snapshot or second timestamp scan.
        with closing(sqlite3.connect(main.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            return _reports_damage(db, snapshot=False)
    needed = sum(path.stat().st_size for path in present if path != Path(f"{main}-shm"))
    if shutil.disk_usage(scratch).free >= needed:
        try:
            return _is_damaged(main, scratch, strict=True)
        except OSError as error:
            if error.errno not in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
                raise
    logging.getLogger(__name__).warning("No space for the History check copy. Trying the live checkpoint instead.")
    return False


def segmented_damage(store: HistoryStore, scratch: Path) -> DamagedHistory | None:
    """Under the writer lock, before a checkpoint can change the evidence."""
    main = store.file_path
    present = _present(main)
    for path in present:
        if _is_special(path) or path.lstat().st_nlink != 1:
            raise ValueError(f"History needs a single-link regular file: {path.name}.")
    checked = main.lstat() if main in present else None
    if pending_restore(main) or (checked is not None and _segmented_check(main, scratch, present)):
        return DamagedHistory(store, checked)
    return None


def rollback_copy(store: HistoryStore, directory: Path) -> tuple[Path | None, DamagedHistory | None]:
    main = store.file_path
    present = _present(main)
    checked = main.lstat() if main in present else None
    interrupted = pending_restore(main)
    # SQLite refuses a sidecar that is a link. Leave that to it, and never move one.
    linked = any(_is_special(path) for path in present if path != main)
    if interrupted or (present and not linked and (checked is None or _is_damaged(main, directory.parent))):
        return None, DamagedHistory(store, checked)
    try:
        return (store._create_rollback_snapshot(directory) if checked else None), None
    except sqlite3.DatabaseError as error:
        # Only if the check could not run, for example without space for a copy.
        if linked or _code(error) not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            raise
        return None, DamagedHistory(store, checked)


def finish_restore(
    store: HistoryStore, import_seeds: tuple[tuple[str, int], ...] | None,
    *, initialize: bool, validated: bool,
) -> None:
    from history_service.store import _COUNT_TABLE_COLUMNS

    if initialize:
        store._initialize_schema(migration_lock_held=True, import_seeds=import_seeds)
    elif validated or import_seeds:
        # Admin skips schema startup. Install triggers and verified seeds
        # so mutations keep counters exact before restart.
        with closing(store._connect(migration_lock_held=True)) as connection, connection:
            if import_seeds:
                connection.execute(f"CREATE TABLE IF NOT EXISTS history_table_counts {_COUNT_TABLE_COLUMNS}")
            store._ensure_table_count_triggers(connection)
            if import_seeds:
                store._seed_import_counts(connection, import_seeds)


class DamagedHistory:
    """Set the live files aside until the import is decided. Only move known files.

    ``checked`` is the database file the check looked at, or None if only its
    log or journal was left. A ``.pending`` record stops History from starting
    while files are moved; the next restore sets everything aside again.
    """

    def __init__(self, store: HistoryStore, checked: os.stat_result | None) -> None:
        self.store = store
        self.main = store.file_path
        self.checked = checked
        self.stem = f"{self.main}{_PREFIX}{datetime.now(timezone.utc):%Y%m%dT%H%M%S.%fZ}"
        self.intent = Path(self.stem + ".pending")
        self.intent_info: os.stat_result | None = None
        self.candidate: os.stat_result | None = None
        self.moved: dict[Path, os.stat_result] = {}
        self.cleared = False
        self.earlier: list[Path] = []
        self.kept: list[str] = []
        self.locks = ExitStack()

    def hold_for_decision(self, store: HistoryStore) -> nullcontext:
        """Keep the non-reentrant writer fence through commit or rollback."""
        from history_service.store import history_write_lock

        if store is not self.store:
            raise ValueError("History restore target changed.")
        self.locks.enter_context(history_write_lock(self.main, blocking=False))
        return nullcontext()

    def _aside(self, live: Path) -> Path:
        return Path(self.stem + live.name[len(self.main.name):])

    def publish(
        self, path: Path, descriptor: int, content: tuple[int, str],
        seeds: tuple[tuple[str, int], ...] | None,
    ) -> None:
        """Called with both store locks held, after all incoming member checks."""
        from history_service.store import HistoryStore, VALIDATED_MEMBER_CHANGED_MESSAGE

        store = self.store
        store._refuse_private_copy_side_files(path)
        if store._hash_private_publication_descriptor(descriptor) != content:
            raise ValueError(VALIDATED_MEMBER_CHANGED_MESSAGE)
        # Finish schema/count work in private. No SQLite open on the new live
        # path can create sidecars that rollback would have to guess about.
        private = HistoryStore(str(path), initialize=False)
        finish_restore(private, seeds, initialize=store._initialize_enabled, validated=True)
        store._refuse_private_copy_side_files(path)
        owner = self.checked or self.main.parent.stat()
        os.fchown(descriptor, owner.st_uid, owner.st_gid)
        if self.checked is not None:
            os.fchmod(descriptor, stat.S_IMODE(owner.st_mode))
        prepared = store._hash_private_publication_descriptor(descriptor)
        self.set_aside(os.fstat(descriptor))
        store._publish_replacement(
            path, self.main, temp_descriptor=os.dup(descriptor), expected_content=prepared,
        )

    def set_aside(self, candidate: os.stat_result) -> None:
        from history_service.store import RENAME_NOREPLACE

        store = self.store
        self.candidate = candidate
        store._require_no_pending_quarantine_intent(restoring=True)
        store._require_no_pending_lifecycle_markers()
        if not _same(self.main, self.checked):
            raise ValueError("The History database was replaced during the restore. Restore the backup again.")
        names = sorted(os.listdir(self.main.parent))
        self.earlier = [self.main.with_name(name) for name in names if _is_record(self.main, name)]
        self.kept = [str(self.main.with_name(name)) for name in names
                     if self.earlier and name.startswith(self.main.name + _PREFIX) and not name.endswith(".pending")]
        for live in _present(self.main):
            if _is_special(live):
                raise ValueError(f"{live.name} is not a regular file. Remove it, then restore the backup again.")
        self._record_intent()
        try:
            for live in reversed(_present(self.main)):
                info = live.lstat()
                store._rename_at2(live, self._aside(live), flags=RENAME_NOREPLACE)
                self.moved[live] = info
            self.cleared = True
            store._fsync_directory(self.main.parent)
            self._require_only()
        except OSError as error:
            if error.errno in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                raise ValueError("History needs a filesystem that supports rename without overwriting.") from error
            raise
        store._journal_mode_identity = None
        self.kept[:0] = [str(self._aside(live)) for live in reversed(self.moved)]

    def _record_intent(self) -> None:
        try:
            self.store._publish_quarantine_intent(self.intent)
        except OSError as error:
            if not self.cleared and not self.moved and not isinstance(error, FileExistsError):
                self.intent.unlink(missing_ok=True)
            raise ValueError(f"Cannot save History recovery record {self.intent.name}: {error.strerror}.") from error
        self.intent_info = self.intent.lstat()

    def _require_only(self, *expected: Path) -> None:
        if unexpected := set(_present(self.main)) - set(expected):
            raise ValueError(f"Unexpected History file during restore: {min(unexpected).name}.")

    def _require_kept(self) -> None:
        for path, info in ((self.intent, self.intent_info), *((self._aside(p), i) for p, i in self.moved.items())):
            if not _same(path, info):
                raise ValueError(f"History file changed during restore: {path.name}.")

    def _clear(self, *records: Path) -> None:
        for record in (*records, self.intent):
            record.unlink()
        self.intent_info = None
        self.store._fsync_directory(self.main.parent)

    def commit(self) -> None:
        with self.store._lock:
            self._require_only(self.main)
            if not _same(self.main, self.candidate):
                raise ValueError(f"History file changed during restore: {self.main.name}.")
            self._require_kept()
            self._clear(*self.earlier)

    def rollback(self) -> None:
        if not self.cleared and not self.moved and self.intent_info is None:
            return
        try:
            with self.store._lock:
                self._undo_locked()
        except Exception as error:
            raise RuntimeError(
                f"History recovery required. Restore the backup again. Earlier files are kept as {self.stem}*: {error}"
            ) from error

    def _undo_locked(self) -> None:
        from history_service.store import RENAME_NOREPLACE

        store = self.store
        if self.intent_info is None:
            # Re-arm the startup fence if the final commit barrier failed.
            self._record_intent()
        self._require_kept()
        incoming = Path(self.stem + ".rollback")
        published = self.cleared and _same(self.main, self.candidate)
        if self.cleared:
            self._require_only(*([self.main] if published else []))
        if published:
            # Away from the old log's name: a crash must not pair the two.
            store._rename_at2(self.main, incoming, flags=RENAME_NOREPLACE)
        for live in reversed(self.moved):
            store._rename_at2(self._aside(live), live, flags=RENAME_NOREPLACE)
        store._journal_mode_identity = None
        store._hot_summary_counts.clear()
        store._fsync_directory(self.main.parent)
        if published:
            incoming.unlink()
        # Earlier interrupted restores still need their record, or this one.
        if all(map(path_entry_exists, self.earlier)):
            self._clear()
