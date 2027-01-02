from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from app.config import (
    StorageViewBindingConfig,
    StorageViewConfig,
    StorageViewLayoutOverridesConfig,
    StorageViewRenderConfig,
    SystemConfig,
)
from app.models.domain import EnclosureOption
from app.services.profile_registry import (
    ESXI_AOC_SLG4_2H8M2_PROFILE_ID,
    SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID,
    UNIFI_UNVR_FRONT_4_PROFILE_ID,
    UNIFI_UNVR_PRO_FRONT_7_PROFILE_ID,
)
from app.services.storage_view_templates import build_sequential_layout, get_storage_view_template

if TYPE_CHECKING:
    from app.models.domain import EnclosureProfileView, StorageViewRuntimeView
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


def storage_view_is_shown(view: "StorageViewConfig | StorageViewRuntimeView") -> bool:
    """True when the main page lists this view."""
    return bool(view.enabled) and view.render.show_in_main_ui is not False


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


def printed_bay_number(slot: int, layout_first_number: Any, site_first_number: int) -> str:
    """The number a person reads on a bay (#2061). Every printed bay number comes from here.

    A layout can say what its first bay is printed as (the Dell MD1280 prints 1
    while SES counts from 0). Otherwise the site-wide setting applies. The slot
    itself never changes.
    """
    first = layout_first_number if isinstance(layout_first_number, int) else site_first_number
    return f"{slot + first:02d}"


def printed_bay_of_shelf(
    profile_registry: "ProfileRegistry",
    system: SystemConfig,
    slot: int,
    enclosure_id: str | None,
    options: Mapping[str, EnclosureOption],
    *,
    guess: bool = False,
) -> str | None:
    """The printed number of a bay of a shelf that isn't the one being drawn.

    ``options`` are the shelves the system has reported, if any. Without
    ``guess``, None for another shelf unless its own setting or its id names a
    layout. The system's default layout proves nothing for it: the shelf may be
    detected with a layout of its own (#2073).
    """
    key = enclosure_id or ""
    option = options.get(key)
    if key.startswith(("storage-view:", "virtual-system:")) or (option is not None and option.kind != "physical"):
        # A disk without a bay: the page counts these from 1.
        return f"{slot + 1:02d}" if guess else None
    if option is None:
        # The id of one drawer of a shelf, or of a chassis known only by its layout, ends in the layout's id.
        named = profile_registry.get(key.rpartition("::")[2])
        option = EnclosureOption(id=key, label=key, profile_id=named.id if named else None)
        configured = (system.enclosure_profiles or {}).get(key) or option.profile_id
        if not guess and profile_registry.get(configured) is None:
            return None
    profile = profile_registry.resolve_for_enclosure(system, option)
    return printed_bay_number(
        slot, profile.slot_number_base if profile else None, profile_registry.settings.layout.slot_number_base
    )


def number_history_homes(
    payload: dict[str, Any],
    printed_bay: Callable[[str, int, str], str | None],
) -> dict[str, Any]:
    """Name a followed disk's bays by the numbers they print now (#2061, #2007); unknown shelves keep stored labels."""
    disk_history = payload.get("disk_history")
    if not isinstance(disk_history, dict):
        return payload

    def renumber(home: Any) -> Any:
        if not isinstance(home, dict) or not home.get("enclosure_id") or type(home.get("slot")) is not int:
            return home
        printed = printed_bay(str(home.get("system_id")), home["slot"], home["enclosure_id"])
        return {**home, "slot_label": printed} if printed is not None else home

    homes, current = disk_history.get("homes"), disk_history.get("current_home")
    return {**payload, "disk_history": {
        **disk_history,
        **({"homes": [renumber(h) for h in homes]} if isinstance(homes, list) else {}),
        **({"current_home": renumber(current)} if isinstance(current, dict) else {}),
    }}


def storage_view_slot_label(
    storage_view: StorageViewConfig,
    slot_value: int,
    *,
    selected_profile: "EnclosureProfileView | None" = None,
    default_slot_number_base: int = 0,
) -> str:
    template = get_storage_view_template(storage_view.template_id)
    overrides = storage_view.layout_overrides.slot_labels if storage_view.layout_overrides else {}
    if slot_value in overrides:
        return overrides[slot_value]
    if template and slot_value in template.default_slot_labels:
        return template.default_slot_labels[slot_value]
    if storage_view.kind == "ses_enclosure" and selected_profile:
        return printed_bay_number(slot_value, selected_profile.slot_number_base, default_slot_number_base)
    return f"Slot {slot_value + 1}"


def storage_view_slot_size(
    storage_view: StorageViewConfig,
    slot_value: int,
) -> str | None:
    overrides = storage_view.layout_overrides.slot_sizes if storage_view.layout_overrides else {}
    return overrides.get(slot_value)
