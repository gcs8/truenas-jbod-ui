"""Retention and grooming for catalogued backup artifacts.

One rule decides every deletion, per backup class and location (#1964, #1965):
a copy may go only when enough newer copies that stay there contain every
group it contains. Newer means added later, and a copy of one History never
stands in for a copy of another. :func:`deletion_plan` is that rule. It does no I/O, so a
preview, a clean-up and any later caller all get the same answer.

``LifecycleManager.apply`` then does the reading and deleting. Before it
deletes, ``apply`` reads back the newest covering copy and compares size and SHA-256 with the catalog.
The catalogue's ``verified`` flag alone is not enough: it records the last
completed check, which for some targets compared only the size. A copy that
cannot be read, is missing or does not match justifies nothing. Files without
a catalogue record are only reported, by :func:`reconcile`.
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable, Collection, Iterable, Mapping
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
from .contents import CONFIG_GROUP, HISTORY_GROUP
from .errors import describe_error
from .transport import ArchiveTransportError, LocalDirectoryTarget

DEFAULT_UNVERIFIED_GRACE = timedelta(hours=24)
DEFAULT_ACTOR = "lifecycle"
_DIGEST_CHUNK = 1024 * 1024
# An age limit never leaves fewer than this many newer covering copies.
AGE_KEEP_COUNT = 3
# Read attempts in one apply: covering copies per (class, location) pair, and
# unverified copies tried again per location. Running out never permits a delete.
KEEPER_READS_PER_GROUP = 3
UNVERIFIED_READS_PER_LOCATION = 3
KEEPER_BUDGET_EXHAUSTED = "keeper-check-budget-exhausted"
KEEPER_ALL_MISSING = "keeper-all-missing"
# What a copy whose contents were never recorded is assumed to hold at least.
_CORE_GROUPS = {"config": frozenset({CONFIG_GROUP}), "full": frozenset({CONFIG_GROUP, HISTORY_GROUP})}
_MATCH, _MISMATCH, _MISSING = "match", "mismatch", "missing"
# What an earlier run found. It is reported again but never justifies a deletion.
_STILL_BAD, _STILL_UNREAD = "still damaged or missing", "still unverified"

PlanKind = Literal["retention", "unverified"]


class KeeperCheckUnavailable(RuntimeError):
    """A kept copy's payload could not be checked, so no deletion may rely on it.

    ``reason`` is a fixed code shown in grooming status (never provider text):
    ``keeper-unverifiable`` (the target offers no way to read the bytes back),
    ``keeper-unreadable`` (a local copy exists but cannot be read),
    ``keeper-readback-failed`` (a remote readback did not complete),
    ``keeper-scratch-capacity`` (no room to stage a remote readback),
    ``keeper-check-failed`` (any other error during the read),
    ``keeper-all-missing`` (every copy tried was absent, as on an empty mount)
    or ``keeper-check-budget-exhausted`` (the read budget ran out before
    enough kept copies matched).
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"Kept copy could not be checked ({reason}).")
        self.reason = reason


class GroomableTarget(Protocol):
    """The part of ``ArchiveTarget`` grooming needs.

    ``delete`` may either return quietly (the transport targets in
    ``transport.py`` are idempotent) or raise ``FileNotFoundError`` when the
    object is already gone; only the latter is reported as ``already_missing``.
    Transport and timeout errors make that location unavailable. Any other
    exception is treated as unexpected and stops ``apply``.
    """

    def list(self, prefix: str = "") -> list[Any]: ...

    def delete(self, name: str) -> bool | None: ...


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
    # The newer copies that make this deletion safe, newest first.
    witnesses: tuple[ArtifactRecord, ...] = field(default=(), compare=False, repr=False)
    by_age: bool = False
    # Enough newer copies stay here, but they are not known to contain everything in it.
    irreplaceable: bool = False


@dataclass(frozen=True, slots=True)
class GroomingPlan:
    """A dry-run preview: what may be deleted, and what a limit hit but the rule keeps."""

    generated_at: datetime
    items: tuple[PlanItem, ...]
    guarded: tuple[PlanItem, ...] = ()

    @property
    def irreplaceable(self) -> int:
        """How many old copies stay only because of what they contain."""
        return sum(item.irreplaceable for item in (*self.items, *self.guarded))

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
    # Unverified copies that matched when read again, now marked verified.
    restored: tuple[ArtifactRecord, ...] = ()
    # Planned items the rule no longer allows, or that were not read this time.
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


def _describe(delta: timedelta) -> str:
    seconds = int(delta.total_seconds())
    if seconds % 86400 == 0:
        return f"{seconds // 86400}d"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    return f"{seconds}s"


def _age_key(record: ArtifactRecord) -> tuple[int, datetime, str]:
    """Copies in the order they were added. Dates count only without a catalogue."""
    return record.added, record.created_at, record.artifact_id


def deletion_plan(
    records: Iterable[ArtifactRecord],
    contents: Mapping[str, frozenset[str]],
    rule: RetentionRule,
    now: datetime,
    *,
    claimed: Collection[str] = frozenset(),
    unreadable: Collection[str] = frozenset(),
    grace: timedelta = DEFAULT_UNVERIFIED_GRACE,
    histories: Mapping[str, str | None] | None = None,
) -> GroomingPlan:
    """Decide which copies of ``rule``'s class and location may go. Pure: no I/O.

    ``contents`` maps an artifact id to the groups known to be in it. ``claimed``
    ids are already being deleted; ``unreadable`` ids failed a read just now.

    A verified copy may go when ``keep_count`` newer copies cover it, or when it
    is older than ``max_age`` and ``AGE_KEEP_COUNT`` newer copies do. A copy
    covers another when it contains every group the other contains. Only copies
    that stay count: walking from newest to oldest, a counted copy has already
    been decided, so the plan stays safe when all of it is carried out. Pinned,
    unverified, claimed and unreadable copies never count, nor do copies with
    unknown contents. An unknown copy is itself taken to hold every group seen
    here, and at least the core ones.

    ``histories`` has the start mark of the History in a copy. Copies with the
    same mark, and settings backups, replace each other in the order they were
    added. Copies with different marks never do. Without a mark (an older version
    made the copy, or someone started over) nobody can tell whose History it is:
    such a copy replaces another only if its date isn't older either, and a marked
    one replaces it only if it has no History. A copy that isn't in ``histories``
    never recorded whether it has a mark. It never replaces a marked one.

    An unverified copy past ``grace`` is listed as ``"unverified"``. It must be
    read again, and only a copy found missing or damaged may go.
    """
    group = sorted(
        (
            record
            for record in records
            if (record.backup_class, record.location) == (rule.backup_class, rule.location)
            and record.artifact_id not in claimed
        ),
        key=_age_key,
        reverse=True,
    )
    marks = histories or {}
    everything = _CORE_GROUPS[rule.backup_class].union(*(contents.get(r.artifact_id, ()) for r in group))
    staying: list[ArtifactRecord] = []
    items: list[PlanItem] = []
    guarded: list[PlanItem] = []
    for record in group:
        if record.preserved:
            continue
        age = now - record.created_at
        held = contents.get(record.artifact_id, everything)
        began = marks.get(record.artifact_id)
        replaced_by_any = began is None and HISTORY_GROUP not in held
        covers = tuple(
            newer for newer in staying if newer.artifact_id in contents and held <= contents[newer.artifact_id] and (
                rule.backup_class == "config"
                or (mark := marks.get(newer.artifact_id)) == began is not None
                or (newer.created_at >= record.created_at and (
                    replaced_by_any or (mark is None and (began is None or newer.artifact_id in marks))
                ))
            )
        )
        if not record.verified:
            if age > grace:
                reason = f"unverified for longer than grace {_describe(grace)} (age {_describe(age)})"
                lone = bool(staying) and not covers
                items.append(PlanItem(record, reason, "unverified", covers, irreplaceable=lone))
            continue
        if record.artifact_id in unreadable:
            continue
        aged = rule.max_age is not None and age > rule.max_age
        by_count = rule.keep_count is not None and len(covers) >= max(rule.keep_count, 1)
        reasons = [f"covered by keep_count {rule.keep_count}"] if by_count else []
        if aged:
            reasons.append(f"older than max_age {_describe(rule.max_age)} (age {_describe(age)})")
        if by_count or (aged and len(covers) >= AGE_KEEP_COUNT):
            needed = max(rule.keep_count, 1) if by_count else AGE_KEEP_COUNT
            items.append(PlanItem(record, "; ".join(reasons), "retention", covers[:needed], by_age=not by_count))
            continue
        if aged or (rule.keep_count is not None and len(staying) >= rule.keep_count):
            enough = [max(rule.keep_count, 1)] if rule.keep_count is not None else []
            enough += [AGE_KEEP_COUNT] if aged else []
            reason = "too few newer copies contain everything in it"
            guarded.append(PlanItem(record, reason, "retention", irreplaceable=len(staying) >= min(enough)))
        staying.append(record)
    return GroomingPlan(now, tuple(items), tuple(guarded))


@dataclass
class _Run:
    """What one ``apply`` has read, may delete and has done so far."""

    now: datetime
    preview: frozenset[ArtifactRecord]
    targets: dict[str, GroomableTarget] = field(default_factory=dict)
    # Artifact id -> _MATCH, _MISMATCH, _MISSING or why it could not be read.
    reads: dict[str, str] = field(default_factory=dict)
    allowed: dict[str, PlanItem] = field(default_factory=dict)
    # (class, location) -> the first check there that did not finish.
    failures: dict[tuple[str, str], str] = field(default_factory=dict)
    # Location -> why it is left alone for the rest of the run.
    blocked: dict[str, str] = field(default_factory=dict)
    deleted: list[PlanItem] = field(default_factory=list)
    missing: list[PlanItem] = field(default_factory=list)
    refused: list[tuple[PlanItem, str]] = field(default_factory=list)
    kept: list[PlanItem] = field(default_factory=list)
    downgraded: list[ArtifactRecord] = field(default_factory=list)
    restored: list[ArtifactRecord] = field(default_factory=list)

    def refuse(self, item: PlanItem, message: str) -> None:
        self.failures.setdefault((item.record.backup_class, item.record.location), message)
        self.refused.append((item, message))

    def result(self) -> ApplyResult:
        failed, error = self.refused[0] if self.refused else (None, None)
        by_location: dict[str, str] = {}
        for (_, location), message in self.failures.items():
            by_location.setdefault(location, message)
        return ApplyResult(
            deleted=tuple(self.deleted),
            already_missing=tuple(self.missing),
            failed=failed,
            error=error,
            not_attempted=tuple(item for item, _ in self.refused[1:]),
            failed_locations=by_location | self.blocked,
            downgraded=tuple(self.downgraded),
            restored=tuple(self.restored),
            kept_after_replan=tuple(self.kept),
        )


@dataclass
class LifecycleManager:
    catalog: ArtifactCatalog
    rules: Iterable[RetentionRule] = ()
    unverified_grace: timedelta = DEFAULT_UNVERIFIED_GRACE
    # How apply() reads a kept copy back; None means local_payload_digest,
    # which checks the local backup directory and refuses every other target.
    payload_digest: PayloadDigest | None = None
    # Contents of copies catalogued before the catalogue recorded them.
    legacy_contents: Mapping[str, frozenset[str]] = field(default_factory=dict)
    # When the History in each copy began, or None if the copy doesn't say.
    histories: Mapping[str, str | None] = field(default_factory=dict)
    # False after a settings backup: a FULL that already failed is not downloaded again for it.
    retry_fulls: bool = True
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

    def _group(self, rule: RetentionRule) -> list[ArtifactRecord]:
        return self.catalog.list(backup_class=rule.backup_class, location=rule.location)

    def _decide(self, rule: RetentionRule, now: datetime, unreadable: Collection[str] = frozenset()) -> GroomingPlan:
        records = self._group(rule)
        recorded = {r.artifact_id: r.contents for r in records if r.contents is not None}
        plan = deletion_plan(
            records,
            {**self.legacy_contents, **recorded},
            rule,
            now,
            claimed={record.artifact_id for record, _, _ in self.catalog.claimed_deletions()},
            unreadable=unreadable,
            grace=self.unverified_grace,
            histories=self.histories,
        )
        kept = self.catalog.kept_elsewhere()
        return replace(plan, items=tuple(item for item in plan.items if item.record.artifact_id not in kept))

    def plan(self, now: datetime) -> GroomingPlan:
        """A dry run that reads only the catalogue, oldest copy first."""
        now = utc(now)
        plans = [self._decide(rule, now) for rule in self.rules]
        items = sorted((item for plan in plans for item in plan.items), key=lambda item: _age_key(item.record))
        return GroomingPlan(now, tuple(items), tuple(item for plan in plans for item in plan.guarded))

    # -- applying ------------------------------------------------------------

    def apply(
        self,
        plan: GroomingPlan,
        target_resolver: TargetResolver,
        *,
        actor: str = DEFAULT_ACTOR,
        now: Callable[[], datetime] | None = None,
    ) -> ApplyResult:
        """Delete what ``plan`` lists, as far as the rule and fresh reads still allow it.

        Each location is checked first, then the copies are deleted one by one,
        oldest first. A copy that fails its check leaves the others alone, a
        transport error ends its location, and any other error while deleting ends
        the run.
        """
        clock = now or (lambda: datetime.now(timezone.utc))
        run = _Run(utc(clock()), frozenset(item.record for item in plan.items))
        for location in dict.fromkeys(item.record.location for item in plan.items):
            try:
                run.targets[location] = target_resolver(location)
                self._retry_unverified(location, run)
                for rule in self.rules:
                    if rule.location == location:
                        self._confirm(rule, run)
            except Exception as exc:  # noqa: BLE001 - reported per location, nothing there is deleted
                run.blocked[location] = describe_error(exc)
        for index, item in enumerate(plan.items):
            if not self._finish(item, run, actor, clock):
                run.refused.extend((rest, "not attempted") for rest in plan.items[index + 1 :])
                break
        return run.result()

    def _finish(self, item: PlanItem, run: _Run, actor: str, clock: Callable[[], datetime]) -> bool:
        """Delete or keep one planned copy. False when an unexpected error must end the run."""
        artifact_id, location = item.record.artifact_id, item.record.location
        group = (item.record.backup_class, location)
        read = run.reads.get(artifact_id, _MATCH)
        if location in run.blocked:
            run.refuse(item, run.blocked[location])
        elif artifact_id in run.allowed:
            try:
                self._delete(run.allowed[artifact_id], run, actor, clock)
            except Exception as exc:  # noqa: BLE001 - reported, not swallowed
                run.blocked[location] = describe_error(exc)
                run.refuse(item, run.blocked[location])
                return isinstance(exc, (ConnectionError, TimeoutError, ArchiveTransportError))
        elif item.kind == "unverified" and read != _MATCH and not (
            # Damaged or gone, and nothing newer has what it had: no later run can settle that.
            item.irreplaceable and read in (_MISMATCH, _MISSING, _STILL_BAD)
        ):
            run.refuse(item, f"{item.record.name}: {read}; no confirmed replacement.")
        elif item.kind == "retention" and group in run.failures:
            run.refuse(item, run.failures[group])
        else:
            run.kept.append(item)
        return True

    def _retry_unverified(self, location: str, run: _Run) -> None:
        """Read a few old unverified copies again, those not tried for longest first."""
        due = [
            item.record
            for rule in self.rules
            if rule.location == location
            for item in self._decide(rule, run.now).unverified_items
            if item.record in run.preview
        ]
        order = self.catalog.probe_order()
        due.sort(key=lambda record: (order.get(record.artifact_id, 0), _age_key(record)))
        if not self.retry_fulls:
            fulls = [record for record in due if record.backup_class == "full"]
            # Still reported, so a settings backup does not hide a failure it did not check.
            bad = self.catalog.failed_checks()
            run.reads.update(
                (r.artifact_id, _STILL_BAD if r.artifact_id in bad else _STILL_UNREAD)
                for r in fulls
                if r.artifact_id in order
            )
            due = [record for record in due if record not in fulls]
        for record in due[:UNVERIFIED_READS_PER_LOCATION]:
            self.catalog.record_probe(record.artifact_id)
            self._read(record, run)

    def _confirm(self, rule: RetentionRule, run: _Run) -> None:
        """Read covering copies until every planned deletion here is justified or the reads run out."""
        ready, waiting = self._justified(rule, run)
        for _ in range(KEEPER_READS_PER_GROUP):
            keeper = self._next_keeper(rule, waiting, run)
            if keeper is None:
                break
            self._read(keeper, run)
            ready, waiting = self._justified(rule, run)
        run.allowed.update((item.record.artifact_id, item) for item in ready)

        # Unverified copies that failed again are reported one by one in _finish.
        reads = [(r, run.reads[r.artifact_id]) for r in self._group(rule) if r.verified and r.artifact_id in run.reads]
        missing = [r for r, read in reads if read == _MISSING]
        if any(read == _MATCH for _, read in reads):
            # Something here is readable, so these are gone and not just out of sight.
            run.downgraded.extend(self.catalog.mark_unverified(r.artifact_id) for r in missing)
            missing = []
        unread = [read for _, read in reads if read not in (_MATCH, _MISMATCH, _MISSING)]
        if unread or missing or waiting:
            reason = unread[0] if unread else KEEPER_ALL_MISSING if missing else KEEPER_BUDGET_EXHAUSTED
            run.failures.setdefault((rule.backup_class, rule.location), str(KeeperCheckUnavailable(reason)))

    def _justified(self, rule: RetentionRule, run: _Run) -> tuple[list[PlanItem], list[PlanItem]]:
        """Decide again with what was read: the deletions that are safe now, and those awaiting a read."""
        failed = {r.artifact_id for r in self._group(rule) if run.reads.get(r.artifact_id, _MATCH) != _MATCH}
        due = [item for item in self._decide(rule, run.now, failed).items if item.record in run.preview]
        # The nightly removal of one aged copy needs one match. Several at once, or
        # one after a copy we relied on turned out bad, need the whole floor read.
        retried = {record.artifact_id for record in run.preview if not record.verified}
        for_age = AGE_KEEP_COUNT if sum(item.by_age for item in due) > 1 or failed - retried else 1
        ready: list[PlanItem] = []
        waiting: list[PlanItem] = []
        for item in due:
            if item.kind == "unverified" and run.reads.get(item.record.artifact_id) not in (_MISMATCH, _MISSING):
                continue
            matched = sum(run.reads.get(witness.artifact_id) == _MATCH for witness in item.witnesses)
            if matched >= (for_age if item.by_age else 1):
                ready.append(item)
            elif item.witnesses:
                waiting.append(item)
        return ready, waiting

    def _next_keeper(self, rule: RetentionRule, waiting: Iterable[PlanItem], run: _Run) -> ArtifactRecord | None:
        keeper = self._newest_keeper({r for item in waiting for r in item.witnesses}, run.reads.keys())
        if keeper is None:
            group = self._group(rule)
            reads = {run.reads.get(r.artifact_id) for r in group if r.verified}
            if _MISSING in reads and _MATCH not in reads:
                # Any copy that matches tells a lost file from an empty mount.
                keeper = self._newest_keeper(group, run.reads.keys())
        return keeper

    def _newest_keeper(self, records: Iterable[ArtifactRecord], tried: Collection[str]) -> ArtifactRecord | None:
        """The newest untried copy with the catalogue flag, which is not yet proof of a match."""
        return max(
            (
                r
                for r in records
                if r.verified and r.artifact_id not in tried and not self.catalog.is_deletion_claimed(r.artifact_id)
            ),
            key=_age_key,
            default=None,
        )

    def _read(self, record: ArtifactRecord, run: _Run) -> None:
        """Read one copy back and note the outcome. Connection errors end the location."""
        artifact_id = record.artifact_id
        try:
            found = (self.payload_digest or local_payload_digest)(record, run.targets[record.location])
        except FileNotFoundError:
            run.reads[artifact_id] = _MISSING
            if not record.verified:
                self.catalog.mark_unverified(artifact_id)
        except (ConnectionError, TimeoutError):
            raise
        except KeeperCheckUnavailable as exc:
            run.reads[artifact_id] = exc.reason
        except Exception:  # noqa: BLE001 - an unread copy justifies nothing
            run.reads[artifact_id] = "keeper-check-failed"
        else:
            if found == (record.size, record.sha256):
                run.reads[artifact_id] = _MATCH
                if not record.verified:
                    run.restored.append(
                        self.catalog.mark_verified(artifact_id, size=record.size, sha256=record.sha256)
                    )
            else:
                run.reads[artifact_id] = _MISMATCH
                marked = self.catalog.mark_unverified(artifact_id, mismatch=True)
                if record.verified:
                    run.downgraded.append(marked)

    def _delete(self, item: PlanItem, run: _Run, actor: str, clock: Callable[[], datetime]) -> None:
        record = item.record
        target = run.targets[record.location]
        self.catalog.claim_deletion(record, actor=actor, now=clock(), witnesses=item.witnesses)
        gone = run.reads.get(record.artifact_id) == _MISSING
        try:
            if not gone and isinstance(target, LocalDirectoryTarget):
                matched = {w.name: (w.size, w.sha256) for w in item.witnesses if run.reads.get(w.artifact_id) == _MATCH}
                gone = target.delete(record.name, keepers=matched) is False
            elif not gone:
                gone = target.delete(record.name) is False
        except FileNotFoundError:
            gone = True
        except Exception:
            self.catalog.release_deletion(record.artifact_id)
            raise
        except BaseException:
            if self._object_still_present(target, record.name):
                self.catalog.release_deletion(record.artifact_id)
            raise
        if gone and record.verified:
            # A share that is empty for a moment looks the same. The next clean-up reads this copy again, then decides.
            self.catalog.defer_deletion(record.artifact_id)
            run.kept.append(item)
            return
        reason = f"{item.kind}: {item.reason}" + ("; object was already missing" if gone else "")
        self.catalog.record_deletion(record.artifact_id, reason=reason, actor=actor, now=clock(), expected=record)
        (run.missing if gone else run.deleted).append(item)

    @staticmethod
    def _object_still_present(target: GroomableTarget, name: str) -> bool:
        """Return True only when the target confirms ``name`` is still present."""
        try:
            objects = target.list(name)
        except BaseException:
            return False
        return any(getattr(obj, "name", None) == name for obj in objects)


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
