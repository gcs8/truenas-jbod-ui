"""Place saved-view drives in stable slots without shifting missing entries (#1956)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from app.config import StorageViewConfig
from app.services.parsers import normalize_device_name, normalize_text


@dataclass(frozen=True, slots=True)
class SavedDriveSlotSpec:
    serial: str | None = None
    pcie: str | None = None
    device: str | None = None

    @property
    def primary_field_and_token(self) -> tuple[str, str]:
        if self.serial:
            return ("serial", self.serial)
        if self.pcie:
            return ("pcie", self.pcie)
        if self.device:
            return ("device", self.device)
        return ("saved", "")

    @property
    def identity_label(self) -> str:
        return self.serial or self.pcie or self.device or ""


@dataclass(frozen=True, slots=True)
class SavedSlotPlacement:
    candidate: dict[str, Any] | None = None
    missing: SavedDriveSlotSpec | None = None
    claimed_elsewhere: bool = False


def _spec_for_token(field_name: str, token: str) -> SavedDriveSlotSpec:
    if field_name == "serial":
        return SavedDriveSlotSpec(serial=token)
    if field_name == "pcie":
        return SavedDriveSlotSpec(pcie=token)
    if field_name == "device":
        return SavedDriveSlotSpec(device=token)
    return SavedDriveSlotSpec()


def _clean_binding_tokens(values: list[str], *, device: bool = False) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in values:
        token = (normalize_device_name(raw) or normalize_text(raw)) if device else normalize_text(raw)
        if token and token not in seen:
            seen.add(token)
            result.append(token)
    return result


def plan_candidate_storage_view_slots(
    storage_view: StorageViewConfig,
    available_candidates: list[dict[str, Any]],
    visible_slot_count: int,
    *,
    candidate_matches_token: Callable[[dict[str, Any], str, str], bool],
    candidate_sort_key: Callable[[dict[str, Any]], Any],
    claimed_candidates: Sequence[dict[str, Any]] = (),
) -> list[SavedSlotPlacement]:
    """Match live drives against all saved tokens first, joining aliases without positional zipping."""
    binding = storage_view.binding
    pool_names = _clean_binding_tokens(binding.pool_names)
    named_pool_only = binding.mode == "pool" and bool(pool_names)

    saved_tokens: list[tuple[str, str]] = []
    if not named_pool_only:
        saved_tokens.extend(("serial", token) for token in _clean_binding_tokens(binding.serials))
        saved_tokens.extend(("pcie", token) for token in _clean_binding_tokens(binding.pcie_addresses))
        saved_tokens.extend(("device", token) for token in _clean_binding_tokens(binding.device_names, device=True))

    used_available: set[int] = set()
    matched_tokens: set[int] = set()
    live_by_token: dict[int, list[dict[str, Any]]] = {}
    for cand_idx, cand in enumerate(available_candidates):
        hits = [
            tok_idx
            for tok_idx, (field_name, token) in enumerate(saved_tokens)
            if candidate_matches_token(cand, field_name, token)
        ]
        if not hits:
            continue
        used_available.add(cand_idx)
        matched_tokens.update(hits)
        first_idx = hits[0]
        field_name, token = saved_tokens[first_idx]
        live_by_token.setdefault(first_idx, []).append({**cand, "_placement_key": f"{field_name} match: {token}"})
    for entries in live_by_token.values():
        entries.sort(key=candidate_sort_key)

    claimed_tokens_handled: set[int] = set()
    claimed_by_token: dict[int, SavedDriveSlotSpec] = {}
    for cand in claimed_candidates:
        hits = [
            tok_idx
            for tok_idx, (field_name, token) in enumerate(saved_tokens)
            if tok_idx not in matched_tokens
            and tok_idx not in claimed_tokens_handled
            and candidate_matches_token(cand, field_name, token)
        ]
        if not hits:
            continue
        claimed_tokens_handled.update(hits)
        first_idx = hits[0]
        field_name, token = saved_tokens[first_idx]
        claimed_by_token[first_idx] = _spec_for_token(field_name, token)

    ordered_placements: list[SavedSlotPlacement] = []
    for tok_idx, (field_name, token) in enumerate(saved_tokens):
        if tok_idx in live_by_token:
            ordered_placements.extend(SavedSlotPlacement(candidate=c) for c in live_by_token[tok_idx])
        elif tok_idx in matched_tokens:
            continue
        elif tok_idx in claimed_by_token:
            ordered_placements.append(SavedSlotPlacement(missing=claimed_by_token[tok_idx], claimed_elsewhere=True))
        elif tok_idx in claimed_tokens_handled:
            continue
        else:
            ordered_placements.append(SavedSlotPlacement(missing=_spec_for_token(field_name, token)))

    if pool_names and binding.mode != "serial":
        for pool_name in pool_names:
            pool_matches = [
                (cand_idx, cand)
                for cand_idx, cand in enumerate(available_candidates)
                if cand_idx not in used_available
                and candidate_matches_token(cand, "pool", pool_name)
            ]
            pool_matches.sort(key=lambda item: candidate_sort_key(item[1]))
            for cand_idx, cand in pool_matches:
                used_available.add(cand_idx)
                ordered_placements.append(
                    SavedSlotPlacement(candidate={**cand, "_placement_key": f"pool match: {pool_name}"})
                )

    leftover = [cand for cand_idx, cand in enumerate(available_candidates) if cand_idx not in used_available]
    if leftover:
        leftover.sort(key=candidate_sort_key)
        ordered_placements.extend(
            SavedSlotPlacement(candidate={**cand, "_placement_key": "fallback inventory order"})
            for cand in leftover
        )

    while (
        len(ordered_placements) > visible_slot_count
        and any(p.candidate is not None for p in ordered_placements[visible_slot_count:])
        and any(p.missing is not None and p.missing.serial for p in ordered_placements[:visible_slot_count])
    ):
        drop_idx = next(
            (
                idx
                for idx in range(visible_slot_count - 1, -1, -1)
                if ordered_placements[idx].missing is not None and ordered_placements[idx].missing.serial is None
            ),
            None,
        )
        if drop_idx is None:
            break
        ordered_placements.pop(drop_idx)

    placements = ordered_placements[:visible_slot_count]
    while len(placements) < visible_slot_count:
        placements.append(SavedSlotPlacement())
    return placements


def missing_saved_warning(view_label: str, slot_label: str, placement: SavedSlotPlacement) -> str | None:
    if placement.missing is None:
        return None
    if placement.claimed_elsewhere:
        return f"{view_label} ({slot_label}): saved drive {placement.missing.identity_label} is shown in another view."
    return f"{view_label} ({slot_label}): saved drive {placement.missing.identity_label} not found."


def placeholder_runtime_slot_kwargs(
    assignment_rank: int,
    missing_saved: SavedDriveSlotSpec | None,
    *,
    claimed_elsewhere: bool = False,
) -> dict[str, Any]:
    if missing_saved is None:
        return {
            "occupied": False,
            "state": "empty",
            "source": "placeholder",
            "assignment_rank": assignment_rank,
            "placement_key": f"layout slot {assignment_rank}",
        }
    field_name, token = missing_saved.primary_field_and_token
    if claimed_elsewhere:
        placement_key = f"saved {field_name} shown in another view: {token}"
        description = f"Saved drive {missing_saved.identity_label} is shown in another view."
    else:
        placement_key = f"saved {field_name} not found: {token}"
        description = f"Saved drive {missing_saved.identity_label} not found."
    return {
        "occupied": False,
        "presence_known": False,
        "state": "unknown",
        "source": "placeholder",
        "assignment_rank": assignment_rank,
        "placement_key": placement_key,
        "serial": missing_saved.serial,
        "transport_address": missing_saved.pcie,
        "device_name": missing_saved.device,
        "description": description,
    }
