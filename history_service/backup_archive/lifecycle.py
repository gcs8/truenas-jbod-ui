"""Retention and grooming for catalogued backup artifacts.

Rules are per (backup class, location): keep the newest ``keep_count`` copies
and/or copies younger than ``max_age``. A copy past either limit is a
candidate, oldest first. The guarantees, in order:

* Only catalogued artifacts are ever deleted; objects a location holds without
  a catalog record are reported by :func:`reconcile` and never touched.
* Preserved (pinned) artifacts are never deleted and do not count toward
  ``keep_count``.
* The newest copy of a class at a location that passed its last completed
  check is never deleted, even when a limit says it should be (it is listed in
  ``GroomingPlan.guarded``). That check is what the catalogue's ``verified``
  flag records: the upload check, which for some targets compares the size
  only, or a later Verify. It is not by itself a readback of the content.
* ``max_age`` never reduces a (class, location) pair below the newest
  ``MIN_AGE_KEEP_COUNT`` unpreserved copies that passed their last completed
  check, so a backup gap or a forward clock jump cannot leave a single copy.
  An explicit ``keep_count`` limit still applies as configured.
* Unverified copies (partial or failed readback) do not count toward
  ``keep_count``; once older than the grace period they become candidates of
  kind ``"unverified"``, listed separately from retention deletions. Before
  acting on one, ``apply`` reads it back: a matching copy has its ``verified``
  flag restored and is kept, a corrupt copy is deleted, and a missing copy is
  tombstoned only after a flagged copy in the same pair is confirmed intact
  (otherwise the location is refused with ``keeper-all-missing``).
* A (class, location) pair without a rule is left alone entirely.
* A retention deletion never relies on a kept copy that was not just checked
  (#1188). Before the first retention deletion of a (class, location) pair,
  ``apply`` reads back the newest kept copy with the ``verified`` flag set and
  compares size and SHA-256 with the catalog. One matching copy is enough. A
  missing or mismatching one is marked unverified, the pair is replanned (only
  planned items that are still due stay) and the next newest flagged copy is tried,
  at most ``KEEPER_READS_PER_GROUP`` reads per pair, stopping as soon as no
  deletion remains. Missing keepers are held back until at least one checked
  copy in the pair is confirmed present; if every checked copy is missing at
  once, the location is treated as an outage and refused with
  ``keeper-all-missing`` without downgrading any copy. A keeper that cannot be
  checked, or a read budget spent without a match, refuses the location with a
  named reason.

``LifecycleManager.plan(now)`` is a dry run that reads only the catalog.
``apply(plan, resolver)`` deletes at most the planned items, tombstoning each
in the catalog. A location whose
target cannot be opened, or whose deletion reports a connection/timeout
failure, is skipped (recorded in ``ApplyResult.failed_locations``) while the
other locations are still groomed; any other unexpected error stops the run
with the partial progress in the result.
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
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
# all without a matching keeper refuses the location; it never permits a delete.
KEEPER_READS_PER_GROUP = 3
KEEPER_BUDGET_EXHAUSTED = "keeper-check-budget-exhausted"
KEEPER_ALL_MISSING = "keeper-all-missing"
# Smallest safe floor for the age rule (max_age): keeps redundancy across a
# long gap or a forward clock jump without defeating short age policies.
MIN_AGE_KEEP_COUNT = 3

PlanKind = Literal["retention", "unverified"]
_ProbeStatus = Literal["match", "mismatch", "missing"]


class KeeperCheckUnavailable(RuntimeError):
    """A kept copy's payload could not be checked, so no deletion may rely on it.

    ``reason`` is a fixed code shown in grooming status (never provider text):
    ``keeper-unverifiable`` (the target offers no way to read the bytes back),
    ``keeper-unreadable`` (a local copy exists but cannot be read),
    ``keeper-readback-failed`` (a remote readback did not complete),
    ``keeper-scratch-capacity`` (no room to stage a remote readback),
    ``keeper-check-budget-exhausted`` (the read budget ran out before a kept
    copy matched) or ``keeper-all-missing`` (every checked copy at the
    location was missing at once, treated as an outage rather than damage).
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
    # Planned items left in place because the replan after a downgrade keeps them.
    kept_after_replan: tuple[PlanItem, ...] = ()
    # Unverified candidates whose readback matched and whose flag was restored.
    restored: tuple[ArtifactRecord, ...] = ()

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


def _describe(delta: timedelta) -> str:
    seconds = int(delta.total_seconds())
    if seconds % 86400 == 0:
        return f"{seconds // 86400}d"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    return f"{seconds}s"


@dataclass
class LifecycleManager:
    catalog: ArtifactCatalog
    rules: Iterable[RetentionRule] = ()
    unverified_grace: timedelta = DEFAULT_UNVERIFIED_GRACE
    # How apply() reads a kept copy back; None means local_payload_digest,
    # which checks the local backup directory and refuses every other target.
    payload_digest: PayloadDigest | None = None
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

    def _plan_group(
        self, rule: RetentionRule, records: list[ArtifactRecord], now: datetime
    ) -> tuple[list[PlanItem], list[PlanItem]]:
        items: list[PlanItem] = []
        guarded: list[PlanItem] = []
        verified = [record for record in records if record.verified]
        newest_verified = max(
            verified, key=lambda record: (record.created_at, record.artifact_id), default=None
        )
        # Newest first so the index is the copy's rank for keep_count.
        counted = sorted(
            (record for record in verified if not record.preserved),
            key=lambda record: (record.created_at, record.artifact_id),
            reverse=True,
        )
        for rank, record in enumerate(counted, start=1):
            reasons: list[str] = []
            if rule.keep_count is not None and rank > rule.keep_count:
                reasons.append(f"beyond keep_count {rule.keep_count} (newest #{rank})")
            if (
                rule.max_age is not None
                and rank > MIN_AGE_KEEP_COUNT
                and now - record.created_at > rule.max_age
            ):
                reasons.append(
                    f"older than max_age {_describe(rule.max_age)} "
                    f"(age {_describe(now - record.created_at)})"
                )
            if not reasons or self.catalog.is_deletion_claimed(record.artifact_id):
                continue
            item = PlanItem(record=record, reason="; ".join(reasons), kind="retention")
            if newest_verified is not None and record.artifact_id == newest_verified.artifact_id:
                guarded.append(item)
            else:
                items.append(item)
        for record in records:
            if record.verified or record.preserved or self.catalog.is_deletion_claimed(record.artifact_id):
                continue
            age = now - record.created_at
            if age > self.unverified_grace:
                items.append(
                    PlanItem(
                        record=record,
                        reason=(
                            f"unverified for longer than grace {_describe(self.unverified_grace)} "
                            f"(age {_describe(age)})"
                        ),
                        kind="unverified",
                    )
                )
        return items, guarded

    def plan(self, now: datetime) -> GroomingPlan:
        """Dry run: every deletion grooming would make at ``now``, oldest first."""

        now = utc(now)
        items: list[PlanItem] = []
        guarded: list[PlanItem] = []
        for (backup_class, location), rule in sorted(self._rules.items()):
            records = self.catalog.list(backup_class=backup_class, location=location)
            group_items, group_guarded = self._plan_group(rule, records, now)
            items.extend(group_items)
            guarded.extend(group_guarded)
        order = lambda item: (item.record.created_at, item.record.artifact_id)  # noqa: E731
        return GroomingPlan(
            generated_at=now, items=tuple(sorted(items, key=order)), guarded=tuple(sorted(guarded, key=order))
        )

    # -- keeper checks -------------------------------------------------------

    def _newest_keeper(self, records: list[ArtifactRecord], pending: set[str]) -> ArtifactRecord | None:
        """The newest flagged copy that stays after ``pending`` is deleted.

        Flagged means the ``verified`` catalogue flag is set. It records the
        last completed check, which can be a size-only upload check, so this
        copy has not necessarily been read back yet.
        """

        return max(
            (
                record
                for record in records
                if record.verified
                and record.artifact_id not in pending
                and not self.catalog.is_deletion_claimed(record.artifact_id)
            ),
            key=lambda record: (record.created_at, record.artifact_id),
            default=None,
        )

    @staticmethod
    def _with_unverified(records: list[ArtifactRecord], unverified_ids: set[str]) -> list[ArtifactRecord]:
        if not unverified_ids:
            return records
        return [
            replace(record, verified=False) if record.artifact_id in unverified_ids else record
            for record in records
        ]

    def _probe_payload(self, record: ArtifactRecord, target: GroomableTarget) -> _ProbeStatus:
        digest = self.payload_digest or local_payload_digest
        try:
            size, sha256 = digest(record, target)
        except FileNotFoundError:
            return "missing"
        return "match" if size == record.size and sha256 == record.sha256 else "mismatch"

    def _confirm_target_populated(
        self, backup_class: str, location: str, target: GroomableTarget
    ) -> None:
        """Confirm at least one flagged copy in the pair still matches on ``target``."""

        records = self.catalog.list(backup_class=backup_class, location=location)
        candidates = sorted(
            (
                record
                for record in records
                if record.verified and not self.catalog.is_deletion_claimed(record.artifact_id)
            ),
            key=lambda record: (record.created_at, record.artifact_id),
            reverse=True,
        )
        for candidate in candidates[:KEEPER_READS_PER_GROUP]:
            if self._probe_payload(candidate, target) == "match":
                return
        raise KeeperCheckUnavailable(KEEPER_ALL_MISSING)

    def _confirm_keepers(
        self,
        backup_class: str,
        location: str,
        pending: set[str],
        target: GroomableTarget,
        planned_at: datetime,
        downgraded: list[ArtifactRecord],
    ) -> tuple[set[str], bool]:
        """Find one kept copy that matches; return ``(safe_pending, target_present)``.

        The newest flagged copy that stays is read first. If it matches, the
        check ends and ``pending`` may be deleted. A mismatching copy is marked
        unverified (and appended to ``downgraded``) at once; a missing copy is
        held back until another checked copy in the pair is confirmed present.
        In both cases the pair is replanned in memory (which can only shrink
        ``pending``) and the next newest flagged copy is tried, up to
        ``KEEPER_READS_PER_GROUP`` reads. If every checked copy is missing at
        once, no copy is marked unverified and ``keeper-all-missing`` is raised.
        Spending the read budget with deletions still pending raises
        ``keeper-check-budget-exhausted``.
        """

        rule = self._rules.get((backup_class, location))
        reads = 0
        checked_ids: set[str] = set()
        missing_keepers: list[ArtifactRecord] = []
        saw_present = False

        def commit_missing() -> None:
            for record in missing_keepers:
                downgraded.append(self.catalog.mark_unverified(record.artifact_id))
            missing_keepers.clear()

        def replan_pending() -> set[str]:
            if rule is None:
                return set()
            current = self._with_unverified(
                self.catalog.list(backup_class=backup_class, location=location), checked_ids
            )
            replanned, _guarded = self._plan_group(rule, current, planned_at)
            # Never add a deletion the reviewed plan did not contain.
            return pending & {item.record.artifact_id for item in replanned if item.kind == "retention"}

        while reads < KEEPER_READS_PER_GROUP and pending:
            records = self._with_unverified(
                self.catalog.list(backup_class=backup_class, location=location), checked_ids
            )
            keeper = self._newest_keeper(records, pending)
            if keeper is None:
                # Nothing checked stays, so nothing may be deleted.
                pending = set()
                break
            reads += 1
            status = self._probe_payload(keeper, target)
            checked_ids.add(keeper.artifact_id)
            if status == "match":
                saw_present = True
                commit_missing()
                return pending, True
            if status == "mismatch":
                saw_present = True
                commit_missing()
                downgraded.append(self.catalog.mark_unverified(keeper.artifact_id))
                pending = replan_pending()
            else:
                if saw_present:
                    downgraded.append(self.catalog.mark_unverified(keeper.artifact_id))
                else:
                    missing_keepers.append(keeper)
                pending = replan_pending()

        if missing_keepers and not saw_present:
            records = self.catalog.list(backup_class=backup_class, location=location)
            candidates = sorted(
                (
                    record
                    for record in records
                    if record.verified
                    and record.artifact_id not in checked_ids
                    and not self.catalog.is_deletion_claimed(record.artifact_id)
                ),
                key=lambda record: (record.created_at, record.artifact_id),
                reverse=True,
            )
            for candidate in candidates:
                if reads >= KEEPER_READS_PER_GROUP:
                    break
                reads += 1
                status = self._probe_payload(candidate, target)
                checked_ids.add(candidate.artifact_id)
                if status == "match":
                    saw_present = True
                    commit_missing()
                    break
                if status == "mismatch":
                    saw_present = True
                    commit_missing()
                    downgraded.append(self.catalog.mark_unverified(candidate.artifact_id))
                    break
            if not saw_present:
                raise KeeperCheckUnavailable(KEEPER_ALL_MISSING)

        if not pending:
            return pending, saw_present
        raise KeeperCheckUnavailable(KEEPER_BUDGET_EXHAUSTED)

    # -- applying ------------------------------------------------------------

    @staticmethod
    def _object_still_present(target: GroomableTarget, name: str) -> bool:
        """Return True only when the target confirms ``name`` is still present."""
        try:
            objects = target.list(name)
        except BaseException:
            return False
        return any(getattr(obj, "name", None) == name for obj in objects)

    def apply(
        self,
        plan: GroomingPlan,
        target_resolver: TargetResolver,
        *,
        actor: str = DEFAULT_ACTOR,
        now: Callable[[], datetime] | None = None,
    ) -> ApplyResult:
        """Delete exactly ``plan.items`` in order, tombstoning each one.

        Before each deletion the catalog atomically claims the record: it must
        still equal the planned record (so a copy pinned after planning is not
        deleted) and must not have become the newest copy with the ``verified``
        flag (the last completed check passed), and while
        the claim is held it cannot be pinned. An object already gone from its
        location is tombstoned as missing. When a location's target cannot be
        resolved, or deletion reports a connection/timeout failure, that
        location's items are skipped and the others continue. Any other failure
        releases the claim and stops the run.

        Before the first retention deletion of each (class, location) pair the
        pair's keepers are read back (see ``_confirm_keepers``). A downgraded
        keeper can only shrink the set of deletions; a keeper that cannot be
        checked refuses the whole location with a ``KeeperCheckUnavailable``
        reason in ``failed_locations``.
        """

        clock = now or (lambda: datetime.now(timezone.utc))
        deleted: list[PlanItem] = []
        missing: list[PlanItem] = []
        targets: dict[str, GroomableTarget] = {}
        failed_locations: dict[str, str] = {}
        first_failure: tuple[PlanItem, str] | None = None
        skipped: list[PlanItem] = []
        downgraded: list[ArtifactRecord] = []
        kept: list[PlanItem] = []
        restored: list[ArtifactRecord] = []
        confirmed: dict[tuple[str, str], set[str]] = {}
        target_present: set[tuple[str, str]] = set()
        items = list(plan.items)
        for index, item in enumerate(items):
            record = item.record

            def stop(message: str) -> ApplyResult:
                return ApplyResult(
                    deleted=tuple(deleted),
                    already_missing=tuple(missing),
                    failed=item,
                    error=message,
                    not_attempted=tuple(skipped + items[index + 1 :]),
                    failed_locations=failed_locations,
                    downgraded=tuple(downgraded),
                    kept_after_replan=tuple(kept),
                    restored=tuple(restored),
                )

            if record.location in failed_locations:
                skipped.append(item)
                continue
            if record.location not in targets:
                try:
                    targets[record.location] = target_resolver(record.location)
                except Exception as exc:  # noqa: BLE001 - reported per location, not swallowed
                    failed_locations[record.location] = describe_error(exc)
                    first_failure = first_failure or (item, failed_locations[record.location])
                    skipped.append(item)
                    continue
            target = targets[record.location]
            group = (record.backup_class, record.location)
            skip_target_delete = False
            if item.kind == "retention":
                if group not in confirmed:
                    pending = {
                        entry.record.artifact_id
                        for entry in items
                        if entry.kind == "retention"
                        and (entry.record.backup_class, entry.record.location) == group
                    }
                    try:
                        safe_pending, present = self._confirm_keepers(
                            *group, pending, target, plan.generated_at, downgraded
                        )
                    except KeeperCheckUnavailable as exc:
                        message = str(exc)
                    except (ConnectionError, TimeoutError) as exc:
                        message = describe_error(exc)
                    except Exception as exc:  # noqa: BLE001 - refuse the location, never delete unchecked
                        message = f"{KeeperCheckUnavailable('keeper-check-failed')} {describe_error(exc)}"
                    else:
                        confirmed[group] = safe_pending
                        if present:
                            target_present.add(group)
                        message = None
                    if message is not None:
                        failed_locations[record.location] = message
                        first_failure = first_failure or (item, message)
                        skipped.append(item)
                        continue
                if record.artifact_id not in confirmed[group]:
                    kept.append(item)
                    continue
            elif item.kind == "unverified":
                try:
                    status = self._probe_payload(record, target)
                    if status == "missing" and group not in target_present:
                        self._confirm_target_populated(*group, target)
                        target_present.add(group)
                except KeeperCheckUnavailable as exc:
                    message = str(exc)
                except (ConnectionError, TimeoutError) as exc:
                    message = describe_error(exc)
                except Exception as exc:  # noqa: BLE001 - refuse the location, never delete unchecked
                    message = f"{KeeperCheckUnavailable('keeper-check-failed')} {describe_error(exc)}"
                else:
                    message = None
                if message is not None:
                    failed_locations[record.location] = message
                    first_failure = first_failure or (item, message)
                    skipped.append(item)
                    continue
                if status == "match":
                    target_present.add(group)
                    try:
                        restored.append(
                            self.catalog.mark_verified(
                                record.artifact_id,
                                sha256=record.sha256,
                                size=record.size,
                                now=clock(),
                            )
                        )
                    except Exception as exc:  # noqa: BLE001 - reported, not swallowed
                        return stop(describe_error(exc))
                    continue
                if status == "mismatch":
                    target_present.add(group)
                else:
                    skip_target_delete = True
            try:
                self.catalog.claim_deletion(record, actor=actor, now=clock())
            except Exception as exc:  # noqa: BLE001 - reported, not swallowed
                return stop(describe_error(exc))
            gone = False
            if skip_target_delete:
                gone = True
            else:
                try:
                    target.delete(record.name)
                except FileNotFoundError:
                    gone = True
                except (ConnectionError, TimeoutError) as exc:
                    self.catalog.release_deletion(record.artifact_id)
                    message = describe_error(exc)
                    failed_locations[record.location] = message
                    first_failure = first_failure or (item, message)
                    skipped.append(item)
                    continue
                except Exception as exc:  # noqa: BLE001 - reported, not swallowed
                    self.catalog.release_deletion(record.artifact_id)
                    return stop(describe_error(exc))
                except BaseException:
                    if self._object_still_present(target, record.name):
                        self.catalog.release_deletion(record.artifact_id)
                    raise
            try:
                reason = f"{item.kind}: {item.reason}"
                if gone:
                    reason += "; object was already missing"
                self.catalog.record_deletion(
                    record.artifact_id, reason=reason, actor=actor, now=clock(), expected=record
                )
            except Exception as exc:  # noqa: BLE001 - reported, not swallowed
                return stop(describe_error(exc))
            (missing if gone else deleted).append(item)
        failed, error = first_failure or (None, None)
        return ApplyResult(
            deleted=tuple(deleted),
            already_missing=tuple(missing),
            failed=failed,
            error=error,
            not_attempted=tuple(entry for entry in skipped if entry is not failed),
            failed_locations=failed_locations,
            downgraded=tuple(downgraded),
            kept_after_replan=tuple(kept),
            restored=tuple(restored),
        )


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
