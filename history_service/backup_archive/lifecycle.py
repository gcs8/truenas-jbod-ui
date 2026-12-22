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
  ``keep_count``; past the grace period, each run re-reads at most
  ``UNVERIFIED_READS_PER_LOCATION`` per location (least recently tried first,
  never reading the same file twice in one run). A match restores ``verified``;
  a mismatch is deleted; a missing copy is tombstoned only after another copy
  in the same pair matched in the same run. A failed or unconfirmed missing
  read skips only that copy, names it in status, and carries on.
* A (class, location) pair without a rule is left alone entirely.
* Before deleting in a (class, location) pair, ``apply`` recomputes
  eligibility from the catalog (never widening the preview) and checks kept
  copies (#1188). For count-driven deletions and ordinary one-copy age
  rotation, ``apply`` reads back the newest kept copy with the ``verified``
  flag set and compares size and SHA-256 with the catalog (up to
  ``KEEPER_READS_PER_GROUP`` reads). Deleting more than one copy by age
  requires all ``MIN_AGE_KEEP_COUNT`` floor copies to match. Missing keepers
  are held back until another copy in the pair matches; if every checked copy
  is missing at once, only that pair is refused with ``keeper-all-missing``
  and no copy is downgraded.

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
# Re-reads of unverified candidates per location in one apply (on top of the
# kept-copy checks), least recently tried first.
UNVERIFIED_READS_PER_LOCATION = 3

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


class _ApplyProbeState:
    """Per-apply probe cache, matched pairs, and keeper read counters."""
    def __init__(self, prober: Callable[[ArtifactRecord, GroomableTarget], _ProbeStatus]) -> None:
        self._prober = prober
        self.cache: dict[str, _ProbeStatus | KeeperCheckUnavailable] = {}
        self.matched: dict[tuple[str, str], set[str]] = {}
        self.reads: dict[tuple[str, str], int] = {}

    def probe(self, record: ArtifactRecord, target: GroomableTarget) -> _ProbeStatus:
        if (cached := self.cache.get(record.artifact_id)) is not None:
            if isinstance(cached, KeeperCheckUnavailable):
                raise cached
            return cached
        try:
            status = self._prober(record, target)
        except KeeperCheckUnavailable as exc:
            self.cache[record.artifact_id] = exc
            raise
        self.cache[record.artifact_id] = status
        if status == "match":
            self.matched.setdefault((record.backup_class, record.location), set()).add(record.artifact_id)
        return status

    def read_keeper(self, group: tuple[str, str], record: ArtifactRecord, target: GroomableTarget) -> _ProbeStatus | None:
        if record.artifact_id not in self.cache:
            if self.reads.get(group, 0) >= KEEPER_READS_PER_GROUP:
                return None
            self.reads[group] = self.reads.get(group, 0) + 1
        return self.probe(record, target)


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
    # Reasons age-driven deletions were skipped when the floor could not be confirmed.
    age_floor_notes: tuple[str, ...] = ()
    # Unverified candidates deferred to a later run by the per-location read cap.
    deferred_unverified: tuple[PlanItem, ...] = ()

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

    def _retention_sets(
        self, rule: RetentionRule, records: list[ArtifactRecord], now: datetime
    ) -> tuple[list[ArtifactRecord], set[str], set[str], ArtifactRecord | None]:
        """Return ``(counted, count_due, age_due, newest_verified)`` excluding claimed rows."""

        live = [record for record in records if not self.catalog.is_deletion_claimed(record.artifact_id)]
        verified = [record for record in live if record.verified]
        newest_verified = max(
            verified, key=lambda record: (record.created_at, record.artifact_id), default=None
        )
        # Newest first so the index is the copy's rank for keep_count and age floor.
        counted = sorted(
            (record for record in verified if not record.preserved),
            key=lambda record: (record.created_at, record.artifact_id),
            reverse=True,
        )
        count_due: set[str] = set()
        age_due: set[str] = set()
        for rank, record in enumerate(counted, start=1):
            if newest_verified is not None and record.artifact_id == newest_verified.artifact_id:
                continue
            if rule.keep_count is not None and rank > rule.keep_count:
                count_due.add(record.artifact_id)
            if (
                rule.max_age is not None
                and rank > MIN_AGE_KEEP_COUNT
                and now - record.created_at > rule.max_age
            ):
                age_due.add(record.artifact_id)
        return counted, count_due, age_due, newest_verified

    def _plan_group(
        self, rule: RetentionRule, records: list[ArtifactRecord], now: datetime
    ) -> tuple[list[PlanItem], list[PlanItem]]:
        items: list[PlanItem] = []
        guarded: list[PlanItem] = []
        counted, count_due, age_due, newest_verified = self._retention_sets(rule, records, now)
        for rank, record in enumerate(counted, start=1):
            reasons = []
            if rule.keep_count is not None and rank > rule.keep_count:
                reasons.append(f"beyond keep_count {rule.keep_count} (newest #{rank})")
            if rule.max_age is not None and rank > MIN_AGE_KEEP_COUNT and now - record.created_at > rule.max_age:
                reasons.append(f"older than max_age {_describe(rule.max_age)} (age {_describe(now - record.created_at)})")
            if not reasons:
                continue
            item = PlanItem(record=record, reason="; ".join(reasons), kind="retention")
            if newest_verified is not None and record.artifact_id == newest_verified.artifact_id:
                guarded.append(item)
            elif record.artifact_id in count_due or record.artifact_id in age_due:
                items.append(item)
        for record in records:
            if record.verified or record.preserved or self.catalog.is_deletion_claimed(record.artifact_id):
                continue
            age = now - record.created_at
            if age > self.unverified_grace:
                items.append(
                    PlanItem(
                        record=record,
                        reason=f"unverified for longer than grace {_describe(self.unverified_grace)} (age {_describe(age)})",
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

    def _verified_candidates(self, backup_class: str, location: str, exclude_ids: set[str]) -> list[ArtifactRecord]:
        return sorted(
            (r for r in self.catalog.list(backup_class=backup_class, location=location)
             if r.verified and r.artifact_id not in exclude_ids and not self.catalog.is_deletion_claimed(r.artifact_id)),
            key=lambda r: (r.created_at, r.artifact_id),
            reverse=True,
        )

    def _confirm_pair_match(
        self, group: tuple[str, str], exclude_id: str, target: GroomableTarget, state: _ApplyProbeState
    ) -> bool:
        """True only when another copy in ``group`` matched in this same run."""
        if state.matched.get(group, set()) - {exclude_id}:
            return True
        for candidate in self._verified_candidates(*group, {exclude_id}):
            try:
                status = state.read_keeper(group, candidate, target)
            except KeeperCheckUnavailable:
                continue
            if status is None:
                break
            if status == "match":
                return True
        return False

    def _confirm_keepers(
        self,
        group: tuple[str, str],
        planned_by_id: Mapping[str, ArtifactRecord],
        target: GroomableTarget,
        planned_at: datetime,
        downgraded: list[ArtifactRecord],
        state: _ApplyProbeState,
        age_floor_notes: list[str],
    ) -> set[str]:
        """Recompute eligibility from the catalog and confirm kept copies (never widens)."""
        backup_class, location = group
        rule = self._rules.get(group)
        pending = set(planned_by_id)
        if rule is None or not pending:
            return set()
        held_unverified: set[str] = set()
        missing_keepers: list[ArtifactRecord] = []
        saw_match = saw_any_present = bool(state.matched.get(group))

        def record_result(record: ArtifactRecord, status: _ProbeStatus) -> None:
            nonlocal saw_match, saw_any_present
            if status == "match":
                saw_match = saw_any_present = True
                for held in missing_keepers:
                    downgraded.append(self.catalog.mark_unverified(held.artifact_id))
                missing_keepers.clear()
                return
            held_unverified.add(record.artifact_id)
            if status == "mismatch":
                saw_any_present = True
                downgraded.append(self.catalog.mark_unverified(record.artifact_id))
            elif saw_match:
                downgraded.append(self.catalog.mark_unverified(record.artifact_id))
            else:
                missing_keepers.append(record)

        def live_state() -> tuple[list[ArtifactRecord], list[ArtifactRecord], set[str], set[str], set[str]]:
            raw = self.catalog.list(backup_class=backup_class, location=location)
            current = self._with_unverified(raw, held_unverified)
            counted, count_due, age_due, newest = self._retention_sets(rule, current, planned_at)
            by_id = {r.artifact_id: r for r in raw}
            changed = {aid for aid in pending if by_id.get(aid) != planned_by_id[aid]}
            if (
                rule.keep_count is not None
                and newest is not None
                and newest.artifact_id in pending
                and self._newest_keeper(current, pending) is not None
            ):
                count_due.add(newest.artifact_id)
            return current, counted, pending & count_due, pending & age_due, changed

        current, counted, count_due, age_due, changed = live_state()
        age_only = age_due - count_due
        if not (count_due or age_only or changed):
            return set()
        if len(age_only) > 1:
            floor = [r for r in counted if r.artifact_id not in (count_due | age_only)][:MIN_AGE_KEEP_COUNT]
            matched_floor = 0
            for candidate in floor:
                if (status := state.read_keeper(group, candidate, target)) is None:
                    break
                matched_floor += status == "match"
                record_result(candidate, status)
            if not saw_any_present:
                raise KeeperCheckUnavailable(KEEPER_ALL_MISSING)
            _cur, _cnt, count_due, age_due, changed = live_state()
            if matched_floor == MIN_AGE_KEEP_COUNT:
                return count_due | age_due | changed
            age_floor_notes.append(
                f"Age clean-up skipped for {backup_class} at {location}: only {matched_floor} of {MIN_AGE_KEEP_COUNT} floor copies matched."
            )
            if count_due and matched_floor == 0:
                raise KeeperCheckUnavailable(KEEPER_BUDGET_EXHAUSTED)
            return (count_due | changed) if count_due else changed

        due = count_due | age_only
        while due:
            keeper = self._newest_keeper(current, due)
            if keeper is None:
                due = set()
                break
            status = state.read_keeper(group, keeper, target)
            if status is None:
                break
            record_result(keeper, status)
            if status == "match":
                _cur, _cnt, count_due, age_due, changed = live_state()
                return count_due | age_due | changed
            current, _cnt, count_due, age_due, changed = live_state()
            due = count_due | age_due

        if missing_keepers and not saw_any_present:
            for candidate in self._verified_candidates(backup_class, location, held_unverified):
                status = state.read_keeper(group, candidate, target)
                if status is None:
                    break
                record_result(candidate, status)
                if status == "match":
                    break
            if not saw_any_present:
                raise KeeperCheckUnavailable(KEEPER_ALL_MISSING)
        if not due:
            return changed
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
        deleted, missing, skipped, deferred_unverified = [], [], [], []
        downgraded, kept, restored, age_floor_notes = [], [], [], []
        targets: dict[str, GroomableTarget] = {}
        failed_locations: dict[str, str] = {}
        blocked_locations: set[str] = set()
        blocked_groups: set[tuple[str, str]] = set()
        confirmed: dict[tuple[str, str], set[str]] = {}
        first_failure: tuple[PlanItem, str] | None = None
        state = _ApplyProbeState(self._probe_payload)
        items = list(plan.items)

        unverified_by_loc: dict[str, list[PlanItem]] = {}
        for item in items:
            if item.kind == "unverified":
                unverified_by_loc.setdefault(item.record.location, []).append(item)
        attempts = self.catalog.unverified_probe_attempts(
            item.record.artifact_id for entries in unverified_by_loc.values() for item in entries
        ) if unverified_by_loc else {}
        selected_unverified = {
            loc: {e.record.artifact_id for e in sorted(
                entries,
                key=lambda e: (e.record.artifact_id in attempts, attempts.get(e.record.artifact_id, 0), e.record.created_at, e.record.artifact_id),
            )[:UNVERIFIED_READS_PER_LOCATION]}
            for loc, entries in unverified_by_loc.items()
        }

        for index, item in enumerate(items):
            record = item.record
            group = (record.backup_class, record.location)

            def skip_item(note: str, *, block_loc: bool = False, block_group: bool = False) -> None:
                nonlocal first_failure
                if block_loc:
                    blocked_locations.add(record.location)
                if block_group:
                    blocked_groups.add(group)
                existing = failed_locations.get(record.location)
                if not existing:
                    failed_locations[record.location] = note
                elif note not in existing:
                    failed_locations[record.location] = f"{existing} {note}"
                first_failure = first_failure or (item, note)
                skipped.append(item)

            def stop(message: str) -> ApplyResult:
                return ApplyResult(
                    tuple(deleted), tuple(missing), item, message, tuple(skipped + items[index + 1 :]),
                    failed_locations, tuple(downgraded), tuple(kept), tuple(restored),
                    tuple(age_floor_notes), tuple(deferred_unverified),
                )

            if record.location in blocked_locations or group in blocked_groups:
                skipped.append(item)
                continue
            if item.kind == "unverified" and record.artifact_id not in selected_unverified.get(record.location, ()):
                deferred_unverified.append(item)
                continue
            if record.location not in targets:
                try:
                    targets[record.location] = target_resolver(record.location)
                except Exception as exc:  # noqa: BLE001 - reported per location, not swallowed
                    skip_item(describe_error(exc), block_loc=True)
                    continue
            target = targets[record.location]
            skip_target_delete = False
            if item.kind == "retention":
                if group not in confirmed:
                    planned_by_id = {
                        e.record.artifact_id: e.record
                        for e in items
                        if e.kind == "retention" and (e.record.backup_class, e.record.location) == group
                    }
                    try:
                        confirmed[group] = self._confirm_keepers(
                            group, planned_by_id, target, plan.generated_at, downgraded, state, age_floor_notes
                        )
                    except KeeperCheckUnavailable as exc:
                        if exc.reason == KEEPER_ALL_MISSING:
                            skip_item(f"{exc} [{record.backup_class}]", block_group=True)
                        else:
                            skip_item(str(exc), block_loc=True)
                        continue
                    except (ConnectionError, TimeoutError) as exc:
                        skip_item(describe_error(exc), block_loc=True)
                        continue
                    except Exception as exc:  # noqa: BLE001 - refuse the location, never delete unchecked
                        skip_item(f"{KeeperCheckUnavailable('keeper-check-failed')} {describe_error(exc)}", block_loc=True)
                        continue
                if record.artifact_id not in confirmed[group]:
                    kept.append(item)
                    continue
            elif item.kind == "unverified":
                try:
                    status = state.probe(record, target)
                except (ConnectionError, TimeoutError) as exc:
                    skip_item(describe_error(exc), block_loc=True)
                    continue
                except Exception as exc:  # noqa: BLE001 - skip only this copy, never delete unchecked
                    self.catalog.record_unverified_probe_attempt(record.artifact_id, now=clock())
                    reason = exc.reason if isinstance(exc, KeeperCheckUnavailable) else f"keeper-check-failed: {describe_error(exc)}"
                    skip_item(f"Skipped unverified {record.name} ({reason}).")
                    continue
                if status == "match":
                    try:
                        restored.append(
                            self.catalog.mark_verified(record.artifact_id, sha256=record.sha256, size=record.size, now=clock())
                        )
                    except Exception as exc:  # noqa: BLE001 - reported, not swallowed
                        return stop(describe_error(exc))
                    continue
                if status == "missing":
                    try:
                        has_match = self._confirm_pair_match(group, record.artifact_id, target, state)
                    except (ConnectionError, TimeoutError) as exc:
                        skip_item(describe_error(exc), block_loc=True)
                        continue
                    if not has_match:
                        self.catalog.record_unverified_probe_attempt(record.artifact_id, now=clock())
                        skip_item(f"Skipped unverified {record.name} ({KEEPER_ALL_MISSING}).")
                        continue
                    skip_target_delete = True
            try:
                self.catalog.claim_deletion(record, actor=actor, now=clock())
            except Exception as exc:  # noqa: BLE001 - reported, not swallowed
                return stop(describe_error(exc))
            gone = skip_target_delete
            if not skip_target_delete:
                try:
                    target.delete(record.name)
                except FileNotFoundError:
                    gone = True
                except (ConnectionError, TimeoutError) as exc:
                    self.catalog.release_deletion(record.artifact_id)
                    skip_item(describe_error(exc), block_loc=True)
                    continue
                except Exception as exc:  # noqa: BLE001 - reported, not swallowed
                    self.catalog.release_deletion(record.artifact_id)
                    return stop(describe_error(exc))
                except BaseException:
                    if self._object_still_present(target, record.name):
                        self.catalog.release_deletion(record.artifact_id)
                    raise
            try:
                reason = f"{item.kind}: {item.reason}" + ("; object was already missing" if gone else "")
                self.catalog.record_deletion(record.artifact_id, reason=reason, actor=actor, now=clock(), expected=record)
            except Exception as exc:  # noqa: BLE001 - reported, not swallowed
                return stop(describe_error(exc))
            (missing if gone else deleted).append(item)
        failed, error = first_failure or (None, None)
        return ApplyResult(
            tuple(deleted), tuple(missing), failed, error, tuple(e for e in skipped if e is not failed),
            failed_locations, tuple(downgraded), tuple(kept), tuple(restored),
            tuple(age_floor_notes), tuple(deferred_unverified),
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
