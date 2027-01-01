"""Backup scheduler core: build, catalog, ship and groom backup archives.

One process owns every write here (the ``enclosure-backup-scheduler`` sidecar):

* **config** backups are driven by the change journal (``ConfigBackupCoalescer``):
  a burst of config edits becomes one backup, and a burst that nets out to no
  change becomes nothing.
* **full** backups run on a cron schedule.

Both build their archive with the existing ``ScheduledBackupRunner`` (encrypted,
preflighted), catalog it in ``ArtifactCatalog`` with its change ids, copy it to
every enabled remote target, then plan and apply grooming with
``LifecycleManager``. A single job lock makes backups and grooming single-flight.

A small, secret-free status file (``BACKUP_ARCHIVE_STATUS_FILE``) records the
last result per class and per target; the main UI reads it for ``/healthz``.
"""

from __future__ import annotations

import contextlib
import copy
import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import local as _ThreadLocal
from types import MappingProxyType
from typing import Any, BinaryIO

import yaml

from history_service.backup_archive.catalog import (
    APP_KEEP_ACTOR,
    LOCAL_LOCATION,
    ArtifactCatalog,
    ArtifactRecord,
    CatalogError,
    new_artifact_id,
    validate_record,
)
from history_service.backup_archive.cron import CronSchedule
from history_service.backup_archive.documents import MAX_STRUCTURED_YAML_MEMBER_BYTES, open_document, read_document
from history_service.backup_archive.errors import describe_error as _describe_error
from history_service.backup_archive.contents import GROUP_LABELS, HISTORY_GROUP, known_contents
from history_service.backup_archive.journal import (
    SNAPSHOT_ERROR_PREFIX,
    ChangeJournal,
    ConfigBackupCoalescer,
    CoalescerResult,
)
from history_service.backup_archive.lifecycle import (
    DEFAULT_UNVERIFIED_GRACE,
    ApplyResult,
    GroomableTarget,
    GroomingPlan,
    KeeperCheckUnavailable,
    LifecycleManager,
    LocalBackupDirectory,
    PayloadDigest,
    RetentionRule,
    local_payload_digest,
    local_target_resolver,
)
from history_service.backup_archive.policy import (
    ArchiveTarget,
    BackupPolicy,
    validate_filesystem_target_roots,
)
from history_service.backup_archive.settings import PROVIDERS
from history_service.backup_archive.target_disk import TargetDisks
from history_service.backup_archive.transport import (
    ArchiveDownloadTooLargeError,
    ArchivePublicationUncertainError,
    DescriptorDownloadDestination,
    LocalDirectoryTarget,
    StoredObject,
    open_target,
    transport_encrypted,
)
from history_service.backup_health import KEY_LABELS, BackupFinding, evaluate_backup_health, parse_utc as _parse_status_utc
from history_service.lost_history import (
    GONE,
    GOOD,
    UNCHECKED,
    Backup,
    find_loss,
    is_another_history,
    live_history,
    newest_own_copy,
)
from history_service import work_folders
from history_service.rename_noreplace import rename_noreplace_in as _rename_noreplace_in
from history_service.scheduled_backup import ScheduledBackupRunner
from history_service.scheduled_rotation import _out_of_space

logger = logging.getLogger(__name__)

STATUS_SCHEMA_VERSION = 1
STATUS_FILE_MODE = 0o640
SHARED_STATUS_DIRECTORY_MODE = 0o2750
PLAN_TTL_SECONDS = 600
MAX_PLANS = 16
MAX_DETAIL_CHARS = 300
MAX_ARTIFACT_META_BYTES = 64 * 1024 * 1024
BACKUP_CLASSES = ("config", "full")
HISTORY_REPLACEMENT_COPIES = 14
# Grooming's remote keeper readback stages one copy under the state directory
# (#1188). It is refused unless the copy plus this much stays free there.
KEEPER_SCRATCH_PREFIX = "keeper-check-"
# Local FULL reads made by grooming's keeper check in one run, by artifact id:
# (size, sha256), or None for a read that did not complete.
_LocalReads = dict[str, tuple[int, str] | None]
KEEPER_SCRATCH_HEADROOM_BYTES = 64 * 1024 * 1024
# Older FULLs that one run reads to see whether they really have History. The
# last one may go over it. Archives without History are small.
HISTORY_CHECK_BYTES = 256 * 1024 * 1024
HISTORY_CHECK_FAILURES = 3
# After this many failures an older archive is not opened again until someone verifies it.
CONTENTS_TRIES = 2
LOST_HISTORY_CHECK_SECONDS = 60.0
# Verify and download read a remote copy into a ``backup-fetch-*`` directory
# under the state directory (#1290). One whose clean-up failed is reclaimed by
# a later fetch once it is shown to be this account's, unused and of the
# expected layout; anything else is left in place, and a fetch is refused while
# this many such directories (each may hold a full copy) are left.
FETCH_WORKSPACE_PREFIX = "backup-fetch-"
MAX_ABANDONED_FETCH_WORKSPACES = 4
_FETCH_WORKSPACE_FILE = "archive"
# Made by the fetch that created the workspace, before anyone else can look at
# it: an empty directory proves nothing about who made it, this file does.
_FETCH_WORKSPACE_MARKER = "fetch-workspace"
_FETCH_WORKSPACE_QUARANTINE_PREFIX = f"{FETCH_WORKSPACE_PREFIX}quarantine-"
# Left in place, but it holds no copy, so it doesn't count towards the limit.
_EMPTY_WORKSPACE = "empty"
# Every process sharing the state folder holds this file lock while it makes
# and locks a fetch workspace, and while it removes one, so a scan never sees a
# workspace its creator has not locked yet and nothing is swapped mid-removal.
_FETCH_STATE_LOCK_FILE = ".backup-fetch.lock"
_COPY_CHUNK = 1024 * 1024
# Marks the synthetic config run recorded when the journal or config snapshot cannot be read.
JOURNAL_CHECK_PREFIX = "Config changes could not be checked: "
# Trust-on-first-use SFTP targets pin new host keys here, in the scheduler's
# private state, never in a file a target names (#816).
SFTP_PIN_FILE_NAME = "sftp_known_hosts"


class SchedulerBusyError(RuntimeError):
    """Another backup or grooming run holds the job lock."""


class ArtifactNotFoundError(LookupError):
    pass


class ArchiveIntegrityError(RuntimeError):
    """A copy's bytes do not match its catalogued size and SHA-256."""


class FetchWorkspaceError(RuntimeError):
    """A remote copy cannot be fetched into the state folder safely (#1290)."""


class FetchWorkspaceLimitError(FetchWorkspaceError):
    """Too many abandoned fetch workspaces are left to make another copy (#1290)."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(timezone.utc).isoformat()


def describe_error(exc: BaseException) -> str:
    """Short operator-facing text without raw provider data (#737)."""

    return _describe_error(exc, MAX_DETAIL_CHARS)


def config_group_keys(all_backup_groups: tuple[str, ...], history_group: str) -> list[str]:
    """Config class = every default backup group except the history database."""

    return [key for key in all_backup_groups if key != history_group]


def _is_journal_check_record(record: Any) -> bool:
    return (
        isinstance(record, dict)
        and record.get("ok") is False
        and isinstance(record.get("detail"), str)
        and record["detail"].startswith(JOURNAL_CHECK_PREFIX)
    )


@dataclass
class RunRecord:
    at: str
    ok: bool
    detail: str | None = None
    artifact_id: str | None = None
    unreadable: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {"at": self.at, "ok": self.ok, "detail": self.detail, "artifact_id": self.artifact_id,
                **({"unreadable": list(self.unreadable)} if self.unreadable else {})}


@dataclass
class SchedulerPaths:
    local_dir: Path            # local archive root (the ``local`` location)
    state_dir: Path            # private: catalog + artifact metadata
    journal_path: Path         # shared config-change journal
    status_file: Path | None   # secret-free status for /healthz (shared status dir)
    passphrase_file: Path | None
    runner_status_dir: Path    # shared status dir for ScheduledBackupRunner status files
    full_status_file: Path | None = None  # e.g. SCHEDULED_BACKUP_STATUS_FILE, keeps segment retention fed
    history_backup_dir: Path | None = None
    history_long_term_backup_dir: Path | None = None
    history_database_stem: str = "history"


@dataclass
class _PlanEntry:
    expires_at: float
    plan: GroomingPlan


class BackupScheduler:
    def __init__(
        self,
        policy: BackupPolicy,
        backup_service: Any,
        paths: SchedulerPaths,
        *,
        app_gid: int,
        config_groups: list[str],
        full_groups: list[str],
        snapshot_config: Callable[[], Mapping[str, Any]],
        open_target_fn: Callable[..., Any] = open_target,
        runner_factory: Callable[..., Any] = ScheduledBackupRunner,
        clock: Callable[[], datetime] = _utcnow,
        monotonic: Callable[[], float] = time.monotonic,
        local_tz: Any = None,
    ) -> None:
        # Policy loading normally performs this check, but the scheduler is the
        # final authority because its local root may be injected directly and
        # filesystem aliases may have changed since the config was parsed. A
        # target that cannot be inspected right now must not stop local
        # backups; the per-operation check below refuses it until it can.
        validate_filesystem_target_roots(
            policy.enabled_targets(),
            paths.local_dir,
            allow_unavailable=True,
        )
        self.policy = policy
        self.backup_service = backup_service
        self.paths = paths
        self.app_gid = int(app_gid)
        self.groups = {"config": list(config_groups), "full": list(full_groups)}
        self._open_target = open_target_fn
        self._open_target_is_default = open_target_fn is open_target
        self._runner_factory = runner_factory
        self._clock = clock
        self._monotonic = monotonic
        self._local_tz = local_tz
        self._job_lock = threading.Lock()
        self._job_owner = _ThreadLocal()
        self._state_lock = threading.RLock()
        self._running: dict[str, str] | None = None
        self._plans: dict[str, _PlanEntry] = {}
        # Older copies whose target or file was away when they should have been looked into: others go first.
        self._not_reached: Counter[str] = Counter()
        self._active_fetch_reservations: dict[str, int] = {}
        self._status: dict[str, Any] = {"classes": {}, "targets": {}}
        self._published_loss: dict[str, Any] | None = None
        self._loss_checked = 0.0
        self._full_started_at: datetime | None = None
        self._last_full_ok_at: datetime | None = None
        self._last_clock: datetime = self._clock()
        paths.local_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        paths.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.catalog = ArtifactCatalog(paths.state_dir / "catalog.sqlite3")
        self._meta_path = paths.state_dir / "artifact-meta.json"
        try:
            self._meta: dict[str, dict[str, Any]] = self._load_meta()
            self._recover_publications()
        except BaseException:
            self.catalog.close()
            raise
        self._clean_abandoned_backups()
        self._load_status()
        self.journal: ChangeJournal | None = None
        self.coalescer: ConfigBackupCoalescer | None = None
        self._coalescer_error: str | None = None
        self._coalescer_prior_run: dict[str, Any] | None = None
        stored = self._status["classes"].get("config")
        if _is_journal_check_record(stored):
            # A check failure restored from the status file is never the last real run.
            self._coalescer_error = stored["detail"]
        if policy.config.enabled:
            self.journal = ChangeJournal(paths.journal_path, file_mode=0o660)
            self.coalescer = ConfigBackupCoalescer(
                self.journal,
                snapshot_config=snapshot_config,
                make_backup=lambda change_ids, snapshot: self._run_class_locked_or_busy("config", change_ids, snapshot),
                clock=monotonic,
                quiet_period=float(policy.config.debounce_seconds),
                max_delay=float(policy.config.max_delay_seconds),
            )
        self._cron = CronSchedule.parse(policy.full.schedule) if policy.full.enabled else None
        self.next_full_at: datetime | None = self._compute_next_full(self._clock())

    # -- metadata and status persistence -----------------------------------------------

    def _load_meta(self) -> dict[str, dict[str, Any]]:
        try:
            with open_document(self._meta_path) as source:
                payload = json.loads(read_document(source, MAX_ARTIFACT_META_BYTES).decode("utf-8"))
        except FileNotFoundError:
            return {}
        # This file also holds publication ownership. Corruption or unreadable
        # state must not turn pending generations into apparently foreign files.
        if not isinstance(payload, dict) or any(not isinstance(meta, dict) for meta in payload.values()):
            raise ValueError("Backup artifact metadata is invalid.")
        return payload

    def _metadata_snapshot(self, artifact_id: str | None = None) -> dict[str, Any]:
        # Nested groups, verification results and publication identities must not
        # remain aliases into live state after the lock is released.
        with self._state_lock:
            metadata = self._meta if artifact_id is None else self._meta.get(artifact_id) or {}
            return copy.deepcopy(metadata)

    def _save_meta(self, metadata: dict[str, dict[str, Any]]) -> None:
        # Serialize snapshots through rename and directory durability, so a
        # concurrent verification cannot replace a newer ownership intent.
        with self._state_lock:
            self._write_meta(metadata)

    def _current_meta(self) -> dict[str, dict[str, Any]]:
        """The details without those of copies that are gone. Recovery intents always stay (#2045)."""
        with self._state_lock:
            catalogued = {record.artifact_id for record in self.catalog.list()}
            return {key: meta for key, meta in self._meta.items() if key in catalogued or "publication" in meta}

    def _write_meta(self, payload: dict[str, dict[str, Any]]) -> None:
        with self._state_lock:
            temporary = self._meta_path.with_name(f".{self._meta_path.name}.{uuid.uuid4().hex}.tmp")
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, sort_keys=True)
                    handle.flush()
                    written = os.fstat(handle.fileno())
                    if written.st_size > MAX_ARTIFACT_META_BYTES:
                        raise ValueError("Backup artifact metadata exceeds its size limit.")
                    os.fsync(handle.fileno())
                try:
                    os.replace(temporary, self._meta_path)
                except BaseException:
                    # A failed acknowledgement can follow a completed rename.
                    # Retain ownership if installed, or if inspection cannot
                    # rule it out. Never overwrite that intent with an old view.
                    try:
                        installed = self._meta_path.lstat()
                    except FileNotFoundError:
                        pass
                    except OSError:
                        self._meta = payload
                    else:
                        if (installed.st_dev, installed.st_ino) == (written.st_dev, written.st_ino):
                            self._meta = payload
                    raise
                self._meta = payload
                descriptor = os.open(self._meta_path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            finally:
                temporary.unlink(missing_ok=True)

    def _remember_publication(
        self, artifact_id: str, backup_class: str, created_at: datetime,
        change_ids: tuple[str, ...], temporary: Path, target: Path,
    ) -> None:
        """Reuse private artifact metadata as a pre-publication ownership intent."""
        metadata = temporary.lstat()
        parent = target.parent.stat()
        size, digest = _hash_file(temporary)
        artifact_meta = {
            "publication": {
                "backup_class": backup_class,
                "name": f"{backup_class}/{target.name}",
                "created_at": _iso(created_at),
                "size": size,
                "sha256": digest,
                "change_ids": list(change_ids),
                "device": metadata.st_dev,
                "inode": metadata.st_ino,
                "parent_device": parent.st_dev,
                "parent_inode": parent.st_ino,
                "temporary_name": temporary.name,
            },
            "history_replacement": False,
        }
        with self._state_lock:
            # Stage the new intent without exposing it to later unrelated saves
            # when serialization, file durability or replacement fails. Once
            # replaced, _save_meta keeps it even if directory durability fails.
            # Details of deleted copies must not use up the size limit.
            self._save_meta({**self._current_meta(), artifact_id: artifact_meta})

    def _pending_publications(self, metadata: Mapping[str, Any] | None = None) -> list[ArtifactRecord]:
        if metadata is None:
            metadata = self._metadata_snapshot()
        records = []
        for artifact_id, meta in metadata.items():
            intent = meta.get("publication")
            if intent is None:
                continue
            try:
                record = validate_record(ArtifactRecord(
                    artifact_id=artifact_id, backup_class=intent["backup_class"],
                    location=LOCAL_LOCATION, name=intent["name"],
                    created_at=datetime.fromisoformat(intent["created_at"]),
                    size=intent["size"], sha256=intent["sha256"], verified=False,
                    change_ids=tuple(intent["change_ids"]), preserved=True,
                    preserve_reason="Interrupted publication; verify before releasing preservation.",
                    preserved_by=APP_KEEP_ACTOR,
                ))
                if record.name.split("/")[:1] != [record.backup_class] or len(record.name.split("/")) != 2:
                    raise ValueError("Invalid publication path")
                for key in ("device", "inode", "parent_device", "parent_inode"):
                    if type(intent[key]) is not int or intent[key] < 0:
                        raise ValueError("Invalid publication identity")
                temporary_name = intent.get("temporary_name")
                target_name = record.name.split("/", 1)[1]
                if (
                    temporary_name is not None
                    and (
                        not isinstance(temporary_name, str)
                        or re.fullmatch(
                            rf"\.{re.escape(target_name)}\.[0-9a-f]{{32}}\.tmp",
                            temporary_name,
                        )
                        is None
                    )
                ):
                    raise ValueError("Invalid publication temporary name")
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("Backup publication ownership metadata is invalid.") from exc
            records.append(record)
        return records

    def _publication_descriptor(
        self,
        descriptor: int,
        record: ArtifactRecord,
        intent: Mapping[str, Any],
    ) -> os.stat_result | None:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or (metadata.st_dev, metadata.st_ino) != (intent["device"], intent["inode"])
            or metadata.st_size != record.size
        ):
            return None
        digest = hashlib.sha256()
        remaining = record.size
        while remaining:
            chunk = os.read(descriptor, min(_COPY_CHUNK, remaining))
            if not chunk:
                return None
            remaining -= len(chunk)
            digest.update(chunk)
        if os.read(descriptor, 1) or digest.hexdigest() != record.sha256:
            return None
        if self._snapshot_identity(os.fstat(descriptor)) != self._snapshot_identity(metadata):
            return None
        return metadata

    def _publication_state(self, record: ArtifactRecord, intent: Mapping[str, Any]) -> str:
        path = self._local_path(record)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            parent = os.fstat(directory)
            if (parent.st_dev, parent.st_ino) != (intent["parent_device"], intent["parent_inode"]):
                return "mismatch"
            temporary_name = intent.get("temporary_name")
            try:
                descriptor = os.open(
                    path.name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=directory,
                )
            except FileNotFoundError:
                if temporary_name is None:
                    return "missing"
                try:
                    temporary = os.open(
                        temporary_name,
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=directory,
                    )
                except FileNotFoundError:
                    return "missing"
                try:
                    temporary_metadata = self._publication_descriptor(temporary, record, intent)
                    if temporary_metadata is None or temporary_metadata.st_nlink != 1:
                        return "mismatch"
                    if (
                        self._snapshot_identity(
                            os.stat(temporary_name, dir_fd=directory, follow_symlinks=False)
                        )
                        != self._snapshot_identity(temporary_metadata)
                    ):
                        return "mismatch"
                finally:
                    os.close(temporary)
                os.unlink(temporary_name, dir_fd=directory)
                os.fsync(directory)
                return "missing"
            try:
                metadata = self._publication_descriptor(descriptor, record, intent)
                if metadata is None:
                    return "mismatch"
                if (
                    self._snapshot_identity(os.stat(path.name, dir_fd=directory, follow_symlinks=False))
                    != self._snapshot_identity(metadata)
                ):
                    return "mismatch"
                if metadata.st_nlink == 1:
                    if temporary_name is not None:
                        try:
                            os.stat(temporary_name, dir_fd=directory, follow_symlinks=False)
                        except FileNotFoundError:
                            pass
                        else:
                            return "mismatch"
                    return "match"
                if metadata.st_nlink != 2 or temporary_name is None:
                    return "mismatch"
                temporary_metadata = os.stat(
                    temporary_name,
                    dir_fd=directory,
                    follow_symlinks=False,
                )
                if self._snapshot_identity(temporary_metadata) != self._snapshot_identity(metadata):
                    return "mismatch"
                os.unlink(temporary_name, dir_fd=directory)
                os.fsync(directory)
                published = os.fstat(descriptor)
                if (
                    published.st_nlink != 1
                    or self._snapshot_identity(
                        os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                    )
                    != self._snapshot_identity(published)
                ):
                    return "mismatch"
                return "match"
            finally:
                os.close(descriptor)
        finally:
            os.close(directory)

    def _recover_publications(self) -> None:
        # Only exact intents are considered. Never enumerate or adopt files by
        # filename. Recovered copies remain pinned and unverified, so interrupted
        # directory barriers cannot supply replacement/retention credit.
        metadata = self._metadata_snapshot()
        pending = self._pending_publications(metadata)
        if not pending:
            return
        deleted = {item.record.artifact_id for item in self.catalog.tombstones(location=LOCAL_LOCATION)}
        for record in pending:
            intent = metadata[record.artifact_id]["publication"]
            try:
                if self.catalog.get(record.artifact_id) is None and record.artifact_id not in deleted:
                    state = self._publication_state(record, intent)
                    if state == "mismatch":
                        continue
                    if state == "match":
                        self.catalog.add(record)
                with self._state_lock:
                    # The intent stays if clearing did not persist. A catalog
                    # record or tombstone still wins on startup.
                    cleared = {key: value for key, value in self._meta[record.artifact_id].items() if key != "publication"}
                    self._save_meta({**self._meta, record.artifact_id: cleared})
            except (OSError, ValueError, sqlite3.Error) as exc:
                logger.warning("Backup publication recovery remains pending (%s).", type(exc).__name__)

    def _full_schedule_payload(self) -> dict[str, Any]:
        return {
            "enabled": self.policy.full.enabled,
            "schedule": self.policy.full.schedule if self.policy.full.enabled else None,
            "tz": getattr(self._local_tz, "key", None) or "UTC",
            "started_at": _iso(self._full_started_at),
            "last_ok_at": _iso(self._last_full_ok_at),
        }

    def _no_usable_history_backup(self) -> bool:
        with self._state_lock:
            claimed = {record.artifact_id for record, _, _ in self.catalog.claimed_deletions()}
            failed = self.catalog.failed_checks()
            if not failed:
                return False
            records = [r for r in self.catalog.list(backup_class="full") if r.artifact_id not in claimed]
            meta = self._metadata_snapshot()
        enabled = {LOCAL_LOCATION, *(t.target_id for t in self.policy.enabled_targets())}
        live = [r for r in records if r.location in enabled]
        contents = {r.artifact_id: known_contents(r, meta.get(r.artifact_id, {})) for r in live}
        with_history = [r for r in live if HISTORY_GROUP in (contents[r.artifact_id] or ())]
        if not with_history or any(r.verified and contents[r.artifact_id] is None for r in live):
            return False
        return all(not r.verified and r.artifact_id in failed for r in with_history)

    def _clean_abandoned_backups(self) -> None:
        keep = {n for m in self._metadata_snapshot().values()
                if isinstance(p := m.get("publication"), dict) and isinstance(n := p.get("temporary_name"), str)}
        for cls in BACKUP_CLASSES:
            work_folders.remove_abandoned_backups(self.paths.local_dir / cls, keep=keep)

    def _clean_abandoned_copies(self) -> None:
        for target in (t for t in self.policy.enabled_targets() if t.settings.provider == "filesystem"):
            try:
                self._target_disks().require(target)
                validate_filesystem_target_roots((target,), self.paths.local_dir)
                for cls in BACKUP_CLASSES:
                    work_folders.remove_abandoned_backups(Path(os.path.realpath(target.settings.root)) / cls)
            except Exception as exc:  # noqa: BLE001 - an unavailable target must not fail a finished backup
                logger.warning("Could not check unfinished backup files on %s (%s).", target.target_id, type(exc).__name__)

    def _load_status(self) -> None:
        payload = read_archive_status(self.paths.status_file) if self.paths.status_file is not None else None
        if payload:
            self._status["classes"] = dict(payload.get("classes") or {})
            self._status["targets"] = dict(payload.get("targets") or {})
            if isinstance(payload.get("grooming"), dict):
                self._status["grooming"] = payload["grooming"]
            if isinstance(payload.get("lost_history"), dict):
                self._published_loss = payload["lost_history"]
            verified_full = self._validated_verified_full_receipt(payload.get("verified_full"))
            if verified_full is not None:
                self._status["verified_full"] = verified_full
        runs = self._status["targets"]
        previous = {key for key, run in runs.items() if isinstance(run, dict) and run.get("duplicate_of")}
        for key in previous:
            del runs[key]
        for target in self.policy.targets:
            if target.duplicate_of:
                detail = f"Choose another folder for {target.target_id} or disable it. It shares a folder with {target.duplicate_of}."
                run = RunRecord(_iso(self._clock()) or "", False, detail)
                runs[target.target_id] = {**run.as_dict(), "duplicate_of": target.duplicate_of}
        if self.policy.full.enabled:
            persisted = payload.get("full_schedule") if isinstance(payload, dict) else None
            same = isinstance(persisted, dict) and persisted.get("enabled") is True and persisted.get("schedule") == self.policy.full.schedule
            self._full_started_at = (_parse_status_utc(persisted.get("started_at")) if same else None) or self._clock()
            full_run = self._status["classes"].get("full")
            ok_at = _parse_status_utc(full_run.get("at")) if isinstance(full_run, dict) and full_run.get("ok") is True else None
            if ok_at is None and isinstance(persisted, dict):
                ok_at = _parse_status_utc(persisted.get("last_ok_at"))
            if ok_at is None and (local_fulls := self.catalog.list(backup_class="full", location=LOCAL_LOCATION)):
                ok_at = local_fulls[-1].created_at
            self._last_full_ok_at = ok_at
        if self.paths.status_file is None:
            return
        if (
            payload is None
            or previous or any(t.duplicate_of for t in self.policy.targets)
            or ("verified_full" in payload and "verified_full" not in self._status)
            or payload.get("full_schedule") != self._full_schedule_payload()
            or payload.get("config_enabled") != self.policy.config.enabled
            or payload.get("no_usable_history") != self._no_usable_history_backup()
            or payload.get("damaged_recent_full", []) != self._damaged_full_dates()
        ):
            self._write_status()

    def _validated_verified_full_receipt(self, value: Any) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        artifact_id = value.get("artifact_id")
        created_at = value.get("created_at")
        groups = value.get("included_groups")
        if (
            not isinstance(artifact_id, str)
            or not isinstance(created_at, str)
            or not isinstance(groups, list)
            or HISTORY_GROUP not in groups
            or any(not isinstance(group, str) or not group for group in groups)
            or len(groups) != len(set(groups))
        ):
            return None
        record = self.catalog.get(artifact_id)
        meta = self._metadata_snapshot(artifact_id)
        if (
            record is None
            or record.backup_class != "full"
            or record.location != LOCAL_LOCATION
            or not record.verified
            or self.catalog.is_deletion_claimed(artifact_id)
            or self._artifact_state(record, meta) != "ok"
            or HISTORY_GROUP not in (known_contents(record, meta) or ())
            or _iso(record.created_at) != created_at
        ):
            return None
        return {
            "artifact_id": artifact_id,
            "created_at": created_at,
            "included_groups": list(groups),
        }

    def _status_payload(self, lost: dict[str, Any] | None) -> dict[str, Any]:
        with self._state_lock:
            payload: dict[str, Any] = {
                "schema_version": STATUS_SCHEMA_VERSION,
                "updated_at": _iso(self._clock()),
                "config_enabled": self.policy.config.enabled,
                "full_schedule": self._full_schedule_payload(),
                "no_usable_history": self._no_usable_history_backup(),
                "damaged_recent_full": self._damaged_full_dates(),
                "classes": self._status["classes"],
                "targets": {
                    target.target_id: {
                        **(self._status["targets"].get(target.target_id) or {}),
                        "label": target.label,
                    }
                    for target in self.policy.targets
                    if target.enabled and self._status["targets"].get(target.target_id)
                },
            }
            if self._status.get("grooming"):
                payload["grooming"] = self._status["grooming"]
            verified_full = self._validated_verified_full_receipt(
                self._status.get("verified_full")
            )
            if verified_full is not None:
                payload["verified_full"] = verified_full
            else:
                self._status.pop("verified_full", None)
            with_history = self._history_backups()
            store = getattr(self.backup_service, "store", None)
            if with_history and store is not None:
                # For History's next start: an empty folder is then not a first start (#2059).
                newest = next((backup for backup in with_history if backup.state == GOOD), with_history[0])
                payload["history_backup"] = {
                    "at": _iso(newest.made), "began": newest.began, "verified": newest.state == GOOD,
                    "database": str(store.file_path.absolute()),
                }
            payload["lost_history"] = lost
        return payload

    def _write_status(self) -> None:
        path = self.paths.status_file
        if path is None:
            return
        with self._state_lock:
            self._published_loss = self._lost_history()
            self._loss_checked = self._monotonic()
            payload = self._status_payload(self._published_loss)
        try:
            write_shared_status(path, payload, app_gid=self.app_gid)
        except Exception as exc:  # noqa: BLE001 - status is advisory; never fail a backup on it
            logger.warning("Backup archive status could not be written (%s).", type(exc).__name__)

    def health_findings(self) -> list[BackupFinding]:
        """Only looks: what is published is for ``_write_status`` to change, or tick() misses a loss."""
        from history_service import restore_marker

        return evaluate_backup_health(
            archive=self._status_payload(self._lost_history()), scheduled=None, archive_expected=False, scheduled_expected=False,
            now=self._clock(), restore_paused=restore_marker.has_marker(restore_marker.config_folder()),
        )

    def _record_class(self, backup_class: str, record: RunRecord) -> None:
        with self._state_lock:
            self._status["classes"][backup_class] = record.as_dict()
        self._write_status()

    def _record_target(self, target_id: str, backup_class: str, record: RunRecord) -> None:
        """A settings copy doesn't replace a FULL that failed there: the target still lacks that FULL."""
        with self._state_lock:
            last = self._status["targets"].get(target_id)
            if backup_class == "config" and isinstance(last, dict) and last.get("ok") is False:
                if last.get("backup_class") != "config":  # Earlier releases didn't write it: it may be the FULL.
                    return
            self._status["targets"][target_id] = {**record.as_dict(), "backup_class": backup_class}

    # -- scheduling --------------------------------------------------------------------

    def _compute_next_full(self, now: datetime) -> datetime | None:
        return None if self._cron is None else self._cron.next_after_utc(now, self._local_tz)

    def tick(self) -> None:
        """One scheduler step: config coalescer, then a due full backup."""

        if self.coalescer is not None:
            try:
                result: CoalescerResult = self.coalescer.tick()
            except Exception as exc:  # noqa: BLE001 - recorded in status; full backups still run
                error = describe_error(exc)
            else:
                if result.status == "failed":
                    logger.warning("Config backup failed: %s", result.error)
                elif result.status in {"backup", "noop"}:
                    logger.info("Config backup %s: %d change(s).", result.status, len(result.change_ids))
                # Keep a snapshot refusal through backoff, including after a restart.
                error = self.coalescer.last_error or ""
                if not error and result.status in {"not_due", "busy"}:
                    error = (self._coalescer_error or "").removeprefix(JOURNAL_CHECK_PREFIX)
                if result.status == "idle" or not error.startswith(SNAPSHOT_ERROR_PREFIX):
                    error = ""
            if error:
                detail = f"{JOURNAL_CHECK_PREFIX}{error}"[:MAX_DETAIL_CHARS]
                if detail != self._coalescer_error:
                    if self._coalescer_error is None:
                        with self._state_lock:
                            prior = self._status["classes"].get("config")
                            self._coalescer_prior_run = None if _is_journal_check_record(prior) else prior
                    self._coalescer_error = detail
                    logger.error("%s", detail)
                    self._record_class("config", RunRecord(at=_iso(self._clock()) or "", ok=False, detail=detail))
            elif self._coalescer_error is not None:
                # Readable again: put back the last real run unless a backup replaced it.
                with self._state_lock:
                    current = self._status["classes"].get("config")
                    restore = isinstance(current, dict) and current.get("detail") == self._coalescer_error
                    if restore and self._coalescer_prior_run is not None:
                        self._status["classes"]["config"] = self._coalescer_prior_run
                    elif restore:
                        self._status["classes"].pop("config", None)
                self._coalescer_error = None
                self._coalescer_prior_run = None
                if restore:
                    self._write_status()
        if self._monotonic() - self._loss_checked >= LOST_HISTORY_CHECK_SECONDS:
            if self._lost_history() != self._published_loss:
                self._write_status()  # It was lost, or someone restored it or started over.
            self._loss_checked = self._monotonic()
        now = self._clock()
        if self._full_started_at is not None and self._full_started_at > now + timedelta(minutes=5):
            # The clock was ahead at the start. Without this, a missed backup would never count as late.
            self._full_started_at = now
            self._write_status()
        if self.next_full_at is not None and now < self._last_clock:
            expected = self._compute_next_full(now)
            if expected is not None and expected < self.next_full_at:
                self.next_full_at = expected
        self._last_clock = now
        if self.next_full_at is not None and now >= self.next_full_at:
            self.next_full_at = self._compute_next_full(now)
            try:
                self.run_now("full")
            except SchedulerBusyError:
                logger.info("Scheduled full backup deferred: another backup run is in progress.")
                self.next_full_at = now + timedelta(minutes=1)
            except Exception as exc:  # noqa: BLE001 - recorded in status; loop continues
                logger.error("Scheduled full backup failed with %s.", type(exc).__name__)

    def seconds_until_next_tick(self, *, maximum: float = 5.0) -> float:
        waits = [maximum]
        if self.coalescer is not None:
            remaining = self.coalescer.seconds_until_due()
            if remaining is not None:
                waits.append(remaining)
        if self.next_full_at is not None:
            waits.append((self.next_full_at - self._clock()).total_seconds())
        return max(0.2, min(waits))

    # -- running backups ---------------------------------------------------------------

    @property
    def running(self) -> dict[str, str] | None:
        with self._state_lock:
            return dict(self._running) if self._running else None

    def _reserve(self, label: str) -> None:
        if not self._job_lock.acquire(blocking=False):
            raise SchedulerBusyError("A backup or grooming run is already in progress.")
        with self._state_lock:
            self._running = {"backup_class": label, "started_at": _iso(self._clock()) or ""}

    def _release(self) -> None:
        with self._state_lock:
            self._running = None
        self._job_lock.release()

    @contextlib.contextmanager
    def _job(self, label: str) -> Iterator[None]:
        if getattr(self._job_owner, "held", False):
            yield  # this thread already holds the reservation (start_run worker)
            return
        self._reserve(label)
        try:
            yield
        finally:
            self._release()

    def start_run(self, backup_class: str) -> threading.Thread:
        """Reserve the job lock now, then run ``backup_class`` in a worker thread.

        The reservation is taken before this returns, so a caller that answers
        "started" is never racing a scheduled tick for the lock.
        """

        if backup_class not in BACKUP_CLASSES:
            raise ValueError("backup_class must be config or full.")
        self._reserve(backup_class)

        def worker() -> None:
            self._job_owner.held = True
            try:
                self.run_now(backup_class)
            except Exception as exc:  # noqa: BLE001 - recorded in status by _run_class
                logger.error("Requested %s backup failed: %s", backup_class, type(exc).__name__)
            finally:
                self._job_owner.held = False
                self._release()

        thread = threading.Thread(target=worker, name=f"backup-run-{backup_class}", daemon=True)
        try:
            thread.start()
        except BaseException:
            self._release()
            raise
        return thread

    def _run_class_locked_or_busy(
        self, backup_class: str, change_ids: tuple[str, ...],
        snapshot: Mapping[str, Any] | None = None,
    ) -> ArtifactRecord:
        # Called by the coalescer; a busy job lock is a failure it retries with backoff.
        with self._job(backup_class):
            return self._run_class(backup_class, change_ids, snapshot)

    def run_now(self, backup_class: str) -> ArtifactRecord | None:
        """Run a backup of ``backup_class`` now (single-flight)."""

        if backup_class not in BACKUP_CLASSES:
            raise ValueError("backup_class must be config or full.")
        if backup_class == "config" and self.coalescer is not None:
            # Through the coalescer so pending journal entries are committed to it.
            if not getattr(self._job_owner, "held", False):
                with self._job("config"):
                    pass  # fail fast with SchedulerBusyError when something is running
            result = self.coalescer.run()
            if result.status == "busy":
                raise SchedulerBusyError("A backup or grooming run is already in progress.")
            if result.status == "failed":
                raise RuntimeError(result.error or "config backup failed")
            if result.status in {"noop", "idle"}:
                return self._run_class_locked_or_busy("config", ())
            return result.record
        with self._job(backup_class):
            return self._run_class(backup_class, ())

    def _runner(
        self,
        backup_class: str,
        snapshot: Mapping[str, Any] | None = None,
        *,
        before_publish: Callable[[Path, Path], None],
        count_contents: Callable[[Any], frozenset[str] | None] | None = None,
    ) -> Any:
        status_file = (
            self.paths.full_status_file
            if backup_class == "full" and self.paths.full_status_file is not None
            else self.paths.runner_status_dir / f"archive-{backup_class}-backup.json"
        )
        if self.paths.passphrase_file is None:
            raise ValueError("No backup archive passphrase file is configured.")
        backup_service = self.backup_service
        if isinstance(snapshot, ConfigFileSnapshot):
            backup_service = backup_service.with_captured_config_files(snapshot.files)
        return self._runner_factory(
            backup_service,
            destination_dir=self.paths.local_dir / backup_class,
            status_file=status_file,
            passphrase_file=self.paths.passphrase_file,
            included_groups=self.groups[backup_class],
            retention_count=1,
            app_gid=self.app_gid,
            clock=self._clock,
            apply_retention=False,
            before_publish=before_publish,
            count_contents=count_contents,
            archive_format=self.policy.full.archive_format if backup_class == "full" else "7z",
        )

    def _run_class(
        self, backup_class: str, change_ids: tuple[str, ...],
        snapshot: Mapping[str, Any] | None = None,
    ) -> ArtifactRecord:
        if backup_class == "full":
            self._clean_abandoned_backups()
        started = self._clock()
        artifact_id = new_artifact_id()
        try:
            checked = False

            def count_contents(active_runner: Any) -> frozenset[str] | None:
                nonlocal checked
                checked = True
                return self._without_another_history(
                    active_runner,
                    active_runner.last_contents,
                    getattr(active_runner, "last_history_started_at", None),
                )

            runner = self._runner(
                backup_class,
                snapshot,
                before_publish=lambda temporary, target: self._remember_publication(
                    artifact_id, backup_class, started, change_ids, temporary, target
                ),
                count_contents=count_contents if backup_class == "full" else None,
            )
            status = runner.run_once()
            contents, history_started_at = runner.last_contents, getattr(runner, "last_history_started_at", None)
            if backup_class == "full" and not checked:
                contents = self._without_another_history(runner, contents, history_started_at)
            name = f"{backup_class}/{status['last_artifact_name']}"
            record = ArtifactRecord(
                artifact_id=artifact_id,
                backup_class=backup_class,  # type: ignore[arg-type]
                location=LOCAL_LOCATION,
                name=name,
                created_at=started,
                size=int(status["last_size_bytes"]),
                sha256=str(status["last_sha256"]),
                verified=True,  # the runner preflighted and hashed the published file
                contents=contents,
                change_ids=tuple(change_ids),
            )
            self.catalog.add(record, now=started)
            groups = [group for group in self.groups[backup_class] if group in (record.contents or ())]
            can_replace_history = backup_class == "full" and HISTORY_GROUP in groups
            artifact_meta = _manifest_meta(runner.last_manifest or {}, groups)
            artifact_meta["history_replacement"] = can_replace_history
            if can_replace_history:
                artifact_meta |= {"history_checked": True, "history_started_at": history_started_at}
            with self._state_lock:
                self._save_meta({**self._meta, record.artifact_id: artifact_meta})
            if can_replace_history:
                with self._state_lock:
                    self._status["verified_full"] = {
                        "artifact_id": record.artifact_id,
                        "created_at": _iso(record.created_at),
                        "included_groups": groups,
                    }
        except Exception as exc:
            self._record_class(backup_class, RunRecord(at=_iso(started) or "", ok=False, detail=describe_error(exc)))
            raise
        ship_failures = self._ship(record)
        detail = None if not ship_failures else f"{len(ship_failures)} remote copy failure(s)"
        skipped = tuple(g for g in KEY_LABELS if g in (runner.last_manifest or {}).get("unreadable", []))
        if backup_class == "full":
            self._last_full_ok_at = started
        self._record_class(
            backup_class,
            RunRecord(at=_iso(started) or "", ok=True, detail=detail, artifact_id=record.artifact_id, unreadable=skipped),
        )
        self._clean_up_after_backup(runner, record, can_replace_history)
        if backup_class == "full":
            # Last: a network folder that hangs must not hold up the local backup.
            self._clean_abandoned_copies()
        return record

    # -- a lost History (#2059) ---------------------------------------------------------

    def _fulls_with_history(self, *, checked: bool = False) -> list[tuple[ArtifactRecord, dict[str, Any]]]:
        """FULLs with History, newest first. ``checked`` leaves out what only older details claim."""
        metadata = self._metadata_snapshot()
        found = [(r, metadata.get(r.artifact_id) or {}) for r in reversed(self.catalog.list(backup_class="full"))]
        return [
            (record, meta) for record, meta in found
            if HISTORY_GROUP in (known_contents(record, meta) or ()) and (meta.get("history_checked") is True or not checked)
        ]

    def _without_another_history(
        self, runner: Any | None, contents: frozenset[str] | None, started_at: str | None
    ) -> frozenset[str] | None:
        """Take History out of a FULL's contents if older FULLs hold a different, lost one, or may hold it.

        Without ``runner`` no older archive is opened for this.
        """
        if contents is None or (HISTORY_GROUP in contents and started_at is None):
            return contents
        if runner is not None:
            self._check_claimed_history(runner)
        metadata = self._metadata_snapshot()
        earlier = [
            (r.created_at, metadata.get(r.artifact_id, {}).get("history_started_at"))
            for r in self.catalog.list(backup_class="full") if r.contents is None or HISTORY_GROUP in r.contents
        ]
        return contents - {HISTORY_GROUP} if is_another_history(started_at, earlier) else contents

    def _check_claimed_history(self, runner: Any) -> None:
        """Read older FULLs that claim History, newest first, until one really has it.

        Earlier releases also counted an empty database, which the backup job itself
        had made for an installation that never used History. A copy that cannot be
        read keeps its claim.
        """
        read, failed, seen = 0, 0, set()
        for record, meta in self._fulls_with_history():
            if meta.get("history_checked") is True or read > HISTORY_CHECK_BYTES or failed >= HISTORY_CHECK_FAILURES:
                return
            if (record.name, record.sha256) in seen:
                continue
            read += record.size
            try:
                with self.materialize(record.artifact_id) as (_, handle):
                    found = self._read_older_archive(runner, record, handle)
            except Exception as exc:  # noqa: BLE001 - the next copy may be readable
                failed += 1
                logger.warning("An older FULL could not be checked for History (%s).", type(exc).__name__)
                continue
            seen.add((record.name, record.sha256))
            if HISTORY_GROUP in self._record_older_contents(record, found):
                return

    def _read_older_archive(self, runner: Any, record: ArtifactRecord, handle: BinaryIO) -> dict[str, Any]:
        return self.backup_service.preflight_scheduled_bundle_file(
            Path(f"/proc/self/fd/{handle.fileno()}").resolve(), passphrase=runner._read_passphrase(),
            expected_groups=None, archived_at=record.created_at,
        )

    def _record_older_contents(self, record: ArtifactRecord, found: Mapping[str, Any]) -> frozenset[str]:
        """Record what an older archive turned out to contain, for every copy of it."""
        contents = frozenset(found["contents"])
        if HISTORY_GROUP in contents:
            with self._state_lock:
                staged = self._meta.copy()
                for copy_ in self.catalog.list(backup_class="full"):
                    if (copy_.name, copy_.sha256) == (record.name, record.sha256):
                        staged[copy_.artifact_id] = dict(
                            staged.get(copy_.artifact_id, {}),
                            history_checked=True, history_started_at=found["history_started_at"],
                        )
                self._save_meta(staged)
        contents = self._without_another_history(None, contents, found["history_started_at"]) or frozenset()
        self.catalog.record_contents(record.name, record.sha256, contents)
        return contents

    def _look_into_older_copies(self, runner: Any, backup_class: str) -> None:
        """Record what copies from before contents were recorded hold. Clean-up keeps them until then (#2076).

        Each run reads up to ``HISTORY_CHECK_BYTES``, or one larger archive. The oldest
        local one comes first, and one that failed comes last.
        """
        def save_tries(artifact_id: str, tries: int) -> None:
            with self._state_lock:
                self._save_meta({**self._meta, artifact_id: {**self._meta.get(artifact_id, {}), "contents_tries": tries}})

        meta = self._metadata_snapshot()
        waiting = [
            (meta.get(r.artifact_id, {}).get("contents_tries", 0), r)
            for r in self.catalog.list(backup_class=backup_class) if r.contents is None
        ]
        waiting = [(tries, r) for tries, r in waiting if tries < CONTENTS_TRIES]
        waiting.sort(key=lambda item: (
            item[0], self._not_reached[item[1].artifact_id], item[1].location != LOCAL_LOCATION, item[1].created_at
        ))
        read = 0
        done: set[tuple[str, str]] = set()
        away: set[str] = set()
        for tries, record in waiting:
            if (record.name, record.sha256) in done or record.location in away:
                continue
            if read and read + record.size > HISTORY_CHECK_BYTES:
                return
            # Saved first: a run that is killed while reading must not try the same archive for ever.
            save_tries(record.artifact_id, tries + 1)
            read += record.size  # A damaged copy is read to its end as well.
            opened = False
            try:
                with self.materialize(record.artifact_id) as (_, handle):
                    opened = True
                    found = self._read_older_archive(runner, record, handle)
            except Exception as exc:  # noqa: BLE001 - a copy that can't be read stays
                logger.warning("Older backup %s could not be looked into (%s).", record.name, type(exc).__name__)
                no_space = _out_of_space(exc)
                if no_space or not (opened or isinstance(exc, ArchiveIntegrityError)):
                    save_tries(record.artifact_id, tries)  # This says nothing about the archive.
                    if no_space:
                        return
                    self._not_reached[record.artifact_id] += 1
                    if record.location != LOCAL_LOCATION:
                        away.add(record.location)
                elif opened:  # The same archive in another place is no better.
                    for _, same in waiting:
                        if (same.name, same.sha256) == (record.name, record.sha256):
                            save_tries(same.artifact_id, tries + 1)
            else:
                self._record_older_contents(record, found)
            if opened:
                done.add((record.name, record.sha256))

    def _history_backups(self) -> list[Backup]:
        found = []
        for record, meta in self._fulls_with_history(checked=True):
            # A file that is gone or cut short is never named as the one to restore.
            state = {"ok": GOOD, "missing": GONE}.get(self._artifact_state(record, meta), UNCHECKED)
            if record.location != LOCAL_LOCATION and not self.policy.target(record.location):
                state = UNCHECKED
            found.append(Backup(record.created_at, meta.get("history_started_at"), state=state))
        return found

    def _lost_history(self) -> dict[str, Any] | None:
        """What is left of a History that is gone, until someone decides."""
        store = getattr(self.backup_service, "store", None)
        if store is None:
            return None
        from history_service import restore_marker

        paths = self.paths
        try:
            file_path = getattr(store, "file_path", None)
            folders = (
                (restore_marker.config_folder(), Path(file_path).parent)
                if isinstance(file_path, (str, os.PathLike))
                else (restore_marker.config_folder(),)
            )
            if restore_marker.has_marker(*folders):
                return None
            live = live_history(store)
            if live.kind == "unknown":
                return self._published_loss  # Not being able to look settles nothing.
            return find_loss(store, live, self._history_backups(), lambda before: newest_own_copy(
                paths.history_backup_dir, paths.history_long_term_backup_dir, paths.history_database_stem, before,
            ))
        except Exception as exc:  # noqa: BLE001 - never fail a backup or the list of backups on this
            logger.warning("Could not check whether an earlier History is missing (%s).", type(exc).__name__)
            return self._published_loss

    def _clean_up_after_backup(self, runner: Any, record: ArtifactRecord, can_replace_history: bool) -> None:
        grooming_succeeded = False
        # Local FULL payload reads made by grooming's keeper check in this run
        # (None when the read did not complete). The sidecar credit below
        # reuses them and counts them against its own 14-read allowance.
        local_digests: _LocalReads = {}
        try:
            self._look_into_older_copies(runner, record.backup_class)
            grooming = self._groom_locked(local_digests, retry_fulls=record.backup_class == "full")
            grooming_succeeded = grooming is None or grooming.location_complete(LOCAL_LOCATION)
        except Exception as exc:  # noqa: BLE001 - grooming failure never fails the backup
            logger.warning("Backup grooming failed after %s backup (%s).", record.backup_class, type(exc).__name__)
        if can_replace_history and grooming_succeeded:
            try:
                verified_fulls = self._verify_local_full_candidates(local_digests)
                with self.catalog.unclaimed_verified_fence(verified_fulls) as full_copy_count:
                    sidecar_keep = max(0, HISTORY_REPLACEMENT_COPIES - full_copy_count)
                    removed = self._remove_replaced_history_snapshots(
                        record.created_at,
                        keep_count=sidecar_keep,
                    )
            except Exception as exc:  # noqa: BLE001 - the verified FULL remains valid if cleanup fails
                logger.warning(
                    "Older history sidecar copies could not be removed after the verified FULL (%s).",
                    type(exc).__name__,
                )
            else:
                if removed:
                    logger.info(
                        "Removed %d replaced history sidecar backup %s; "
                        "%d digest-checked local FULL %s.",
                        removed,
                        "copy" if removed == 1 else "copies",
                        full_copy_count,
                        "copy remains" if full_copy_count == 1 else "copies remain",
                    )

    def _history_snapshot_specs(self) -> tuple[tuple[Path, re.Pattern[str]], ...]:
        backup_dir = self.paths.history_backup_dir
        if backup_dir is None:
            return ()
        stem = re.escape(self.paths.history_database_stem)
        specs: list[tuple[Path, re.Pattern[str]]] = [
            (
                backup_dir,
                re.compile(rf"^{stem}-[0-9]{{8}}T[0-9]{{6}}Z\.sqlite3$"),
            )
        ]
        if self.paths.history_long_term_backup_dir is not None:
            long_term = self.paths.history_long_term_backup_dir
            specs.extend(
                (
                    (
                        long_term / "weekly",
                        re.compile(rf"^{stem}-weekly-[0-9]{{4}}-W[0-9]{{2}}\.sqlite3$"),
                    ),
                    (
                        long_term / "monthly",
                        re.compile(rf"^{stem}-monthly-[0-9]{{4}}-[0-9]{{2}}\.sqlite3$"),
                    ),
                )
            )
        return tuple(specs)

    @staticmethod
    def _snapshot_identity(metadata: os.stat_result) -> tuple[int, ...]:
        return (
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_mode,
            metadata.st_nlink,
            metadata.st_uid,
            metadata.st_gid,
            metadata.st_size,
            metadata.st_mtime_ns,
            metadata.st_ctime_ns,
        )

    def _verify_local_full_candidates(self, digests: _LocalReads | None = None) -> list[ArtifactRecord]:
        """Digest-check candidate local FULLs with history outside any catalog write lock (#1188).

        Candidates are checked newest first with a bounded size-and-SHA-256
        read. ``digests`` carries the local FULL reads grooming's keeper check
        already made in this run (``None`` for a read that did not complete).
        Those count against ``HISTORY_REPLACEMENT_COPIES`` first and are
        reused, never repeated, so the keeper check and this check together
        read at most that many local FULLs in one run. Every attempt counts,
        whether or not it earns credit, so corrupt or unreadable copies cannot
        make this read every FULL. A copy that does not match is marked
        unverified and earns no credit. A missing one earns none either, and is
        marked only when another copy matched: an empty folder is no proof that
        a file is gone. A copy that cannot be read earns no credit. After a downgrade the status is published
        again so a ``verified_full`` receipt for that copy is withdrawn.
        """

        metadata = self._metadata_snapshot()
        local = LocalBackupDirectory(self.paths.local_dir)
        prior = dict(digests or {})
        unused = set(prior)
        verified: list[ArtifactRecord] = []
        attempts = len(prior)
        downgraded = False
        missing: list[ArtifactRecord] = []
        for artifact in reversed(self.catalog.list(backup_class="full", location=LOCAL_LOCATION)):
            if len(verified) >= HISTORY_REPLACEMENT_COPIES:
                break
            reused = artifact.artifact_id in prior
            unused.discard(artifact.artifact_id)
            if not reused and attempts >= HISTORY_REPLACEMENT_COPIES:
                if not unused:
                    break
                continue
            if self.catalog.is_deletion_claimed(artifact.artifact_id):
                continue
            meta = metadata.get(artifact.artifact_id) or {}
            if HISTORY_GROUP not in (known_contents(artifact, meta) or ()) or self._artifact_state(artifact, meta) != "ok":
                continue
            if reused:
                observed = prior[artifact.artifact_id]
                if observed is None:
                    continue  # grooming could not read it; already counted
            else:
                attempts += 1
                try:
                    observed = local_payload_digest(artifact, local)
                except FileNotFoundError:
                    missing.append(artifact)
                    continue
                except KeeperCheckUnavailable as exc:
                    logger.warning("A local FULL earned no history sidecar credit (%s).", exc.reason)
                    continue
            if observed != (artifact.size, artifact.sha256):
                try:
                    self.catalog.mark_unverified(artifact.artifact_id, mismatch=True)
                except CatalogError:
                    # A deletion claim or tombstone won the race during readback; earn no credit.
                    continue
                downgraded = True
                continue
            verified.append(artifact)
        if verified:
            for artifact in missing:
                with contextlib.suppress(CatalogError):
                    self.catalog.mark_unverified(artifact.artifact_id)
                    downgraded = True
        if downgraded:
            self._write_status()
        return verified

    def _verified_local_full_count(self, digests: _LocalReads | None = None) -> int:
        """Local FULLs with history whose bytes match and remain unclaimed in the catalog."""

        verified = self._verify_local_full_candidates(digests)
        with self.catalog.unclaimed_verified_fence(verified) as count:
            return count

    @staticmethod
    def _open_snapshot_directory(root: Path) -> int | None:
        flags = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        try:
            return os.open(root, flags)
        except OSError as exc:
            if exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
                return None
            raise

    def _remove_replaced_history_snapshots(
        self,
        replacement_at: datetime,
        *,
        keep_count: int,
    ) -> int:
        """Remove only excess sidecar snapshots older than a verified FULL.

        Scheduler FULLs and retained sidecars jointly maintain the 14-copy
        replacement floor. The caller runs this after archive grooming, so only
        local FULLs that still exist and remain catalog-verified count toward
        that floor. Same-age/newer files, unrelated names, symlinks, and
        hard-linked files are left alone.
        """

        replacement_ns = int(replacement_at.astimezone(timezone.utc).timestamp() * 1_000_000_000)
        specs = self._history_snapshot_specs()
        candidates: list[tuple[int, int, str, tuple[int, ...]]] = []
        for spec_index, (root, name_pattern) in enumerate(specs):
            descriptor = self._open_snapshot_directory(root)
            if descriptor is None:
                continue
            try:
                with os.scandir(descriptor) as entries:
                    for entry in entries:
                        if name_pattern.fullmatch(entry.name) is None:
                            continue
                        try:
                            metadata = os.stat(
                                entry.name,
                                dir_fd=descriptor,
                                follow_symlinks=False,
                            )
                        except FileNotFoundError:
                            continue
                        if (
                            not stat.S_ISREG(metadata.st_mode)
                            or metadata.st_nlink != 1
                            or metadata.st_mtime_ns >= replacement_ns
                        ):
                            continue
                        candidates.append(
                            (
                                metadata.st_mtime_ns,
                                spec_index,
                                entry.name,
                                self._snapshot_identity(metadata),
                            )
                        )
            finally:
                os.close(descriptor)

        remove_count = max(0, len(candidates) - max(0, keep_count))
        removed = 0
        for _, spec_index, name, initial_identity in sorted(candidates)[:remove_count]:
            root, name_pattern = specs[spec_index]
            if name_pattern.fullmatch(name) is None:
                continue
            descriptor = self._open_snapshot_directory(root)
            if descriptor is None:
                continue
            try:
                try:
                    current = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if (
                    self._snapshot_identity(current) != initial_identity
                    or not stat.S_ISREG(current.st_mode)
                    or current.st_nlink != 1
                    or current.st_mtime_ns >= replacement_ns
                ):
                    continue
                os.unlink(name, dir_fd=descriptor)
                os.fsync(descriptor)
                removed += 1
            finally:
                os.close(descriptor)
        return removed

    # -- shipping ----------------------------------------------------------------------

    def _target_disks(self) -> TargetDisks:
        return TargetDisks(self.paths.state_dir)

    @contextlib.contextmanager
    def _open_configured_target(self, target: ArchiveTarget) -> Iterator[Any]:
        # Recheck immediately before every operation. This catches a symlink or
        # bind-visible alias introduced after startup, before copy or retention
        # receives a second catalog identity for local bytes.
        if target.duplicate_of:
            raise ConnectionError(f"Choose a different folder from {target.duplicate_of}.")
        peers = (target,)
        if target.settings.provider == "filesystem":
            validate_filesystem_target_roots((target,), self.paths.local_dir)
            peers = (
                target,
                *(peer for peer in self.policy.enabled_targets() if peer.target_id != target.target_id),
            )
            validate_filesystem_target_roots(peers, self.paths.local_dir, allow_unavailable=True)
        opened = (
            self._open_target(
                target.settings,
                local_archive_root=self.paths.local_dir,
                sftp_pin_file=self.paths.state_dir / SFTP_PIN_FILE_NAME,
            )
            if self._open_target_is_default
            else self._open_target(target.settings)
        )
        with opened as remote:
            if target.settings.provider == "filesystem" and isinstance(remote, LocalDirectoryTarget):
                def validate_target() -> None:
                    validate_filesystem_target_roots((target,), self.paths.local_dir)
                    validate_filesystem_target_roots(peers, self.paths.local_dir, allow_unavailable=True)

                remote.before_mutation = validate_target
            yield remote

    def _remote_record(
        self,
        source: ArtifactRecord,
        target: ArchiveTarget,
        stored: StoredObject,
        *,
        preserved: bool = False,
    ) -> ArtifactRecord:
        return ArtifactRecord(
            artifact_id=new_artifact_id(),
            backup_class=source.backup_class,
            location=target.target_id,
            name=source.name,
            created_at=source.created_at,
            size=stored.size,
            sha256=stored.sha256,
            verified=bool(stored.verified),
            change_ids=source.change_ids,
            contents=source.contents,
            preserved=preserved,
            preserve_reason=(
                "Remote publication has uncertain directory durability; verify before releasing preservation."
                if preserved
                else ""
            ),
            preserved_by=APP_KEEP_ACTOR if preserved else "",
        )

    def _catalog_remote(
        self,
        source: ArtifactRecord,
        remote_record: ArtifactRecord,
        *,
        upload_check: str = "readback",
        upload_provider: str | None = None,
    ) -> None:
        self.catalog.add(remote_record)
        with self._state_lock:
            # Copy only what describes the archive itself. Verify results and
            # publication intents belong to the source copy: a Verify of the local
            # file must never make this remote copy look read back (#1202).
            source_meta = self._metadata_snapshot(source.artifact_id)
            meta = {key: source_meta[key] for key in _ARCHIVE_DESCRIPTION_KEYS if key in source_meta}
            # #722: remember how the upload was checked, so the detail view can
            # say "size only" until an explicit verify re-reads and hashes it.
            meta["upload_check"] = upload_check
            # #1288: and which provider took the upload, so the check is read
            # from this copy's record and never from the target's current settings.
            if upload_provider is not None:
                meta["upload_provider"] = upload_provider
            self._save_meta({**self._meta, remote_record.artifact_id: meta})

    def _ship(self, record: ArtifactRecord) -> list[str]:
        failures: list[str] = []
        local_path = self._local_path(record)
        for target in self.policy.enabled_targets():
            at = _iso(self._clock()) or ""
            try:
                self._target_disks().require(target)
                with self._open_configured_target(target) as remote:
                    stored = remote.put(local_path, record.name)
                    if not stored.verified:
                        try:
                            remote.delete(record.name)
                        except Exception:  # noqa: BLE001 - cleanup must not mask the verify failure
                            logger.warning("Unverified remote backup copy on %s could not be removed.", target.target_id)
                        raise RuntimeError("remote copy could not be verified")
                if stored.size != record.size or stored.sha256 != record.sha256:
                    raise RuntimeError("remote copy does not match the local archive")
                remote_record = self._remote_record(record, target, stored)
                self._catalog_remote(
                    record, remote_record, upload_check=stored.upload_check, upload_provider=target.settings.provider
                )
                self._record_target(target.target_id, record.backup_class, RunRecord(at=at, ok=True, artifact_id=remote_record.artifact_id))
            except ArchivePublicationUncertainError as exc:
                remote_record = self._remote_record(record, target, exc.stored, preserved=True)
                try:
                    if remote_record.size != record.size or remote_record.sha256 != record.sha256:
                        raise RuntimeError("uncertain remote copy does not match the local archive")
                    self._catalog_remote(
                        record,
                        remote_record,
                        upload_check=exc.stored.upload_check,
                        upload_provider=target.settings.provider,
                    )
                except Exception as catalog_exc:  # noqa: BLE001 - keep target failure isolated
                    logger.warning(
                        "Uncertain remote backup copy to %s could not be catalogued (%s).",
                        target.target_id,
                        type(catalog_exc).__name__,
                    )
                logger.warning(
                    "Remote backup copy to %s has uncertain directory durability.",
                    target.target_id,
                )
                self._record_target(
                    target.target_id,
                    record.backup_class,
                    RunRecord(
                        at=at,
                        ok=False,
                        detail=describe_error(exc),
                        artifact_id=remote_record.artifact_id,
                    ),
                )
                failures.append(target.target_id)
            except Exception as exc:  # noqa: BLE001 - one target failing must not stop the others
                logger.warning("Remote backup copy to %s failed (%s).", target.target_id, type(exc).__name__)
                self._record_target(target.target_id, record.backup_class, RunRecord(at=at, ok=False, detail=describe_error(exc)))
                failures.append(target.target_id)
        self._write_status()
        return failures

    # -- grooming ----------------------------------------------------------------------

    def retention_rules(self) -> list[RetentionRule]:
        rules: list[RetentionRule] = []
        shared = {t.duplicate_of for t in self.policy.targets if t.duplicate_of and t.target_id in self.catalog.locations()}
        for backup_class in BACKUP_CLASSES:
            class_policy = self.policy.class_policy(backup_class)
            rules.append(RetentionRule(backup_class, LOCAL_LOCATION, keep_count=class_policy.local_keep))
            if class_policy.remote_keep is None and class_policy.remote_max_age_days is None:
                continue
            for target in self.policy.enabled_targets():
                if target.target_id in shared:  # The other catalogue may still protect these same files.
                    continue
                rules.append(
                    RetentionRule(
                        backup_class,
                        target.target_id,
                        keep_count=class_policy.remote_keep,
                        max_age=self.policy.max_age(backup_class),
                    )
                )
        return rules

    def _notices(self, history_lost: bool = False) -> list[str]:
        """Why older copies stay: for the Backups page only, never a health problem (#1965)."""
        labels = {LOCAL_LOCATION: "Local", **{t.target_id: t.label for t in self.policy.enabled_targets()}}
        notices: list[str] = []
        with self._state_lock:
            plan = self._manager().plan(self._clock())
            irreplaceable = {item.record.artifact_id for item in (*plan.items, *plan.guarded) if item.irreplaceable}
            claimed = {record.artifact_id for record, _, _ in self.catalog.claimed_deletions()}
            for location, label in labels.items():
                for backup_class, name in (("full", "full backup"), ("config", "settings backup")):
                    records = [
                        record
                        for record in self.catalog.list(backup_class=backup_class, location=location)
                        if record.artifact_id not in claimed
                    ]
                    contents = [r.contents for r in records]
                    unread = [
                        r.name.rsplit("/", 1)[-1] for r in records if r.contents is None
                        and self._meta.get(r.artifact_id, {}).get("contents_tries", 0) >= CONTENTS_TRIES
                    ]
                    if unread:
                        notices.append(
                            f"{label}: clean-up keeps {', '.join(unread)}. What is inside is unknown, because opening it "
                            "failed. It may be damaged or need another passphrase. Run Verify on it to have the next backup try again."
                        )
                    if not records or contents[-1] is None:
                        continue
                    missing = frozenset().union(*(groups for groups in contents if groups)) - contents[-1]
                    # The page already says that History is gone, and what to do.
                    missing -= {HISTORY_GROUP} if history_lost else set()
                    if missing:
                        names = ", ".join(GROUP_LABELS.get(group, group) for group in sorted(missing))
                        notice = f"{label}: the newest {name} does not contain {names}."
                        good = [(r, groups) for r, groups in zip(records, contents) if groups and r.verified]
                        unsure = missing - frozenset().union(*(groups for _, groups in good))
                        kept_for = (groups for r, groups in good if r.artifact_id in irreplaceable)
                        # A pinned or unverified newest copy replaces nothing, whatever it contains.
                        counts = records[-1].verified and not records[-1].preserved
                        if unsure:
                            # Damaged, missing, unreadable or not checked yet: the catalogue does not say which (#2075).
                            names = ", ".join(GROUP_LABELS.get(group, group) for group in sorted(unsure))
                            notice += (
                                f" No older copy known to contain {names} passed its last check. "
                                "If one is still there, run Verify on it."
                            )
                        elif counts and missing <= frozenset().union(*kept_for):
                            notice += " Older copies that do are kept for that reason."
                        notices.append(notice)
            stay = plan.irreplaceable
        if stay:
            notices.append(
                f"{stay} older {'copy stays' if stay == 1 else 'copies stay'} listed because newer ones "
                f"are not known to contain everything {'it' if stay == 1 else 'they'} had."
            )
        return notices

    def _manager(self, local_digests: _LocalReads | None = None, *, retry_fulls: bool = True) -> LifecycleManager:
        return LifecycleManager(
            self.catalog, self.retention_rules(), payload_digest=self._keeper_digest(local_digests),
            retry_fulls=retry_fulls,
        )

    def _keeper_digest(self, local_digests: _LocalReads | None = None) -> PayloadDigest:
        """How grooming re-reads a kept copy before it deletes anything (#1188).

        Local copies are hashed in place. A remote copy is read back through
        the target's streaming ``get`` into a private scratch file under the
        state directory with a hard limit of the recorded size, the same
        bounded readback an explicit verify uses. Only FTP checks a parent
        listing after a missing-file reply. Nothing is buffered in
        memory and the scratch file is removed at once. The transports have no
        digest-only read, so the scratch file stays: leftover ``keeper-check-*``
        directories from an interrupted run are removed first, and the check
        is refused with ``keeper-scratch-capacity`` unless the state
        filesystem has room for the copy plus ``KEEPER_SCRATCH_HEADROOM_BYTES``.
        A readback that reports the object as absent (ENOENT, directly or as
        the cause) fails the keeper; a target without ``get`` or any other
        readback failure refuses the deletion with a named reason and leaves
        the keeper's flag alone.
        """

        def digest(record: ArtifactRecord, target: GroomableTarget) -> tuple[int, str]:
            if record.location == LOCAL_LOCATION:
                # Record local FULL attempts before reading, so a failed read
                # still counts against the run's sidecar-credit allowance.
                reads = local_digests if record.backup_class == "full" else None
                if reads is not None:
                    reads[record.artifact_id] = None
                observed = local_payload_digest(record, target)
                if reads is not None:
                    reads[record.artifact_id] = observed
                return observed
            get: Any = getattr(target, "get", None)
            if not callable(get):
                raise KeeperCheckUnavailable("keeper-unverifiable")
            try:
                _remove_stale_keeper_scratch(self.paths.state_dir)
                free = _scratch_free_bytes(self.paths.state_dir)
            except OSError as exc:
                raise KeeperCheckUnavailable("keeper-readback-failed") from exc
            if free < record.size + KEEPER_SCRATCH_HEADROOM_BYTES:
                raise KeeperCheckUnavailable("keeper-scratch-capacity")
            try:
                workspace = Path(tempfile.mkdtemp(prefix=KEEPER_SCRATCH_PREFIX, dir=self.paths.state_dir))
            except OSError as exc:
                # Never read as "keeper missing": that would downgrade a good copy.
                raise KeeperCheckUnavailable("keeper-readback-failed") from exc
            try:
                size, sha256 = get(record.name, workspace / "archive", limit=record.size)
                return int(size), str(sha256)
            except ArchiveDownloadTooLargeError:
                return record.size + 1, ""
            except (ConnectionError, TimeoutError):
                raise
            except Exception as exc:  # noqa: BLE001 - refuse, never delete on an unchecked keeper
                if _reports_absent(exc):
                    raise FileNotFoundError(record.name) from exc
                raise KeeperCheckUnavailable("keeper-readback-failed") from exc
            finally:
                for child in workspace.iterdir():
                    child.unlink(missing_ok=True)
                workspace.rmdir()

        return digest

    @contextlib.contextmanager
    def _resolver(self) -> Iterator[Callable[[str], Any]]:
        with contextlib.ExitStack() as stack:
            opened: dict[str, Any] = {}

            def remote(location: str) -> Any:
                if location not in opened:
                    target = self.policy.target(location)
                    if target is None:
                        raise LookupError(f"No archive target is configured for location {location!r}.")
                    self._target_disks().require(target)
                    opened[location] = stack.enter_context(self._open_configured_target(target))
                return opened[location]

            yield local_target_resolver(self.paths.local_dir, remote)

    def _groom_locked(self, local_digests: _LocalReads | None = None, *, retry_fulls: bool = True) -> Any:
        manager = self._manager(local_digests, retry_fulls=retry_fulls)
        plan = manager.plan(self._clock())
        if not plan.items:
            self._record_grooming_result(ApplyResult((), ()), retry_fulls=retry_fulls)
            return None
        with self._resolver() as resolver:
            result = manager.apply(plan, resolver, actor="scheduler", now=self._clock)
        if result.error:
            logger.warning("Backup grooming stopped early (%s).", result.error.split(":", 1)[0])
        self._record_grooming_result(result, retry_fulls=retry_fulls)
        return result

    def _damaged_full_dates(self) -> list[str]:
        return self.catalog.damaged_full_dates([LOCAL_LOCATION, *(t.target_id for t in self.policy.enabled_targets())])

    def _recent_failed_fulls(self) -> set[str]:
        """FULLs found damaged or missing that are still too new for clean-up to try again."""
        failed, now = self.catalog.failed_checks(), self._clock()
        if not failed:
            return set()
        return {
            record.artifact_id
            for record in self.catalog.list(backup_class="full")
            if record.artifact_id in failed
            and not record.preserved
            and now - record.created_at <= DEFAULT_UNVERIFIED_GRACE
        }

    def _record_grooming_result(self, result: Any, *, retry_fulls: bool = True) -> None:
        with self._state_lock:
            gone = {item.record.artifact_id for item in (*result.deleted, *result.already_missing)}
            kept = {key: meta for key, meta in self._current_meta().items() if key not in gone}
            if len(kept) != len(self._meta):
                self._save_meta(kept)
        failed_locations = dict(result.failed_locations)
        if result.failed is not None and result.error and result.failed.record.location not in failed_locations:
            # A location that opened but then failed a deletion or claim stopped the run.
            failed_locations[result.failed.record.location] = result.error
        detail = result.error
        downgraded = getattr(result, "downgraded", ())
        count = len(downgraded)
        if not retry_fulls:
            # A settings backup does not read these again, so it must not clear the finding either.
            count += len(self._recent_failed_fulls() - {record.artifact_id for record in downgraded})
        if count:
            # #1188: a kept copy failed its payload check; say so even when the
            # replanned run otherwise completed.
            # "N of the copies it kept", so the count cannot read as a tally of kept copies.
            note = (
                f"{count} of the copies it kept failed the size and SHA-256 "
                f"check and {'was' if count == 1 else 'were'} marked unverified."
            )
            detail = note if detail is None else f"{detail} {note}"
        if downgraded:
            count = len(downgraded)
            logger.warning(
                "Backup grooming marked %d kept %s unverified.", count, "copy" if count == 1 else "copies"
            )
        self._record_grooming(
            ok=not result.error,
            deleted=len(result.deleted) + len(result.already_missing),
            detail=detail,
            failed_locations=failed_locations,
        )

    def _record_grooming(
        self, *, ok: bool, deleted: int, detail: str | None, failed_locations: Mapping[str, str]
    ) -> None:
        def short(text: str | None) -> str | None:
            return None if text is None else " ".join(text.split())[:MAX_DETAIL_CHARS]

        with self._state_lock:
            self._status["grooming"] = {
                "at": _iso(self._clock()),
                "ok": ok,
                "deleted": deleted,
                "detail": short(detail),
                "failed_locations": {location: short(text) for location, text in failed_locations.items()},
            }
        self._write_status()

    def plan(self) -> tuple[str, datetime, GroomingPlan]:
        plan = self._manager().plan(self._clock())
        now = self._monotonic()
        with self._state_lock:
            for token, entry in list(self._plans.items()):
                if entry.expires_at < now:
                    del self._plans[token]
            while len(self._plans) >= MAX_PLANS:
                del self._plans[next(iter(self._plans))]
            token = secrets.token_urlsafe(24)
            self._plans[token] = _PlanEntry(expires_at=now + PLAN_TTL_SECONDS, plan=plan)
        return token, self._clock() + timedelta(seconds=PLAN_TTL_SECONDS), plan

    def apply(self, plan_token: Any) -> Any:
        with self._state_lock:
            entry = self._plans.pop(plan_token, None) if isinstance(plan_token, str) else None
        if entry is None or entry.expires_at < self._monotonic():
            raise LookupError("The grooming plan expired or was already used; preview it again.")
        with self._job("lifecycle"), self._resolver() as resolver:
            result = self._manager().apply(entry.plan, resolver, actor="admin", now=self._clock)
            self._record_grooming_result(result)
        return result

    # -- library queries ---------------------------------------------------------------

    def _local_path(self, record: ArtifactRecord) -> Path:
        path = self.paths.local_dir.joinpath(*record.name.split("/"))
        parent = path.parent.resolve()
        root = self.paths.local_dir.resolve()
        if parent != root and root not in parent.parents:
            raise ValueError("Artifact path escapes the backup directory.")
        return path

    def get(self, artifact_id: str) -> ArtifactRecord:
        record = self.catalog.get(artifact_id) if isinstance(artifact_id, str) else None
        if record is None:
            raise ArtifactNotFoundError("Backup not found.")
        return record

    def artifact_state(self, record: ArtifactRecord) -> str:
        return self._artifact_state(record, self._metadata_snapshot(record.artifact_id))

    def _artifact_state(self, record: ArtifactRecord, meta: Mapping[str, Any]) -> str:
        schema = meta.get("schema_version")
        if schema is not None and schema not in (1, 2):
            return "unsupported"
        if record.location == LOCAL_LOCATION:
            try:
                metadata = os.lstat(self._local_path(record))
            except (OSError, ValueError):
                return "missing"
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != record.size:
                return "incomplete"
        if not record.verified:
            return "incomplete"
        return "ok"

    def serialize(self, record: ArtifactRecord) -> dict[str, Any]:
        return self._serialize(record, self._metadata_snapshot(record.artifact_id))

    def _serialize(self, record: ArtifactRecord, meta: Mapping[str, Any]) -> dict[str, Any]:
        state = self._artifact_state(record, meta)
        return {
            "id": record.artifact_id,
            "backup_class": record.backup_class,
            "location": record.location,
            "created_at": _iso(record.created_at),
            "size": record.size,
            "sha256": record.sha256,
            "verified": record.verified,
            "restorable": state == "ok",
            "key_groups": None if record.contents is None else sorted(record.contents & KEY_LABELS.keys()),
            "state": state,
            "preserved": record.preserved,
            "preserve_reason": record.preserve_reason or None,
            "preserved_by": record.preserved_by or None,
            "change_count": len(record.change_ids),
            "app_version": meta.get("app_version"),
            # #1202: the list says what the details say. None for local copies
            # and copies catalogued before #722.
            "upload_check": self._presented_upload_check(record, meta),
            "last_verify": _list_last_verify(record, meta),
        }

    def _presented_upload_check(self, record: ArtifactRecord, meta: Mapping[str, Any]) -> str | None:
        """How this copy was checked at upload, claiming no more than the record shows.

        Earlier releases stored "readback" for an S3 upload whose ETag matched,
        which read nothing back, and the stored record cannot tell that apart
        from a real readback (#1202). Such a record is presented as either until
        its own Verify passes. The provider is the one this copy recorded at
        upload, never the target's current one: a target's provider can change
        after the copy was made, so a record that names no known provider is
        presented as either too (#1288).
        """

        value = _upload_check(meta)
        if value == "readback" and record.location != LOCAL_LOCATION:
            provider = meta.get("upload_provider")
            if not (isinstance(provider, str) and provider in PROVIDERS) or provider == "s3":
                return "provider_checksum_or_readback"
        return value

    def detail(self, artifact_id: str) -> dict[str, Any]:
        record = self.get(artifact_id)
        meta = self._metadata_snapshot(record.artifact_id)
        payload = self._serialize(record, meta)
        entries: dict[str, Any] = {}
        if record.change_ids and self.paths.journal_path.exists():
            try:
                journal = self.journal or ChangeJournal(self.paths.journal_path, file_mode=0o660)
                entries = {entry.change_id: entry for entry in journal.entries()}
            except Exception as exc:  # noqa: BLE001 - detail stays useful without the journal
                logger.warning("Change journal could not be read (%s).", type(exc).__name__)
        payload["changes"] = [
            {
                "change_id": change_id,
                "at": _iso(entries[change_id].at) if change_id in entries else None,
                "action": entries[change_id].action if change_id in entries else None,
                "subject": entries[change_id].subject if change_id in entries else None,
            }
            for change_id in record.change_ids
        ]
        payload["inspect"] = (
            {
                "groups": meta.get("groups") or sorted(record.contents or ()),
                "encrypted": True,
                "schema_version": meta.get("schema_version"),
                "app_version": meta.get("app_version"),
                "packaging": meta.get("packaging"),
            }
            if meta
            else None
        )
        payload["last_verify"] = _detail_last_verify(record, meta)
        return payload

    def library(self) -> dict[str, Any]:
        # Prevent intent clearing between the catalog read and metadata copy.
        # Lock order is state -> catalog; catalog methods never acquire state.
        # Validation and filesystem inspection below use only the detached copy.
        with self._state_lock:
            records = self.catalog.list()
            metadata = self._metadata_snapshot()
            deleted = (
                {item.record.artifact_id for item in self.catalog.tombstones(location=LOCAL_LOCATION)}
                if any(meta.get("publication") is not None for meta in metadata.values()) else set()
            )
            kept = self.catalog.kept_elsewhere()
        known = {record.artifact_id for record in records}
        pending_publications = self._pending_publications(metadata)
        if pending_publications:
            known.update(deleted)
            pending_publications = [record for record in pending_publications if record.artifact_id not in known]
        records.extend(pending_publications)
        storage: dict[str, dict[str, int]] = {}
        for record in records:
            bucket = storage.setdefault(record.location, {"config_bytes": 0, "full_bytes": 0, "count": 0})
            bucket[f"{record.backup_class}_bytes"] += record.size
            bucket["count"] += 1
        with self._state_lock:
            class_runs = dict(self._status["classes"])
            target_runs = dict(self._status["targets"])
            grooming = self._status.get("grooming")
            # #1188: read the job reservation with the stored clean-up result,
            # so one answer never pairs an earlier result with a later idle state.
            running = self.running
        pending = 0
        if self.coalescer is not None:
            try:
                pending = self.coalescer.poll()
            except Exception:  # noqa: BLE001 - informational
                pending = 0
        config = self.policy.config
        full = self.policy.full
        lost = self._lost_history()
        findings = self.health_findings()
        warnings = [f.message for f in findings if f.code in {"class_late", "keys_unreadable", "damaged_recent_full"}]
        problems = [f.message for f in findings if f.code == "no_usable_history"]
        return {
            "available": True,
            "detail": (
                "Interrupted backup publications require recovery; pending sizes are recorded intent sizes."
                if pending_publications else None
            ),
            "running": running,
            "passphrase_configured": self.paths.passphrase_file is not None,
            "classes": {
                "config": {
                    "enabled": config.enabled,
                    "debounce_seconds": config.debounce_seconds,
                    "max_delay_seconds": config.max_delay_seconds,
                    "local_keep": config.local_keep,
                    "remote_keep": config.remote_keep,
                    "remote_max_age_days": config.remote_max_age_days,
                    "pending_changes": pending,
                    "last_run": class_runs.get("config"),
                },
                "full": {
                    "enabled": full.enabled,
                    "include_keys": full.include_keys,
                    "schedule": full.schedule,
                    "tz": getattr(self._local_tz, "key", None) or self._clock().astimezone().tzname(),
                    "next_run_at": _iso(self.next_full_at),
                    "local_keep": full.local_keep,
                    "remote_keep": full.remote_keep,
                    "remote_max_age_days": full.remote_max_age_days,
                    "last_run": class_runs.get("full"),
                },
            },
            "targets": [
                {
                    "id": target.target_id,
                    "label": target.label,
                    "provider": target.settings.provider,
                    "transport_encrypted": transport_encrypted(target.settings),
                    "enabled": target.enabled,
                    "last_run": _target_run(target_runs.get(target.target_id)),
                }
                for target in self.policy.targets
            ],
            "artifacts": [
                {"kept_elsewhere": record.artifact_id in kept, **self._serialize(record, metadata.get(record.artifact_id) or {})}
                for record in reversed(records)
            ],
            "storage": storage,
            "warnings": warnings,
            "problems": problems,
            "notices": self._notices(lost is not None),
            "lost_history": lost,
            "grooming": grooming,
        }

    # -- per-artifact actions ----------------------------------------------------------

    def preserve(self, artifact_id: str, *, reason: str, actor: str) -> dict[str, Any]:
        self.get(artifact_id)
        record = self.catalog.set_preserve(artifact_id, reason=reason, actor=actor, now=self._clock())
        return self.serialize(record)

    def unpreserve(self, artifact_id: str, *, actor: str) -> dict[str, Any]:
        self.get(artifact_id)
        record = self.catalog.clear_preserve(artifact_id, actor=actor, now=self._clock())
        return self.serialize(record)

    @contextlib.contextmanager
    def materialize(self, artifact_id: str) -> Iterator[tuple[ArtifactRecord, BinaryIO]]:
        """Yield the artifact through the same descriptor that passed verification."""

        record = self.get(artifact_id)
        if record.location == LOCAL_LOCATION:
            path = self._local_path(record)
            if not path.is_file() or path.is_symlink():
                raise ArtifactNotFoundError("The local copy is missing.")
            with _verified_file(record, path) as handle:
                yield record, handle
            return
        target = self.policy.target(record.location)
        if target is None:
            raise ArtifactNotFoundError("The target holding this copy is no longer configured.")
        workspace = self._new_fetch_workspace(required_bytes=record.size)
        try:
            destination = DescriptorDownloadDestination(
                workspace.descriptor,
                _FETCH_WORKSPACE_FILE,
            )
            with self._open_configured_target(target) as remote:
                size, digest = remote.get(record.name, destination, limit=record.size + 1)
            # Never hand out bytes the catalogue did not record: a target (or an
            # on-path attacker for plain FTP/NFS) could substitute another backup.
            _require_match(record, size, digest)
            with _verified_file(
                record,
                _FETCH_WORKSPACE_FILE,
                directory=workspace.descriptor,
            ) as handle:
                yield record, handle
        finally:
            try:
                with _state_folder_lock(workspace.root):
                    _remove_fetch_workspace(workspace.root, workspace.name, workspace.descriptor)
            except (OSError, FetchWorkspaceError) as exc:
                # Never let clean-up replace the result of the read and comparison (#1202).
                # A later fetch reclaims the directory once this lock is gone (#1290).
                logger.error("Backup fetch workspace could not be removed (%s).", type(exc).__name__)
            finally:
                reservations = getattr(self, "_active_fetch_reservations", None)
                if reservations is not None:
                    lock = getattr(self, "_state_lock", None)
                    with lock if lock is not None else contextlib.nullcontext():
                        reservations.pop(workspace.name, None)
                os.close(workspace.descriptor)
                os.close(workspace.root)

    def _pending_fetch_bytes(self, root: int) -> int:
        """Unwritten bytes still expected by concurrent remote fetches in ``root``."""

        reservations = getattr(self, "_active_fetch_reservations", None)
        if not reservations:
            return 0
        lock = getattr(self, "_state_lock", None)
        with lock if lock is not None else contextlib.nullcontext():
            active = list(reservations.items())
        reserved = 0
        for name, expected_size in active:
            try:
                written = os.stat(f"{name}/{_FETCH_WORKSPACE_FILE}", dir_fd=root, follow_symlinks=False).st_size
            except OSError:
                written = 0
            reserved += max(0, expected_size - written)
        return reserved

    def _new_fetch_workspace(self, *, required_bytes: int = 0) -> _FetchWorkspace:
        """Reclaim abandoned fetch workspaces, check free space, then make and lock a new one (#1290).

        The state folder is opened once and everything below happens relative
        to that descriptor, under the state-folder file lock. The returned
        workspace descriptor holds an exclusive ``flock`` on the new directory
        for as long as the fetch uses it; the lock ends with the descriptor or
        the process, which is how a later scan tells a live fetch from
        abandoned work. Refuses with ``FetchWorkspaceLimitError``, before any
        copy is made, while ``MAX_ABANDONED_FETCH_WORKSPACES`` or more
        abandoned directories could not be reclaimed, and with
        ``FetchWorkspaceError`` when the state filesystem lacks room for the
        copy plus ``KEEPER_SCRATCH_HEADROOM_BYTES`` after accounting for active
        fetches.
        """

        root = _open_state_folder(self.paths.state_dir)
        try:
            with _state_folder_lock(root):
                found = _reclaim_fetch_workspaces_in(root, owner=os.geteuid())
                left = sum(found.left.values())
                if found.reclaimed or left:
                    reasons = ", ".join(f"{reason}={count}" for reason, count in sorted(found.left.items())) or "none"
                    logger.warning(
                        "Backup fetch workspaces: reclaimed %d, left %d in place (%s), %d in use.",
                        found.reclaimed, left, reasons, found.in_use,
                    )
                left -= found.left.get(_EMPTY_WORKSPACE, 0)
                if left >= MAX_ABANDONED_FETCH_WORKSPACES:
                    raise FetchWorkspaceLimitError(
                        f"Backup fetch refused: {left} abandoned fetch workspaces could not be reclaimed "
                        f"(limit {MAX_ABANDONED_FETCH_WORKSPACES}). The scheduler log names the reasons; "
                        "remove them from the scheduler state folder."
                    )
                pending = self._pending_fetch_bytes(root)
                try:
                    free = _scratch_free_bytes(self.paths.state_dir, dir_fd=root)
                except OSError as exc:
                    raise FetchWorkspaceError(
                        "Backup fetch refused: could not check free disk space in scheduler state."
                    ) from exc
                available = max(0, free - pending)
                needed = required_bytes + KEEPER_SCRATCH_HEADROOM_BYTES
                if available < needed:
                    raise FetchWorkspaceError(
                        f"Backup fetch refused: scheduler state needs {needed} bytes free "
                        f"({required_bytes} bytes plus scratch headroom); {available} bytes is available."
                    )
                name, held = _make_fetch_workspace(root)
                reservations = getattr(self, "_active_fetch_reservations", None)
                if reservations is not None:
                    lock = getattr(self, "_state_lock", None)
                    with lock if lock is not None else contextlib.nullcontext():
                        reservations[name] = required_bytes
        except BaseException:
            os.close(root)
            raise
        return _FetchWorkspace(
            root=root,
            name=name,
            descriptor=held,
        )

    def verify(self, artifact_id: str) -> dict[str, Any]:
        at = _iso(self._clock())
        ok = False
        # Which of three things happened (#1202), decided by where the attempt
        # stopped and never by an error's text: "matched", "mismatch" (the
        # comparison ran and failed, or the local copy is gone), or "not_read"
        # (opening or reading the copy failed, so nothing was checked).
        outcome: str | None = "not_read"
        record = self.get(artifact_id)
        updated: ArtifactRecord | None = None
        ambient = sys.exc_info()[1]  # what the caller is already handling is not about this copy
        try:
            with self.materialize(artifact_id):
                outcome = None  # read and matched; a later failure claims no outcome
            updated = self.catalog.mark_verified(artifact_id, sha256=record.sha256, size=record.size, now=self._clock())
            ok = True
            outcome = "matched"
            detail = "Readback matched the catalogued size and SHA-256."
        except CatalogError:
            raise
        except (ArchiveIntegrityError, ArchiveDownloadTooLargeError) as exc:
            # A copy that no longer matches must lose its verified flag, so it is
            # neither offered for restore nor protected as the newest copy that
            # passed its last completed check.
            updated = self.catalog.mark_unverified(artifact_id, mismatch=True)
            outcome = "mismatch"
            detail = str(exc)
        except ArtifactNotFoundError as exc:
            if record.location != LOCAL_LOCATION:
                raise
            updated = self.catalog.mark_unverified(artifact_id)
            outcome = "mismatch"
            detail = str(exc)
        except Exception as exc:  # noqa: BLE001 - e.g. target unreachable; state unknown, keep flag
            detail = describe_error(exc)
            rejection = rejected_copy_error(exc, ambient)
            if rejection is not None:  # a later failure (e.g. clean-up) must not hide the rejection
                updated = self.catalog.mark_unverified(artifact_id, mismatch=True)
                outcome, detail = "mismatch", str(rejection)
        with self._state_lock:
            meta = self._meta.get(artifact_id, {}).copy()
            # The result names the copy it read, so it never counts for another (#1202).
            meta["last_verify"] = {"at": at, "ok": ok, "detail": detail, "artifact_id": artifact_id}
            if ok:
                meta.pop("contents_tries", None)
            if outcome is not None:
                meta["last_verify"]["outcome"] = outcome
            self._save_meta({**self._meta, artifact_id: meta})
        # Re-publish (or clear) verified_full from the catalog's current flag so
        # the history sidecar never suppresses its own copy after a failed
        # readback of the replacement artifact.
        self._write_status()
        return {
            "ok": ok,
            "outcome": outcome,
            "artifact": self.serialize(updated if updated is not None else self.get(artifact_id)),
            "detail": detail,
        }

    def test_target(self, target_id: str) -> dict[str, Any]:
        target = self.policy.target(target_id)
        if target is None:
            raise ArtifactNotFoundError("Target not found.")
        try:
            self._target_disks().require(target)
            with self._open_configured_target(target) as remote:
                return remote.test()
        except Exception as exc:  # noqa: BLE001 - connection failures are results, not errors
            return {
                "ok": False,
                "detail": describe_error(exc),
                "duration_ms": 0,
                "provider": target.settings.provider,
                "transport_encrypted": transport_encrypted(target.settings),
            }

    def close(self) -> None:
        self.catalog.close()


def _target_run(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {"at": value.get("at"), "ok": bool(value.get("ok")), "detail": value.get("detail")}


def _upload_check(meta: Mapping[str, Any]) -> str | None:
    value = meta.get("upload_check")
    # A malformed stored value is unknown for that copy; it must not break the list.
    return value if isinstance(value, str) and value in {"readback", "provider_checksum", "size"} else None


def _own_last_verify(record: ArtifactRecord, meta: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The last explicit Verify result of this copy, or None.

    A result counts only when it names this copy. Earlier releases wrote no
    name and copied the local copy's result into each remote copy's metadata,
    so an unnamed result on a remote copy says nothing about that copy's bytes:
    the copy reads as its upload check until its own Verify reads it back. A
    local copy's metadata is written only by its own run and its own Verify,
    so its unnamed result is its own (#1202).
    """

    value = meta.get("last_verify")
    if not isinstance(value, Mapping):
        return None
    if "artifact_id" in value:
        return value if value["artifact_id"] == record.artifact_id else None
    return value if record.location == LOCAL_LOCATION else None


def _list_last_verify(record: ArtifactRecord, meta: Mapping[str, Any]) -> dict[str, Any] | None:
    """When this copy's last explicit Verify ran and whether it passed, without its text.

    Only a boolean ``True`` counts as passed, so a malformed record never
    upgrades a size-only copy. The details add the result's text.
    """

    value = _own_last_verify(record, meta)
    if value is None:
        return None
    at = value.get("at")
    return {"at": at if isinstance(at, str) else None, "ok": _verify_result(value)[0]}


def _detail_last_verify(record: ArtifactRecord, meta: Mapping[str, Any]) -> dict[str, Any] | None:
    """The list summary of this copy's last Verify plus its text, by the same rules."""

    value = _own_last_verify(record, meta)
    if value is None:
        return None
    detail = value.get("detail")
    summary = _list_last_verify(record, meta)
    return {**summary, "outcome": _verify_result(value)[1], "detail": detail if isinstance(detail, str) else None}


def _verify_result(value: Mapping[str, Any]) -> tuple[bool, str | None]:
    """Whether a saved Verify result passed, and its outcome, for the list and the details alike.

    Only a boolean ``True`` counts as passed, so a malformed record never
    upgrades a size-only copy. Results from earlier releases carry no outcome
    and keep their boolean. A result that carries an outcome passes only with
    "matched": ``ok: true`` beside "not_read", "mismatch" or a malformed
    outcome contradicts itself, so it has not passed and claims no outcome
    (#1289). An outcome is shown only when it agrees with ``ok``.
    """

    ok = value.get("ok") is True
    if "outcome" not in value:
        return ok, None
    outcome = value["outcome"]
    if not (isinstance(outcome, str) and outcome in _VERIFY_OUTCOMES and (outcome == "matched") is ok):
        return False, None
    return ok, outcome


_VERIFY_OUTCOMES = frozenset({"matched", "mismatch", "not_read"})


# Metadata that describes the archive content and so holds for every copy of it.
_ARCHIVE_DESCRIPTION_KEYS = (
    "app_version", "schema_version", "packaging", "groups", "history_replacement", "history_checked", "history_started_at",
)


def _manifest_meta(manifest: Mapping[str, Any], groups: list[str]) -> dict[str, Any]:
    return {
        "app_version": manifest.get("app_version") if isinstance(manifest.get("app_version"), str) else None,
        "schema_version": manifest.get("schema_version") if isinstance(manifest.get("schema_version"), int) else None,
        "packaging": manifest.get("packaging") if isinstance(manifest.get("packaging"), str) else None,
        "groups": list(groups),
    }


def _remove_stale_keeper_scratch(state_dir: Path) -> None:
    """Remove ``keeper-check-*`` directories this service left behind (#1188).

    Keeper checks run one at a time under the job reservation and remove their
    own scratch directory, so any directory found here was left by a killed or
    interrupted run. Only plain directories owned by this process's user are
    removed; symlinks and other owners are left alone. The state folder is
    opened once and every look and removal is relative to that descriptor, so
    a path swapped later cannot point the removal elsewhere (#1290).
    """

    owner = os.geteuid() if hasattr(os, "geteuid") else None
    root = os.open(state_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        with os.scandir(root) as entries:
            names = [entry.name for entry in entries if entry.name.startswith(KEEPER_SCRATCH_PREFIX)]
        for name in names:
            try:
                metadata = os.stat(name, dir_fd=root, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(metadata.st_mode) or (owner is not None and metadata.st_uid != owner):
                continue
            shutil.rmtree(name, dir_fd=root)
    finally:
        os.close(root)


_DIRECTORY_OPEN_FLAGS = (
    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
)
_STATE_FOLDER_REFUSED = (
    "Backup fetch refused: the scheduler state folder is not a private directory of the scheduler account "
    "(a real directory, not a link, owned by it and not writable by others)."
)


@dataclass
class _FetchWorkspace:
    """One live fetch's workspace, held through descriptors (#1290)."""

    root: int  # the state folder, opened once
    name: str
    descriptor: int  # the workspace directory; holds its ``flock`` while the fetch runs


@dataclass
class _FetchReclaim:
    """What one scan of ``backup-fetch-*`` entries did (#1290)."""

    reclaimed: int = 0
    in_use: int = 0
    left: dict[str, int] = field(default_factory=dict)  # abandoned but kept, by reason


class _WorkspaceMoved(OSError):
    """The workspace name no longer names the directory that was checked."""


def _open_state_folder(state_dir: Path) -> int:
    """Open the state folder once, without following a link, and check it is private.

    Every later look, creation and removal of fetch workspaces is relative to
    the returned descriptor, so swapping the folder (or any folder above it)
    for a link afterwards cannot move them anywhere else.
    """

    try:
        root = os.open(state_dir, _DIRECTORY_OPEN_FLAGS)
    except OSError as exc:
        raise FetchWorkspaceError(_STATE_FOLDER_REFUSED) from exc
    try:
        metadata = os.fstat(root)
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        ):
            raise FetchWorkspaceError(_STATE_FOLDER_REFUSED)
    except BaseException:
        os.close(root)
        raise
    return root


@contextlib.contextmanager
def _state_folder_lock(root: int) -> Iterator[None]:
    """Hold the state folder's fetch lock, shared by every process using the folder."""

    lock = os.open(
        _FETCH_STATE_LOCK_FILE,
        os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
        0o600,
        dir_fd=root,
    )
    try:
        metadata = os.fstat(lock)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid():
            raise FetchWorkspaceError(_STATE_FOLDER_REFUSED)
        fcntl.flock(lock, fcntl.LOCK_EX)  # released when the descriptor closes
        yield
    finally:
        os.close(lock)


def _make_fetch_workspace(root: int) -> tuple[str, int]:
    """Make, lock and mark a new workspace in ``root``; call with the state-folder lock held."""

    for _ in range(100):
        name = f"{FETCH_WORKSPACE_PREFIX}{secrets.token_hex(8)}"
        try:
            os.mkdir(name, 0o700, dir_fd=root)
        except FileExistsError:
            continue
        try:
            held = os.open(name, _DIRECTORY_OPEN_FLAGS, dir_fd=root)
            try:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                marker_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                os.close(os.open(_FETCH_WORKSPACE_MARKER, marker_flags | getattr(os, "O_CLOEXEC", 0), 0o600, dir_fd=held))
            except BaseException:
                os.close(held)
                raise
        except BaseException:
            with contextlib.suppress(OSError):
                os.rmdir(name, dir_fd=root)  # still empty: the marker is the last step
            raise
        return name, held
    raise FileExistsError(errno.EEXIST, "No unused fetch workspace name was found.")


def _remove_fetch_workspace(root: int, name: str, descriptor: int) -> None:
    """Empty, detach and remove the checked workspace through pinned names.

    Call with the state-folder lock held, which every scheduler process takes
    before it makes or removes a workspace. A process that ignores the lock can
    still replace ``name`` after the identity check, so removal first renames it
    without replacement to an unpredictable quarantine name under ``root``.
    The quarantine entry must still be the opened directory before its final
    ``rmdir``. A swapped-in directory is retained under that name, never removed.
    The marker goes last: if anything before it fails, a later fetch can still
    tell whose directory this is and reclaim it (#1991).
    """

    checked = os.fstat(descriptor)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(_FETCH_WORKSPACE_FILE, dir_fd=descriptor)
    current = os.stat(name, dir_fd=root, follow_symlinks=False)
    if (current.st_dev, current.st_ino) != (checked.st_dev, checked.st_ino):
        raise _WorkspaceMoved(errno.ESTALE, "The workspace name no longer names the checked directory.")
    for _ in range(100):
        quarantine = f"{_FETCH_WORKSPACE_QUARANTINE_PREFIX}{secrets.token_hex(8)}"
        try:
            _detach_fetch_workspace(root, name, quarantine)
        except FileExistsError:
            continue
        break
    else:
        raise FileExistsError(errno.EEXIST, "No unused fetch workspace quarantine name was found.")
    detached = os.stat(quarantine, dir_fd=root, follow_symlinks=False)
    if (detached.st_dev, detached.st_ino) != (checked.st_dev, checked.st_ino):
        raise _WorkspaceMoved(errno.ESTALE, "The detached workspace is not the checked directory.")
    with contextlib.suppress(FileNotFoundError):
        os.unlink(_FETCH_WORKSPACE_MARKER, dir_fd=descriptor)
    os.rmdir(quarantine, dir_fd=root)


def _detach_fetch_workspace(root: int, name: str, quarantine: str) -> None:
    """Rename without replacement, also where the storage can't promise that (NFS, older ZFS)."""

    try:
        _rename_noreplace_in(root, name, quarantine)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
            raise
        # A plain rename could only replace an empty directory of that name. The
        # name is random and nothing has it, so there is none to lose.
        try:
            os.stat(quarantine, dir_fd=root, follow_symlinks=False)
        except FileNotFoundError:
            os.rename(name, quarantine, src_dir_fd=root, dst_dir_fd=root)
        else:
            raise FileExistsError(errno.EEXIST, "The quarantine name is in use.") from exc


def _reclaim_fetch_workspaces(state_dir: Path, *, owner: int | None) -> _FetchReclaim:
    """Open the state folder, take its lock and reclaim abandoned workspaces (#1290)."""

    root = _open_state_folder(state_dir)
    try:
        with _state_folder_lock(root):
            return _reclaim_fetch_workspaces_in(root, owner=owner)
    finally:
        os.close(root)


def _reclaim_fetch_workspaces_in(root: int, *, owner: int | None) -> _FetchReclaim:
    """Remove abandoned ``backup-fetch-*`` directories whose state is established (#1290).

    Call with the state-folder lock held. Unlike keeper checks, fetches run
    concurrently, so a directory is removed only when it is a plain directory
    owned by ``owner``, its lock can be taken (no live fetch holds it) and it
    holds nothing but the fetched file and the creator's marker, at least one
    of them. Every other entry with the prefix is left untouched and counted
    by reason; in-use directories are counted separately.
    """

    result = _FetchReclaim()
    with os.scandir(root) as entries:
        names = [entry.name for entry in entries if entry.name.startswith(FETCH_WORKSPACE_PREFIX)]
    for name in names:
        outcome = _reclaim_fetch_workspace(root, name, owner)
        if outcome == "reclaimed":
            result.reclaimed += 1
        elif outcome == "in-use":
            result.in_use += 1
        elif outcome is not None:
            result.left[outcome] = result.left.get(outcome, 0) + 1
    return result


def _reclaim_fetch_workspace(root: int, name: str, owner: int | None) -> str | None:
    try:
        descriptor = os.open(name, _DIRECTORY_OPEN_FLAGS, dir_fd=root)
    except FileNotFoundError:
        return None  # removed meanwhile
    except OSError as exc:
        return "not-a-directory" if exc.errno in (errno.ELOOP, errno.ENOTDIR) else "unreadable"
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISDIR(metadata.st_mode):
            return "not-a-directory"
        if owner is not None and metadata.st_uid != owner:
            return "other-owner"
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "in-use"
        try:
            names = os.listdir(descriptor)
            # An empty directory proves nothing about who made it (#1290).
            if not names:
                return _EMPTY_WORKSPACE
            if any(
                child not in (_FETCH_WORKSPACE_FILE, _FETCH_WORKSPACE_MARKER)
                or not stat.S_ISREG(os.stat(child, dir_fd=descriptor, follow_symlinks=False).st_mode)
                for child in names
            ):
                return "unrecognised-layout"
            _remove_fetch_workspace(root, name, descriptor)
        except FileNotFoundError:
            return None
        except _WorkspaceMoved:
            return "unrecognised-layout"  # the name now points somewhere else
        except OSError:
            return "removal-failed"
        return "reclaimed"
    finally:
        os.close(descriptor)


def _scratch_free_bytes(path: Path, *, dir_fd: int | None = None) -> int:
    """Bytes available to unprivileged writers on the filesystem holding ``path`` or ``dir_fd``."""

    if dir_fd is not None:
        fstatvfs = getattr(os, "fstatvfs", None)
        if fstatvfs is not None:
            stats = fstatvfs(dir_fd)
            return stats.f_bavail * (stats.f_frsize or stats.f_bsize)
    return shutil.disk_usage(path).free


def _reports_absent(exc: BaseException) -> bool:
    """True when a readback failed because the object does not exist (ENOENT)."""

    for candidate in (exc, exc.__cause__):
        if isinstance(candidate, FileNotFoundError) or (
            isinstance(candidate, OSError) and candidate.errno == errno.ENOENT
        ):
            return True
    return False


def _require_match(record: ArtifactRecord, size: int, digest: str) -> None:
    if size != record.size or digest != record.sha256:
        raise ArchiveIntegrityError("Readback does not match the catalogued size and SHA-256.")


def rejected_copy_error(exc: BaseException, ambient: BaseException | None = None) -> BaseException | None:
    """The size or content check's rejection behind ``exc``, by type, or None (#1202).

    ``ambient`` is the exception the caller was handling when the attempt began.
    That one object is skipped, and so is anything reached only through it, so a
    rejection the caller was already handling is not taken for this copy. Nothing
    else ties an exception to an attempt: an exception object kept from earlier
    and chained in later is examined like any other.
    """

    pending, seen = [exc], set()
    while pending and len(seen) < 32:  # bounded; ``seen`` also stops a cycle
        current = pending.pop()
        if current is ambient:
            continue
        if isinstance(current, (ArchiveIntegrityError, ArchiveDownloadTooLargeError)):
            return current
        if id(current) not in seen:
            seen.add(id(current))
            pending += [link for link in (current.__cause__, current.__context__) if link is not None]
    return None


def _hash_file(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(_COPY_CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


@contextlib.contextmanager
def _verified_file(
    record: ArtifactRecord,
    path: str | Path,
    *,
    directory: int | None = None,
) -> Iterator[BinaryIO]:
    """Verify and yield one regular file without reopening its name."""

    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    descriptor = os.open(path, flags, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ArchiveIntegrityError("The copy is not a regular file.")
        digest = hashlib.sha256()
        size = 0
        while chunk := handle.read(_COPY_CHUNK):
            digest.update(chunk)
            size += len(chunk)
        _require_match(record, size, digest.hexdigest())
        handle.seek(0)
        yield handle


# -- config snapshot for the coalescer's content hash -------------------------------------


class ConfigFileSnapshot(dict[str, Any]):
    """Hash projection plus the exact source bytes used to build that projection."""

    def __init__(self, documents: Mapping[str, Any], files: Mapping[Path, bytes | None]) -> None:
        super().__init__(documents)
        self.files = MappingProxyType(dict(files))


JSON_STATE_SNAPSHOT_FILES = {"mappings": "mapping_file", "sas_fabric_aliases": "sas_fabric_alias_file"}


def snapshot_config_files(
    paths: Mapping[str, Path],
    *,
    read_json_state: Callable[[BinaryIO, str], bytes],
) -> ConfigFileSnapshot:
    """Capture once for both hashing and export; missing documents remain hashed."""

    snapshot: dict[str, Any] = {}
    files: dict[Path, bytes | None] = {}
    for logical, path in paths.items():
        try:
            source = open_document(path)
        except FileNotFoundError:
            content = None
        else:
            with source:
                if logical in JSON_STATE_SNAPSHOT_FILES:
                    content = read_json_state(source, path.name)
                else:
                    content = read_document(source, MAX_STRUCTURED_YAML_MEMBER_BYTES)
        files[path.absolute()] = content
        if content is None:
            snapshot[logical] = None
            continue
        text = content.decode("utf-8")
        snapshot[logical] = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
    return ConfigFileSnapshot(snapshot, files)


# -- shared status file ---------------------------------------------------------------------


def write_shared_status(path: Path, payload: Mapping[str, Any], *, app_gid: int) -> None:
    """Atomically write ``payload`` as 0640 JSON in a setgid 2750 directory owned by us."""

    directory = path.parent
    metadata = directory.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or stat.S_IMODE(metadata.st_mode) != SHARED_STATUS_DIRECTORY_MODE
        or metadata.st_uid != os.geteuid()
        or metadata.st_gid != app_gid
    ):
        raise ValueError("Backup status directory must be owned by the backup user and APP_GID with mode 2750.")
    content = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, STATUS_FILE_MODE)
    try:
        os.fchmod(descriptor, STATUS_FILE_MODE)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def read_archive_status(path: str | Path, *, max_bytes: int = 256 * 1024) -> dict[str, Any] | None:
    """Read the scheduler status file; ``None`` when absent, unsafe or malformed."""

    try:
        with open_document(Path(path)) as source:
            if stat.S_IMODE(os.fstat(source.fileno()).st_mode) & 0o022:
                return None
            content = read_document(source, max_bytes)
        payload = json.loads(content)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("schema_version") != STATUS_SCHEMA_VERSION:
        return None
    return payload


__all__ = [
    "ArchiveIntegrityError",
    "ArtifactNotFoundError",
    "BackupScheduler",
    "JSON_STATE_SNAPSHOT_FILES",
    "SchedulerBusyError",
    "SchedulerPaths",
    "config_group_keys",
    "read_archive_status",
    "snapshot_config_files",
    "write_shared_status",
]
