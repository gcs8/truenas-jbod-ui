"""Set the earlier history database aside, so that a FULL restore never deletes it.

Ordinary History is always renamed with its log files, whatever state it is in (#2322).
Nothing here copies or deletes it, and the incoming database takes its place. Segmented
History comes here only if its database is damaged.
"""

from __future__ import annotations

import ast
import errno
import logging
import os
import re
import shutil
import sqlite3
import stat
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from app.compose_profiles import kubernetes_runtime, mode_without_fs_group, owner_for_new_file
from history_service import restore_marker
from history_service.segment_catalog import file_identity, open_regular_file, path_entry_exists
from history_service.startup import HistoryStartupError

if TYPE_CHECKING:
    from history_service.store import HistoryStore


UNFINISHED = "History recovery required: a FULL restore was interrupted."
_DAMAGED = ".damaged-before-restore-"  # Of segmented History, and up to v0.24.11 of ordinary History too.
_SUFFIXES = ("", "-journal", "-wal", "-shm")
_SQLITE_LOCK_BYTES = (512, 0x40000000)  # Length and start of the bytes that SQLite locks in a database file.
_IN_USE = (
    "Another program is still reading History, so it was not replaced. "
    "Stop that program, then restore the backup again."
)
# These say that the check could not run, not that the database is damaged.
_NOT_DAMAGE = frozenset({
    sqlite3.SQLITE_PERM, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_NOMEM,
    sqlite3.SQLITE_READONLY, sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_FULL,
    sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_PROTOCOL, sqlite3.SQLITE_AUTH,
})


def _is_record(main: Path, name: str) -> bool:
    kept = rf"({re.escape(_DAMAGED)}[0-9]{{8}}T[0-9]{{6}}\.[0-9]{{6}}Z|\.before-restore-[0-9a-f]{{32}})"
    return re.fullmatch(re.escape(main.name) + kept + r"\.pending", name) is not None


def pending_restore(main: Path) -> bool:
    return main.parent.exists() and any(_is_record(main, name) for name in os.listdir(main.parent))


def check_restore_intent(main: Path, name: str) -> None:
    # The name alone stops startup, including after a short write. History
    # need not be able to read a private record created by a different UID.
    record = _is_record(main, name)
    if (record or name == restore_marker.NAME) and (interrupted := restore_marker.notice("history", main.parent)):
        raise HistoryStartupError(interrupted)
    if record:
        # The record is there before the first file moves.
        stem = main.with_name(name.removesuffix(".pending"))
        kept = f" The earlier files are kept as {stem.name}*." if _present(stem) else ""
        raise HistoryStartupError(f"{UNFINISHED} Restore the backup again in Admin.{kept}")


def _present(main: Path) -> list[Path]:
    return [path for suffix in _SUFFIXES if path_entry_exists(path := Path(f"{main}{suffix}"))]


def _is_special(path: Path) -> bool:
    return not stat.S_ISREG(path.lstat().st_mode)


def _same(path: Path, expected: os.stat_result | None, *, unchanged: bool = False) -> bool:
    """Whether ``path`` is still the file seen earlier, or still absent."""
    try:
        found = path.lstat()
    except FileNotFoundError:
        return expected is None
    if unchanged and expected and (found.st_size != expected.st_size or found.st_mtime_ns != expected.st_mtime_ns):
        return False
    return expected is not None and os.path.samestat(found, expected)


def _unmoved_identity(info: os.stat_result) -> tuple[int, ...]:
    """What a rename leaves as it is. Kubernetes can set mode and group again at each start."""
    identity = list(file_identity(info)[:-1])
    if kubernetes_runtime():
        identity[2], identity[5] = mode_without_fs_group(info), 0
    return tuple(identity)


def _code(error: sqlite3.Error) -> int:
    return (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF


def _reports_damage(connection: sqlite3.Connection) -> bool:
    try:
        result = str(connection.execute("PRAGMA quick_check(1)").fetchone()[0])
    except UnicodeDecodeError:
        return True
    except sqlite3.Error as error:
        if _code(error) in _NOT_DAMAGE:
            raise
        return True
    if any(int(code) & 0xFF in _NOT_DAMAGE for code in re.findall(r"error code[ =](\d+)", result)):
        raise sqlite3.OperationalError(result)
    return result != "ok"


def opens_alone(main: Path) -> bool:
    """Whether the file holds a sound History without a log. Nothing is written, also not beside it.

    For a copy that a segmented restore set aside: its log was folded in before,
    so one with content beside it means that the file may not be all of it.
    """
    try:
        if any(_is_special(path) or path.lstat().st_nlink != 1 for path in _present(main)) or _has_open_log(main):
            return False
        with closing(sqlite3.connect(main.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            # SQLite takes an empty file for a sound database without tables.
            return not _reports_damage(db) and db.execute("SELECT 1 FROM sqlite_master").fetchone() is not None
    except (OSError, sqlite3.Error):
        return False  # The check could not run, so nobody knows that it opens.


def _has_open_log(main: Path) -> bool:
    """Whether opening the database could make SQLite replay and delete a file.

    A finished journal is empty or starts with a zero byte.
    """
    for suffix in ("-journal", "-wal"):
        try:
            with open_regular_file(f"{main}{suffix}", invalid="Not a regular file", single_link=False) as (descriptor, _):
                if os.read(descriptor, 1) not in (b"", b"\0"):
                    return True
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return True  # Nobody knows what it holds.
    return False


def _is_damaged(main: Path, scratch: Path, *, capture: DamagedHistory | None = None) -> bool:
    """Check a stopped segmented database in place, or a private copy if it has a log to replay.

    History itself is only read, and no file appears next to it.
    """
    def state() -> dict[Path, tuple[int, int, int]]:
        found = {path: path.lstat() for path in _present(main)}
        if capture is not None:
            capture.checked = found.get(main)  # The successful attempt's final stat.
        for path, info in found.items():
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f"History needs a single-link regular file: {path.name}.")
        found.pop(Path(f"{main}-shm"), None)
        return {path: (info.st_ino, info.st_size, info.st_mtime_ns) for path, info in found.items()}

    for _ in range(3):
        try:
            before = state()
            if main not in before:
                continue
            wal = Path(f"{main}-wal")
            if Path(f"{main}-journal") not in before and (wal not in before or not before[wal][1]):
                with closing(sqlite3.connect(main.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                    damaged = _reports_damage(db)
            else:
                if shutil.disk_usage(scratch).free < sum(size for _, size, _ in before.values()):
                    raise OSError(errno.ENOSPC, "No room for the History check copy")
                with TemporaryDirectory(dir=scratch, ignore_cleanup_errors=True) as folder:
                    for path in before:
                        shutil.copyfile(path, Path(folder, path.name))
                    with closing(sqlite3.connect(Path(folder, main.name))) as connection:
                        damaged = _reports_damage(connection)
            if state() == before:
                return damaged
        except FileNotFoundError:
            continue  # A running writer finished with its journal.
    raise ValueError("History changed during the check. Stop History and retry the restore.")


def segmented_damage(store: HistoryStore, scratch: Path, checkpoint: Callable[[Path], None]) -> DamagedHistory | None:
    """Under the writer lock, before a checkpoint can change the evidence."""
    main = store.file_path
    damage = DamagedHistory(store, main.lstat() if path_entry_exists(main) else None)
    if stem := _unfinished(main):
        if damage.checked is None:
            raise ValueError("The original History database is missing from an unfinished set-aside.")
        damage.stem = str(stem)  # Resume the same group under this attempt's own rollback record.
        return damage
    if damage.checked is None:
        return damage if pending_restore(main) else None
    try:
        damaged = _is_damaged(main, scratch, capture=damage)
    except OSError as error:
        if error.errno not in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
            raise
        logging.getLogger(__name__).warning("No space for the History check copy. Trying the live checkpoint instead.")
        checkpoint(main)
        damaged = _is_damaged(main, scratch, capture=damage)
        if damaged:
            logging.getLogger(__name__).warning("History is damaged. Its WAL was folded in before setting it aside.")
    return damage if damaged else None


def _unfinished(main: Path) -> Path | None:
    for record in main.parent.iterdir() if main.parent.exists() else ():
        if _is_record(main, record.name):
            stem = record.with_suffix("")
            if (files := _present(stem)) and stem not in files:
                return stem  # Sidecars move before the database.
    return None


def _is_recorded(record: Path, info: os.stat_result) -> bool:
    """Whether the record was made for this file. A rename does not change the answer."""
    expected = repr(_unmoved_identity(info)).encode()
    try:
        with open_regular_file(record, private=True, invalid="Invalid restore record") as (descriptor, _):
            return os.read(descriptor, len(expected) + 1) == expected
    except (OSError, ValueError):
        return False


def _set_without_its_database(main: Path, checked: os.stat_result | None) -> Path | None:
    """The set of a restore killed between the log and the database, if the live file is that database.

    The folder can have moved to other storage since, so only the size and time count, which a copy keeps.
    A log without its database loses readings. So if it isn't certain, nothing is restored.
    """
    stem = _unfinished(main)
    if stem is None or checked is None:
        return None
    try:
        with open_regular_file(Path(f"{stem}.pending"), invalid="Invalid restore record") as (descriptor, _):
            recorded = ast.literal_eval(os.read(descriptor, 4096).decode())
        if recorded is None:
            return None  # There was no database, only its log.
        same = tuple(recorded[6:8]) == (checked.st_size, checked.st_mtime_ns) and not any(
            path_entry_exists(f"{stem}{suffix}") and path_entry_exists(f"{main}{suffix}") for suffix in _SUFFIXES
        )  # A second log means that another program opened the database since.
    except (OSError, ValueError, SyntaxError, TypeError):
        same = False
    if not same:
        raise ValueError(
            f"An interrupted restore renamed the log of {main.name} to {stem.name}-*, and it isn't certain that the two "
            f"still belong together. Nothing was restored. Copy the History folder first. If you didn't replace or open "
            f"{main.name} since, rename those files back to {main.name}-*. Otherwise move them to another folder. "
            f"Then restore the backup again."
        )
    return stem


def kept_by(attempts: Iterable[restore_marker.Attempt], main: Path) -> list[str]:
    """What interrupted restores of ordinary History had kept already."""
    return [str(path) for attempt in attempts for path in _present(restore_marker.before_restore(main, attempt.id))]


def _pending_files(records: list[Path]) -> list[str]:
    return [str(p) for record in records for p in _present(record.with_suffix(""))]


def finish_pending(main: Path, *, recovering: bool = False) -> list[str]:
    records = [p for p in main.parent.iterdir() if _is_record(main, p.name)]
    if not records or _unfinished(main) or (
        recovering and (_present(main) != [main] or _is_damaged(main, main.parent))
    ):
        return []  # Never clear an incomplete recovery's startup fence.
    kept = _pending_files(records)
    logging.getLogger(__name__).info("Damaged History files are kept: %s", ", ".join(kept))
    for record in records:
        record.unlink()
    restore_marker._fsync_directory(main.parent)
    return kept


def _open_in_this_process(main: Path) -> bool:
    for descriptor in os.listdir("/proc/self/fd"):
        with suppress(OSError):
            if os.path.samestat(os.stat(f"/proc/self/fd/{descriptor}"), main.lstat()):
                return True
    return False


@contextmanager
def nobody_has_open(main: Path) -> Iterator[None]:
    """Hold SQLite's own lock on the database, so that its files can be renamed together. Writes nothing.

    A program that has it open would go on with a log whose name by then belongs to another database.
    Renaming needs only the folder. So where the lock can't be had at all, because the file is read-only for
    this user or the share has no locks, the restore goes on without this check.
    """
    import fcntl

    from history_service.store import WRITE_LOCK_PATIENCE_SECONDS

    for path in _present(main):
        if _is_special(path):
            raise ValueError(f"{path.name} is not a regular file. Remove it, then restore the backup again.")
    if not path_entry_exists(main):
        yield
        return
    deadline = time.monotonic() + WRITE_LOCK_PATIENCE_SECONDS
    # The lock only sees other processes, and closing the file would end the locks of this one.
    while _open_in_this_process(main):
        if time.monotonic() >= deadline:
            raise ValueError(_IN_USE)
        time.sleep(0.02)
    try:
        descriptor = os.open(main, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    except PermissionError:
        descriptor = None
    if descriptor is None:
        yield
        return
    try:
        while True:
            try:
                fcntl.lockf(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB, *_SQLITE_LOCK_BYTES)
                break
            except (BlockingIOError, PermissionError) as error:
                if time.monotonic() >= deadline:
                    raise ValueError(_IN_USE) from error
                time.sleep(0.02)
            except OSError as error:
                if error.errno not in (errno.ENOLCK, errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL):
                    raise
                break
        yield
    finally:
        os.close(descriptor)


def earlier_history(store: HistoryStore, attempt_id: str) -> DamagedHistory:
    """What a restore of ordinary History sets aside: all that is there, or nothing on a new installation."""
    main = store.file_path
    checked = main.lstat() if path_entry_exists(main) else None
    damage = DamagedHistory(store, checked, attempt_id)
    if stem := _set_without_its_database(main, checked):
        damage.unfinished = stem
    return damage


def fold_log(store: HistoryStore) -> None:
    """Leave the live database as one complete file before another one takes its name (#1967).

    SQLite would replay a log that is still there into the new database, and
    without its log the earlier one lacks its last writes.
    """
    from history_service.store import SQLITE_CONNECT_TIMEOUT_SECONDS

    main = store.file_path
    side_files = [path for path in _present(main) if path != main]
    if path_entry_exists(main) and any(p.lstat().st_size for p in side_files if not p.name.endswith("-shm")):
        try:
            uri = f"{main.absolute().as_uri()}?mode=rw"
            with closing(sqlite3.connect(uri, uri=True, timeout=SQLITE_CONNECT_TIMEOUT_SECONDS)) as connection:
                connection.execute("SELECT 1 FROM sqlite_master").fetchone()  # Undoes what a journal says.
                busy, logged, folded = connection.execute("PRAGMA wal_checkpoint(FULL)").fetchone()
            if busy and not 0 <= logged == folded:
                raise ValueError(_IN_USE)
        except sqlite3.DatabaseError as error:
            # Exactly DatabaseError means damaged: then there is nothing whole to keep.
            if type(error) is not sqlite3.DatabaseError:
                if _code(error) == sqlite3.SQLITE_FULL:
                    raise ValueError(
                        "There is too little free space next to History, so it was not replaced. "
                        "Free some space, then restore the backup again."
                    ) from error
                raise
    for path in reversed(side_files):  # The log goes after its index.
        path.unlink(missing_ok=True)
    store._fsync_directory(main.parent)  # Also for a log that closing the last connection removed.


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
    Ordinary History needs no check and gives an ``attempt_id`` for the name.
    """

    def __init__(self, store: HistoryStore, checked: os.stat_result | None, attempt_id: str | None = None) -> None:
        self.segmented = attempt_id is None
        self.store = store
        self.main = store.file_path
        self.checked = checked
        self.stem = str(restore_marker.before_restore(self.main, attempt_id)) if attempt_id else (
            f"{self.main}{_DAMAGED}{datetime.now(timezone.utc):%Y%m%dT%H%M%S.%fZ}")
        self.intent = Path(self.stem + ".pending")
        self.intent_info: os.stat_result | None = None
        self.candidate: os.stat_result | None = None
        self.moved: dict[Path, os.stat_result] = {}
        self.cleared = False
        self.unfinished: Path | None = None
        self.earlier: list[Path] = []
        self.kept: list[str] = []
        self.locks = ExitStack()

    def hold_for_decision(self, store: HistoryStore) -> nullcontext:
        """Keep the non-reentrant writer fence through commit or rollback."""
        from history_service.store import patient_history_write_lock

        if store is not self.store:
            raise ValueError("History restore target changed.")
        self.locks.enter_context(patient_history_write_lock(self.main))
        return nullcontext()

    def _aside(self, live: Path) -> Path:
        return Path(self.stem + live.name[len(self.main.name):])

    def _prior_metadata(self) -> os.stat_result | None:
        # Only one pending move, with the same file (rename changes ctime).
        try:
            record, = (p for p in self.main.parent.iterdir() if _is_record(self.main, p.name))
            info = record.with_suffix("").lstat()
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and _is_recorded(record, info):
                return info
        except (OSError, ValueError):
            pass
        return None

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
        prior = self.checked or self._prior_metadata()
        owner = prior or self.main.parent.stat()
        os.fchown(descriptor, *owner_for_new_file(owner))
        os.fchmod(descriptor, stat.S_IMODE(prior.st_mode) if prior is not None else 0o600)
        prepared = store._hash_private_publication_descriptor(descriptor)
        self.set_aside(os.fstat(descriptor), lambda: store._publish_replacement(
            path, self.main, temp_descriptor=os.dup(descriptor), expected_content=prepared, keep_mode=True,
        ))

    def set_aside(self, candidate: os.stat_result, publish: Callable[[], None] | None = None) -> None:
        from history_service.store import RENAME_NOREPLACE

        store = self.store
        self.candidate = candidate
        store._require_no_pending_quarantine_intent(restoring=True)
        store._require_no_pending_lifecycle_markers()
        if not _same(self.main, self.checked, unchanged=self.segmented):
            raise ValueError("The History database was replaced during the restore. Restore the backup again.")
        names = sorted(os.listdir(self.main.parent))
        self.earlier = [self.main.with_name(name) for name in names if _is_record(self.main, name)]
        self.kept = _pending_files(self.earlier)
        for live in _present(self.main):
            if _is_special(live) or (self.segmented and live.lstat().st_nlink != 1):
                raise ValueError(f"{live.name} is not a regular file. Remove it, then restore the backup again.")
        try:
            # A stopped segmented History has no other reader, and its restore holds its own records.
            with nullcontext() if self.segmented else nobody_has_open(self.main):
                if self.unfinished:
                    # Its log goes back first, so that a stop or a failure at any later step finds one set.
                    for path in _present(self.unfinished):
                        back = self.main.with_name(self.main.name + path.name[len(self.unfinished.name):])
                        store._rename_at2(path, back, flags=RENAME_NOREPLACE)
                    store._fsync_directory(self.main.parent)
                    self.kept = _pending_files(self.earlier)
                self._record_intent()
                for live in reversed(_present(self.main)):
                    info = live.lstat()
                    store._rename_at2(live, self._aside(live), flags=RENAME_NOREPLACE)
                    self.moved[live] = info
            self.cleared = True
            store._fsync_directory(self.main.parent)
            self._require_only()
            if publish is not None:
                publish()
        except OSError as error:
            if error.errno in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                raise ValueError("History needs a filesystem that supports rename without overwriting.") from error
            raise
        store._journal_mode_identity = None
        self.kept[:0] = [str(self._aside(live)) for live in reversed(self.moved)]

    def _record_intent(self) -> None:
        try:
            identity = _unmoved_identity(self.checked) if self.checked else None
            self.store._publish_quarantine_intent(self.intent, repr(identity).encode())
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
            if self.kept:
                logging.getLogger(__name__).info("The earlier History is kept: %s", ", ".join(self.kept))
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
