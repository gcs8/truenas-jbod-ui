"""Durable catalog of every backup artifact the app wrote.

The catalog is the only source grooming acts on: an object a backup location
holds is eligible for deletion only when it has a catalog record here, never
because its name looks like a backup. Each record names one copy of one backup
(``backup_class``) at one ``location`` (``"local"`` or a remote target id).

Storage is a small SQLite database in a private directory (WAL journal, a
``schema_version`` table). Deleting a copy moves its record into
``tombstones`` with the time, reason and actor, and pin/unpin actions are kept
in ``preserve_events``, so the history of what was removed and why stays
auditable after the artifact itself is gone.

Deleting a stored object is a three-step protocol so a pin or readback update
can never race a deletion: ``claim_deletion`` atomically re-checks the record
and marks it as being deleted (``set_preserve``, ``clear_preserve``,
``mark_verified``, and ``mark_unverified`` all refuse while a claim is held),
the caller removes the object, then ``record_deletion`` tombstones it or
``release_deletion`` drops the claim. A claim left by a crash stays visible in
``claimed_deletions()`` and keeps the artifact out of later plans.

The newest copy is the one added last (``rowid``), whatever its date says: the
clock may have been wrong when a copy was made.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import stat
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

CATALOG_SCHEMA_VERSION = 1
BACKUP_CLASSES: tuple[str, ...] = ("config", "full")
LOCAL_LOCATION = "local"
APP_KEEP_ACTOR = "scheduler-recovery"  # Marks a copy keep by itself when its upload could not be confirmed.

BackupClass = Literal["config", "full"]

_ARTIFACT_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_LOCATION_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
_MAX_TEXT = 512
_MAX_CHANGE_IDS = 10_000

_SCHEMA = (
    """
    CREATE TABLE schema_version (
        version INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE artifacts (
        artifact_id TEXT PRIMARY KEY,
        backup_class TEXT NOT NULL CHECK (backup_class IN ('config', 'full')),
        location TEXT NOT NULL,
        name TEXT NOT NULL,
        created_at TEXT NOT NULL,
        size INTEGER NOT NULL CHECK (size >= 0),
        sha256 TEXT NOT NULL,
        verified INTEGER NOT NULL CHECK (verified IN (0, 1)),
        verified_at TEXT,
        change_ids TEXT NOT NULL DEFAULT '[]',
        preserved INTEGER NOT NULL DEFAULT 0 CHECK (preserved IN (0, 1)),
        preserve_reason TEXT NOT NULL DEFAULT '',
        preserved_by TEXT NOT NULL DEFAULT '',
        preserved_at TEXT,
        deletion_claimed_at TEXT,
        deletion_claimed_by TEXT NOT NULL DEFAULT '',
        cataloged_at TEXT NOT NULL,
        contents TEXT,
        probe_order INTEGER,
        check_failed INTEGER,
        payload_mismatch INTEGER,
        UNIQUE (location, name)
    )
    """,
    """
    CREATE INDEX artifacts_by_group
        ON artifacts (backup_class, location, created_at, artifact_id)
    """,
    """
    CREATE TABLE tombstones (
        artifact_id TEXT PRIMARY KEY,
        backup_class TEXT NOT NULL,
        location TEXT NOT NULL,
        name TEXT NOT NULL,
        created_at TEXT NOT NULL,
        size INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        verified INTEGER NOT NULL,
        change_ids TEXT NOT NULL,
        contents TEXT,
        deleted_at TEXT NOT NULL,
        reason TEXT NOT NULL,
        actor TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE preserve_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        artifact_id TEXT NOT NULL,
        action TEXT NOT NULL CHECK (action IN ('preserve', 'unpreserve')),
        reason TEXT NOT NULL,
        actor TEXT NOT NULL,
        at TEXT NOT NULL
    )
    """,
)


class CatalogError(ValueError):
    """The catalog refused an operation (bad input, unknown or duplicate id)."""


def _newest_verified_id(connection: sqlite3.Connection, backup_class: str, location: str) -> str | None:
    row = connection.execute(
        "SELECT artifact_id FROM artifacts WHERE backup_class = ? AND location = ? AND verified = 1 "
        "ORDER BY rowid DESC LIMIT 1",
        (backup_class, location),
    ).fetchone()
    return None if row is None else row[0]


@dataclass(frozen=True, slots=True)
class ArtifactRecord:
    artifact_id: str
    backup_class: BackupClass
    location: str
    name: str
    created_at: datetime
    size: int
    sha256: str
    verified: bool
    change_ids: tuple[str, ...] = ()
    preserved: bool = False
    preserve_reason: str = ""
    preserved_by: str = ""
    contents: frozenset[str] | None = None
    # The place in the order of adding. Only ``ArtifactCatalog.list`` fills it in.
    added: int = field(default=0, compare=False)


@dataclass(frozen=True, slots=True)
class Tombstone:
    """What was deleted, when, why and by whom (the record at deletion time)."""

    record: ArtifactRecord
    deleted_at: datetime
    reason: str
    actor: str


@dataclass(frozen=True, slots=True)
class PreserveEvent:
    artifact_id: str
    action: Literal["preserve", "unpreserve"]
    reason: str
    actor: str
    at: datetime


def new_artifact_id() -> str:
    """An opaque, server-issued artifact id."""

    return secrets.token_hex(16)


def utc(value: datetime) -> datetime:
    """``value`` in UTC; naive datetimes are refused rather than guessed."""

    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise CatalogError("Timestamps must be timezone-aware.")
    return value.astimezone(timezone.utc)


def _timestamp_text(value: datetime) -> str:
    # One fixed-width format so the text sorts in time order inside SQLite.
    return utc(value).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _timestamp_value(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


def validate_object_name(name: str) -> str:
    """A relative POSIX object name: no absolute path, ``..``, backslash or empty part."""

    if not isinstance(name, str) or not name or len(name) > 1024:
        raise CatalogError("Artifact name is invalid.")
    if "\\" in name or "\x00" in name or name.startswith("/"):
        raise CatalogError("Artifact name is invalid.")
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise CatalogError("Artifact name is invalid.")
    if any(ord(char) < 32 for char in name):
        raise CatalogError("Artifact name is invalid.")
    return name


def validate_location(location: str) -> str:
    if not isinstance(location, str) or not _LOCATION_PATTERN.fullmatch(location):
        raise CatalogError("Artifact location is invalid.")
    return location


def validate_backup_class(backup_class: str) -> str:
    if backup_class not in BACKUP_CLASSES:
        raise CatalogError("Backup class must be 'config' or 'full'.")
    return backup_class


def _require_text(value: str, *, label: str, required: bool) -> str:
    if not isinstance(value, str) or len(value) > _MAX_TEXT or "\x00" in value:
        raise CatalogError(f"{label} is invalid.")
    value = value.strip()
    if required and not value:
        raise CatalogError(f"{label} is required.")
    return value


def validate_record(record: ArtifactRecord) -> ArtifactRecord:
    if not isinstance(record, ArtifactRecord):
        raise CatalogError("Expected an ArtifactRecord.")
    if not isinstance(record.artifact_id, str) or not _ARTIFACT_ID_PATTERN.fullmatch(record.artifact_id):
        raise CatalogError("Artifact id is invalid.")
    validate_backup_class(record.backup_class)
    validate_location(record.location)
    validate_object_name(record.name)
    if type(record.size) is not int or record.size < 0:
        raise CatalogError("Artifact size is invalid.")
    if not isinstance(record.sha256, str) or not _SHA256_PATTERN.fullmatch(record.sha256):
        raise CatalogError("Artifact sha256 must be 64 lowercase hex characters.")
    if type(record.verified) is not bool or type(record.preserved) is not bool:
        raise CatalogError("Artifact flags must be booleans.")
    if not isinstance(record.change_ids, tuple) or len(record.change_ids) > _MAX_CHANGE_IDS:
        raise CatalogError("Artifact change ids must be a tuple.")
    for change_id in record.change_ids:
        _require_text(change_id, label="Change id", required=True)
    return replace(record, created_at=utc(record.created_at))


def _ensure_private_directory(path: Path) -> None:
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    metadata = path.lstat()
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISDIR(metadata.st_mode)
        or stat.S_IMODE(metadata.st_mode) & 0o022
    ):
        raise CatalogError("Backup catalog directory must be a private directory.")


def _ensure_private_database_file(path: Path) -> None:
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as exc:
        raise CatalogError("Backup catalog database must be a private regular file.") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) & 0o077:
            raise CatalogError("Backup catalog database must be a private regular file.")
    finally:
        os.close(descriptor)


class ArtifactCatalog:
    """SQLite-backed catalog of backup artifacts, their pins and their deletions."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        _ensure_private_directory(self.path.parent)
        _ensure_private_database_file(self.path)
        self._lock = threading.RLock()
        self._own_claims: set[str] = set()  # Any other claim is left over from a crash and deletes nothing.
        self._connection = sqlite3.connect(
            self.path, isolation_level=None, check_same_thread=False, timeout=10.0
        )
        try:
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._connection.execute("PRAGMA synchronous=FULL")
            self._connection.execute("PRAGMA foreign_keys=ON")
            self._initialise_schema()
        except BaseException:
            self._connection.close()
            raise

    # -- lifecycle -----------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def __enter__(self) -> ArtifactCatalog:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            connection = self._connection
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            connection.execute("COMMIT")

    def _initialise_schema(self) -> None:
        with self._write() as connection:
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
            ).fetchone()
            if exists is None:
                for statement in _SCHEMA:
                    connection.execute(statement)
                connection.execute(
                    "INSERT INTO schema_version (version) VALUES (?)", (CATALOG_SCHEMA_VERSION,)
                )
                return
            rows = connection.execute("SELECT version FROM schema_version").fetchall()
            if len(rows) != 1 or type(rows[0][0]) is not int:
                raise CatalogError("Backup catalog schema version is unreadable.")
            if rows[0][0] > CATALOG_SCHEMA_VERSION:
                raise CatalogError("Backup catalog was written by a newer version of the app.")
            if rows[0][0] < 1:
                raise CatalogError("Backup catalog schema version is unsupported.")

            # Nullable additions: v1 writers name their columns and can roll back.
            columns = {row[1] for row in connection.execute("PRAGMA table_info(artifacts)")}
            if "contents" not in columns:
                connection.execute("ALTER TABLE artifacts ADD COLUMN contents TEXT")
                connection.execute("ALTER TABLE artifacts ADD COLUMN probe_order INTEGER")
                connection.execute("ALTER TABLE tombstones ADD COLUMN contents TEXT")
            if "check_failed" not in columns:
                connection.execute("ALTER TABLE artifacts ADD COLUMN check_failed INTEGER")
            if "payload_mismatch" not in columns:
                connection.execute("ALTER TABLE artifacts ADD COLUMN payload_mismatch INTEGER")

    def damaged_full_dates(self, locations: Iterable[str]) -> list[str]:
        """The newest FULL per location, if damaged. A missing copy sets check_failed but isn't a mismatch."""
        with self._lock:
            return [date for location in locations for date, failed, mismatch in self._connection.execute(
                "SELECT created_at, check_failed, payload_mismatch FROM artifacts WHERE backup_class = 'full' "
                "AND location = ? AND deletion_claimed_at IS NULL ORDER BY rowid DESC LIMIT 1",
                (location,),
            ) if failed and mismatch]

    def probe_order(self) -> dict[str, int]:
        with self._lock:
            return dict(self._connection.execute(
                "SELECT artifact_id, probe_order FROM artifacts WHERE probe_order IS NOT NULL"
            ))

    def failed_checks(self) -> set[str]:
        """Unverified copies whose last read found them damaged or missing, not just unreadable."""
        with self._lock:
            return {row[0] for row in self._connection.execute(
                "SELECT artifact_id FROM artifacts WHERE verified = 0 AND check_failed = 1"
            )}

    def record_probe(self, artifact_id: str) -> None:
        """Note that a read is starting; until it ends, nothing is known about the copy."""
        # Logical time keeps retries fair across restarts and wall-clock changes.
        with self._write() as connection:
            connection.execute(
                "UPDATE artifacts SET check_failed = NULL, "
                "probe_order = (SELECT COALESCE(MAX(probe_order), 0)+1 FROM artifacts) WHERE artifact_id = ?", (artifact_id,)
            )

    def schema_version(self) -> int:
        with self._lock:
            return int(self._connection.execute("SELECT version FROM schema_version").fetchone()[0])

    # -- records -------------------------------------------------------------

    _COLUMNS = (
        "artifact_id, backup_class, location, name, created_at, size, sha256, verified, "
        "change_ids, preserved, preserve_reason, preserved_by, contents"
    )

    @staticmethod
    def _record_from_row(row: tuple, added: int = 0) -> ArtifactRecord:
        return ArtifactRecord(
            artifact_id=row[0],
            backup_class=row[1],
            location=row[2],
            name=row[3],
            created_at=_timestamp_value(row[4]),
            size=int(row[5]),
            sha256=row[6],
            verified=bool(row[7]),
            change_ids=tuple(json.loads(row[8])),
            preserved=bool(row[9]),
            preserve_reason=row[10],
            preserved_by=row[11],
            contents=None if row[12] is None else frozenset(json.loads(row[12])),
            added=added,
        )

    def add(self, record: ArtifactRecord, *, now: datetime | None = None) -> ArtifactRecord:
        """Catalogue a new copy. Ids and (location, name) pairs are unique, tombstones included."""

        record = validate_record(record)
        preserve_reason = _require_text(record.preserve_reason, label="Preserve reason", required=False)
        preserved_by = _require_text(record.preserved_by, label="Preserved by", required=False)
        if record.preserved and not preserved_by:
            raise CatalogError("A preserved artifact needs the actor who preserved it.")
        if not record.preserved and (preserve_reason or preserved_by):
            raise CatalogError("Preserve details are only valid on a preserved artifact.")
        record = replace(record, preserve_reason=preserve_reason, preserved_by=preserved_by)
        stamp = _timestamp_text(now or datetime.now(timezone.utc))
        with self._write() as connection:
            if connection.execute(
                "SELECT 1 FROM tombstones WHERE artifact_id = ?", (record.artifact_id,)
            ).fetchone():
                raise CatalogError("Artifact id was already used by a deleted artifact.")
            try:
                connection.execute(
                    f"INSERT INTO artifacts ({self._COLUMNS}, verified_at, preserved_at, cataloged_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.artifact_id,
                        record.backup_class,
                        record.location,
                        record.name,
                        _timestamp_text(record.created_at),
                        record.size,
                        record.sha256,
                        int(record.verified),
                        json.dumps(list(record.change_ids)),
                        int(record.preserved),
                        record.preserve_reason,
                        record.preserved_by,
                        None if record.contents is None else json.dumps(sorted(record.contents)),
                        stamp if record.verified else None,
                        stamp if record.preserved else None,
                        stamp,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise CatalogError("Artifact id or location/name is already catalogued.") from exc
            if record.preserved:
                connection.execute(
                    "INSERT INTO preserve_events (artifact_id, action, reason, actor, at) "
                    "VALUES (?, 'preserve', ?, ?, ?)",
                    (record.artifact_id, record.preserve_reason, record.preserved_by, stamp),
                )
        return record

    def get(self, artifact_id: str) -> ArtifactRecord | None:
        with self._lock:
            row = self._connection.execute(
                f"SELECT {self._COLUMNS} FROM artifacts WHERE artifact_id = ?", (artifact_id,)
            ).fetchone()
        return None if row is None else self._record_from_row(row)

    def list(
        self, *, backup_class: str | None = None, location: str | None = None
    ) -> list[ArtifactRecord]:
        """Live records in the order they were added, optionally filtered."""

        clauses: list[str] = []
        params: list[str] = []
        if backup_class is not None:
            clauses.append("backup_class = ?")
            params.append(validate_backup_class(backup_class))
        if location is not None:
            clauses.append("location = ?")
            params.append(validate_location(location))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._connection.execute(
                f"SELECT {self._COLUMNS}, rowid FROM artifacts {where} ORDER BY rowid",
                params,
            ).fetchall()
        return [self._record_from_row(row[:-1], row[-1]) for row in rows]

    def locations(self) -> list[str]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT DISTINCT location FROM artifacts ORDER BY location"
            ).fetchall()
        return [row[0] for row in rows]

    def _record_for_id(self, connection: sqlite3.Connection, artifact_id: str) -> ArtifactRecord:
        row = connection.execute(
            f"SELECT {self._COLUMNS} FROM artifacts WHERE artifact_id = ?", (artifact_id,)
        ).fetchone()
        if row is None:
            raise CatalogError("Artifact is not catalogued.")
        return self._record_from_row(row)

    def _require_unclaimed(self, connection: sqlite3.Connection, artifact_id: str, action: str) -> None:
        row = connection.execute(
            "SELECT deletion_claimed_at FROM artifacts WHERE artifact_id = ?", (artifact_id,)
        ).fetchone()
        if row is None:
            raise CatalogError("Artifact is not catalogued.")
        if row[0] is not None:
            raise CatalogError(f"Artifact is being deleted and can no longer be {action}.")

    def set_preserve(
        self, artifact_id: str, *, reason: str, actor: str, now: datetime | None = None
    ) -> ArtifactRecord:
        """Pin an artifact: grooming never deletes it and it stops counting toward keep-N."""

        reason = _require_text(reason, label="Preserve reason", required=True)
        actor = _require_text(actor, label="Actor", required=True)
        stamp = _timestamp_text(now or datetime.now(timezone.utc))
        with self._write() as connection:
            self._require_unclaimed(connection, artifact_id, "preserved")
            # The other side of the check in claim_deletion: the same backup is being deleted elsewhere.
            if self._own_claims.intersection(row[0] for row in connection.execute(
                "SELECT d.artifact_id FROM artifacts a JOIN artifacts d ON d.name = a.name AND d.sha256 = a.sha256 "
                "WHERE a.artifact_id = ? AND d.deletion_claimed_at IS NOT NULL AND ? NOT IN (a.location, d.location)",
                (artifact_id, LOCAL_LOCATION),
            )):
                raise CatalogError("The same backup is being deleted at another destination right now. Try again in a minute.")
            if (
                connection.execute(
                    "UPDATE artifacts SET preserved = 1, preserve_reason = ?, preserved_by = ?, "
                    "preserved_at = ? WHERE artifact_id = ? AND deletion_claimed_at IS NULL",
                    (reason, actor, stamp, artifact_id),
                ).rowcount
                == 0
            ):
                raise CatalogError("Artifact is being deleted and can no longer be preserved.")
            connection.execute(
                "INSERT INTO preserve_events (artifact_id, action, reason, actor, at) "
                "VALUES (?, 'preserve', ?, ?, ?)",
                (artifact_id, reason, actor, stamp),
            )
            record = self._record_for_id(connection, artifact_id)
        return record

    def clear_preserve(
        self, artifact_id: str, *, actor: str, reason: str = "", now: datetime | None = None
    ) -> ArtifactRecord:
        """Unpin an artifact; it returns to normal grooming."""

        reason = _require_text(reason, label="Unpreserve reason", required=False)
        actor = _require_text(actor, label="Actor", required=True)
        stamp = _timestamp_text(now or datetime.now(timezone.utc))
        with self._write() as connection:
            self._require_unclaimed(connection, artifact_id, "unpreserved")
            if (
                connection.execute(
                    "UPDATE artifacts SET preserved = 0, preserve_reason = '', preserved_by = '', "
                    "preserved_at = NULL WHERE artifact_id = ? AND deletion_claimed_at IS NULL",
                    (artifact_id,),
                ).rowcount
                == 0
            ):
                raise CatalogError("Artifact is being deleted and can no longer be unpreserved.")
            connection.execute(
                "INSERT INTO preserve_events (artifact_id, action, reason, actor, at) "
                "VALUES (?, 'unpreserve', ?, ?, ?)",
                (artifact_id, reason, actor, stamp),
            )
            record = self._record_for_id(connection, artifact_id)
        return record

    def preserve_history(self, artifact_id: str | None = None) -> list[PreserveEvent]:
        where, params = ("WHERE artifact_id = ?", (artifact_id,)) if artifact_id else ("", ())
        with self._lock:
            rows = self._connection.execute(
                f"SELECT artifact_id, action, reason, actor, at FROM preserve_events {where} "
                "ORDER BY event_id",
                params,
            ).fetchall()
        return [
            PreserveEvent(row[0], row[1], row[2], row[3], _timestamp_value(row[4])) for row in rows
        ]

    def mark_verified(
        self,
        artifact_id: str,
        *,
        sha256: str | None = None,
        size: int | None = None,
        now: datetime | None = None,
    ) -> ArtifactRecord:
        """Record a passed readback check. ``sha256``/``size``, when given, must match the record."""

        stamp = _timestamp_text(now or datetime.now(timezone.utc))
        with self._write() as connection:
            row = connection.execute(
                "SELECT sha256, size, deletion_claimed_at FROM artifacts WHERE artifact_id = ?",
                (artifact_id,),
            ).fetchone()
            if row is None:
                raise CatalogError("Artifact is not catalogued.")
            if row[2] is not None:
                raise CatalogError("Artifact is being deleted and can no longer be verified.")
            if sha256 is not None and sha256 != row[0]:
                raise CatalogError("Readback sha256 does not match the catalogued artifact.")
            if size is not None and size != row[1]:
                raise CatalogError("Readback size does not match the catalogued artifact.")
            if (
                connection.execute(
                    "UPDATE artifacts SET verified = 1, probe_order = NULL, check_failed = NULL, verified_at = ? "
                    "WHERE artifact_id = ? AND deletion_claimed_at IS NULL",
                    (stamp, artifact_id),
                ).rowcount
                == 0
            ):
                raise CatalogError("Artifact is being deleted and can no longer be verified.")
            record = self._record_for_id(connection, artifact_id)
        return record

    def record_contents(self, name: str, sha256: str, contents: frozenset[str]) -> None:
        """Correct what every copy of one archive is known to contain, after it was read."""
        with self._write() as connection:
            connection.execute(
                "UPDATE artifacts SET contents = ? WHERE name = ? AND sha256 = ? AND deletion_claimed_at IS NULL",
                (json.dumps(sorted(contents)), name, sha256),
            )

    def mark_unverified(self, artifact_id: str, *, mismatch: bool = False) -> ArtifactRecord:
        """Record a failed readback: clear the copy's ``verified`` catalogue flag.

        It stops being the protected newest copy that passed its last completed
        check, and after the unverified grace period grooming may delete it.
        """

        with self._write() as connection:
            self._require_unclaimed(connection, artifact_id, "marked unverified")
            if (
                connection.execute(
                    "UPDATE artifacts SET verified = 0, verified_at = NULL, check_failed = 1, payload_mismatch = ?, "
                    "probe_order = (SELECT COALESCE(MAX(probe_order), 0)+1 FROM artifacts) "
                    "WHERE artifact_id = ? AND deletion_claimed_at IS NULL",
                    (mismatch, artifact_id),
                ).rowcount
                == 0
            ):
                raise CatalogError("Artifact is being deleted and can no longer be marked unverified.")
            record = self._record_for_id(connection, artifact_id)
        return record

    def claim_deletion(
        self,
        expected: ArtifactRecord,
        *,
        actor: str,
        now: datetime | None = None,
        protect_newest_verified: bool = True,
        witnesses: Iterable[ArtifactRecord] = (),
    ) -> None:
        """Atomically check ``expected`` is still current and deletable, and claim it.

        Refused when the record changed (for example it was pinned), is
        preserved, is already claimed, or (by default) is the newest copy of its
        class at its location with the ``verified`` flag (its last completed
        check, which can be the upload check, passed).
        """

        actor = _require_text(actor, label="Actor", required=True)
        stamp = _timestamp_text(now or datetime.now(timezone.utc))
        with self._write() as connection:
            row = connection.execute(
                f"SELECT {self._COLUMNS}, deletion_claimed_at FROM artifacts WHERE artifact_id = ?",
                (expected.artifact_id,),
            ).fetchone()
            if row is None:
                raise CatalogError("Artifact is no longer catalogued.")
            if row[-1] is not None:
                raise CatalogError("Artifact deletion is already claimed.")
            current = self._record_from_row(row[:-1])
            if current != expected:
                raise CatalogError("Artifact changed since the plan was made.")
            if current.preserved:
                raise CatalogError("Artifact is preserved.")
            if connection.execute(
                "SELECT 1 FROM artifacts WHERE name = ? AND sha256 = ? AND preserved = 1 AND preserved_by <> ? "
                "AND location <> ? AND ? NOT IN (location, ?)",
                (current.name, current.sha256, APP_KEEP_ACTOR, current.location, LOCAL_LOCATION, current.location),
            ).fetchone():
                raise CatalogError("The same backup is marked keep at another destination.")
            # Same write transaction as the claim: a concurrent pin, failed
            # Verify or pending deletion cannot silently consume a keep slot.
            for witness in witnesses:
                live = connection.execute(
                    f"SELECT {self._COLUMNS} FROM artifacts WHERE artifact_id = ? AND deletion_claimed_at IS NULL",
                    (witness.artifact_id,),
                ).fetchone()
                if live is None or self._record_from_row(live) != witness:
                    raise CatalogError("A covering copy changed since the plan was made.")
            if protect_newest_verified and _newest_verified_id(
                connection, current.backup_class, current.location
            ) == current.artifact_id:
                # The flag is the last completed check, which can be a size or
                # provider-checksum check at upload; say no more than that (#1202).
                raise CatalogError(
                    "Artifact is the newest copy of its class at this location that passed its last "
                    "completed check (the upload check or a later Verify), so it is kept."
                )
            connection.execute(
                "UPDATE artifacts SET deletion_claimed_at = ?, deletion_claimed_by = ? "
                "WHERE artifact_id = ?",
                (stamp, actor, current.artifact_id),
            )
            self._own_claims.add(current.artifact_id)

    def release_deletion(self, artifact_id: str) -> None:
        """Drop a deletion claim after the object could not be removed."""

        with self._write() as connection:
            connection.execute(
                "UPDATE artifacts SET deletion_claimed_at = NULL, deletion_claimed_by = '' "
                "WHERE artifact_id = ?",
                (artifact_id,),
            )

    def defer_deletion(self, artifact_id: str) -> None:
        """Give up a claim on a copy that wasn't found. It counts as unverified, but no check of it has failed."""
        with self._write() as connection:
            connection.execute(
                "UPDATE artifacts SET deletion_claimed_at = NULL, deletion_claimed_by = '', verified = 0, verified_at = NULL, "
                "check_failed = NULL, probe_order = NULL WHERE artifact_id = ?", (artifact_id,)
            )

    def kept_elsewhere(self) -> set[str]:
        """Copies at a destination whose backup a person marked keep at any other one, in use or not. Local marks stay local."""
        with self._lock:
            return {row[0] for row in self._connection.execute(
                "SELECT a.artifact_id FROM artifacts a JOIN artifacts k ON k.name = a.name AND k.sha256 = a.sha256 "
                "WHERE k.preserved = 1 AND k.preserved_by <> ? AND k.location <> a.location AND ? NOT IN (a.location, k.location)",
                (APP_KEEP_ACTOR, LOCAL_LOCATION),
            )}

    def claimed_deletions(self) -> list[tuple[ArtifactRecord, datetime, str]]:
        """Records whose deletion was claimed but not finished (e.g. after a crash)."""

        with self._lock:
            rows = self._connection.execute(
                f"SELECT {self._COLUMNS}, deletion_claimed_at, deletion_claimed_by FROM artifacts "
                "WHERE deletion_claimed_at IS NOT NULL ORDER BY created_at, artifact_id"
            ).fetchall()
        return [(self._record_from_row(row[:-2]), _timestamp_value(row[-2]), row[-1]) for row in rows]

    def is_deletion_claimed(self, artifact_id: str) -> bool:
        with self._lock:
            row = self._connection.execute(
                "SELECT deletion_claimed_at FROM artifacts WHERE artifact_id = ?", (artifact_id,)
            ).fetchone()
        return row is not None and row[0] is not None

    @contextmanager
    def unclaimed_verified_fence(self, records: Iterable[ArtifactRecord]) -> Iterator[int]:
        """Count ``records`` that are still live, verified, matching, and unclaimed under ``BEGIN IMMEDIATE``.

        The write transaction stays open until the context exits so a concurrent
        worker on another SQLite connection cannot claim, tombstone, or unverify
        one of the counted copies between the check and the caller's action.
        """

        unique = {record.artifact_id: record for record in records}
        artifact_ids = list(unique)
        with self._write() as connection:
            count = 0
            for offset in range(0, len(artifact_ids), 500):
                batch = artifact_ids[offset : offset + 500]
                placeholders = ", ".join("?" for _ in batch)
                rows = connection.execute(
                    f"SELECT {self._COLUMNS} FROM artifacts "
                    f"WHERE artifact_id IN ({placeholders}) "
                    "AND verified = 1 AND deletion_claimed_at IS NULL",
                    batch,
                ).fetchall()
                for row in rows:
                    current = self._record_from_row(row)
                    expected = unique[current.artifact_id]
                    if (
                        current.backup_class == expected.backup_class
                        and current.location == expected.location
                        and current.size == expected.size
                        and current.sha256 == expected.sha256
                    ):
                        count += 1
            yield count

    def record_deletion(
        self,
        artifact_id: str,
        *,
        reason: str,
        actor: str,
        now: datetime | None = None,
        expected: ArtifactRecord | None = None,
    ) -> Tombstone:
        """Move a record into ``tombstones``. With ``expected``, refuse if the record changed."""

        reason = _require_text(reason, label="Deletion reason", required=True)
        actor = _require_text(actor, label="Actor", required=True)
        deleted_at = utc(now or datetime.now(timezone.utc))
        with self._write() as connection:
            row = connection.execute(
                f"SELECT {self._COLUMNS} FROM artifacts WHERE artifact_id = ?", (artifact_id,)
            ).fetchone()
            if row is None:
                raise CatalogError("Artifact is not catalogued.")
            record = self._record_from_row(row)
            if expected is not None and record != expected:
                raise CatalogError("Artifact changed since it was planned for deletion.")
            if record.preserved:
                # Tombstones never hold pinned copies: unpin first, which is audited.
                raise CatalogError("Artifact is preserved; clear the preserve flag before deleting it.")
            connection.execute(
                "INSERT INTO tombstones (artifact_id, backup_class, location, name, created_at, "
                "size, sha256, verified, change_ids, deleted_at, reason, actor, contents) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.artifact_id,
                    record.backup_class,
                    record.location,
                    record.name,
                    row[4],
                    record.size,
                    record.sha256,
                    int(record.verified),
                    row[8],
                    _timestamp_text(deleted_at),
                    reason,
                    actor,
                    row[12],
                ),
            )
            connection.execute("DELETE FROM artifacts WHERE artifact_id = ?", (artifact_id,))
        return Tombstone(record=record, deleted_at=deleted_at, reason=reason, actor=actor)

    def tombstones(
        self, *, backup_class: str | None = None, location: str | None = None
    ) -> list[Tombstone]:
        clauses: list[str] = []
        params: list[str] = []
        if backup_class is not None:
            clauses.append("backup_class = ?")
            params.append(validate_backup_class(backup_class))
        if location is not None:
            clauses.append("location = ?")
            params.append(validate_location(location))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._connection.execute(
                "SELECT artifact_id, backup_class, location, name, created_at, size, sha256, "
                f"verified, change_ids, deleted_at, reason, actor, contents FROM tombstones {where} "
                "ORDER BY deleted_at, artifact_id",
                params,
            ).fetchall()
        return [
            Tombstone(
                record=ArtifactRecord(
                    artifact_id=row[0],
                    backup_class=row[1],
                    location=row[2],
                    name=row[3],
                    created_at=_timestamp_value(row[4]),
                    size=int(row[5]),
                    sha256=row[6],
                    verified=bool(row[7]),
                    change_ids=tuple(json.loads(row[8])),
                    contents=None if row[12] is None else frozenset(json.loads(row[12])),
                ),
                deleted_at=_timestamp_value(row[9]),
                reason=row[10],
                actor=row[11],
            )
            for row in rows
        ]
