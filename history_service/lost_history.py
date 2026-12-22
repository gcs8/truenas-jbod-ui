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
# Same names and values as in store.py, which this module must not need to load.
_RECOVERY_STATE_NAME, _PENDING, _DECIDED = "quarantine_recovery", "ready", "consumed"
_INSERT = "INSERT INTO history_maintenance_state (name, backup_at, state) VALUES (?, ?, ?)"


@dataclass(frozen=True)
class Signs:
    """What still shows that History existed before."""

    backup_at: datetime | None = None  # the newest backup that has it
    copy_at: datetime | None = None  # the newest of History's own copies
    leftovers: bool = False

    def __bool__(self) -> bool:
        return bool(self.backup_at or self.copy_at or self.leftovers)

    def as_dict(self) -> dict[str, str | None]:
        return {
            "backup_at": self.backup_at.isoformat() if self.backup_at else None,
            "copy_at": self.copy_at.isoformat() if self.copy_at else None,
        }


@dataclass(frozen=True)
class LiveHistory:
    """The state of the live database: ``missing``, ``unknown``, ``fine``, ``empty``, ``lost`` or ``set aside``."""

    kind: str
    since: datetime | None = None
    # Only while nobody has decided about this database.
    started_at: str | None = None


def describe(found: Mapping[str, Any]) -> str:
    """What to tell a person. The same words on every page, in health and in the log."""
    backup_at, copy_at = parse_time(found.get("backup_at")), parse_time(found.get("copy_at"))
    if backup_at is not None:
        where = f"The newest backup that has it is from {backup_at:%Y-%m-%d %H:%M} UTC."
        restore = "restore that backup"
    elif copy_at is not None:
        where = f"The newest copy of it is from {copy_at:%Y-%m-%d %H:%M} UTC, in History's own backups folder."
        restore = "put that copy back"
    else:
        where, restore = "No backup that has it was found.", "restore a backup you kept elsewhere"
    return (
        f"The earlier History is gone. {where} If its folder is on a drive or share, check that it is mounted "
        f"and restart History. Otherwise {restore}, or start over in Admin under Backups."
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
    rows = connection.execute(
        "SELECT name, backup_at, state FROM history_maintenance_state WHERE name IN (?, ?)",
        (START_STATE_NAME, _RECOVERY_STATE_NAME),
    )
    return {str(name): (str(at), str(state)) for name, at, state in map(tuple, rows)}


def decided(connection: sqlite3.Connection) -> bool:
    """True once someone chose to go on with this database."""
    return _marks(connection).get(_RECOVERY_STATE_NAME, ("", ""))[1] == _DECIDED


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


def live_history(store: HistoryStore, *, own: bool = False) -> LiveHistory:
    """Look at the live database. Only History itself (``own``) may open it in the ordinary way."""
    try:
        if not store.file_path.lstat().st_size:
            return LiveHistory("unknown")
        with store._readonly_connection(timeout=1) if own else _look(store.file_path) as connection:
            marks = _marks(connection)
            recovery_at, recovery = marks.get(_RECOVERY_STATE_NAME, (None, None))
            started_at, start = marks.get(START_STATE_NAME, (None, None))
            if recovery == _PENDING:
                kind = "lost" if start == STARTED_AFTER_LOSS else "set aside"
                return LiveHistory(kind, parse_time(recovery_at), started_at)
            if recovery == _DECIDED:
                return LiveHistory("fine")
            unused = store.segment_catalog_path is None and never_used(connection)
            return LiveHistory("empty" if unused else "fine", started_at=started_at)
    except FileNotFoundError:
        return LiveHistory("missing")
    except (OSError, sqlite3.Error):
        return LiveHistory("unknown")


# -- signs of an earlier History ----------------------------------------------------------


def newest_own_copy(
    folder: str | Path | None, long_term: str | Path | None, stem: str, before: datetime | None = None
) -> datetime | None:
    """The date of the newest copy that History made of itself, before ``before``."""
    roots = [Path(folder)] if folder else []
    roots += [Path(long_term) / "weekly", Path(long_term) / "monthly"] if long_term else []
    dates = []
    for root in roots:
        try:
            for path in root.glob(f"{stem}-*.sqlite3"):
                metadata = path.lstat()
                if metadata.st_size:
                    dates.append(datetime.fromtimestamp(metadata.st_mtime, tz=timezone.utc))
        except OSError:
            continue
    return max((at for at in dates if before is None or at < before), default=None)


def _backup_dates(settings: HistorySettings, *, proven: bool) -> list[datetime | None]:
    """Dates of backups with History, from the status files that the backup jobs share."""
    from history_service.backup_scheduler.service import read_archive_status
    from history_service.scheduled_backup import read_scheduled_backup_status
    from history_service.scheduled_rotation import read_history_dates

    dates: list[datetime | None] = []
    status = read_archive_status(settings.backup_archive_status_file) if settings.backup_archive_status_file else None
    known = (status or {}).get("history_backup")
    if isinstance(known, dict):
        # Another History, in another folder, may share this status file.
        if known.get("database") == str(Path(settings.sqlite_path).absolute()):
            dates.append(parse_time(known.get("at")))
    elif status and not proven and isinstance(status.get("verified_full"), dict):
        dates.append(parse_time(status["verified_full"].get("created_at")))
    if settings.scheduled_backup_status_file:
        archives = read_history_dates(settings.scheduled_backup_status_file)
        dates += archives or []
        run = None if proven or archives is not None else read_scheduled_backup_status(settings.scheduled_backup_status_file)
        # The scheduler writes this file too, and says more in its own.
        if run and status is None and HISTORY_GROUP in set(run["included_groups"]) - set(run["last_absent_groups"]):
            dates.append(parse_time(run["last_success_at"]))
    return dates


def find_signs(
    settings: HistorySettings, *, before: datetime | None = None, leftovers: bool = False, proven: bool = False
) -> Signs:
    dates = [at for at in _backup_dates(settings, proven=proven) if at and (before is None or at < before)]
    copy_at = newest_own_copy(settings.backup_dir, settings.long_term_backup_dir, Path(settings.sqlite_path).stem, before)
    return Signs(max(dates, default=None), copy_at, leftovers)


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


def record_start(store: HistoryStore, settings: HistorySettings, before: Before) -> None:
    """Note once when a new database was created, and mark it if an earlier History is missing.

    A database that was there already is only looked at when it was never used: an
    earlier start may have been killed before this note.
    """
    if before.database and store.segment_catalog_path is not None:
        return
    with store._readonly_connection() as connection:
        if _marks(connection) or (before.database and not never_used(connection)):
            return
    signs = find_signs(settings, leftovers=before.leftovers, proven=before.database)
    now = datetime.now(timezone.utc).isoformat()
    with store._locked_write_connection() as connection, connection:
        connection.execute(_INSERT, (START_STATE_NAME, now, STARTED_AFTER_LOSS if signs else STARTED))
        if signs:
            connection.execute(_INSERT, (_RECOVERY_STATE_NAME, now, _PENDING))


def open_and_note_start(settings: HistorySettings, build: Callable[[HistorySettings], HistoryStore]) -> HistoryStore:
    before = look_before_start(settings)
    store = build(settings)
    record_start(store, settings, before)
    return store


def known_loss(store: HistoryStore, settings: HistorySettings, *, own: bool = False) -> dict[str, str | None] | None:
    """What is left of a History that is gone, as far as this service can see, until someone decides."""
    live = live_history(store, own=own)
    if live.kind not in ("missing", "lost"):
        return None
    signs = find_signs(settings, before=live.since)
    return signs.as_dict() if signs or live.kind == "lost" else None


def start_over(store: HistoryStore) -> bool:
    """Go on with this database on purpose. Returns whether a decision was waiting."""
    if store.acknowledge_quarantine_recovery():
        return True
    with store._locked_write_connection() as connection, connection:
        # A backup job can know of an earlier History that History itself had no sign of.
        if _RECOVERY_STATE_NAME not in _marks(connection):
            connection.execute(_INSERT, (_RECOVERY_STATE_NAME, datetime.now(timezone.utc).isoformat(), _DECIDED))
    return False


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
