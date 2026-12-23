"""The RAID card's own record of a drive, and the bay that shows it, on ESXi.

The card numbers its drives by its own slots. A layout's bays can carry other
numbers, so a card slot number alone never names a bay (#1981).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from app.models.domain import SlotView
from app.services.parsers import normalize_text

if TYPE_CHECKING:
    from app.services.inventory import DiskRecord

CARD_RECORD_KEY = "storcli_physical_drive"


def note_card_drive(view: SlotView, disk: DiskRecord | None) -> None:
    """Give the bay the card's record of the disk it shows; SMART is read from it.

    Also for a disk assigned by hand, and on a layout that is filled by hand
    only: the record is the disk's own and says nothing about the bay (#1980).
    """
    if disk is not None and disk.raw.get("platform") == "esxi":
        view.raw_status[CARD_RECORD_KEY] = disk.raw


def bay_of_card_drive(slots: Iterable[SlotView], disk: DiskRecord) -> int | None:
    """The bay that shows this drive of the card, or None if no bay does."""
    card_slot = disk.raw.get("storcli_controller_slot")
    for slot in slots:
        record = slot.raw_status.get(CARD_RECORD_KEY)
        if (
            isinstance(record, dict) and record.get("storcli_controller_slot") == card_slot
            and (slot.serial or None) == (disk.serial or None)
        ):
            return slot.slot
    return None


def storcli_virtual_drive_metadata(
    virtual_drives: list[dict[str, Any]],
) -> dict[tuple[str | None, str], dict[str, list[str]]]:
    metadata_by_slot: dict[tuple[str | None, str], dict[str, list[str]]] = {}
    for virtual_drive in virtual_drives:
        name = normalize_text(virtual_drive.get("name")) or (
            f"VD{virtual_drive.get('vd_id')}" if virtual_drive.get("vd_id") is not None else "Virtual Drive"
        )
        raid_level = normalize_text(virtual_drive.get("raid"))
        controller_id = normalize_text(virtual_drive.get("controller_id"))
        for physical_drive in virtual_drive.get("physical_drives") or []:
            if not isinstance(physical_drive, dict):
                continue
            slot_key = normalize_text(physical_drive.get("slot_key"))
            if not slot_key:
                continue
            physical_controller_id = (
                normalize_text(physical_drive.get("controller_id")) or controller_id
            )
            metadata = metadata_by_slot.setdefault(
                (physical_controller_id, slot_key),
                {"names": [], "raid_levels": []},
            )
            if name not in metadata["names"]:
                metadata["names"].append(name)
            if raid_level and raid_level not in metadata["raid_levels"]:
                metadata["raid_levels"].append(raid_level)
    return metadata_by_slot
