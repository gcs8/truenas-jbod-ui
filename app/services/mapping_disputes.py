"""Resolve disk claims on the physical shelf before projecting a drawer (#1957)."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple, TypeVar

from app.models.domain import ManualMapping, SlotView, slot_occupancy
from app.services.parsers import normalize_lookup_keys, normalize_text
from app.services.quantastor_smart import canonical_lun

if TYPE_CHECKING:
    from app.services.inventory import DiskRecord

RecordT = TypeVar("RecordT", "DiskRecord", SlotView)


def serial_key(value: str | None) -> str:
    return (normalize_text(value) or "").casefold()


def same_serial_text(reported: str, saved: str | None, manual: DiskRecord | None, disks) -> bool:
    """Whether an unmatched reading is the saved serial with other punctuation.

    Only for that comparison. It never joins two disks (#987).
    """
    def plain(value: str | None) -> str:
        return "".join(filter(str.isalnum, serial_key(value)))

    text = plain(reported)
    return bool(text) and text == plain(manual.serial if manual else saved) and all(
        disk is manual or plain(disk.serial) != text for disk in disks)


def disk_key(disk: DiskRecord) -> str:
    # The record shows a LUN ID when the disk reports no serial. That is not a
    # serial, so it cannot contradict one.
    lun = canonical_lun(disk.serial)
    borrowed = lun and (lun == canonical_lun(disk.lunid) or (
        not disk.raw.get("serial") and lun == canonical_lun(disk.raw.get("serial_lunid"))))
    # A device is only comparable within this poll on the same node.
    return (not borrowed and serial_key(disk.serial)) or "device:" + serial_key(disk.device_name or disk.identifier or disk.lunid)


def match_manual_mapping(mapping: ManualMapping | None, records: Mapping[str, RecordT]) -> RecordT | None:
    if not mapping:
        return None
    if mapping.serial:
        # Never interpret a device-looking serial (or a substring of it) as a
        # path or model.
        record = records.get(mapping.serial.lower())
        if record and serial_key(record.serial) == serial_key(mapping.serial):
            return record
        # Older releases stored a LUN ID in the serial field. Neighbouring LUNs
        # share shifted lookup keys, so find the disk with exactly this one.
        wanted = canonical_lun(mapping.serial)
        return next((item for item in records.values() if wanted and wanted == canonical_lun(
            item.logical_unit_id if isinstance(item, SlotView) else item.lunid)), None)
    for value in (mapping.gptid, mapping.device_name):
        for key in normalize_lookup_keys(value):
            if record := records.get(key):
                return record
    return None


class Conflict(NamedTuple):
    """A contradicted assignment, remembered until the bays that showed it are read again."""
    saved: str
    places: frozenset[int]
    exact: bool  # False when only a bare slot number said so.


@dataclass(slots=True)
class DiskResolution:
    disk: DiskRecord | None
    source: str
    stale_manual_mapping: bool = False
    mapping: ManualMapping | None = None
    manual: DiskRecord | None = None
    hardware: DiskRecord | None = None
    unscoped: bool = False
    claims: dict[str, str] = field(default_factory=dict)
    status: dict[str, Any] = field(default_factory=dict)

    @property
    def was_read(self) -> bool:
        return bool(self.claims) or self.source in {"ses-empty", "ubntstorage"}

    @property
    def assigned(self) -> str:
        if self.manual:
            return disk_key(self.manual)
        if not self.mapping or self.mapping.serial:
            return serial_key(self.mapping.serial) if self.mapping else ""
        # A device or GPTID that is gone cannot describe the disk now in this bay.
        departed = self.mapping.gptid or self.mapping.device_name
        return "device:" + serial_key(departed) if departed and self.claims else ""

    @property
    def disputed_manual_mapping(self) -> bool:
        return bool(self.status.get("mapping_disputed"))

    def apply_status(self, raw: dict[str, Any]) -> None:
        if self.source != "unknown" or not raw.get("mapping_resolution_source"):
            raw["mapping_resolution_source"] = self.source
        raw["stale_manual_mapping"] = self.stale_manual_mapping
        if self.mapping and (self.status or self.stale_manual_mapping):
            raw["saved_assignment"] = self.mapping.model_dump(include={"serial", "device_name", "gptid", "notes"})
        if self.status.get("mapping_override") or self.status.get("mapping_displaced"):
            # These coordinates belong to the bay. Facts from a displaced
            # occupant do not belong to the displayed disk.
            keep = {"enclosure_id", "enclosure_label", "enclosure_name", "mapping_resolution_source",
                    "ses_targets", "ses_device", "ses_element_id", "ses_slot_number", "identify_active",
                    "bmc_controller_id", "bmc_physical_index", "bmc_slot_number", "vendor_slot_number",
                    "saved_assignment", "stale_manual_mapping", "bmc_identify_active", "bmc_enclosure_id"}
            for name in raw.keys() - keep:
                del raw[name]
            raw["present"] = True if self.disk else None
        raw.update(self.status)


def decide_shelf(bays: dict[int, DiskResolution], warnings: list[str], *, label_base: int,
                 scope: str | None, conflicts: dict) -> None:
    # A weak bare slot may be offset from the actual shelf numbering. Do not
    # let it create a second location for an already placed disk.
    placed = {k for b in bays.values() if not b.unscoped for k in b.claims}
    locations = defaultdict(set)
    assignments = defaultdict(set)
    corrections = defaultdict(set)
    agreed = defaultdict(set)
    for n, bay in bays.items():
        remembered = conflicts.get((scope, n))
        if bay.unscoped and (placed.intersection(bay.claims) or (
                remembered and remembered.exact and bay.assigned in bay.claims)):
            bay.hardware = None
            bay.claims.clear()
            if not bay.manual:
                bay.disk, bay.source = None, "unknown"
        for token in bay.claims:
            locations[token].add(n)
        key, mapping = bay.assigned, bay.mapping
        if not mapping or not key or bay.stale_manual_mapping:
            continue
        assignments[key].add(n)
        if bay.claims.keys() == {key}:
            agreed[key].add(n)
        elif (mapping.overrides_serial and bay.manual and len(bay.claims) == 1
              and serial_key(mapping.overrides_serial) in bay.claims):
            corrections[key].add(n)
    corrected = {k: next(iter(ns)) for k, ns in corrections.items()
                 if len(ns) == 1 and k not in agreed
                 and all(len(locations[t]) == 1 for n in ns for t in bays[n].claims)}

    for n, bay in bays.items():
        mapping, key = bay.mapping, bay.assigned
        address = (scope, n)
        saved = (mapping.serial or mapping.device_name or mapping.gptid) if mapping else None
        remembered = conflicts.get(address)
        if remembered and (remembered.saved != saved or bay.claims.keys() == {key}):
            del conflicts[address]
            remembered = None
        if bay.stale_manual_mapping:
            continue
        observed = next(iter(bay.claims), None) if len(bay.claims) == 1 else None
        unique = bool(observed and len(locations[observed]) == 1)
        # The saved serial is live on one device and this bay names another.
        # Also when an assignment by device name or GPTID names one that is gone.
        manual = bay.manual
        other_device = bool(bay.hardware and key not in bay.claims and (
            key.startswith("device:") if manual is None else manual is not bay.hardware and not (
                canonical_lun(manual.lunid) and canonical_lun(manual.lunid) == canonical_lun(bay.hardware.lunid))))
        if not unique:
            bay.hardware = None  # Ambiguous serials cannot select a BMC position, either.
        here = bay.claims.get(observed) if observed and not observed.startswith("device:") else None
        # The user has overruled the reading of a confirmed bay.
        other = locations[key] - {n, *corrected.values()}
        moved = any(token in corrected for token in bay.claims)
        if mapping and corrected.get(key) == n:
            conflicts.pop(address, None)
            bay.disk, bay.source = bay.manual, mapping.source
            bay.status.update(mapping_override=True, observed_disk={"serial": here}, mapping_dispute_reason=(
                f"Assignment confirmed against {here}. Clear it with Remove assignment to use the hardware reading."))
            continue
        evidence = []
        if saved and key:
            different = any(k != key and not k.startswith("device:") for k in bay.claims)
            if different and key in bay.claims and locations[key] == {n} and not moved and not remembered:
                # One of two readings agrees. That is no reason to hide the disk.
                reason = f"{', '.join(bay.claims.values())} reported here. Showing the saved assignment: {saved}."
                bay.status["mapping_dispute_reason"] = reason
                warnings.append(f"Bay {n + label_base:02d}: {reason}")
                continue
            if different:
                evidence.append(f"{', '.join(bay.claims.values())} reported here")
            elif other_device:
                evidence.append("A different disk, without a serial, reported here")
            if key not in bay.claims and other:
                evidence.append(f"{saved} reported in bay {', '.join(f'{s + label_base:02d}' for s in sorted(other))}")
            if evidence:
                places = frozenset({n} if different or other_device else other)
                conflicts[address] = Conflict(saved, places, not any(bays[m].unscoped for m in places))
            elif remembered and bay.claims:
                evidence.append("A disk without a serial reported here")
            elif remembered:
                if n not in remembered.places and all(m in bays and bays[m].was_read for m in remembered.places):
                    del conflicts[address]  # The saved disk is no longer reported in the other bay.
                else:
                    evidence.append("No new reading has resolved the previous conflict")
        if evidence and mapping:
            bay.source = "disputed"
            bay.disk = bay.hardware if unique and not moved else None
            bay.status.update(mapping_disputed=True, observed_disk={"serial": here}, mapping_override_allowed=bool(
                bay.disk and here and mapping.serial and bay.manual and key not in agreed
                and key != observed and corrections[key] <= {n}))
            reason = f"Saved assignment: {saved}. {'; '.join(evidence)}."
            if mapping.notes:
                reason += f" The saved note is for {saved}."
        elif moved or (key in corrected and not bay.claims) or (observed in agreed and not unique and not saved):
            bay.disk, bay.source = None, "unknown"
            reason = "Conflicting positions for the same disk. Verify the bay numbering."
        else:
            if mapping and bay.disk and len(assignments[key]) > 1 and not (unique and key in bay.claims and bay.disk.serial):
                if not bay.disk.serial:  # Two bays claim this serial and this disk reports none.
                    bay.mapping = mapping.model_copy(update={"serial": None})
                # Nothing tells which assignment is wrong, so do not hide the disk.
                numbers = ", ".join(f"{m + label_base:02d}" for m in sorted(assignments[key]))
                reason = f"{saved} is assigned to bays {numbers}. Check which bay holds it."
                bay.status["mapping_dispute_reason"] = reason
                warnings.append(f"Bay {n + label_base:02d}: {reason}")
            continue
        if not bay.disk and evidence and unique and here and not moved and not bay.hardware:
            # A serial-only enclosure reading establishes identity, not a SMART path.
            bay.status.update(serial_hint=here, present=True, device_hint=None, device_names=[])
        elif not bay.disk:
            bay.status["mapping_displaced"] = True
            reason += " The disk in this bay is unknown."
        bay.status["mapping_dispute_reason"] = reason
        warnings.append(f"Bay {n + label_base:02d}: {reason}")


def confirmation(slot: SlotView | None, mapping: ManualMapping, *, requested: bool = False) -> str | None:
    raw = slot.raw_status if slot else {}
    if not slot or slot_occupancy(slot) != "present" or raw.get("mapping_displaced"):
        return None
    if raw.get("mapping_disputed"):
        if not requested or not raw.get("mapping_override_allowed"):
            return None
    elif not raw.get("mapping_override"):
        return None
    if mapping.serial and serial_key(mapping.serial) == serial_key(raw["saved_assignment"]["serial"]):
        return raw["observed_disk"]["serial"]
    return None
