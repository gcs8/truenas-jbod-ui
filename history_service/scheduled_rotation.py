"""What the one-shot backup job may delete, and what it remembers about its archives (#2065).

The rule is ``deletion_plan``, the same one the backup scheduler uses: an archive
may go only when enough newer ones contain everything in it. The job has no
catalogue, so it keeps a small file beside its status file. An archive whose
contents are not known is never deleted and never counts as a replacement.
"""

from __future__ import annotations

import errno
import logging
import re
import sqlite3
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from history_service.backup_archive.catalog import LOCAL_LOCATION, ArtifactCatalog, ArtifactRecord
from history_service.backup_archive.contents import GROUP_LABELS, HISTORY_GROUP
from history_service.backup_archive.errors import describe_error
from history_service.backup_archive.lifecycle import (
    GroomingPlan,
    LifecycleManager,
    LocalBackupDirectory,
    RetentionRule,
    deletion_plan,
    local_payload_digest,
)
from history_service.backup_archive.target_disk import TargetDisks
from history_service.backup_capacity import NoSpaceError
from history_service.work_folders import remove_abandoned_backups
from history_service.lost_history import GONE, GOOD, Backup, is_another_history, parse_time
from history_service.scheduled_backup import _MAX_FILES_BYTES, _read_json_object, files_path

SCHEMA_VERSION = 1
# Older archives read per run, and when a run stops starting another one.
READS_PER_RUN = 3
READ_SECONDS = 15 * 60
# A read that was cut short is tried once more in a later run.
MAX_TRIES = 2
# Entries kept for archives that are out of sight, as on a drive that is not mounted.
ABSENT_ENTRIES = 200
# Why a file stays: the reason, what a person can do, and whether it settles itself.
# No advice here says to delete anything. Only ``can_delete`` does, and deletion_plan fills it.
REASONS = {
    "missing": (
        "the newest readable backup does not contain {parts}.",
        "Find out why new backups lack it. If that is on purpose, move these files to another folder.",
        False,
    ),
    "fewer": (
        "fewer than {keep} newer backups contain everything in them.",
        "Nothing. They go once enough newer backups do.",
        True,
    ),
    "unreadable": (
        "could not be read (7z format, hard link, another passphrase or damage).",
        "Check them in Admin with the passphrase they were made with. "
        "If they cannot be read there either, move them to another folder.",
        False,
    ),
    "waiting": ("not read yet. Each run reads up to {reads}.", "Nothing. The next runs read them.", True),
    "retry": (
        "could not be read this time, or the run was cut short.",
        "Check the disk that holds the backups. A later run tries once more.",
        False,
    ),
    "no_space": (
        "not read, because there is too little room for temporary files.",
        "Make room on that drive, but keep these files: nobody has checked what is in them.",
        False,
    ),
    "not_read": ("not read, because the job had a problem.", "See the problem in the log.", False),
    "later": (
        "dated later than the backup just made, so they do not count.",
        "Check the clock of this machine. If it is right, move these files to another folder.",
        False,
    ),
    "unconfirmed": (
        "a newer backup that replaces them could not be read back.",
        "Check the drive that holds the backups. The next run tries again.",
        False,
    ),
    "failed": (
        "newer backups replace them, but the job could not finish deleting them.",
        "See the log, and check the permissions of the backup folder. The next run tries again.",
        False,
    ),
}
# File names per list in the log. The file beside the status file has all of them.
LOG_NAMES = 5
logger = logging.getLogger(__name__)


def _created_at(name: str) -> datetime:
    return datetime.strptime(name.split("-")[3], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)


def _valid(name: str, entry: object) -> bool:
    """True only for an entry in exactly the shape that this version writes."""
    if not isinstance(entry, dict) or type(entry.get("size")) is not int or entry["size"] < 0:
        return False
    if entry.keys() == {"size", "tries"}:
        return type(entry["tries"]) is int and 0 <= entry["tries"] <= MAX_TRIES
    if entry.keys() - {"history_started_at", "history_database"} != {"size", "sha256", "contents"}:
        return False
    if not isinstance(entry.get("history_database", ""), str):
        return False
    if "history_started_at" in entry and parse_time(entry["history_started_at"]) is None:
        return False
    contents, digest = entry["contents"], entry["sha256"]
    try:
        _created_at(name)
    except (IndexError, ValueError):
        return False
    return (
        isinstance(contents, list)
        and all(isinstance(group, str) and group for group in contents)
        and len(set(contents)) == len(contents)
        and isinstance(digest, str)
        and re.fullmatch(r"[0-9a-f]{64}", digest) is not None
    )


def _entry(name: str, size: int, checked: object, database: object = None) -> dict[str, Any]:
    """What one checked archive contains, and which database its History is from if this job just made it."""
    found = checked if isinstance(checked, dict) else {}
    entry = {"size": size, "sha256": found.get("sha256"), "contents": found.get("contents")}
    if found.get("history_started_at"):
        entry["history_started_at"] = found["history_started_at"]
    if database is not None and HISTORY_GROUP in (entry["contents"] or ()):
        entry["history_database"] = str(Path(str(database)).absolute())
    return entry if _valid(name, entry) else {"size": size, "tries": 0}


def _histories(archives: dict[str, dict[str, Any]]) -> list[tuple[datetime, str | None]]:
    """The date of each archive with History, and when the History in it began."""
    return [
        (_created_at(name), entry.get("history_started_at"))
        for name, entry in archives.items() if HISTORY_GROUP in entry.get("contents", ())
    ]


def _counted(archives: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """A History that began after an older backup was made does not replace the one in it."""
    histories = _histories(archives)
    return {
        name: entry | {"contents": [group for group in entry["contents"] if group != HISTORY_GROUP]}
        if is_another_history(entry.get("history_started_at"), histories) else entry
        for name, entry in archives.items()
    }


def read_history_backups(status_file: str | Path, database: str) -> list[Backup] | None:
    """The one-shot job's backups that have History, or None if it left no such file.

    Several Histories can share this file. Entries of an older version, and of an
    archive that was read later, do not say which database they are from.
    """
    payload = _read_json_object(files_path(status_file), _MAX_FILES_BYTES) or {}
    archives = payload.get("archives")
    if payload.get("schema_version") != SCHEMA_VERSION or not isinstance(archives, dict):
        return None
    mine = {k: v for k, v in archives.items() if _valid(k, v) and v.get("history_database", database) == database}
    absent = payload.get("absent")
    absent = absent if isinstance(absent, list) else []
    return [
        Backup(
            _created_at(name), entry.get("history_started_at"), True if "history_database" in entry else None,
            GONE if name in absent else GOOD,
        )
        for name, entry in _counted(mine).items() if HISTORY_GROUP in entry.get("contents", ())
    ]


def _problem(payload: dict[str, Any]) -> dict[str, str] | None:
    found = payload.get("problem")
    if isinstance(found, dict) and all(isinstance(found.get(key), str) for key in ("error", "what_to_do")):
        return found
    return None


def cleanup_problem(status_file: str | Path, status: dict[str, Any] | None) -> str | None:
    """Why the one-shot job's last clean-up failed, "" if it did not, or None if that is not known.

    The backup scheduler writes the same status file but not this one. After a switch
    to it, the newest backup is not listed here and the old answer no longer counts.
    """
    payload = _read_json_object(files_path(status_file), _MAX_FILES_BYTES) or {}
    archives = payload.get("archives")
    if payload.get("schema_version") != SCHEMA_VERSION or not isinstance(archives, dict):
        return None
    if (status or {}).get("last_artifact_name") not in archives:
        return None
    found = _problem(payload)
    return f"{found['error'].rstrip('.')}. {found['what_to_do']}" if found else ""


def _since(kept: object) -> str | None:
    try:
        since = kept["since"]  # type: ignore[index]
        datetime.fromisoformat(since)
    except (KeyError, TypeError, ValueError):
        return None
    return since


def _names(names: list[str]) -> str:
    more = len(names) - LOG_NAMES
    return ", ".join(names[:LOG_NAMES]) + (f" and {more} more" if more > 0 else "")


def _out_of_space(exc: BaseException | None) -> bool:
    while exc is not None:
        if (
            isinstance(exc, NoSpaceError)
            or getattr(exc, "errno", None) in (errno.ENOSPC, errno.EDQUOT)
            or getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL
        ):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


@dataclass
class OneShotRotation:
    service: Any
    folder: Path
    keep: int
    owned: Callable[[Path], bool]
    load: Callable[[], dict[str, Any] | None]
    save: Callable[[dict[str, Any]], None]
    archives: dict[str, dict[str, Any]] = field(init=False)
    kept: dict[str, Any] | None = field(init=False)
    # The first step of this run that failed after the new backup was in place.
    problem: dict[str, str] | None = field(init=False, default=None)
    # The same from the run before. It stays on record until this run has its own answer.
    last_problem: dict[str, str] | None = field(init=False, default=None)
    no_space: bool = field(init=False, default=False)
    learned: bool = field(init=False, default=False)
    # Size and SHA-256 read back in this run, and the archives where that failed.
    read_back: dict[str, tuple[int, str]] = field(init=False, default_factory=dict)
    unconfirmed: set[str] = field(init=False, default_factory=set)
    removed: int = field(init=False, default=0)

    @staticmethod
    def require_disk(status: Path, folder: Path) -> None:
        # Moving status onto the backup disk must not look like an unmount.
        disk = TargetDisks(status.parent, f".{status.name}.disk")
        disk.require_folder(str(folder), str(status.parent.stat().st_dev), job=True)

    def __post_init__(self) -> None:
        remove_abandoned_backups(self.folder)
        payload = self.load() or {}
        # Another version may mean something else by the same words. The archives are then read again.
        if type(payload.get("schema_version")) is not int or payload["schema_version"] != SCHEMA_VERSION:
            payload = {}
        self.last_problem = _problem(payload)
        archives = payload.get("archives")
        self.archives = {k: v for k, v in archives.items() if _valid(k, v)} if isinstance(archives, dict) else {}
        since = _since(payload.get("kept"))
        self.kept = {"since": since} if since else None

    def remember(self, name: str, size: int, checked: object) -> None:
        """Save what a new archive contains, before its final name exists."""
        self.archives[name] = _entry(name, size, checked, getattr(getattr(self.service, "store", None), "file_path", None))
        self._save()

    def history_counts(self, name: str) -> bool:
        """Whether History in ``name`` counts now, before any older unread archives can hide a loss."""
        files = self._files()
        entry = files.get(name) or {}
        if HISTORY_GROUP not in entry.get("contents", ()):
            return False
        start = parse_time(entry.get("history_started_at"))
        if start is None:
            return True
        return not any(
            "contents" not in other and other.get("tries", MAX_TRIES) < MAX_TRIES and _created_at(other_name) < start
            for other_name, other in files.items()
        )

    def run(self, passphrase: str, published: str, size: int, digest: str, now: datetime) -> int:
        """Read a few older archives, delete what the rule allows and say what stays. Returns the number deleted.

        The new backup is in place, so an error here is a problem of its own and is never raised.
        """
        self.read_back[published] = (size, digest)
        for step, action in (
            ("reading older backups", lambda: self._learn(passphrase)),
            ("deleting older backups", lambda: self._rotate(published, now)),
            ("reporting on older backups", lambda: self._report(published, now)),
        ):
            try:
                action()
            except Exception as exc:  # noqa: BLE001 - logged and written down below
                advice = (
                    "Make room on the drives for backups, status and temporary files. Keep the backups."
                    if _out_of_space(exc) else "See the log. The next run tries again."
                )
                self._failed(step, describe_error(exc), advice)
        return self.removed

    def _failed(self, step: str, error: str, advice: str) -> None:
        self.problem = self.problem or {"error": f"{step}: {error}", "what_to_do": advice}
        logger.error("The new backup is fine, but %s failed: %s. %s", step, error, advice)

    def _files(self) -> dict[str, dict[str, Any]]:
        """This job's archives and what is known about each, newest first. Links and other files are left out."""
        found = {}
        for path in sorted(self.folder.iterdir(), key=lambda p: p.name, reverse=True):
            try:
                size = path.lstat().st_size if self.owned(path) else None
            except FileNotFoundError:
                continue
            if size is not None:
                entry = self.archives.get(path.name)
                found[path.name] = entry if entry and entry["size"] == size else {"size": size, "tries": 0}
        return _counted(found)

    def _records(self, files: dict[str, dict[str, Any]], published: str) -> list[ArtifactRecord]:
        """The archives that count, newest first: known contents, and not dated after the new one.

        So the new archive is always the newest here, also after the clock was set back
        or when another one was made in the same second.
        """
        newest = _created_at(published)
        records = [
            ArtifactRecord(
                artifact_id=name, backup_class="full", location=LOCAL_LOCATION, name=name,
                created_at=_created_at(name) + timedelta(microseconds=name == published),
                size=entry["size"], sha256=entry["sha256"],
                verified=True, contents=frozenset(entry["contents"]),
            )
            for name, entry in files.items() if "contents" in entry and _created_at(name) <= newest
        ]
        return sorted(records, key=lambda record: record.created_at, reverse=True)

    def _learn(self, passphrase: str) -> None:
        stop = time.monotonic() + READ_SECONDS
        unread = [name for name, entry in self._files().items() if entry.get("tries", MAX_TRIES) < MAX_TRIES]
        for name in [name for name in unread if name.endswith(".7z")]:
            unread.remove(name)
            self._give_up(name)
        for name in unread[:READS_PER_RUN]:
            before = self._files().get(name)
            if before is None:
                continue
            if time.monotonic() >= stop:
                break
            # Saved first: a run that is killed while reading must not try the same archive for ever.
            self.archives[name] = before | {"tries": before["tries"] + 1}
            self._save()
            path = self.folder / name
            try:
                checked = self.service.preflight_scheduled_bundle_file(
                    path, passphrase=passphrase, expected_groups=None, archived_at=_created_at(name)
                )
            except Exception as exc:  # noqa: BLE001 - an archive that cannot be read stays
                if _out_of_space(exc):
                    self.archives[name] = before
                    self.no_space = True
                    self._failed(
                        "reading older backups", "too little room for temporary files",
                        "Make room for them, but keep the backups. The next run tries again.",
                    )
                    break
                if not path.exists():
                    continue
                if not isinstance(exc, (OSError, MemoryError)):
                    self._give_up(name)
                logger.warning("Older backup %s could not be read (%s).", name, type(exc).__name__)
            else:
                self.archives[name] = _entry(name, before["size"], checked)
        self.learned = True

    def _give_up(self, name: str) -> None:
        entry = self._files().get(name)
        if entry is not None:
            self.archives[name] = {"size": entry["size"], "tries": MAX_TRIES}

    def _digest(self, record: ArtifactRecord, target: Any) -> tuple[int, str]:
        if record.name not in self.read_back:
            try:
                self.read_back[record.name] = local_payload_digest(record, target)
            except Exception:
                self.unconfirmed.add(record.name)
                raise
        return self.read_back[record.name]

    def _rotate(self, published: str, now: datetime) -> None:
        """Let the scheduler's own code decide, read back and delete, over a catalogue made for this run."""
        records = self._records(self._files(), published)
        if len(records) <= self.keep:
            return
        folder = LocalBackupDirectory(self.folder)
        with tempfile.TemporaryDirectory(prefix="scheduled-backup-rotation-") as scratch:
            with ArtifactCatalog(Path(scratch) / "catalog.sqlite3") as catalog:
                for record in records:
                    catalog.add(record)
                manager = LifecycleManager(catalog, (self._rule(self.keep),), payload_digest=self._digest)
                result = manager.apply(manager.plan(now), lambda _location: folder, actor="one-shot", now=lambda: now)
                self.removed = len(result.deleted)
                for record in result.downgraded:
                    self._give_up(record.name)
                if result.error:
                    self._failed(
                        "deleting older backups", result.error,
                        "Check the backup folder and its disk. The next run tries again.",
                    )

    @staticmethod
    def _rule(keep: int) -> RetentionRule:
        return RetentionRule("full", LOCAL_LOCATION, keep)

    def _decide(self, records: list[ArtifactRecord], keep: int, now: datetime, **options: Any) -> GroomingPlan:
        return deletion_plan(records, {r.name: r.contents or frozenset() for r in records}, self._rule(keep), now, **options)

    def _good(self, record: ArtifactRecord) -> bool:
        """Read one archive back. One that does not match is not known any more."""
        try:
            matches = self._digest(record, LocalBackupDirectory(self.folder)) == (record.size, record.sha256)
        except Exception:  # noqa: BLE001 - noted in ``unconfirmed``
            return False
        if not matches:
            self._give_up(record.name)
        return matches

    def _report(self, published: str, now: datetime) -> None:
        while True:
            files = self._files()
            records = self._records(files, published)
            plan = self._decide(records, self.keep, now)
            due = {item.record.name: item for item in plan.items}
            guarded = {item.record.name for item in plan.guarded}
            # The same rule with a limit of one: what is left is the newest with something in it.
            spare = {
                item.record.name: item.witnesses[0]
                for item in self._decide(records, 1, now, unreadable=self.unconfirmed).items
            }
            # Nobody is told to delete a file before its replacement was read back.
            if all(self._good(spare[name]) for name in (*due, *guarded) if name in spare):
                break
        newest = records[0].contents or frozenset() if records else frozenset()
        found: dict[str, list[str]] = {}
        missing: set[str] = set()
        for name, entry in files.items():
            if "contents" not in entry:
                # A try that is on record for an archive that is still unread did not finish.
                waiting = "retry" if entry["tries"] else "waiting"
                unread = "no_space" if self.no_space else waiting if self.learned else "not_read"
                reason = unread if entry["tries"] < MAX_TRIES else "unreadable"
            elif _created_at(name) > _created_at(published):
                reason = "later"
            elif name in due:
                blocked = any(record.name in self.unconfirmed for record in due[name].witnesses)
                reason = "unconfirmed" if blocked else "failed"
            elif name in guarded:
                lacks = set(entry["contents"]) - newest
                missing |= lacks
                reason = "missing" if lacks else "fewer"
            else:
                continue
            found.setdefault(reason, []).append(name)
        since = self.kept["since"] if self.kept else now.isoformat()
        self.kept = None
        if found:
            parts = ", ".join(GROUP_LABELS.get(group, group) for group in sorted(missing))
            reasons = [
                {
                    "count": len(found[key]),
                    "why": why.format(parts=parts, keep=self.keep, reads=READS_PER_RUN),
                    "what_to_do": what,
                    "files": found[key],
                }
                for key, (why, what, _settles) in REASONS.items() if key in found
            ]
            can_delete = [name for name in files if name in spare and (name in due or name in guarded)]
            keep = [r.name for r in records if r.name not in spare] + found.get("later", [])
            self.kept = {
                "count": sum(len(names) for names in found.values()), "since": since,
                "reasons": reasons, "can_delete": can_delete, "keep": keep,
            }
            text = [f"{r['count']} ({_names(r['files'])}): {r['why']} {r['what_to_do']}" for r in reasons]
            if can_delete:
                text.append(f"If you need the space, you can delete: {_names(can_delete)}.")
            if keep:
                text.append(f"Keep: {_names(keep)}.")
            logger.log(
                logging.INFO if all(REASONS[key][2] for key in found) else logging.WARNING,
                "Backup files kept besides the newest %d readable ones: %d, since %s. %s",
                self.keep, self.kept["count"], since, " ".join(text),
            )
        self.last_problem = None
        self._save()

    def _save(self) -> None:
        there = self._files().keys()
        for name in sorted(self.archives.keys() - there)[:-ABSENT_ENTRIES]:
            del self.archives[name]
        self.save({
            "schema_version": SCHEMA_VERSION, "problem": self.problem or self.last_problem,
            "kept": self.kept, "archives": self.archives,
            "absent": sorted(self.archives.keys() - there),
        })
