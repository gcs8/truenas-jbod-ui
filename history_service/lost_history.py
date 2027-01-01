"""Tell a History that was lost from one that never existed (#2059).

A new database in an empty folder looks the same in both cases. So History looks
for signs of an earlier one when it creates a database, and marks the new
database if there are any. The mark is the one that a set-aside damaged database
leaves (#417): until someone decides, backups of the new database do not count as
History, and nothing that holds the earlier one is deleted because of them.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from history_service.config import HistorySettings
    from history_service.store import HistoryStore

HISTORY_GROUP = "history_db"
# When this database was created. "claimed" means that an earlier History was missing then.
START_STATE_NAME = "history_start"
STARTED, STARTED_AFTER_LOSS = "ready", "claimed"
# This database came from a backup, so it can be older than the backups in the catalogue.
_RESTORED_STATE_NAME = "history_restored"
# Same names and values as in store.py, which this module must not need to load.
_RECOVERY_STATE_NAME, _PENDING, _DECIDED = "quarantine_recovery", "ready", "consumed"
_INSERT = "INSERT INTO history_maintenance_state (name, backup_at, state) VALUES (?, ?, ?)"


GOOD, UNCHECKED, GONE = "good", "unchecked", "gone"
SEGMENTED, PAUSED, NOT_STARTED = "segmented", "paused", "not started"


@dataclass(frozen=True)
class Backup:
    """A backup with History, as the catalogue or a status file remembers it."""

    made: datetime
    # When the History in it began, if nobody had decided about that one.
    began: str | None = None
    # Whether it was made from this database. None: an older record, which does not say.
    ours: bool | None = True
    # ``unchecked``: it did not pass its last check. ``gone``: it is not in its folder now.
    state: str = GOOD


@dataclass(frozen=True)
class LiveHistory:
    """The state of the live database: ``missing``, ``unknown``, ``fine``, ``empty``, ``lost`` or ``set aside``."""

    kind: str
    since: datetime | None = None
    # Only while nobody has decided about this database.
    started_at: str | None = None
    restored: bool = False


def describe(found: Mapping[str, Any]) -> str:
    """What to tell a person. The same words on every page, in health and in the log."""
    if found.get("unreadable"):
        return (
            "The History database could not be read just now, so it is not known whether the earlier History is "
            "still there. Check the History page."
        )
    backup_at, copy_at = parse_time(found.get("backup_at")), parse_time(found.get("copy_at"))
    blocked = found.get("blocked")
    restore = "restore a backup you kept elsewhere"
    if backup_at is not None:
        where = f"The newest backup that has it is from {backup_at:%Y-%m-%d %H:%M} UTC."
        restore = "restore that backup"
    elif copy_at is not None and blocked != SEGMENTED:  # Those copies lack the segments.
        where = f"The newest copy of it is from {copy_at:%Y-%m-%d %H:%M} UTC, in History's own backups folder."
        restore = "put that copy back"
    elif found.get("unchecked"):
        where = "No backup that has it passed its last check. If one is still there, run Verify on it."
    else:
        where = "No backup that has it was found."
    otherwise = {
        SEGMENTED: (
            f"{restore}. To start over instead, first turn segmented History off: remove "
            "HISTORY_SEGMENT_CATALOG_PATH from .env and recreate the containers. "
            "Then start over in Admin under Backups."
        ),
        NOT_STARTED: f"{restore}, or start History for a new one and then start over in Admin under Backups.",
        PAUSED: f"{restore}. You can't start over while History is paused because its database was damaged.",
    }.get(str(blocked), f"{restore}, or start over in Admin under Backups.")
    return (
        f"The earlier History is gone. {where} If its folder is on a drive or share, check that it is mounted "
        f"and restart History. Otherwise {otherwise}"
    )


def parse_time(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return None if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


# -- reading a database -------------------------------------------------------------------


def never_used(connection: sqlite3.Connection) -> bool:
    """True for a database that never held a reading or event, as a new installation has.

    ``sqlite_sequence`` remembers rows that were deleted since, so a History that
    someone purged is not taken for a new one.
    """
    tables = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND (name = 'sqlite_sequence' "
        "OR name NOT LIKE 'sqlite!_%' ESCAPE '!') "
        "AND name NOT IN ('history_maintenance_state', 'history_table_counts')"
    ).fetchall()
    quoted = [name.replace('"', '""') for (name,) in map(tuple, tables)]
    return not any(connection.execute(f'SELECT 1 FROM "{name}" LIMIT 1').fetchone() for name in quoted)


def _marks(connection: sqlite3.Connection) -> dict[str, tuple[str, str]]:
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'history_maintenance_state'").fetchone():
        return {}  # Older than v0.22.2, or emptied while History was running.
    rows = connection.execute(
        "SELECT name, backup_at, state FROM history_maintenance_state WHERE name IN (?, ?, ?)",
        (START_STATE_NAME, _RECOVERY_STATE_NAME, _RESTORED_STATE_NAME),
    )
    return {str(name): (str(at), str(state)) for name, at, state in map(tuple, rows)}


def decided(connection: sqlite3.Connection) -> bool:
    """True once someone chose to go on with this database."""
    return _marks(connection).get(_RECOVERY_STATE_NAME, ("", ""))[1] == _DECIDED


def restored(connection: sqlite3.Connection) -> bool:
    return _RESTORED_STATE_NAME in _marks(connection)


def note_restored(store: HistoryStore) -> None:
    """Note that this database came from a backup. That decides nothing about an earlier History."""
    with store._locked_write_connection() as connection, connection:
        marks = _marks(connection)
        if START_STATE_NAME in marks and _RESTORED_STATE_NAME not in marks:
            connection.execute(_INSERT, (_RESTORED_STATE_NAME, datetime.now(timezone.utc).isoformat(), STARTED))


def undecided_start(connection: sqlite3.Connection) -> str | None:
    """When this database was created, while nobody has decided about it."""
    marks = _marks(connection)
    return None if marks.get(_RECOVERY_STATE_NAME, ("", ""))[1] == _DECIDED else marks.get(START_STATE_NAME, (None,))[0]


def is_another_history(started_at: str | None, earlier: Iterable[tuple[datetime, str | None]]) -> bool:
    """True when History began after one of these backups was made, so that backup holds a different one.

    ``earlier`` has the date of each backup with History and when the History in it
    began. A backup of the same History never counts, also after the clock was set back.
    """
    start = parse_time(started_at)
    return start is not None and any(made < start and began != started_at for made, began in earlier)


def other_histories(
    started_at: str | None, backups: list[Backup], *, now: datetime | None = None, restored: bool = False
) -> list[Backup]:
    """The backups that hold another History than the one that began at ``started_at``.

    ``now`` is for a catalogue, whose copies were all added before: a new History
    differs from every one in it, whatever the dates say. For a restored one the dates
    count, as they do without a catalogue. A date still to come is wrong and proves nothing.
    """
    if now and not restored and parse_time(started_at) and all(backup.began != started_at for backup in backups):
        return backups
    return [
        backup for backup in backups if is_another_history(started_at, [(backup.made, backup.began)])
        or (restored and now and started_at and backup.made > now and backup.began != started_at)
    ]


def _has_segments(store: HistoryStore) -> bool:
    try:
        return store.segment_catalog_path is not None and bool(store.segment_catalog_path.lstat().st_size)
    except FileNotFoundError:
        return False


@contextmanager
def _look(path: Path) -> Iterator[sqlite3.Connection]:
    """Read the live database without leaving a file beside it, which could lock History out."""
    path = Path(path)
    wal, shm = (os.path.lexists(f"{path}{suffix}") for suffix in ("-wal", "-shm"))
    if wal and not shm:
        raise sqlite3.OperationalError("The History log has no index; reading it would create one.")
    mode = "mode=ro" if wal else "mode=ro&immutable=1"
    with closing(sqlite3.connect(f"{path.absolute().as_uri()}?{mode}", uri=True, timeout=1)) as connection:
        yield connection


def live_history(store: HistoryStore, *, own: bool = False, probe: bool = False) -> LiveHistory:
    """Look at the live database. Only History itself (``own``) may open it in the ordinary way."""
    try:
        if not store.file_path.lstat().st_size:
            return LiveHistory("unknown")
        with store._readonly_connection(timeout=0 if probe else 1) if own else _look(store.file_path) as connection:
            if not connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                return LiveHistory("missing")  # A file that nothing has set up, as after its folder was emptied.
            marks = _marks(connection)
            recovery_at, recovery = marks.get(_RECOVERY_STATE_NAME, (None, None))
            started_at, start = marks.get(START_STATE_NAME, (None, None))
            if recovery == _PENDING:
                kind = "lost" if start == STARTED_AFTER_LOSS else "set aside"
                return LiveHistory(kind, parse_time(recovery_at), started_at, _RESTORED_STATE_NAME in marks)
            if recovery == _DECIDED:
                return LiveHistory("fine")
            unused = not _has_segments(store) and never_used(connection)
            return LiveHistory("empty" if unused else "fine", None, started_at, _RESTORED_STATE_NAME in marks)
    except FileNotFoundError:
        return LiveHistory("missing")
    except (OSError, sqlite3.Error):
        return LiveHistory("unknown")


# -- signs of an earlier History ----------------------------------------------------------


def newest_own_copy(
    folder: str | Path | None, long_term: str | Path | None, stem: str, started_at: str | None = None
) -> tuple[bool, datetime | None]:
    """Whether a History from before ``started_at`` left a used copy, and the date of the newest readable one.

    A copy of the same History never counts, also after the clock was set back. A copy that
    cannot be read is still a sign of an earlier History, but never the one to put back.
    """
    roots = [Path(folder)] if folder else []
    roots += [Path(long_term) / "weekly", Path(long_term) / "monthly"] if long_term else []
    copies = []
    for root in roots:
        try:
            for path in root.glob(f"{stem}-*.sqlite3"):
                metadata = path.lstat()
                if metadata.st_size:
                    copies.append((datetime.fromtimestamp(metadata.st_mtime, tz=timezone.utc), path))
        except OSError:
            continue
    found, before = False, parse_time(started_at)
    for at, path in sorted(copies, reverse=True):
        if before is None or at < before:
            try:
                with _look(path) as connection:
                    same = started_at is not None and _marks(connection).get(START_STATE_NAME, (None,))[0] == started_at
                    if not same and not never_used(connection):  # History also copies a database without readings.
                        return True, at
            except (OSError, sqlite3.Error):
                found = True
    return found, None


def _own_copies(settings: HistorySettings) -> Callable[[str | None], tuple[bool, datetime | None]]:
    stem = Path(settings.sqlite_path).stem
    return lambda started_at: newest_own_copy(settings.backup_dir, settings.long_term_backup_dir, stem, started_at)


def recorded_backups(settings: HistorySettings) -> list[Backup]:
    """Backups with History, from the status files that both backup jobs share."""
    from history_service.backup_scheduler.service import read_archive_status
    from history_service.scheduled_backup import read_scheduled_backup_status
    from history_service.scheduled_rotation import read_history_backups

    found: list[Backup] = []
    database = str(Path(settings.sqlite_path).absolute())

    def add(made: object, **details: Any) -> None:
        if (at := parse_time(made)) is not None:
            found.append(Backup(at, **details))

    status = read_archive_status(settings.backup_archive_status_file) if settings.backup_archive_status_file else None
    known = (status or {}).get("history_backup")
    if isinstance(known, dict):
        add(
            known.get("at"), began=known.get("began"), ours=known.get("database") == database,
            state=UNCHECKED if known.get("verified") is False else GOOD,
        )
    elif status and isinstance(status.get("verified_full"), dict):
        add(status["verified_full"].get("created_at"), ours=None)
    if settings.scheduled_backup_status_file:
        archives = read_history_backups(settings.scheduled_backup_status_file, database)
        found += archives or []
        run = read_scheduled_backup_status(settings.scheduled_backup_status_file) if archives is None else None
        # The scheduler writes this file too, and says more in its own.
        if run and status is None and HISTORY_GROUP in set(run["included_groups"]) - set(run["last_absent_groups"]):
            add(run["last_success_at"], ours=None)
    return found


# -- the rule -----------------------------------------------------------------------------


def find_loss(
    store: HistoryStore, live: LiveHistory, backups: Iterable[Backup],
    newest_copy: Callable[[str | None], tuple[bool, datetime | None]], *, leftovers: bool = False, now: datetime | None = None,
) -> dict[str, Any] | None:
    """What is left of a History that is gone, or None. The one rule for History, both backup jobs and Admin.

    A record that does not name its database is no proof: it may be about another
    History. It counts only beside another sign. ``now``: ``backups`` is a catalogue, newest first.
    """
    if live.kind == "set aside" or (live.kind == "fine" and live.started_at is None):
        return None
    known = [backup for backup in backups if backup.ours is not False]
    if live.kind == "unknown":
        return {"unreadable": True} if any(backup.ours for backup in known) else None
    if live.started_at is not None:
        known = other_histories(live.started_at, known, now=now, restored=live.restored)
    has_copy, copy_at = newest_copy(live.started_at)
    if live.kind == "fine" and not known and copy_at is None:
        return None  # A copy that nobody can read does not cast doubt on a History that works.
    if not (live.kind == "lost" or leftovers or has_copy or any(backup.ours for backup in known)):
        return None
    dates = [backup.made for backup in known if backup.state == GOOD]
    good = (dates[0] if now else max(dates)) if dates else None
    return {
        "backup_at": good.isoformat() if good else None,
        "copy_at": copy_at.isoformat() if copy_at else None,
        "unchecked": good is None and any(backup.state == UNCHECKED for backup in known),
        "blocked": _blocked(store) or (NOT_STARTED if live.kind == "missing" else None),
    }


def _blocked(store: HistoryStore) -> str | None:
    """Why starting over would not give a History that collects and can be backed up."""
    if store.segment_catalog_path is not None and not _has_segments(store):
        return SEGMENTED
    return PAUSED if store.read_collection_pause()[0] else None


def can_start_over(loss: Mapping[str, Any] | None) -> bool:
    return loss is not None and not loss.get("blocked") and not loss.get("unreadable")


def known_loss(
    store: HistoryStore, settings: HistorySettings, *, own: bool = False, probe: bool = False
) -> dict[str, Any] | None:
    """The rule, with what the status files and folders of this service show."""
    from history_service import restore_marker

    folders = (store.file_path.parent,) if own else (restore_marker.config_folder(), store.file_path.parent)
    if restore_marker.has_marker(*folders):
        return None
    live = live_history(store, own=own, probe=probe)
    if (own and live.kind == "unknown") or live.kind == "set aside" or (live.kind == "fine" and live.started_at is None):
        return None
    return find_loss(store, live, recorded_backups(settings), _own_copies(settings))


# -- History's own start ------------------------------------------------------------------


@dataclass(frozen=True)
class Before:
    """What was in the History folder before this start."""

    database: bool
    leftovers: bool


def look_before_start(settings: HistorySettings) -> Before:
    name = Path(settings.sqlite_path).name
    try:
        names = set(os.listdir(Path(settings.sqlite_path).parent))
    except FileNotFoundError:
        names = set()
    own = {name, f"{name}-wal", f"{name}-shm"} if name in names else set()
    return Before(name in names, any(other.startswith(name) for other in names - own))


def record_start(store: HistoryStore, settings: HistorySettings, before: Before = Before(True, False)) -> None:
    """Note once when a new database was created, and mark it if an earlier History is missing.

    A database that was there already is only looked at when it was never used, as
    an earlier start may have been killed before this note, or when History could not
    see the earlier backups then and can now. History looks again before each of its own
    copies, as making one can delete or replace older ones.
    """
    if before.database and _has_segments(store):
        return
    with store._readonly_connection() as connection:
        marks = _marks(connection)
        if _RECOVERY_STATE_NAME in marks or (not marks and before.database and not never_used(connection)):
            return
    started_at = marks.get(START_STATE_NAME, (None,))[0]
    live = LiveHistory("fine", started_at=started_at) if started_at else LiveHistory("missing")
    leftovers = before.leftovers and not started_at
    loss = find_loss(store, live, recorded_backups(settings), _own_copies(settings), leftovers=leftovers)
    if started_at and loss is None:
        return
    at = started_at or datetime.now(timezone.utc).isoformat()
    with store._locked_write_connection() as connection, connection:
        connection.execute("DELETE FROM history_maintenance_state WHERE name = ?", (START_STATE_NAME,))
        connection.execute(_INSERT, (START_STATE_NAME, at, STARTED_AFTER_LOSS if loss else STARTED))
        if loss:
            connection.execute(_INSERT, (_RECOVERY_STATE_NAME, at, _PENDING))


def open_and_note_start(settings: HistorySettings, build: Callable[[HistorySettings], HistoryStore]) -> HistoryStore:
    from history_service import restore_marker
    from history_service.startup import HistoryStartupError

    if interrupted := restore_marker.notice("history", Path(settings.sqlite_path).parent):
        raise HistoryStartupError(interrupted)
    before = look_before_start(settings)
    store = build(settings)
    record_start(store, settings, before)
    return store


# -- starting over ------------------------------------------------------------------------


class StartOverRefused(ValueError):
    """Starting over is not possible now. The message says what to do."""


def segments_missing(store: HistoryStore) -> str | None:
    """Why a lost segmented History can only be restored, or None."""
    if _blocked(store) != SEGMENTED:
        return None
    return (
        "Segmented History can't start over: without its catalog it would not collect, and full backups would fail. "
        "Restore a backup, or turn segmented History off first: remove HISTORY_SEGMENT_CATALOG_PATH from .env and "
        "recreate the containers."
    )


def _require_start_over_possible(store: HistoryStore) -> None:
    from history_service import restore_marker
    from history_service.startup import HistoryStartupError

    folders = (restore_marker.config_folder(), store.file_path.parent)
    if interrupted := restore_marker.notice("admin", *folders):
        raise StartOverRefused(interrupted)
    if restore_marker.has_marker(*folders):
        raise StartOverRefused(str(restore_marker.RestoreRunning()))
    live = live_history(store)
    if store.read_collection_pause()[0]:
        raise StartOverRefused("History is paused because its database was damaged. Restore a backup with History.")
    if live.kind == "missing":
        raise StartOverRefused("There is no new History yet. Start History first, or restart it if it runs. Then start over.")
    if (refusal := segments_missing(store)) is not None:
        raise StartOverRefused(refusal)
    try:
        store._require_no_pending_quarantine_intent()
        store._require_no_pending_lifecycle_markers()
    except (HistoryStartupError, sqlite3.OperationalError) as exc:
        raise StartOverRefused(
            "An interrupted restore or repair of History has to be finished first. Check the History page."
        ) from exc
    if live.kind in ("unknown", "set aside") or store.quick_check() != "ok":
        raise StartOverRefused("History could not be read or needs recovery. Restore a backup, or check the History page.")


def start_over(store: HistoryStore) -> None:
    """Go on with this database on purpose. Everything is checked before anything is changed."""
    from history_service.migration_lock import history_write_lock

    _require_start_over_possible(store)
    with history_write_lock(store.file_path, blocking=False):
        _require_start_over_possible(store)
        settle(store, migration_lock_held=True)


def settle(store: HistoryStore, *, migration_lock_held: bool = False) -> bool:
    """Write the decision down. Returns whether one was waiting."""
    waiting = False
    while store.acknowledge_quarantine_recovery(migration_lock_held=migration_lock_held):
        waiting = True
    with store._locked_write_connection(migration_lock_held=migration_lock_held) as connection, connection:
        # A backup job can know of an earlier History that History itself had no sign of.
        if _RECOVERY_STATE_NAME not in _marks(connection):
            connection.execute(_INSERT, (_RECOVERY_STATE_NAME, datetime.now(timezone.utc).isoformat(), _DECIDED))
    return waiting


def removable_copies(store: HistoryStore, copies: Iterable[Path], keep: int) -> list[Path]:
    """History's own copies that its clean-up may count and delete: none of a History that is missing now."""
    copies = list(copies)
    if len(copies) <= keep:
        return copies  # A backup job copies into a folder of its own, and must not open the database again.
    try:
        since = store.read_quarantine_recovery(readonly=True)
    except (OSError, ValueError, sqlite3.Error):
        return []
    if since is None:
        return copies
    oldest = f"{store.file_path.stem}-{since:%Y%m%dT%H%M%SZ}.sqlite3"
    return [path for path in copies if path.name >= oldest]


def recovery_pending(store: HistoryStore) -> bool:
    try:
        return store.read_quarantine_recovery(readonly=True) is not None
    except (OSError, ValueError, sqlite3.Error):
        return True
