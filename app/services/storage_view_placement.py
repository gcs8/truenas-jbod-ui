"""Place saved-view drives in stable slots without shifting missing entries (#1956)."""

from __future__ import annotations

from collections.abc import Callable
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


def _clean_binding_tokens(values: list[str], *, device: bool = False) -> list[str]:
    result: list[str] = []
    for raw in values:
        token = (normalize_device_name(raw) or normalize_text(raw)) if device else normalize_text(raw)
        if token:
            result.append(token)
    return result


def saved_drive_slot_specs(storage_view: StorageViewConfig) -> list[SavedDriveSlotSpec]:
    binding = storage_view.binding
    serials = _clean_binding_tokens(binding.serials)
    pcie_addresses = _clean_binding_tokens(binding.pcie_addresses)
    device_names = _clean_binding_tokens(binding.device_names, device=True)
    if serials:
        count = max(len(serials), len(pcie_addresses))
        use_devices = len(device_names) == count
        return [
            SavedDriveSlotSpec(
                serial=serials[i] if i < len(serials) else None,
                pcie=pcie_addresses[i] if i < len(pcie_addresses) else None,
                device=device_names[i] if use_devices else None,
            )
            for i in range(count)
        ]
    if pcie_addresses:
        count = len(pcie_addresses)
        use_devices = len(device_names) == count
        return [
            SavedDriveSlotSpec(
                pcie=pcie_addresses[i],
                device=device_names[i] if use_devices else None,
            )
            for i in range(count)
        ]
    return [SavedDriveSlotSpec(device=device) for device in device_names]


def plan_candidate_storage_view_slots(
    storage_view: StorageViewConfig,
    available_candidates: list[dict[str, Any]],
    visible_slot_count: int,
    *,
    candidate_matches_token: Callable[[dict[str, Any], str, str], bool],
    candidate_sort_key: Callable[[dict[str, Any]], Any],
) -> list[SavedSlotPlacement]:
    """Keep each saved drive identity in its own slot; fill spare slots with pool matches."""
    specs = saved_drive_slot_specs(storage_view)
    matched: dict[int, dict[str, Any]] = {}
    used_indices: set[int] = set()

    def match_pass(
        field_name: str,
        getter: Callable[[SavedDriveSlotSpec], str | None],
        allowed: Callable[[SavedDriveSlotSpec, dict[str, Any]], bool],
    ) -> None:
        for spec_idx, spec in enumerate(specs):
            if spec_idx in matched:
                continue
            token = getter(spec)
            if not token:
                continue
            matches = [
                (cand_idx, cand)
                for cand_idx, cand in enumerate(available_candidates)
                if cand_idx not in used_indices
                and allowed(spec, cand)
                and candidate_matches_token(cand, field_name, token)
            ]
            if not matches:
                continue
            matches.sort(key=lambda item: candidate_sort_key(item[1]))
            chosen_idx, chosen = matches[0]
            used_indices.add(chosen_idx)
            matched[spec_idx] = {**chosen, "_placement_key": f"{field_name} match: {token}"}

    match_pass("serial", lambda s: s.serial, lambda _s, _c: True)
    match_pass(
        "pcie",
        lambda s: s.pcie,
        lambda s, c: s.serial is None or normalize_text(c.get("serial")) is None,
    )
    match_pass(
        "device",
        lambda s: s.device,
        lambda s, c: (
            (s.serial is None or normalize_text(c.get("serial")) is None)
            and (s.pcie is None or normalize_text(c.get("transport_address")) is None)
        ),
    )

    pool_names = _clean_binding_tokens(storage_view.binding.pool_names)
    pool_candidates: list[dict[str, Any]] = []
    if pool_names and storage_view.binding.mode != "serial":
        remaining = [
            (cand_idx, cand)
            for cand_idx, cand in enumerate(available_candidates)
            if cand_idx not in used_indices
            and any(candidate_matches_token(cand, "pool", pool_name) for pool_name in pool_names)
        ]
        remaining.sort(key=lambda item: candidate_sort_key(item[1]))
        for _cand_idx, cand in remaining:
            pool_name = normalize_text(cand.get("pool_name")) or pool_names[0]
            pool_candidates.append({**cand, "_placement_key": f"pool match: {pool_name}"})

    placements: list[SavedSlotPlacement] = []
    spare_idx = 0
    for pos in range(visible_slot_count):
        if pos < len(specs):
            cand = matched.get(pos)
            placements.append(
                SavedSlotPlacement(candidate=cand) if cand is not None else SavedSlotPlacement(missing=specs[pos])
            )
        elif spare_idx < len(pool_candidates):
            placements.append(SavedSlotPlacement(candidate=pool_candidates[spare_idx]))
            spare_idx += 1
        else:
            placements.append(SavedSlotPlacement())
    return placements


def placeholder_runtime_slot_kwargs(
    assignment_rank: int,
    missing_saved: SavedDriveSlotSpec | None,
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
    return {
        "occupied": False,
        "presence_known": False,
        "state": "unknown",
        "source": "placeholder",
        "assignment_rank": assignment_rank,
        "placement_key": f"saved {field_name} not found: {token}",
        "serial": missing_saved.serial,
        "transport_address": missing_saved.pcie,
        "device_name": missing_saved.device,
        "description": f"Saved drive {missing_saved.identity_label} not found.",
    }
