"""Resolve disk claims on the physical shelf before projecting a drawer (#1957)."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

from app.models.domain import ManualMapping, SlotView, slot_occupancy
from app.services.parsers import (
    extract_enclosure_slot_candidates, extract_enclosure_slot_count, normalize_device_name,
    normalize_hex_identifier, normalize_lookup_keys, normalize_text,
)
from app.services.quantastor_smart import canonical_lun

if TYPE_CHECKING:
    from app.services.inventory import DiskRecord

RecordT = TypeVar("RecordT", "DiskRecord", SlotView)


def serial_key(value: str | None) -> str:
    return (normalize_text(value) or "").casefold()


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


def shelf_id(value: str) -> str:
    return value.strip().casefold().removeprefix("0x")


def ses_shelves(ssh, by_key, by_sas) -> dict[str, set[str]]:
    named = defaultdict(set)
    for shelf in ssh.ses_enclosures:
        disks = named[shelf_id(shelf.enclosure_id or "")]
        for bay in shelf.slots.values():
            if slot_occupancy(bay) != "empty":
                # SATA disks behind one expander can share a degraded address.
                sas = None if bay.sas_address_degraded else normalize_hex_identifier(bay.sas_address)
                records = [by_key.get(serial_key(normalize_device_name(name))) for name in bay.device_names]
                disks.update(disk_key(disk) for disk in [*records, by_sas.get(sas)] if disk)
    return named


def api_shelves(rows, by_key, api_base) -> dict[str, set[str]]:
    named = defaultdict(set)
    for row in rows:
        disks = named[shelf_id(str(row.get("id") or ""))]
        count = extract_enclosure_slot_count(row, api_base) or 0
        for bay in extract_enclosure_slot_candidates([row], None, count, api_base)[0].values():
            status = f"{bay['status']} {bay['value']} {bay['value_raw']}".lower()
            disk = by_key.get(serial_key(bay["device_hint"]))
            if disk and not any(word in status for word in ("not installed", "empty", "absent")):
                disks.add(disk_key(disk))
    return named


def other_shelves(here: set[str], *sources: Mapping[str, set[str]]) -> list[set[str]]:
    """Only a source that also names this shelf can say that another one is different.

    An entry that shares a disk with this shelf can be a second view of it.
    """
    foreign = []
    for named in sources:
        mine = {key for shelf in here & named.keys() for key in named[shelf]}
        if here & named.keys():
            foreign += [disks for shelf, disks in named.items() if shelf and shelf not in here and mine.isdisjoint(disks)]
    return foreign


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
    def assigned(self) -> str:
        if self.manual:
            return disk_key(self.manual)
        if not self.mapping or self.mapping.serial or self.mapping.gptid:
            return serial_key(self.mapping.serial) if self.mapping else ""
        # A device name that is gone cannot describe the disk now in this bay.
        return "device:" + serial_key(self.mapping.device_name) if self.mapping.device_name and self.claims else ""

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
                 scope: str | None, conflicts: dict, foreign: Iterable[set[str]] = ()) -> None:
    # A weak bare slot may be offset from the actual shelf numbering. Do not
    # let it create a second location for an already placed disk.
    placed = {k for b in bays.values() if not b.unscoped for k in b.claims}
    # If it shares a disk with this shelf, it can be a second view of it.
    own = {k for b in bays.values() for k in b.claims}
    elsewhere = {k for disks in foreign if disks.isdisjoint(own) for k in disks}
    locations = defaultdict(set)
    assignments = defaultdict(set)
    corrections = defaultdict(set)
    agreed = defaultdict(set)
    for n, bay in bays.items():
        if bay.unscoped and (placed.intersection(bay.claims) or ((scope, n) in conflicts and bay.assigned in bay.claims)):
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
        elif (mapping.overrides_serial and bay.manual and not bay.unscoped and len(bay.claims) == 1
              and serial_key(mapping.overrides_serial) in bay.claims):
            corrections[key].add(n)
    corrected = {k: next(iter(ns)) for k, ns in corrections.items()
                 if len(ns) == 1 and k not in agreed
                 and all(len(locations[t]) == 1 for n in ns for t in bays[n].claims)}

    for n, bay in bays.items():
        mapping, key = bay.mapping, bay.assigned
        address = (scope, n)
        saved = (mapping.serial or mapping.device_name or mapping.gptid) if mapping else None
        if not saved or conflicts.get(address) != saved or (not bay.unscoped and bay.claims.keys() == {key}):
            conflicts.pop(address, None)
        if bay.stale_manual_mapping:
            continue
        observed = next(iter(bay.claims), None) if len(bay.claims) == 1 else None
        unique = bool(observed and len(locations[observed]) == 1)
        # The saved serial is live on one device and this bay names another.
        # Also when an assignment by device name alone names one that is gone.
        manual = bay.manual
        other_device = bool(bay.hardware and key not in bay.claims and (
            key.startswith("device:") if manual is None else manual is not bay.hardware and not (
                canonical_lun(manual.lunid) and canonical_lun(manual.lunid) == canonical_lun(bay.hardware.lunid))))
        if not unique:
            bay.hardware = None  # Ambiguous serials cannot select a BMC position, either.
        here = bay.claims.get(observed) if observed and not observed.startswith("device:") else None
        other = locations[key] - {n}
        moved = any(token in corrected for token in bay.claims)
        if mapping and corrected.get(key) == n:
            conflicts[address] = saved
            bay.disk, bay.source = bay.manual, mapping.source
            bay.status.update(mapping_override=True, observed_disk={"serial": here}, mapping_dispute_reason=(
                f"Assignment confirmed against {here}. Clear it with Remove assignment to use the hardware reading."))
            continue
        evidence = []
        if saved and key:
            if any(k != key and not k.startswith("device:") for k in bay.claims):
                evidence.append(f"{', '.join(bay.claims.values())} reported here")
            elif other_device:
                evidence.append("A different disk, without a serial, reported here")
            if key not in bay.claims and other:
                evidence.append(f"{saved} reported in bay {', '.join(f'{s + label_base:02d}' for s in sorted(other))}")
            if not bay.claims and key in elsewhere:
                evidence.append(f"{saved} reported on another shelf")
            if evidence:
                conflicts[address] = saved
            elif conflicts.get(address) == saved:
                evidence.append("No new reading has resolved the previous conflict")
        if evidence and mapping:
            bay.source = "disputed"
            bay.disk = bay.hardware if unique and here and not moved else None
            bay.status.update(mapping_disputed=True, observed_disk={"serial": here}, mapping_override_allowed=bool(
                bay.disk and mapping.serial and bay.manual and key not in agreed
                and key != observed and corrections[key] <= {n}))
            reason = f"Saved assignment: {saved}. {'; '.join(evidence)}."
            if mapping.notes:
                reason += f" The saved note is for {saved}."
        elif (moved or (bay.manual and len(assignments[key]) > 1 and not bay.claims)
              or (observed in agreed and not unique and (not saved or len(agreed[observed]) > 1))):
            bay.disk, bay.source = None, "unknown"
            reason = "Conflicting positions for the same disk. Verify the bay numbering."
        else:
            if mapping and bay.disk and not bay.disk.serial and len(assignments[key]) > 1:
                # Two bays claim this serial and this disk reports none.
                bay.mapping = mapping.model_copy(update={"serial": None})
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
