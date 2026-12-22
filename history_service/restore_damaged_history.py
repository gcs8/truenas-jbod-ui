"""A v1 FULL restore can retain a damaged generation instead of a SQL snapshot."""

from __future__ import annotations

import errno
import os
import re
import sqlite3
import stat
from contextlib import ExitStack, closing, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from history_service.segment_catalog import path_entry_exists
from history_service.startup import HistoryStartupError

if TYPE_CHECKING:
    from history_service.store import HistoryStore


_PREFIX = ".damaged-before-restore-"
_SIDECARS = ("-wal", "-shm")
_UNSUPPORTED = "History repair requires a filesystem that supports rename without overwriting."


def check_restore_intent(main: Path, name: str) -> None:
    # The name alone fences startup, including after a short write. History
    # need not be able to read a private intent created by a different UID.
    if not name.startswith(main.name + _PREFIX) or not name.endswith(".pending"):
        return
    stem = name.removesuffix(".pending")
    if re.fullmatch(r"[0-9]{8}T[0-9]{6}\.[0-9]{6}Z", stem[len(main.name + _PREFIX):]):
        raise HistoryStartupError(
            f"History recovery required: interrupted FULL restore. Inspect {main.name}, "
            f"{stem}, {stem}-wal, {stem}-shm and {stem}.rollback before clearing {name}."
        )


class _DamagedSource(Exception):
    """A read-only SQLite check, not a snapshot failure, confirmed damage."""

    def __init__(self, files: dict[Path, os.stat_result]) -> None:
        self.files = files


def _rollback_source(store: HistoryStore) -> sqlite3.Connection:
    from history_service.store import history_write_lock

    with history_write_lock(store.file_path, blocking=True):
        store._require_no_pending_quarantine_intent()
        store._require_no_pending_lifecycle_markers()
        files = _generation(store.file_path)
        # A normal open can enable WAL (rewriting a DELETE-mode header) or
        # recover a hot journal. Check the WAL-aware source before either.
        wal = Path(f"{store.file_path}-wal")
        reader = store._readonly_connection() if wal in files else closing(
            sqlite3.connect(store.file_path.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)
        )
        with reader as live:
            try:
                result = live.execute("PRAGMA quick_check(1)").fetchone()[0]
            except sqlite3.DatabaseError as error:
                code = (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF
                if code not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                    raise
                damaged = True
            else:
                # B-tree corruption can be returned as a diagnostic row rather
                # than an exception. Never accept a failed I/O as corruption.
                codes = re.findall(r"returns error code (\d+)", result)
                if result != "ok" and (
                    not result.startswith("*** in database main ***")
                    or any(int(code) & 0xFF != sqlite3.SQLITE_CORRUPT for code in codes)
                ):
                    raise ValueError("History did not pass its pre-restore integrity check.")
                damaged = result != "ok"
        observed = _generation(store.file_path)
        if (wal in files) != (wal in observed):
            raise ValueError("History WAL changed during inspection.")
        for path, info in files.items():
            if path == store.file_path or path == wal:
                _require(path, info)
            elif not store._path_matches_metadata(path, info):
                raise ValueError("History SHM changed during inspection.")
        if damaged:
            raise _DamagedSource(observed)
        # Only after a clean check: use the normal read-write open and WAL checkpoint.
        return store._connect_locked()


def copy_snapshot(store: HistoryStore, descriptor: int, *, rollback: bool):
    from history_service.store import count_oversized_restored_timestamps

    source = _rollback_source(store) if rollback else store._connect()
    with closing(source), closing(sqlite3.connect(f"/proc/self/fd/{descriptor}")) as target:
        target.execute("PRAGMA journal_mode=MEMORY")
        source.backup(target)
        target.commit()
        return count_oversized_restored_timestamps(target) if rollback else None


def _regular(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"History restore requires a single-link regular file: {path.name}.")
    return info


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
        info.st_uid, info.st_gid, info.st_mode,
    )


def _refuse_journal(main: Path) -> None:
    journal = Path(f"{main}-journal")
    if path_entry_exists(journal):
        raise ValueError(f"SQLite rollback journal {journal.name} blocks this History restore.")


def require_no_orphan_sidecars(main: Path) -> None:
    _refuse_journal(main)
    for suffix in _SIDECARS:
        if path_entry_exists(f"{main}{suffix}"):
            raise ValueError(f"History restore blocked by orphaned sidecars: {main.name}{suffix} has no database.")


def _generation(main: Path) -> dict[Path, os.stat_result]:
    _refuse_journal(main)
    files = {main: _regular(main)}
    for suffix in _SIDECARS:
        path = Path(f"{main}{suffix}")
        if path_entry_exists(path):
            files[path] = _regular(path)
    return files


def _require(path: Path, expected: os.stat_result) -> None:
    if _identity(_regular(path)) != _identity(expected):
        raise ValueError(f"History file changed during restore: {path.name}.")


def rollback_copy(store: HistoryStore, directory: Path) -> tuple[Path | None, DamagedHistory | None]:
    try:
        snapshot = store._create_rollback_snapshot(directory)
    except _DamagedSource as damage:
        return None, DamagedHistory(store, damage.files)
    except OSError as error:
        if error.errno in (errno.ENOSYS, errno.EOPNOTSUPP) or (error.errno == errno.EINVAL and error.filename):
            raise ValueError(_UNSUPPORTED) from error
        raise
    if snapshot is None:
        raise ValueError("Unable to create rollback snapshot for the live history database.")
    return Path(snapshot), None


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
    """Retain the originals through the import decision. Only move known files."""

    def __init__(self, store: HistoryStore, files: dict[Path, os.stat_result]) -> None:
        self.store = store
        self.files = files
        self.main = store.file_path
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        stem = f"{self.main}{_PREFIX}{stamp}"
        self.asides = {path: Path(stem + path.name[len(self.main.name):]) for path in files}
        self.intent = Path(stem + ".pending")
        self.intent_info: os.stat_result | None = None
        self.candidate: os.stat_result | None = None
        self.moved: list[Path] = []
        self.locks = ExitStack()

    def hold_for_decision(self, store: HistoryStore) -> nullcontext:
        """Keep the non-reentrant writer fence through commit or rollback."""
        from history_service.store import history_write_lock

        if store is not self.store:
            raise ValueError("History restore target changed.")
        self.locks.enter_context(history_write_lock(self.main, blocking=False))
        return nullcontext()

    @property
    def kept(self) -> list[str]:
        return [str(path) for path in self.asides.values()]

    def publish(
        self, path: Path, descriptor: int, content: tuple[int, str],
        seeds: tuple[tuple[str, int], ...] | None,
    ) -> None:
        """Called with both store locks held, after all incoming member checks."""
        from history_service.store import HistoryStore, RENAME_NOREPLACE, VALIDATED_MEMBER_CHANGED_MESSAGE

        store = self.store
        store._refuse_private_copy_side_files(path)
        if store._hash_private_publication_descriptor(descriptor) != content:
            raise ValueError(VALIDATED_MEMBER_CHANGED_MESSAGE)
        # Finish schema/count work in private. No SQLite open on the new live
        # path can create sidecars that rollback would have to guess about.
        private = HistoryStore(str(path), initialize=False)
        finish_restore(private, seeds, initialize=store._initialize_enabled, validated=True)
        store._refuse_private_copy_side_files(path)
        original = self.files[self.main]
        os.fchown(descriptor, original.st_uid, original.st_gid)
        os.fchmod(descriptor, stat.S_IMODE(original.st_mode))
        os.fsync(descriptor)
        prepared = store._hash_private_publication_descriptor(descriptor)
        self.candidate = os.fstat(descriptor)
        if (self.candidate.st_uid, self.candidate.st_gid, self.candidate.st_mode) != (
            original.st_uid, original.st_gid, original.st_mode
        ):
            raise ValueError("History replacement could not preserve ownership and mode.")
        _require(path, self.candidate)
        store._require_no_pending_quarantine_intent()
        store._require_no_pending_lifecycle_markers()
        if _generation(self.main).keys() != self.files.keys():
            raise ValueError("History sidecars changed while preparing the restore.")
        for live, metadata in self.files.items():
            _require(live, metadata)
        for suffix in ("", *_SIDECARS, "-journal"):
            if path_entry_exists(f"{self.asides[self.main]}{suffix}"):
                raise ValueError("Damaged history destination already exists. Retry the restore.")
        self._record_intent()
        try:
            for live in reversed(self.files):
                _require(live, self.files[live])
                store._rename_at2(live, self.asides[live], flags=RENAME_NOREPLACE)
                self.moved.append(live)
            store._fsync_directory(self.main.parent)
            self._require_empty_sidecars()
            store._publish_replacement(
                path, self.main, temp_descriptor=os.dup(descriptor),
                expected_content=prepared, require_absent=True,
            )
        except OSError as error:
            if error.errno in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                raise ValueError(_UNSUPPORTED) from error
            raise
        store._journal_mode_identity = None

    def _record_intent(self) -> None:
        try:
            self.intent_info = self.store._publish_quarantine_intent(self.intent, cleanup_on_failure=not self.moved)
        except OSError as error:
            raise ValueError(f"Cannot save History recovery record {self.intent.name}: {error.strerror}.") from error
        _require(self.intent, self.intent_info)

    def _require_empty_sidecars(self) -> None:
        for suffix in (*_SIDECARS, "-journal"):
            if path_entry_exists(f"{self.main}{suffix}"):
                raise ValueError(f"Unexpected history sidecar during restore: {self.main.name}{suffix}.")

    def _clear(self) -> None:
        assert self.intent_info is not None
        _require(self.intent, self.intent_info)
        self.intent.unlink()
        self.intent_info = None
        self.store._fsync_directory(self.main.parent)

    def commit(self) -> None:
        with self.store._lock:
            assert self.candidate is not None
            _require(self.main, self.candidate)
            self._require_empty_sidecars()
            for live, aside in self.asides.items():
                _require(aside, self.files[live])
            self._clear()

    def rollback(self) -> None:
        if not self.moved and self.intent_info is None:
            return
        try:
            with self.store._lock:
                self._undo_locked()
        except Exception as error:
            raise RuntimeError(
                f"History recovery required. Inspect {self.main} and {', '.join(self.kept)}: {error}"
            ) from error

    def _undo_locked(self) -> None:
        from history_service.store import RENAME_EXCHANGE, RENAME_NOREPLACE

        store = self.store
        if self.intent_info is None:
            # Re-arm the startup fence if the final commit barrier failed.
            self._record_intent()
        assert self.intent_info is not None
        _require(self.intent, self.intent_info)
        for live in self.moved:
            _require(self.asides[live], self.files[live])
        if self.main in self.moved:
            self._require_empty_sidecars()
        displaced = None
        for live in reversed(self.moved):
            aside = self.asides[live]
            if live == self.main and path_entry_exists(live):
                assert self.candidate is not None
                _require(live, self.candidate)
                # Never exchange the incoming database onto the old WAL's
                # stem, even briefly: a crash could make inspection replay it.
                displaced = self.intent.with_suffix(".rollback")
                store._refuse_private_copy_side_files(displaced)
                store._rename_at2(aside, displaced, flags=RENAME_NOREPLACE)
                _require(displaced, self.files[live])
                _require(live, self.candidate)
                store._rename_at2(displaced, live, flags=RENAME_EXCHANGE)
            else:
                store._rename_at2(aside, live, flags=RENAME_NOREPLACE)
            _require(live, self.files[live])
        store._journal_mode_identity = None
        store._hot_summary_counts.clear()
        # Never undo the return of an original after a late barrier failure.
        store._fsync_directory(self.main.parent)
        if displaced is not None:
            assert self.candidate is not None
            _require(displaced, self.candidate)
            displaced.unlink()
            store._fsync_directory(self.main.parent)
        self._clear()
