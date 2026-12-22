"""Place saved-view drives without treating independent binding lists as rows (#1956)."""

from __future__ import annotations

from collections import OrderedDict, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.config import StorageViewConfig
from app.services.parsers import normalize_device_name, normalize_text

Token = tuple[str, str]
Candidate = dict[str, Any]


@dataclass(frozen=True, slots=True)
class SavedDriveSlotSpec:
    field: str
    identity_label: str
    claimed_elsewhere: bool = False
    reserved: bool = True
    uncertain: bool = False

    def message(self, *, prefix: str = "Saved") -> str:
        if self.uncertain:
            return f"{prefix} {self.field} {self.identity_label} was not reported. Check the live drive identity."
        status = "is shown in another view" if self.claimed_elsewhere else "not found"
        return f"{prefix} drive {self.identity_label} {status}."


@dataclass(frozen=True, slots=True)
class _Seat:
    # Display order only. Never recover a disk, request target or reading from this.
    key: str | None
    tokens: tuple[Token, ...]


@dataclass(frozen=True, slots=True)
class _Match:
    candidate: Candidate
    seat: _Seat
    claimed: bool


@dataclass(slots=True)
class PlacementPlan:
    slots: list[Candidate | SavedDriveSlotSpec | None]
    warnings: list[str]
    unplaced: list[dict[str, str]]


def _bindings(view: StorageViewConfig) -> tuple[list[Token], int]:
    binding = view.binding
    pools = binding.pool_names if binding.mode != "serial" else []
    tokens: list[Token] = []
    count = 0
    if not (binding.mode == "pool" and pools):
        # The picker saves three independently deduplicated lists. Only a live
        # match establishes that a serial, address and device name go together.
        devices = dict.fromkeys(normalize_device_name(d) or d for d in binding.device_names)
        for field, values in (("serial", binding.serials), ("pcie", binding.pcie_addresses), ("device", devices)):
            count = max(count, len(values))
            tokens.extend((field, value) for value in values)
    tokens.extend(("pool", pool) for pool in pools)
    return tokens, count


def _ordered_rows(
    tokens: list[Token], saved_count: int, matches: list[_Match], previous: list[_Seat | None],
) -> list[_Match | SavedDriveSlotSpec | None]:
    by_token: dict[Token, list[_Match]] = defaultdict(list)
    covered: set[Token] = set()
    found = 0
    for match in matches:
        primary = match.seat.tokens[0]
        by_token[primary].append(match)
        covered.update(match.seat.tokens)
        if primary[0] != "pool":
            found += 1

    # If an address went unread on a known survivor, do not report that
    # address as the lost disk. Observations don't add to the live matches.
    keys = {m.seat.key for m in matches if m.seat.key}
    survivor_aliases = {token for old in previous if old and old.key in keys for token in old.tokens}
    missing = max(0, saved_count - found)
    # A partial read can account for an unmatched serial/address without
    # proving the drive is gone. Only use this qualification for drives
    # not already identified by the higher-priority field.
    unread_serial = any(not m.candidate.get("serial") and m.seat.tokens[0][0] != "pool" for m in matches)
    unread_address = any(not m.candidate.get("transport_address") and m.seat.tokens[0][0] == "device" for m in matches)
    rows: list[_Match | SavedDriveSlotSpec | None] = []
    for token in tokens:
        field, value = token
        if token in by_token:
            for match in by_token[token]:
                rows.append(SavedDriveSlotSpec(field, value, True) if match.claimed else match)
        elif token not in covered and field != "pool":
            # A serial always has a preferred position, even when another
            # disk matches its old socket. Secondary hints share one budget.
            if field == "serial" or (missing and token not in survivor_aliases):
                uncertain = (field == "serial" and unread_serial) or (field == "pcie" and unread_address)
                known_other = any(old and token in old.tokens and old.key not in keys for old in previous)
                rows.append(SavedDriveSlotSpec(field, value, reserved=bool(missing), uncertain=uncertain and not known_other))
                missing = max(0, missing - 1)
            elif len(rows) < saved_count:
                rows.append(None)
    return rows


def _overflow_identity(candidate: Candidate) -> dict[str, str]:
    # Keep identifiers structured beside the warning so the snapshot redactor
    # can mask even a pool disk that has no slot and no saved serial.
    if serial := normalize_text(candidate.get("serial")):
        return {"serial": serial}
    if names := candidate.get("device_names"):
        return {"device_name": names[0]}
    if address := normalize_text(candidate.get("transport_address")):
        return {"transport_address": address}
    return {"serial_hint": candidate["candidate_id"]}


class SavedViewPlacement:
    """Remember only observed display order, per inventory service and view.

    Pool membership and flat saved values alone cannot reconstruct a previous
    ordering. Hints never admit candidates or change their identity. A stale
    snapshot (e.g. a delayed export) must not replace newer observations.
    """

    def __init__(self) -> None:
        self._orders: OrderedDict[tuple, tuple[datetime, list[_Seat | None]]] = OrderedDict()

    def plan(
        self, view: StorageViewConfig, candidates: list[Candidate], claimed_ids: set[str], labels: list[str],
        *, target: str | None, generated_at: datetime,
        identity_key: Callable[[Candidate], str | None],
        matches_token: Callable[[Candidate, str, str], bool],
        sort_key: Callable[[Candidate], Any],
    ) -> PlacementPlan:
        tokens, saved_count = _bindings(view)
        count = len(labels)
        scope = (view.id, target, view.template_id, count, tuple(tokens))
        stamp, previous = self._orders.get(scope, (generated_at, [None] * count))
        if generated_at < stamp:
            previous = [None] * count

        matches = []
        for candidate in sorted(candidates, key=sort_key):
            hits = tuple(token for token in tokens if matches_token(candidate, *token))
            if not hits:
                continue
            key = identity_key(candidate)
            claimed = key in claimed_ids
            field, value = hits[0]
            if claimed and field == "pool":
                continue
            placed = {**candidate, "_placement_key": f"{field} match: {value}"}
            matches.append(_Match(placed, _Seat(key, hits), claimed))

        rows = _ordered_rows(tokens, saved_count, matches, previous)
        live = {i: row for i, row in enumerate(rows) if isinstance(row, _Match)}
        seated: dict[int, _Match] = {}
        free = set(range(count))

        # Keep survivors before considering replacements. A changed name
        # must not steal a survivor's position. Never use a pool as an alias.
        for field in ("identity", "serial", "pcie", "device"):
            for rank, match in list(live.items()):
                choices = []
                for index in free:
                    old = previous[index]
                    if not old:
                        continue
                    if field == "identity":
                        compatible = old.key and old.key == match.seat.key
                    else:
                        compatible = any(t[0] == field and t in old.tokens for t in match.seat.tokens)
                    if compatible:
                        choices.append(index)
                if len(choices) == 1:
                    index = choices[0]
                    seated[index] = live.pop(rank)
                    free.remove(index)

        # Keep the natural ranks of saved matches. Secondary matches
        # beyond the saved count may be replacements; use unfilled ranks
        # before appending them. A pure pool match prefers a spare.
        for rank, match in list(live.items()):
            if rank in free and rank < saved_count:
                seated[rank] = live.pop(rank)
                free.remove(rank)

        def priority(i: int) -> tuple[int, int]:
            row = rows[i] if i < len(rows) else None
            if isinstance(row, SavedDriveSlotSpec):
                if row.claimed_elsewhere:
                    return 3, i
                if row.reserved:
                    return (1 if previous[i] else 2), i
            # An unmatched value without a missing-drive reservation can
            # belong to a drive found by another name. Use this gap first.
            return (0 if i < saved_count else 1), i

        for index, rank in zip(sorted(free, key=priority), list(live)):
            seated[index] = live.pop(rank)

        warnings: list[str] = []
        slots: list[Candidate | SavedDriveSlotSpec | None] = [None] * count
        remembered = previous.copy()
        for index, match in seated.items():
            slots[index] = match.candidate
            old = previous[index]
            # An incomplete read must not erase the association needed by
            # the next refresh. Do not carry evidence across a replacement.
            if old and old.key and old.key == match.seat.key:
                fields = {field for field, _ in match.seat.tokens}
                retained = tuple(t for t in old.tokens if t[0] not in fields and t[0] in {"pcie", "device"})
                remembered[index] = _Seat(old.key, match.seat.tokens + retained)
            else:
                remembered[index] = match.seat
        # Reassign the budget after seating: a replacement may occupy the
        # first missing serial's rank while a later serial still needs a gap.
        vacancies = sum(isinstance(r, SavedDriveSlotSpec) and r.reserved and not r.claimed_elsewhere for r in rows)
        for index, row in enumerate(rows):
            if not isinstance(row, SavedDriveSlotSpec):
                continue
            label = f" ({labels[index]})" if index < count else ""
            message = row.message(prefix="saved")
            if not row.claimed_elsewhere and not vacancies and index not in seated:
                # A live match used another field and kept its observed
                # position. Never invent an extra missing-drive slot.
                message = f"saved serial {row.identity_label} was not reported. Verify the live identities."
                label = ""
            elif index < count and index not in seated:
                slots[index] = row
                if not row.claimed_elsewhere:
                    vacancies -= 1
            elif index in seated:
                current = seated[index].candidate
                if row.uncertain or (not row.claimed_elsewhere and (row.field != "serial" or not current.get("serial"))):
                    message = f"saved {row.field} {row.identity_label} was not reported. Check the live drive identity."
                else:
                    message += " This slot now shows a different live drive."
            warnings.append(f"{view.label}{label}: {message}")

        unplaced = [_overflow_identity(match.candidate) for match in live.values()]
        if sum(isinstance(r, SavedDriveSlotSpec) and not r.claimed_elsewhere for r in rows) > 1 and any(
            isinstance(rows[i], SavedDriveSlotSpec) for i in seated if i < len(rows)
        ):
            warnings.append(f"{view.label}: the saved values cannot identify which drive used each socket. Verify the live drives.")
        if unplaced:
            names = ", ".join(next(iter(item.values())) for item in unplaced)
            warnings.append(f"{view.label}: no free slots. Live drives not shown: {names}.")
        if generated_at >= stamp:
            self._orders[scope] = generated_at, remembered
            self._orders.move_to_end(scope)
            if len(self._orders) > 256:
                self._orders.popitem(last=False)
        return PlacementPlan(slots, warnings, unplaced)


def placeholder_runtime_slot_kwargs(assignment_rank: int, missing: SavedDriveSlotSpec | None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "occupied": False, "state": "empty", "source": "placeholder",
        "assignment_rank": assignment_rank, "placement_key": f"layout slot {assignment_rank}",
    }
    if missing:
        key = {"serial": "serial", "pcie": "transport_address", "device": "device_name"}[missing.field]
        result.update(presence_known=False, state="unknown", description=missing.message(), placement_key=missing.message())
        result[key] = missing.identity_label
    return result