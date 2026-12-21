from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.services.parsers import normalize_device_name, normalize_text

from app.config import (
    StorageViewBindingConfig,
    StorageViewConfig,
    StorageViewLayoutOverridesConfig,
    StorageViewRenderConfig,
    SystemConfig,
)
from app.services.profile_registry import (
    ESXI_AOC_SLG4_2H8M2_PROFILE_ID,
    SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID,
    UNIFI_UNVR_FRONT_4_PROFILE_ID,
    UNIFI_UNVR_PRO_FRONT_7_PROFILE_ID,
)
from app.services.storage_view_templates import build_sequential_layout, get_storage_view_template

if TYPE_CHECKING:
    from app.models.domain import EnclosureProfileView
    from app.services.profile_registry import ProfileRegistry


UNIFI_EMBEDDED_BOOT_MEDIA_PROFILE_IDS = {
    UNIFI_UNVR_FRONT_4_PROFILE_ID,
    UNIFI_UNVR_PRO_FRONT_7_PROFILE_ID,
}


def _build_inferred_esxi_aoc_view() -> StorageViewConfig:
    return StorageViewConfig(
        id="aoc-slg4-2h8m2",
        label="AOC-SLG4-2H8M2",
        kind="nvme_carrier",
        template_id="aoc-slg4-2h8m2-2",
        enabled=True,
        order=20,
        render=StorageViewRenderConfig(
            show_in_main_ui=False,
            show_in_admin_ui=True,
            default_collapsed=False,
        ),
        binding=StorageViewBindingConfig(
            mode="hybrid",
            pcie_addresses=["C0 x4", "C1 x4"],
            device_names=["13:0", "13:1"],
        ),
        layout_overrides=StorageViewLayoutOverridesConfig(
            slot_sizes={0: "2280", 1: "2280"},
        ),
    )


def _build_inferred_unifi_boot_media_view() -> StorageViewConfig:
    return StorageViewConfig(
        id="embedded-boot-media",
        label="Embedded Boot Media",
        kind="boot_devices",
        template_id="embedded-boot-media-1",
        enabled=True,
        order=30,
        render=StorageViewRenderConfig(
            show_in_main_ui=True,
            show_in_admin_ui=True,
            default_collapsed=True,
        ),
        binding=StorageViewBindingConfig(
            mode="auto",
            device_names=["boot"],
        ),
    )


def _build_inferred_fattwin_rear_view() -> StorageViewConfig:
    return StorageViewConfig(
        id="fat-twin-rear",
        label="Rear 2 Bay",
        kind="manual",
        template_id="fat-twin-rear-2",
        enabled=True,
        order=30,
        render=StorageViewRenderConfig(
            show_in_main_ui=True,
            show_in_admin_ui=True,
            default_collapsed=True,
        ),
        binding=StorageViewBindingConfig(
            mode="hybrid",
            device_names=["bmc-slot:6", "bmc-slot:7"],
        ),
    )


def resolve_system_storage_views(
    system: SystemConfig,
    profile_registry: "ProfileRegistry | None" = None,
    inferred_profile_id: str | None = None,
) -> list[StorageViewConfig]:
    stored_views = list(system.storage_views)
    selected_profile_id = inferred_profile_id or (profile_registry.select_profile_id(system) if profile_registry else None)
    if not stored_views and system.auto_storage_views and selected_profile_id:
        # The generated chassis view carries no layout of its own: it draws
        # whatever layout the system resolves to at render time, so a later
        # Chassis layout choice still reaches it (#953).
        stored_views = [
            StorageViewConfig(
                id="primary-chassis",
                label="Primary Chassis",
                kind="ses_enclosure",
                template_id="ses-auto",
                profile_id=None,
                enabled=True,
                order=10,
                render=StorageViewRenderConfig(
                    show_in_main_ui=True,
                    show_in_admin_ui=True,
                    default_collapsed=False,
                ),
                binding=StorageViewBindingConfig(mode="auto"),
            )
        ]
        if selected_profile_id in UNIFI_EMBEDDED_BOOT_MEDIA_PROFILE_IDS:
            stored_views.append(_build_inferred_unifi_boot_media_view())
        if selected_profile_id == ESXI_AOC_SLG4_2H8M2_PROFILE_ID:
            stored_views.append(_build_inferred_esxi_aoc_view())
        if selected_profile_id == SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID:
            stored_views.append(_build_inferred_fattwin_rear_view())

    return sorted(
        stored_views,
        key=lambda item: (item.order, item.label.lower(), item.id),
    )


def system_storage_views_are_generated(system: SystemConfig) -> bool:
    """True when the views resolve_system_storage_views returns are generated, not saved."""
    return not system.storage_views


def storage_view_profile_is_pinned(
    storage_view: StorageViewConfig,
    profile_registry: "ProfileRegistry | None" = None,
) -> bool:
    """True when a chassis view draws its own saved layout instead of the system's."""
    if storage_view.kind != "ses_enclosure" or not storage_view.profile_id:
        return False
    return profile_registry is None or profile_registry.get(storage_view.profile_id) is not None


def resolve_storage_view_profile(
    storage_view: StorageViewConfig,
    *,
    profile_registry: "ProfileRegistry | None" = None,
    selected_profile: "EnclosureProfileView | None" = None,
) -> "EnclosureProfileView | None":
    if storage_view.kind != "ses_enclosure":
        return None
    if profile_registry and storage_view.profile_id:
        resolved = profile_registry.get(storage_view.profile_id)
        if resolved is not None:
            return resolved
    return selected_profile


def build_storage_view_rows(
    storage_view: StorageViewConfig,
    *,
    selected_profile: "EnclosureProfileView | None" = None,
) -> list[list[int | None]]:
    template = get_storage_view_template(storage_view.template_id)
    if storage_view.kind == "ses_enclosure" and selected_profile and selected_profile.slot_layout:
        return selected_profile.slot_layout
    if template and template.slot_layout:
        return template.slot_layout
    return build_sequential_layout(
        template.rows if template else 1,
        template.columns if template else 1,
        template.slot_count if template else 1,
    )


def ordered_storage_view_slot_indices(
    storage_view: StorageViewConfig,
    *,
    selected_profile: "EnclosureProfileView | None" = None,
) -> list[int]:
    layout_rows = build_storage_view_rows(storage_view, selected_profile=selected_profile)
    visible_slots = [
        int(slot_value)
        for row in layout_rows
        for slot_value in row
        if isinstance(slot_value, int)
    ]
    if storage_view.kind == "ses_enclosure":
        return visible_slots
    return sorted(set(visible_slots))


def storage_view_slot_label(
    storage_view: StorageViewConfig,
    slot_value: int,
    *,
    selected_profile: "EnclosureProfileView | None" = None,
) -> str:
    template = get_storage_view_template(storage_view.template_id)
    overrides = storage_view.layout_overrides.slot_labels if storage_view.layout_overrides else {}
    if slot_value in overrides:
        return overrides[slot_value]
    if template and slot_value in template.default_slot_labels:
        return template.default_slot_labels[slot_value]
    if storage_view.kind == "ses_enclosure" and selected_profile:
        # Live SES slots label as `slot + slot_number_base` (the Dell MD1280
        # silk-screens bays 1-based while SES stays 0-based). The storage-view
        # fallback used to ignore the base and print 0-based labels next to
        # the live 1-based ones (issue #186).
        label_base = selected_profile.slot_number_base
        if not isinstance(label_base, int):
            label_base = 0
        return f"{slot_value + label_base:02d}"
    return f"Slot {slot_value + 1}"


def storage_view_slot_size(
    storage_view: StorageViewConfig,
    slot_value: int,
) -> str | None:
    overrides = storage_view.layout_overrides.slot_sizes if storage_view.layout_overrides else {}
    return overrides.get(slot_value)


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

    def match_pass(field_name: str, getter: Callable[[SavedDriveSlotSpec], str | None], allowed: Callable[[SavedDriveSlotSpec, dict[str, Any]], bool]) -> None:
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
