"""A v1 FULL restore can retain a damaged generation instead of a SQL snapshot."""

from __future__ import annotations

import errno
import json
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
_MANUAL = (
    "This filesystem cannot safely rename history without overwriting another file. "
    "Stop the stack, move the history database, -wal and -shm together to a safe "
    "directory, then retry the FULL restore."
)


def check_restore_intent(main: Path, name: str) -> None:
    # The name alone fences startup, including after a short write. History
    # need not be able to read a private intent created by a different UID.
    if not name.startswith(main.name + _PREFIX) or not name.endswith(".pending"):
        return
    stem = name.removesuffix(".pending")
    if re.fullmatch(r"[0-9]{8}T[0-9]{6}\.[0-9]{6}Z", stem[len(main.name + _PREFIX):]):
        raise HistoryStartupError(
            f"History recovery required: interrupted FULL restore. Inspect {main.name}, "
            f"{stem}, {stem}-wal and {stem}-shm before clearing {name}."
        )


def corruption(error: sqlite3.DatabaseError) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    return isinstance(code, int) and (code & 0xFF) in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


class _CheckLiveSource(Exception):
    """Only a failed source open, copy or scan can request confirmation."""


def copy_snapshot(store: HistoryStore, descriptor: int, *, rollback: bool):
    from history_service.store import count_oversized_restored_timestamps, history_write_lock

    try:
        if rollback:
            with history_write_lock(store.file_path, blocking=True):
                source = store._connect_locked(rollback=True)
        else:
            source = store._connect()
    except sqlite3.DatabaseError as error:
        if rollback and corruption(error):
            raise _CheckLiveSource from error
        raise
    with closing(source), closing(sqlite3.connect(f"/proc/self/fd/{descriptor}")) as target:
        target.execute("PRAGMA journal_mode=MEMORY")
        try:
            source.backup(target)
        except sqlite3.DatabaseError as error:
            if not rollback or not corruption(error):
                raise
            source.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            raise _CheckLiveSource from error
        target.commit()
        if not rollback:
            return None
        try:
            return count_oversized_restored_timestamps(target)
        except sqlite3.DatabaseError as error:
            if not corruption(error):
                raise
            # On success close normally, folding the old WAL into the live
            # database as usual. On suspected damage keep it for recovery.
            source.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            raise _CheckLiveSource from error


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


def _generation(main: Path) -> dict[Path, os.stat_result]:
    if path_entry_exists(f"{main}-journal"):
        raise ValueError("Recover the history rollback journal before restoring.")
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
    """Never use a destination error or a nested exception as evidence of damage."""
    from history_service.store import count_oversized_restored_timestamps, history_write_lock

    main = store.file_path
    before = _regular(main)
    try:
        snapshot = store._create_rollback_snapshot(directory)
    except OSError as error:
        if error.errno in (errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL) and error.filename2:
            raise ValueError(_MANUAL) from error
        raise
    except _CheckLiveSource:
        with history_write_lock(main, blocking=False), store._lock:
            store._require_no_pending_quarantine_intent()
            store._require_no_pending_lifecycle_markers()
            _require(main, before)
            _generation(main)
            # Repeat the failed scan on the live, WAL-aware source only. Open,
            # close, destination and cleanup errors cannot grant permission.
            with store._readonly_connection() as live:
                try:
                    count_oversized_restored_timestamps(live)
                except sqlite3.DatabaseError as error:
                    if not corruption(error):
                        raise
                else:
                    raise ValueError("Rollback snapshot failed but live history damage was not confirmed.")
            _require(main, before)
            return None, DamagedHistory(store, _generation(main))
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
                raise ValueError(_MANUAL) from error
            raise
        store._journal_mode_identity = None

    def _record_intent(self) -> None:
        # Informational only: recovery never executes paths from this file.
        record = {
            "operation": "restore-damaged-history",
            "moves": [{"live": live.name, "kept": aside.name} for live, aside in self.asides.items()],
        }
        self.store._publish_quarantine_intent(self.intent, json.dumps(record).encode())
        self.intent_info = _regular(self.intent)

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
            # A failed directory barrier after marker unlink still needs a
            # fenced rollback, not an unmarked interruption window.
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
                store._rename_at2(aside, live, flags=RENAME_EXCHANGE)
                displaced = aside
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
