"""Compare one shelf's saved assignments with this refresh, before building any disk views."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from app.models.domain import ManualMapping, SlotView, slot_occupancy
from app.services.bay_lights import API_ROW, SERIAL_TEXT, BayReading, _other_serial, _plain, certainly_different
from app.services.parsers import normalize_lookup_keys

if TYPE_CHECKING:
    from app.services.inventory import DiskRecord, DiskResolution


@dataclass
class Bay:
    mapping: ManualMapping | None
    status: dict[str, Any]
    resolution: DiskResolution
    position: tuple[int, int]
    readings: list[BayReading]
    reported: tuple[str, ...] = ()
    reason: str = ""
    other: int | None = None
    replaced: DiskRecord | None = None

    @property
    def view_mapping(self) -> ManualMapping | None:
        # Keep the bay note, never lend the replacement the saved disk's persistent ID.
        return self.mapping.model_copy(update={"gptid": None}) if self.replaced and self.mapping else self.mapping


def decide(bays: dict[int, Bay], disks: list[DiskRecord], manual_only: bool) -> None:
    """Only replace a redundant copy. Neither a swap nor two competing corrections can lose a disk."""
    if manual_only or not any(bay.mapping for bay in bays.values()):
        return
    known = Counter(_plain(disk.serial) for disk in disks)
    clear = {}
    placed = set()
    locations = defaultdict(list)
    for slot, bay in bays.items():
        disk = bay.resolution.disk
        placed.add(_plain(disk.serial if disk else bay.status.get("serial_hint")))
        # A bare slot number can come from another shelf. It counts only where the bay has nothing better.
        readings = [r for r in bay.readings if not r.unscoped] or bay.readings
        names = {r.disk.serial for r in readings if r.disk.serial}
        hint = bay.status.get("serial_hint")
        if hint and all(_other_serial(hint, name) for name in names):  # not just the same serial cut short
            names.add(hint)
        serials = {_plain(name) for name in names}
        conflict = bay.status.get("presence_conflict") or bay.status.get("sas_address_conflict")
        key = next(iter(serials)) if len(serials) == 1 and not conflict else None
        if key and slot_occupancy(bay.status) != "empty" and all(r.disk.serial for r in readings):
            locations[key].append(slot)
            for reading in readings:
                if not reading.unscoped and reading.mapping_source not in {SERIAL_TEXT, API_ROW}:
                    clear[slot] = reading
                    break
        if bay.mapping and bay.mapping.serial:
            if len(serials) > 1 or any(_other_serial(name, bay.mapping.serial) for name in names):
                bay.reported = tuple(sorted(names))
                bay.reason = "Reported here: " + ", ".join(bay.reported) + "."
            elif disk and not disk.serial:
                bay.reason = "The disk has no serial to check against the assignment."
            elif not disk and not known[_plain(bay.mapping.serial)]:
                bay.reason = "The saved serial was not found."
        elif bay.mapping and slot in clear and (reason := reported_instead(clear[slot].disk, disk)):
            # Saved by ID or device name, which can name another disk after a restart. Both disks are read now.
            bay.reported, bay.reason = (clear[slot].disk.serial,), reason

    # An unchanged occurrence of the very same record must survive, not just a similar serial.
    changes = {}
    for slot, bay in bays.items():
        if not bay.mapping or not bay.mapping.serial:
            continue
        saved = bay.mapping.serial
        bay.other = next((n for n in locations[_plain(saved)] if n != slot), None)
        if (reading := clear.get(slot)) and (disk := bay.resolution.disk):
            key = _plain(reading.disk.serial)
            if (known[key] == 1 and locations[key] == [slot] and key not in placed
                    and _other_serial(reading.disk.serial, saved) and _plain(disk.serial) == _plain(saved)):
                changes[slot] = reading
    retained = {id(b.resolution.disk) for n, b in bays.items() if n not in changes}
    for slot, reading in changes.items():
        bay = bays[slot]
        if id(bay.resolution.disk) in retained:
            bay.replaced = bay.resolution.disk
            bay.resolution = replace(bay.resolution, disk=reading.disk, source=reading.mapping_source)


def reported_instead(reported: DiskRecord | None, shown: DiskRecord | None) -> str:
    """Name both disks if the bay reads one and the page shows another."""
    if reported is None or shown is None or not certainly_different(reported, shown):
        return ""
    return f"Reported here: {reported.serial}. This page shows {shown.serial}."


def warning_without_names(slot: SlotView) -> str:
    """The assignment warning for a redacted copy: which kind it is, and no value of any disk."""
    said = ("This bay is shown as empty, but has a saved assignment." if slot.non_identify_state == "empty" else
            "This bay reads another disk than the one assigned." if slot.raw_status.get("assignment_readings") else
            "The saved assignment doesn't match what this page shows, or couldn't be checked.")
    return f"Bay {slot.slot_label}: {said}"


def named_in_empty_bay(view: SlotView, mapping: ManualMapping | None, disk: DiskRecord | None) -> bool:
    return bool(disk is None and view.non_identify_state == "empty" and mapping
                and (mapping.serial or mapping.gptid or mapping.device_name))


def warn(warnings: list[str], view: SlotView, mapping: ManualMapping | None, disk: DiskRecord | None,
         reason: str = "") -> None:
    if not mapping:
        return
    saved = mapping.serial or mapping.gptid or mapping.device_name
    if not saved:
        return
    # Without StorCLI, ESXi can have a BMC serial on the view but no host record.
    different = (_other_serial(mapping.serial, view.serial) if mapping.serial else
                 disk and not disk.lookup_keys.intersection(normalize_lookup_keys(saved)))
    if named_in_empty_bay(view, mapping, disk):
        reason = f"This bay is shown as empty. {reason}".strip()
    if not reason and different:
        reason = f"Showing {view.serial or view.device_name or 'a different disk'}."
    if reason:
        note = f" The note was saved for {saved}." if mapping.notes else ""
        message = f"Bay {view.slot_label}: saved assignment {saved}. {reason}{note}"
        view.raw_status["assignment_warning"] = message
        view.raw_status["saved_assignment"] = mapping.model_dump(include={"serial", "device_name", "gptid", "notes"})
        warnings.append(message)


def warn_shelf(warnings: list[str], views: list[SlotView], bays: dict[int, Bay]) -> None:
    labels = {v.slot: v.slot_label for v in views}
    for view in views:
        bay = bays[view.slot]
        if bay.reported:  # Let the export redactor find even serials drawn nowhere.
            view.raw_status["assignment_readings"] = {"serials": list(bay.reported)}
        reason = bay.reason
        if bay.other is not None:
            reason += f" The saved disk is reported in bay {labels[bay.other]}."
        if bay.replaced:
            reason += f" This page shows {view.serial}."
        warn(warnings, view, bay.mapping, bay.resolution.disk, reason.strip())
