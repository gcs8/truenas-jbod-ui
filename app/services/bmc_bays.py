"""Which bays a BMC or RAID card drive list fills, and which it proves empty.

A bay is empty only when the drive list that covers it was read in full and
names no disk there. A list that was not read, or whose numbers don't fit the
layout, leaves the bay unknown, and a warning says what is missing (#1979).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any

from app.models.domain import SlotState, SlotView, slot_occupancy
from app.services.parsers import canonicalize_ssh_command
from app.services.storage_views import storage_view_is_shown

if TYPE_CHECKING:
    from app.config import StorageViewConfig
    from app.models.domain import StorageViewRuntimeSlot, StorageViewRuntimeView
    from app.services.inventory import DiskRecord
    from app.services.supermicro_bmc import BMCInventory

BMC_SLOT_HINT_REGEX = re.compile(r"^bmc-slot:(\d+)$", re.IGNORECASE)
BMC, RAID_CARD = "the BMC", "the RAID card"
BMC_UNREAD = "the BMC could not be read"
LIST_MISFIT = "the listed disks don't match this layout's bay numbers"
RAID_LIST_UNREAD = "the RAID card's disk list was not read completely"
# On the bays of a layout that the listed disks could not be placed in. They can
# still be assigned by hand, unlike the bays of a list that was not read in full.
UNPLACED_DISKS_KEY = "listed_disks_unplaced"
SHOWN_ITEMS = 12


def bmc_slot_numbers(hints: Iterable[Any]) -> list[int]:
    matches = (BMC_SLOT_HINT_REGEX.fullmatch(str(hint).strip()) for hint in hints)
    return [int(match.group(1)) for match in matches if match]


def profile_bmc_slot_numbers(profile: Any) -> dict[int, int]:
    """The BMC's number for each bay of a layout that names them."""
    return {
        slot: numbers[0]
        for slot, hints in (getattr(profile, "slot_hints", {}) or {}).items()
        if isinstance(slot, int) and isinstance(hints, list) and (numbers := bmc_slot_numbers(hints))
    }


def needs_bmc_number(profile: Any) -> bool:
    if not profile or profile.manual_mapping_only:
        return False
    hints = profile_bmc_slot_numbers(profile)
    return any(slot is not None and slot not in hints for row in profile.slot_layout for slot in row)


def numbered_bays(bays: Iterable[int], hints: dict[int, int], first: int) -> dict[int, int | None]:
    """Use rendered IDs, not screen order, printed labels or the rank of a populated bay."""
    reserved = set(hints.values())
    return {slot: hints.get(slot, None if first + slot in reserved else first + slot) for slot in bays}


def ipmi_bay_numbers(profile: Any, bays: list[int], first: int | None, inventory: BMCInventory,
                     disks: list[DiskRecord], warnings: list[str]) -> tuple[dict[int, int | None], list[DiskRecord], str | None]:
    hints, gap = profile_bmc_slot_numbers(profile), bmc_list_gap(inventory)
    if first is not None:
        numbers = numbered_bays(bays, hints, first)
        if None in numbers.values():
            warnings.append("A BMC bay number is already used by the layout. Check the layout in Admin.")
        return numbers, disks, gap

    # Old assignments and History use the rank of a populated bay, not its BMC number.
    if needs_bmc_number(profile):
        warnings.append(
            "The first BMC bay number is not confirmed. Bays can shift when you pull or add a disk. "
            "Compare the serial number before pulling a disk. "
            "Confirm the first BMC bay number in Admin when available for existing systems."
        )
    reported = sorted({disk.slot for disk in disks if isinstance(disk.slot, int)})
    if inventory.controller_read_failed and not hints.keys() >= set(bays):
        reported, gap = [], f"{gap}, so the order of the bays isn't known"
        if message := undrawn_disks_text(disk for disk in disks if disk.slot not in hints.values()):
            warnings.append(message)
        disks = [disk for disk in disks if disk.slot is None or disk.slot in hints.values()]
    elif not hints and reported and inventory.unread_controllers:
        warnings.append(f"The bay order isn't certain: {gap}. Verify against the chassis.")
    return {slot: hints.get(slot, reported[i] if i < len(reported) else None)
            for i, slot in enumerate(bays)}, disks, gap


def bmc_number_advice(profile: Any, inventory: BMCInventory) -> str:
    bays = {slot for row in profile.slot_layout for slot in row if slot is not None}
    hints = profile_bmc_slot_numbers(profile)
    reported = {drive.slot_number for drive in inventory.drives}
    if (inventory.drive_list_gap or not reported or None in reported or len(reported) != len(inventory.drives)):
        return "The BMC did not give a complete list with unique bay numbers. Check the chassis before choosing."
    fits = [first for first in (0, 1) if reported <= set(numbered_bays(bays, hints, first).values())]
    if not fits:
        return "Neither 0 nor 1 fits every reported bay. Check the layout and the BMC's numbering."
    if len(fits) == 2:
        return "Both 0 and 1 fit the reported bays. Check which number the BMC uses for the first bay."
    return f"Only {fits[0]} fits the reported bays. Confirm the first BMC bay number before saving."


def admit_bmc_bays(
    bmc_disk_records: Iterable[DiskRecord],
) -> tuple[dict[int, DiskRecord], dict[int, list[DiskRecord]]]:
    """Split BMC drives into bay numbers one drive owns and bay numbers several report.

    A bare ``bmc-slot:N`` hint names a bay number, not a controller or
    shelf, so a number reported more than once identifies no single drive.
    """
    observed: dict[int, list[DiskRecord]] = {}
    for disk in bmc_disk_records:
        if isinstance(disk.slot, int):
            observed.setdefault(disk.slot, []).append(disk)
    admitted = {slot: rows[0] for slot, rows in observed.items() if len(rows) == 1}
    ambiguous = {slot: rows for slot, rows in observed.items() if len(rows) > 1}
    return admitted, ambiguous


def record_ambiguous_bmc_bay(
    raw_slot_status: dict[str, Any], warnings: list[str], bmc_slot_number: int, rows: list[DiskRecord],
) -> None:
    # Keep every rejected observation for diagnosis, but no top-level BMC
    # coordinates: those are what make a bay offer the identify light.
    raw_slot_status["bmc_observations"] = [
        {"source": "supermicro_bmc", "serial": observed.serial,
         "controller_id": observed.raw.get("bmc_controller_id"),
         "enclosure_id": observed.raw.get("bmc_enclosure_id"), "slot": observed.slot,
         "admission": "ambiguous-bay"}
        for observed in rows
    ]
    warning = (
        f"The BMC reported {len(rows)} drives at bay number {bmc_slot_number}, so that number is ambiguous: "
        "it places no drive and offers no identify light."
    )
    if warning not in warnings:
        warnings.append(warning)


def bmc_list_gap(inventory: BMCInventory | None) -> str | None:
    """What is missing from the BMC's drive list, or None when all of it was read."""
    return BMC_UNREAD if inventory is None else inventory.drive_list_gap


def _raid_listings(ssh_commands: Iterable[str]) -> set[str]:
    return {
        command for command in map(canonicalize_ssh_command, ssh_commands)
        if re.fullmatch(r"storcli /(?:c\d+|call)/eall/sall show all J", command)
    }


def raid_list_gap(drive_lists: Mapping[str, bool], ssh_commands: Iterable[str]) -> str | None:
    """None when every StorCLI drive listing configured and run passed the parser's census check.

    A bay such a list names no disk in is then empty, as before #1218. A
    listing that failed that check or did not answer proves no absence.
    """
    complete = bool(drive_lists) and all(drive_lists.values()) and _raid_listings(ssh_commands) <= drive_lists.keys()
    return None if complete else RAID_LIST_UNREAD


def bay_list_gap(
    platform: str | None, bmc_used: bool, inventory: BMCInventory | None,
    drive_lists: Mapping[str, bool], ssh_commands: Iterable[str],
) -> str | None:
    """What is missing from the lists that cover the bays the BMC numbers.

    A BMC without a RAID controller list can't answer for a RAID card. On ESXi
    the card's own list must then be complete too, or alone if the BMC lists
    no disks at all.
    """
    ssh_commands = list(ssh_commands)
    if platform != "ipmi" and not bmc_used and inventory is None:
        return raid_list_gap(drive_lists, ssh_commands)
    gap = bmc_list_gap(inventory)
    if platform == "esxi" and inventory is not None and inventory.redfish_alone and (drive_lists or _raid_listings(ssh_commands)):
        raid_gap = raid_list_gap(drive_lists, ssh_commands)
        return raid_gap if inventory.source_details.get("simple_storage_absent") else gap or raid_gap
    return gap


def undrawn_disks_text(disks: Iterable[DiskRecord]) -> str | None:
    """Names the disks that get no bay because a RAID controller between them wasn't read."""
    names = [
        f"number {disk.slot}" + (f" (serial {disk.serial})" if disk.serial else "")
        for disk in sorted(disks, key=lambda disk: disk.slot or 0) if disk.slot is not None
    ]
    if not names:
        return None
    one = len(names) == 1
    return (
        f"{len(names)} disk{'' if one else 's'} listed by the BMC {'is' if one else 'are'} not drawn, because the list is "
        f"not complete: {_some(names)}. Check the storage page of the BMC, or choose an enclosure layout with "
        "BMC bay numbers in Admin."
    )


def mark_unread_view_bays(
    views: Iterable[StorageViewConfig], runtime_views: Iterable[StorageViewRuntimeView],
    bays: Iterable[SlotView], disks: Iterable[DiskRecord], gap: str | None, *, all_views: bool,
) -> None:
    """Saved views filled by BMC bay number: an open bay is empty only if the list behind it was complete.

    A number that only the RAID card lists proves a bay taken, but the view
    can't show which disk it is.
    """
    bays, disks, runtime_views, views = list(bays), list(disks), list(runtime_views), list(views)
    numbers = {view.id: set(bmc_slot_numbers(view.binding.device_names)) for view in views if view.enabled}
    known = set().union(*(numbers[view.id] for view in views if storage_view_is_shown(view)), *(
        bmc_slot_numbers(bay.raw_status.get("device_names") or []) or [bay.slot] for bay in bays
    ))
    shown = _shown_disks([*bays, *(slot for view in runtime_views if storage_view_is_shown(view) for slot in view.slots)])
    homeless = [disk for disk in disks if disk.slot not in known and not _is_shown(disk, shown)]
    bmc_slots = {disk.slot for disk in disks if _lister(disk) == BMC}
    raid_only = [disk for disk in disks if disk.slot not in bmc_slots]
    for view in runtime_views:
        named = numbers.get(view.id, set())
        if view.source != "inventory_binding" or not (named or all_views):
            continue
        in_view = _shown_disks(view.slots)
        reason = gap or (LIST_MISFIT if _fits_nowhere(homeless, disks, named) else None) or (
            "the RAID card lists a disk there that was not read from the BMC"
            if any(disk.slot in named and not _is_shown(disk, in_view) for disk in raid_only) else None
        )
        open_bays = [slot for slot in view.slots if slot_occupancy(slot) == "empty"]
        if reason and open_bays:
            for slot in open_bays:
                slot.presence_known, slot.state = False, SlotState.unknown.value
            view.warnings.append(f"{view.label}: {_unknown_text([slot.slot_label for slot in open_bays], reason)}")


def bays_with_disk(slots: Iterable[SlotView]) -> int:
    """Bays drawn with a disk. A BMC disk has no device name to count by (#2039)."""
    return sum(
        slot_occupancy(slot) == "present" and slot.non_identify_state != SlotState.empty.value for slot in slots
    )


def _some(items: Iterable[Any]) -> str:
    texts = [str(item) for item in items]
    more = len(texts) - SHOWN_ITEMS
    return ", ".join(texts[:SHOWN_ITEMS]) + (f" and {more} more" if more > 0 else "")


def _unknown_text(bays: list[str], reason: str) -> str:
    one = len(bays) == 1
    return (
        f"Bay{'' if one else 's'} {_some(bays)} {'is' if one else 'are'} unknown, not empty: {reason}. "
        "Check at the chassis before you pull or add a disk."
    )


def _lister(disk: DiskRecord) -> str:
    return BMC if disk.raw.get("platform") == "bmc" else RAID_CARD


def _serial(disk: DiskRecord) -> str:
    return (disk.serial or "").casefold()


def _shown_disks(slots: Iterable[SlotView | StorageViewRuntimeSlot]) -> set[str]:
    return {
        text.casefold() for slot in slots if slot_occupancy(slot) == "present"
        for text in (slot.serial, slot.device_name) if text
    }


def _is_shown(disk: DiskRecord, shown: set[str]) -> bool:
    return any(text and text.casefold() in shown for text in (disk.serial, disk.device_name))


def _fits_nowhere(homeless: Iterable[DiskRecord], disks: Iterable[DiskRecord], numbers: Iterable[int | None]) -> bool:
    """Whether a disk without a bay can be in any bay with these numbers.

    It can if it has no number, or if nothing its source lists fits here: that
    source then counts the bays in another way. What fits another layout or
    comes from another source doesn't show that this one fits (#1979).
    """
    numbers = set(numbers) - {None}
    fitting = {_lister(disk) for disk in disks if disk.slot in numbers}
    return any(disk.slot is None or _lister(disk) not in fitting for disk in homeless)


class DriveListCheck:
    """The drive list behind a layout, against the bay numbers of that layout.

    ``bay_numbers`` has every bay the list covers; None is a bay whose number
    isn't known. ``assignable`` are the records that an assignment by hand is
    matched to, if not these. ``other_disks`` come from a source that numbers its bays
    differently: they can lack a bay, but say nothing about this layout.
    """

    def __init__(
        self,
        disks: Iterable[DiskRecord],
        bay_numbers: Mapping[int, int | None],
        gap: str | None,
        *,
        proves_empty: bool = True,
        assignable: Iterable[DiskRecord] | None = None,
        other_disks: Iterable[DiskRecord] = (),
        views: Iterable[StorageViewConfig] = (),
        shown_in_view: Callable[[DiskRecord], bool] = lambda _disk: False,
    ) -> None:
        self._numbers, self._gap, self._proves_empty = bay_numbers, gap, proves_empty
        disks = list(disks)
        assignable = disks if assignable is None else list(assignable)
        self._assignable = {_serial(disk) for disk in assignable} - {""}
        self._listed = {disk.slot for disk in disks}
        known = {number for number in bay_numbers.values() if number is not None}
        known.update(number for view in views for number in bmc_slot_numbers(view.binding.device_names))
        homeless = [disk for disk in disks if disk.slot not in known and not shown_in_view(disk)]
        self.unplaceable = _fits_nowhere(homeless, [*disks, *assignable], bay_numbers.values())
        self._homeless = homeless + [disk for disk in other_disks if not shown_in_view(disk)]

    def occupancy(self, slot: int) -> bool | None:
        """False for a bay that the list proves empty, None when it can't tell."""
        number = self._numbers.get(slot)
        if not self._proves_empty or self._gap or self.unplaceable or number is None or number in self._listed:
            return None
        return False

    def settle(self, slot: int, raw_slot_status: dict[str, Any], disk: DiskRecord | None) -> None:
        """Judge the bay once its reading and its saved assignment have been tried."""
        if self.unplaceable and not self._gap:
            raw_slot_status[UNPLACED_DISKS_KEY] = True
        if disk is None:
            if raw_slot_status["present"] is None:
                raw_slot_status["present"] = self.occupancy(slot)
        elif raw_slot_status["present"] is False and any(
            disk is other or _serial(disk) == _serial(other) != "" for other in self._homeless
        ):
            # The hardware puts this disk in no bay here, so nothing contradicts the assignment.
            raw_slot_status["present"] = None

    def warn(self, views: Iterable[SlotView], warnings: list[str], *, first: int | None = None) -> None:
        views = list(views)
        shown = _shown_disks(views)
        missing: dict[str, list[DiskRecord]] = {}
        for disk in self._homeless:
            if first is not None or not _is_shown(disk, shown):
                missing.setdefault(_lister(disk), []).append(disk)
        if first is not None and (outside := missing.pop(BMC, [])):
            names = [f"{disk.serial or 'Disk without serial'} (BMC bay {disk.slot if disk.slot is not None else 'not reported'})"
                     for disk in outside]
            warnings.append(f"Not drawn: {_some(names)}. Check the layout and First BMC bay number ({first}) in Admin.")
        for lister, disks in missing.items():
            numbers = [disk.slot for disk in disks if disk.slot is not None]
            by_hand = not self._gap and all(_serial(disk) in self._assignable for disk in disks)
            if numbers:
                one = len(numbers) == 1
                warnings.append(
                    f"{len(numbers)} disk{'' if one else 's'} listed by {lister} {'fits' if one else 'fit'} no bay in this "
                    f"layout: number{'' if one else 's'} {_some(sorted(numbers))}. "
                    f"Check the enclosure layout in Admin{', or assign the bay by hand' if by_hand else ''}."
                )
            if unnumbered := len(disks) - len(numbers):
                one = unnumbered == 1
                warnings.append(
                    f"{unnumbered} disk{'' if one else 's'} listed by {lister} {'has' if one else 'have'} no bay number. "
                    f"Find {'its bay' if one else 'their bays'} at the chassis{' and assign the bay by hand' if by_hand else ''}."
                )
        reason = self._gap or (LIST_MISFIT if self.unplaceable else None)
        unread = [
            view.slot_label for view in views
            if view.slot in self._numbers and slot_occupancy(view) == "unknown"
            and "bmc_observations" not in view.raw_status
        ]
        if reason and unread:
            warnings.append(_unknown_text(unread, reason))
