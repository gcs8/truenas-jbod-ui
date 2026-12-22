"""Retention and grooming for catalogued backup artifacts.

Only newer, retained copies in the same class and location can replace a
copy, and each must contain all its groups. The catalogue flag records the
last completed check, which may only have checked size. Before deletion
``apply`` reads back the newest covering keeper and compares size and SHA-256 with the catalog.
Bulk age rotation requires three matches. Retry absent or damaged copies
separately; never infer anything about the other files from a missing one.
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol

from .catalog import (
    LOCAL_LOCATION,
    ArtifactCatalog,
    ArtifactRecord,
    CatalogError,
    utc,
    validate_backup_class,
    validate_location,
    validate_object_name,
)
from .errors import describe_error

DEFAULT_UNVERIFIED_GRACE = timedelta(hours=24)
DEFAULT_ACTOR = "lifecycle"
_DIGEST_CHUNK = 1024 * 1024
# Keeper read attempts per (class, location) pair in one apply. Spending them
# all without a matching keeper never permits a delete.
KEEPER_READS_PER_GROUP = 3
KEEPER_BUDGET_EXHAUSTED = "keeper-check-budget-exhausted"

PlanKind = Literal["retention", "unverified"]


class KeeperCheckUnavailable(RuntimeError):
    """A kept copy's payload could not be checked, so no deletion may rely on it.

    ``reason`` is a fixed code shown in grooming status (never provider text):
    ``keeper-unverifiable`` (the target offers no way to read the bytes back),
    ``keeper-unreadable`` (a local copy exists but cannot be read),
    ``keeper-readback-failed`` (a remote readback did not complete),
    ``keeper-scratch-capacity`` (no room to stage a remote readback) or
    ``keeper-check-budget-exhausted`` (the read budget ran out before a kept
    copy matched).
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"Kept copy could not be checked ({reason}).")
        self.reason = reason


class GroomableTarget(Protocol):
    """The part of ``ArchiveTarget`` grooming needs.

    ``delete`` may either return quietly (the transport targets in
    ``transport.py`` are idempotent) or raise ``FileNotFoundError`` when the
    object is already gone; only the latter is reported as ``already_missing``.
    Connection and timeout errors make that location unavailable. Any other
    exception is treated as unexpected and stops ``apply``.
    """

    def list(self, prefix: str = "") -> list[Any]: ...

    def delete(self, name: str) -> None: ...


TargetResolver = Callable[[str], GroomableTarget]
# Reads a kept copy back and returns its (size, sha256). Raises
# FileNotFoundError when the copy is gone and KeeperCheckUnavailable when it
# cannot be checked; reading stops once more than the recorded size arrived.
PayloadDigest = Callable[[ArtifactRecord, GroomableTarget], tuple[int, str]]


@dataclass(frozen=True, slots=True)
class RetentionRule:
    backup_class: str
    location: str
    keep_count: int | None = None
    max_age: timedelta | None = None

    def __post_init__(self) -> None:
        validate_backup_class(self.backup_class)
        validate_location(self.location)
        if self.keep_count is not None and (type(self.keep_count) is not int or self.keep_count < 0):
            raise ValueError("keep_count must be a non-negative integer or None.")
        if self.max_age is not None and (
            not isinstance(self.max_age, timedelta) or self.max_age <= timedelta(0)
        ):
            raise ValueError("max_age must be a positive timedelta or None.")


@dataclass(frozen=True, slots=True)
class PlanItem:
    record: ArtifactRecord
    reason: str
    kind: PlanKind
    witnesses: tuple[ArtifactRecord, ...] = field(default=(), compare=False, repr=False)
    by_age: bool = False

    def confirmed(self, reads: Mapping[str, str], *, bulk: bool) -> bool:
        if self.kind == "unverified" and reads.get(self.record.artifact_id) not in {"mismatch", "missing"}:
            return False
        needed = 3 if self.by_age and bulk else 1
        return sum(reads.get(r.artifact_id) == "match" for r in self.witnesses) >= needed


@dataclass(frozen=True, slots=True)
class GroomingPlan:
    """A dry-run preview: what would be deleted, and what a limit hit but the guard kept."""

    generated_at: datetime
    items: tuple[PlanItem, ...]
    guarded: tuple[PlanItem, ...] = ()

    @property
    def retention_items(self) -> tuple[PlanItem, ...]:
        return tuple(item for item in self.items if item.kind == "retention")

    @property
    def unverified_items(self) -> tuple[PlanItem, ...]:
        return tuple(item for item in self.items if item.kind == "unverified")


@dataclass(frozen=True, slots=True)
class ApplyResult:
    deleted: tuple[PlanItem, ...]
    already_missing: tuple[PlanItem, ...]
    failed: PlanItem | None = None
    error: str | None = None
    not_attempted: tuple[PlanItem, ...] = ()
    failed_locations: Mapping[str, str] = field(default_factory=dict)
    # Keepers whose payload was missing or did not match, now marked unverified.
    downgraded: tuple[ArtifactRecord, ...] = ()
    restored: tuple[ArtifactRecord, ...] = ()
    # Planned items left in place because the replan after a downgrade keeps them.
    kept_after_replan: tuple[PlanItem, ...] = ()

    @property
    def complete(self) -> bool:
        return self.failed is None and not self.not_attempted

    def location_complete(self, location: str) -> bool:
        """True when every planned item for ``location`` was handled."""

        if location in self.failed_locations:
            return False
        if self.failed is not None and self.failed.record.location == location:
            return False
        return not any(item.record.location == location for item in self.not_attempted)


@dataclass(frozen=True, slots=True)
class ReconcileReport:
    location: str
    missing: tuple[ArtifactRecord, ...]
    uncatalogued: tuple[Any, ...]
    size_mismatch: tuple[tuple[ArtifactRecord, Any], ...] = ()
    tombstoned_but_present: tuple[Any, ...] = ()

    @property
    def clean(self) -> bool:
        return not (
            self.missing or self.uncatalogued or self.size_mismatch or self.tombstoned_but_present
        )


def deletion_plan(records: Iterable[ArtifactRecord], contents: Mapping[str, frozenset[str]],
                  rule: RetentionRule, now: datetime, *, claimed: set[str] | frozenset[str] = frozenset(),
                  grace: timedelta = DEFAULT_UNVERIFIED_GRACE,
                  unreadable: Iterable[str] = ()) -> GroomingPlan:
    """Pure preview for one rule. Only *survivors* can justify another deletion.

    Visit newest first. A survivor added here is never reconsidered, so even
    applying the entire plan cannot remove a witness. Absence from contents
    means unknown, not an empty archive. Unverified items are retry requests.
    """
    group = [r for r in records if r.location == rule.location and r.backup_class == rule.backup_class
             and r.artifact_id not in claimed]
    seen = frozenset().union(*(contents.get(r.artifact_id, ()) for r in group))
    unavailable = set(unreadable)
    keepers: list[ArtifactRecord] = []
    items: list[PlanItem] = []
    guarded: list[PlanItem] = []
    for record in sorted(group, key=lambda r: (r.created_at, r.artifact_id), reverse=True):
        if record.preserved or not record.verified or record.artifact_id in unavailable:
            continue
        groups = contents.get(record.artifact_id, seen)
        covers = [r for r in keepers if groups <= contents[r.artifact_id]]
        count = rule.keep_count is not None and len(covers) >= rule.keep_count
        aged = rule.max_age is not None and now - record.created_at > rule.max_age
        reasons = [f"beyond keep_count {rule.keep_count}"] if count else []
        if aged:
            reasons.append(f"older than max_age {rule.max_age}")
        needed = max(1, rule.keep_count or 0) if count else 3
        if reasons and len(covers) >= needed:
            items.append(PlanItem(record, "; ".join(reasons), "retention",
                                  witnesses=tuple(covers[:needed]), by_age=not count))
            continue
        if count:
            guarded.append(PlanItem(record, "too few newer copies with the same contents", "retention"))
        if record.artifact_id in contents:
            keepers.append(record)

    for record in group:
        if not record.verified and not record.preserved and now - record.created_at > grace:
            groups = contents.get(record.artifact_id, seen)
            covering = tuple(r for r in keepers if groups <= contents[r.artifact_id])
            items.append(PlanItem(record, "unverified past grace; recheck first", "unverified", witnesses=covering))
    return GroomingPlan(now, tuple(items), tuple(guarded))


@dataclass
class _Run:
    targets: dict[str, GroomableTarget] = field(default_factory=dict)
    blocked: set[str] = field(default_factory=set)
    reads: dict[str, str] = field(default_factory=dict)
    allowed: dict[str, PlanItem] = field(default_factory=dict)
    deleted: list[PlanItem] = field(default_factory=list)
    missing: list[PlanItem] = field(default_factory=list)
    skipped: list[PlanItem] = field(default_factory=list)
    kept: list[PlanItem] = field(default_factory=list)
    downgraded: list[ArtifactRecord] = field(default_factory=list)
    restored: list[ArtifactRecord] = field(default_factory=list)
    failures: dict[str, str] = field(default_factory=dict)
    failed: PlanItem | None = None
    error: str | None = None

    def refuse(self, item: PlanItem, message: str) -> None:
        self.failures.setdefault(item.record.location, message)
        if self.failed is None:
            self.failed, self.error = item, message
        else:
            self.skipped.append(item)

    def result(self) -> ApplyResult:
        return ApplyResult(deleted=tuple(self.deleted), already_missing=tuple(self.missing),
                           failed=self.failed, error=self.error, not_attempted=tuple(self.skipped),
                           failed_locations=self.failures, downgraded=tuple(self.downgraded),
                           kept_after_replan=tuple(self.kept), restored=tuple(self.restored))


@dataclass
class LifecycleManager:
    catalog: ArtifactCatalog
    rules: Iterable[RetentionRule] = ()
    unverified_grace: timedelta = DEFAULT_UNVERIFIED_GRACE
    # How apply() reads a kept copy back; None means local_payload_digest,
    # which checks the local backup directory and refuses every other target.
    payload_digest: PayloadDigest | None = None
    legacy_contents: Mapping[str, frozenset[str]] = field(default_factory=dict)
    _rules: dict[tuple[str, str], RetentionRule] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.unverified_grace, timedelta) or self.unverified_grace < timedelta(0):
            raise ValueError("unverified_grace must be a non-negative timedelta.")
        self._rules = {}
        for rule in self.rules:
            key = (rule.backup_class, rule.location)
            if key in self._rules:
                raise ValueError(f"Duplicate retention rule for {key[0]} at {key[1]}.")
            self._rules[key] = rule
        self.rules = tuple(self._rules.values())

    # -- planning ------------------------------------------------------------

    def _group(self, rule: RetentionRule, now: datetime, excluded: Iterable[str] = ()) -> GroomingPlan:
        records = self.catalog.list(backup_class=rule.backup_class, location=rule.location)
        claimed = {r.artifact_id for r, _, _ in self.catalog.claimed_deletions()}
        groups = dict(self.legacy_contents)
        groups.update({r.artifact_id: r.contents for r in records if r.contents is not None})
        return deletion_plan(records, groups, rule, now, claimed=claimed, unreadable=excluded, grace=self.unverified_grace)

    def plan(self, now: datetime) -> GroomingPlan:
        now = utc(now)
        groups = [self._group(rule, now) for rule in self.rules]
        return GroomingPlan(now, tuple(sorted((item for g in groups for item in g.items),
                                              key=lambda i: (i.record.created_at, i.record.artifact_id))),
                            tuple(item for g in groups for item in g.guarded))

    def _probe(self, record: ArtifactRecord, run: _Run) -> None:
        digest = self.payload_digest or local_payload_digest
        key = record.artifact_id
        try:
            value = digest(record, run.targets[record.location])
        except FileNotFoundError:
            run.reads[key] = "missing"
        except (ConnectionError, TimeoutError):
            raise
        except KeeperCheckUnavailable as exc:
            run.reads[key] = exc.reason
        except Exception:
            run.reads[key] = "keeper-check-failed"
        else:
            if value == (record.size, record.sha256):
                run.reads[key] = "match"
                if not record.verified:
                    run.restored.append(self.catalog.mark_verified(key, size=record.size, sha256=record.sha256))
            else:
                run.reads[key] = "mismatch"
                if record.verified:
                    run.downgraded.append(self.catalog.mark_unverified(key))

    def _newest_keeper(self, records: Iterable[ArtifactRecord], tried: set[str]) -> ArtifactRecord | None:
        """Pick the newest untried copy with the catalogue flag, not proof of a match."""
        return max((r for r in set(records) if r.verified and r.artifact_id not in tried
                    and not self.catalog.is_deletion_claimed(r.artifact_id)),
                   key=lambda r: (r.created_at, r.artifact_id), default=None)

    def _confirm(self, rule: RetentionRule, items: list[PlanItem], now: datetime, run: _Run) -> None:
        pending = {i.record for i in items}
        bulk = sum(i.by_age for i in items) > 1
        missing: list[ArtifactRecord] = []
        failed: set[str] = set()
        if not pending:
            return
        for attempt in range(KEEPER_READS_PER_GROUP + 1):
            plan = self._group(rule, now, failed)
            due = [i for i in plan.items if i.record in pending]
            bulk = bulk or sum(i.by_age for i in due) > 1
            allowed = {}
            waiting = []
            # Replace, never accumulate: the latest replan owns the entire decision.
            for item in due:
                if item.confirmed(run.reads, bulk=bulk):
                    allowed[item.record.artifact_id] = item
                elif item.witnesses:
                    waiting.append(item)
            keeper = self._newest_keeper((r for i in waiting for r in i.witnesses), set(run.reads))
            if missing and not keeper:
                records = self.catalog.list(location=rule.location, backup_class=rule.backup_class)
                if any(run.reads.get(r.artifact_id) == "match" for r in records):
                    run.downgraded.extend(self.catalog.mark_unverified(r.artifact_id) for r in missing)
                    missing.clear()
                else:
                    keeper = self._newest_keeper(records, set(run.reads))
            if keeper is None or attempt == KEEPER_READS_PER_GROUP:
                break
            self._probe(keeper, run)
            result = run.reads[keeper.artifact_id]
            if result != "match":
                failed.add(keeper.artifact_id)
                if result == "missing":
                    missing.append(keeper)
        run.allowed.update(allowed)
        if missing or waiting or any(run.reads[k].startswith("keeper-") for k in failed):
            reason = next((run.reads[k] for k in failed if run.reads[k].startswith("keeper-")),
                          "keeper-all-missing" if missing else KEEPER_BUDGET_EXHAUSTED)
            run.failures.setdefault(rule.location, str(KeeperCheckUnavailable(reason)))

    @staticmethod
    def _object_still_present(target: GroomableTarget, name: str) -> bool:
        """Return True only when the target confirms ``name`` is still present."""
        try:
            objects = target.list(name)
        except BaseException:
            return False
        return any(getattr(obj, "name", None) == name for obj in objects)

    def _prepare(self, plan: GroomingPlan, resolver: TargetResolver, now: datetime, run: _Run) -> None:
        preview = {i.record for i in plan.items}
        order = self.catalog.probe_order()
        groups: dict[tuple[str, str], list[PlanItem]] = {}
        for item in self.plan(now).items:
            r = item.record
            if r in preview:
                groups.setdefault((r.backup_class, r.location), []).append(item)
        retries_due = {i.record for items in groups.values() for i in items if i.kind == "unverified"}
        for location in dict.fromkeys(loc for _, loc in groups):
            try:
                run.targets[location] = resolver(location)
            except Exception as exc:
                run.blocked.add(location)
                run.failures[location] = describe_error(exc)
                continue
            retries = [i.record for i in plan.unverified_items if i.record.location == location
                       and i.record in retries_due]
            retries.sort(key=lambda r: order.get(r.artifact_id, 0))
            try:
                for r in retries[:3]:
                    self.catalog.record_probe(r.artifact_id)
                    self._probe(r, run)
                for key, items in groups.items():
                    if key[1] == location:
                        eligible = [i for i in items if i.kind == "retention" or
                                    run.reads.get(i.record.artifact_id) in ("missing", "mismatch")]
                        self._confirm(self._rules[key], eligible, now, run)
            except (ConnectionError, TimeoutError) as exc:
                run.blocked.add(location)
                run.failures[location] = describe_error(exc)

    def _delete(self, item: PlanItem, run: _Run, actor: str, clock: Callable[[], datetime]) -> None:
        record = item.record
        target = run.targets[record.location]
        gone = run.reads.get(record.artifact_id) == "missing"
        self.catalog.claim_deletion(record, actor=actor, now=clock(), witnesses=item.witnesses)
        try:
            if not gone:
                target.delete(record.name)
        except FileNotFoundError:
            gone = True
        except Exception:
            self.catalog.release_deletion(record.artifact_id)
            raise
        except BaseException:
            if self._object_still_present(target, record.name):
                self.catalog.release_deletion(record.artifact_id)
            raise
        reason = f"{item.kind}: {item.reason}" + ("; object was already missing" if gone else "")
        self.catalog.record_deletion(record.artifact_id, reason=reason, actor=actor, now=clock(), expected=record)
        (run.missing if gone else run.deleted).append(item)

    def apply(self, plan: GroomingPlan, target_resolver: TargetResolver, *, actor: str = DEFAULT_ACTOR,
              now: Callable[[], datetime] | None = None) -> ApplyResult:
        clock = now or (lambda: datetime.now(timezone.utc))
        run = _Run()
        self._prepare(plan, target_resolver, clock(), run)
        for index, item in enumerate(plan.items):
            record = item.record
            location = record.location
            key = record.artifact_id
            try:
                if location in run.blocked:
                    run.refuse(item, run.failures[location])
                elif key in run.allowed:
                    self._delete(run.allowed[key], run, actor, clock)
                elif item.kind == "unverified" and run.reads.get(key) not in (None, "match"):
                    run.refuse(item, f"{record.name}: {run.reads[key]}; no confirmed replacement.")
                elif location in run.failures and item.kind == "retention":
                    run.refuse(item, run.failures[location])
                elif item.kind == "retention" and self.catalog.get(key) not in (None, record):
                    raise CatalogError("Artifact changed since the plan was made.")
                else:
                    run.kept.append(item)
            except (ConnectionError, TimeoutError) as exc:
                run.blocked.add(location)
                run.refuse(item, describe_error(exc))
            except PermissionError as exc:
                run.refuse(item, describe_error(exc))
            except Exception as exc:
                run.refuse(item, describe_error(exc))
                run.skipped.extend(plan.items[index + 1:])
                break
        return run.result()


def reconcile(catalog: ArtifactCatalog, target: GroomableTarget, location: str) -> ReconcileReport:
    """Compare the catalog for ``location`` with what ``target.list()`` holds. Never deletes."""

    location = validate_location(location)
    records = catalog.list(location=location)
    objects = list(target.list())
    by_name = {obj.name: obj for obj in objects}
    catalogued_names = {record.name for record in records}
    tombstoned_names = {tombstone.record.name for tombstone in catalog.tombstones(location=location)}
    missing = tuple(record for record in records if record.name not in by_name)
    size_mismatch = tuple(
        (record, by_name[record.name])
        for record in records
        if record.name in by_name and by_name[record.name].size != record.size
    )
    extra = sorted(
        (obj for obj in objects if obj.name not in catalogued_names), key=lambda obj: obj.name
    )
    return ReconcileReport(
        location=location,
        missing=missing,
        uncatalogued=tuple(obj for obj in extra if obj.name not in tombstoned_names),
        size_mismatch=size_mismatch,
        tombstoned_but_present=tuple(obj for obj in extra if obj.name in tombstoned_names),
    )


@dataclass(frozen=True, slots=True)
class LocalObject:
    name: str
    size: int
    modified: datetime | None


class LocalBackupDirectory:
    """The ``local`` location: files under the configured backup directory.

    Names are relative POSIX paths confined to ``root``: absolute paths, ``..``
    and backslashes are refused, and a name whose resolved parent leaves the
    root (through a symlinked directory) or that is not a regular file is
    refused rather than followed. Listing skips symlinks.
    """

    provider = "filesystem"
    location = LOCAL_LOCATION

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise NotADirectoryError(str(self.root))

    def _path(self, name: str) -> Path:
        try:
            validate_object_name(name)
        except CatalogError as exc:
            raise ValueError(str(exc)) from exc
        path = self.root.joinpath(*PurePosixPath(name).parts)
        parent = path.parent.resolve(strict=False)
        if parent != self.root and self.root not in parent.parents:
            raise ValueError("Artifact path escapes the backup directory.")
        return parent / path.name

    def delete(self, name: str) -> None:
        path = self._path(name)
        metadata = os.lstat(path)  # FileNotFoundError when already gone
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("Artifact path is not a regular file.")
        os.unlink(path)

    def digest(self, name: str, *, limit: int) -> tuple[int, str]:
        """(size, sha256) of a regular file, read in chunks; stops once ``limit`` is exceeded.

        Raises ``FileNotFoundError`` when the file is gone, ``ValueError`` for
        a path that escapes the root or is not a regular file, and ``OSError``
        when it cannot be opened or read (a symlink is refused, not followed).
        """

        path = self._path(name)
        # O_NONBLOCK: a FIFO planted under a keeper's name must not block the
        # open before the regular-file check refuses it.
        flags = (
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        descriptor = os.open(path, flags)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError("Artifact path is not a regular file.")
            digest = hashlib.sha256()
            size = 0
            while chunk := os.read(descriptor, _DIGEST_CHUNK):
                size += len(chunk)
                if size > limit:
                    break
                digest.update(chunk)
            return size, digest.hexdigest()
        finally:
            os.close(descriptor)

    def list(self, prefix: str = "") -> list[LocalObject]:
        objects: list[LocalObject] = []
        for directory, dirnames, filenames in os.walk(self.root, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not os.path.islink(os.path.join(directory, d)))
            for filename in sorted(filenames):
                path = Path(directory, filename)
                metadata = path.lstat()
                if not stat.S_ISREG(metadata.st_mode):
                    continue
                name = path.relative_to(self.root).as_posix()
                if not name.startswith(prefix):
                    continue
                objects.append(
                    LocalObject(
                        name=name,
                        size=metadata.st_size,
                        modified=datetime.fromtimestamp(metadata.st_mtime, tz=timezone.utc),
                    )
                )
        return objects


def local_payload_digest(record: ArtifactRecord, target: GroomableTarget) -> tuple[int, str]:
    """Default ``PayloadDigest``: hash a copy in the local backup directory.

    Any other target cannot be content-verified here and is refused, so a
    caller that grooms remote locations must supply its own bounded readback.
    """

    if not isinstance(target, LocalBackupDirectory):
        raise KeeperCheckUnavailable("keeper-unverifiable")
    try:
        return target.digest(record.name, limit=record.size)
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as exc:
        raise KeeperCheckUnavailable("keeper-unreadable") from exc


def local_target_resolver(
    backup_dir: str | os.PathLike[str], remote: Callable[[str], GroomableTarget] | None = None
) -> TargetResolver:
    """Resolve ``local`` to the backup directory and anything else through ``remote``."""

    local = LocalBackupDirectory(backup_dir)

    def resolve(location: str) -> GroomableTarget:
        if location == LOCAL_LOCATION:
            return local
        if remote is None:
            raise LookupError(f"No archive target is configured for location {location!r}.")
        return remote(location)

    return resolve
