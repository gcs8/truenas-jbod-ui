"""Decide saved assignments against physical evidence before building any bay."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

from app.models.domain import ManualMapping, SlotView
from app.services.parsers import normalize_lookup_keys, normalize_text

if TYPE_CHECKING:
    from app.services.inventory import DiskRecord

RecordT = TypeVar("RecordT", "DiskRecord", SlotView)


def serial_key(value: str | None) -> str:
    return (normalize_text(value) or "").casefold()


def match_manual_mapping(mapping: ManualMapping | None, records: Mapping[str, RecordT]) -> RecordT | None:
    if not mapping:
        return None
    if mapping.serial:
        # The general index also contains models, device names and path fragments.
        # A device-looking substring of a serial is never an alias for that serial.
        record = records.get(mapping.serial.lower())
        if record and serial_key(record.serial) == serial_key(mapping.serial):
            return record
        return None
    for value in (mapping.gptid, mapping.device_name):
        for key in normalize_lookup_keys(value):
            if record := records.get(key):
                return record
    return None


@dataclass(slots=True)
class DiskResolution:
    disk: DiskRecord | None
    source: str
    stale_manual_mapping: bool = False
    mapping: ManualMapping | None = None
    manual: DiskRecord | None = None
    hardware: DiskRecord | None = None
    claims: dict[str, str] = field(default_factory=dict)
    status: dict[str, Any] = field(default_factory=dict)

    def claim(self, serial: str | None) -> None:
        if isinstance(serial, str) and serial:
            self.claims[serial_key(serial)] = serial

    @property
    def assigned(self) -> str | None:
        return (self.mapping.serial if self.mapping else None) or (self.manual.serial if self.manual else None)

    @property
    def disputed_manual_mapping(self) -> bool:
        return self.status.get("mapping_disputed") is True

    def override(self) -> bool:
        return bool(
            self.manual and self.mapping and self.mapping.serial and self.mapping.overrides_serial
            and (not self.claims or self.claims.keys() == {serial_key(self.mapping.overrides_serial)})
            and serial_key(self.assigned) not in self.claims
        )

    def apply_status(self, target: dict[str, Any]) -> None:
        if self.source != "unknown" or not target.get("mapping_resolution_source"):
            target["mapping_resolution_source"] = self.source
        target["stale_manual_mapping"] = self.stale_manual_mapping
        if self.mapping and (self.stale_manual_mapping or self.status.get("mapping_displaced")):
            target["saved_assignment"] = mapping_fields(self.mapping)
        if self.mapping and self.mapping.overrides_serial and not self.claims:
            # No serial this poll does not validate a previously wrong target.
            # Preserve the confirmed pair without claiming a fresh observation.
            target["mapping_override"] = True
            target["override_against"] = {"serial": self.mapping.overrides_serial}
            target["saved_assignment"] = mapping_fields(self.mapping)
        target.update(self.status)
        if self.status.get("mapping_override"):
            # Preserve physical controls for CLEAR, not the old disk's facts.
            # Identify stays disabled, even if these coordinates are valid.
            keep = {"enclosure_id", "enclosure_label", "enclosure_name", "mapping_resolution_source",
                    "ses_targets", "ses_device", "ses_element_id", "ses_slot_number", "identify_active",
                    "bmc_controller_id", "bmc_physical_index", "bmc_slot_number", "vendor_slot_number"}
            for name in target.keys() - keep - self.status.keys() - {"override_against"}:
                del target[name]
            target["present"] = True


def decide_shelf(
    bays: dict[int, DiskResolution], warnings: list[str], *, label_base: int,
    hardware_first: bool = False, foreign_serials: set[str] | None = None,
) -> None:
    """Index observations, not rendered disks. A disagreement never erases evidence."""
    locations: dict[str, set[int]] = defaultdict(set)
    assignments: dict[str, set[int]] = defaultdict(set)
    overrides: dict[str, set[int]] = defaultdict(set)
    confirmed: dict[str, set[int]] = defaultdict(set)
    for slot, bay in bays.items():
        for key in bay.claims:
            locations[key].add(slot)
        if bay.assigned and not bay.stale_manual_mapping:
            key = serial_key(bay.assigned)
            assignments[key].add(slot)
            if bay.claims.keys() == {key}:
                confirmed[key].add(slot)
            if bay.override():
                overrides[key].add(slot)

    # A stale correction cannot evict a second assignment the hardware now
    # confirms. The operator must clear the competing assignment first.
    corrected = {key: next(iter(owners)) for key, owners in overrides.items()
                 if len(owners) == 1 and not confirmed[key] and key not in (foreign_serials or ())}

    def label(number: int) -> str:
        return f"{number + label_base:02d}"

    for slot, bay in bays.items():
        mapping = bay.mapping
        saved = bay.assigned
        key = serial_key(saved)
        others = locations.get(key, set()) - {slot}
        elsewhere = bool(foreign_serials and key in foreign_serials)
        contrary = [value for token, value in bay.claims.items() if token != key]
        # A deliberate correction of wrong numbering moves the disk, not the
        # hardware light. Never offer the old coordinates for the corrected disk.
        if mapping and corrected.get(key) == slot:
            bay.disk, bay.source = bay.manual, mapping.source or "manual"
            bay.status.update(mapping_override=True, saved_assignment=mapping_fields(mapping),
                              observed_disk={"serial": next(iter(bay.claims.values()), None)})
            continue
        moved = next((token for token in bay.claims if token in corrected), None)
        if moved and (not saved or not contrary):
            bay.disk, bay.source = None, "unknown"
            bay.status["mapping_displaced"] = True
            warnings.append(f"Bay {label(slot)}: a confirmed assignment places {bay.claims[moved]} "
                            f"in bay {label(corrected[moved])}. Verify bay numbering.")
            continue
        # One hardware record can also be reached by a weaker path alias in
        # another bay. Never draw a second copy beside a confirmed assignment.
        hardware_key = serial_key(bay.hardware.serial) if bay.hardware else ""
        if (hardware_key and not saved and confirmed.get(hardware_key)
                and any(bays[n].hardware is bay.hardware for n in confirmed[hardware_key])):
            bay.disk, bay.source = None, "unknown"
            bay.status["mapping_displaced"] = True
            warnings.append(f"Bay {label(slot)}: the same disk is already confirmed in another bay.")
            continue
        if saved and key in corrected and not bay.claims:
            bay.disk, bay.source = None, "unknown"
            bay.status["mapping_displaced"] = True
            warnings.append(f"Bay {label(slot)}: {saved} is already assigned to bay {label(corrected[key])}.")
            continue
        if not mapping or (bay.stale_manual_mapping and not (others or elsewhere)):
            continue
        contradiction = contrary or (key not in bay.claims and (others or elsewhere))
        if not saved or not contradiction:
            if bay.manual and key and not bay.claims and len(assignments[key]) > 1:
                # Two unverified assignments are not contrary hardware evidence.
                # Neither can establish a unique location.
                bay.disk, bay.source = None, "unknown"
                bay.status["mapping_displaced"] = True
                warnings.append(f"Bay {label(slot)}: several saved assignments name {saved}. Verify its bay.")
            continue
        evidence = []
        if contrary:
            evidence.append(f"{', '.join(contrary)} here")
        if others:
            evidence.append(f"{saved} in bay {', '.join(label(n) for n in sorted(others))}")
        if elsewhere:
            evidence.append(f"{saved} on another shelf")
        reason = (f"Bay {label(slot)} is assigned to {saved}, but the enclosure reports "
                  f"{' and '.join(evidence)}. Identify is off. ")
        if mapping.notes:
            reason += f"The saved note belongs to {saved}. "
        observed = next(iter(bay.claims.values())) if len(bay.claims) == 1 else None
        allow_override = bool(observed and mapping.serial and bay.manual and not elsewhere
                              and not confirmed[key] and len(overrides[key]) <= 1)
        if confirmed[key]:
            reason += "Clear the other confirmed assignment before correcting bay numbering. "
        if allow_override:
            reason += (f"If the enclosure numbers bays incorrectly, verify the disk and save {saved} again "
                       f"to override {observed} while it is reported here. ")
            reason += "Otherwise update or clear the assignment."
        else:
            reason += "Update or clear the assignment."
        warnings.append(reason)
        bay.disk = bay.hardware if hardware_first and not moved else None
        bay.source = "disputed"
        bay.status.update(mapping_disputed=True, mapping_dispute_reason=reason,
                          saved_assignment=mapping_fields(mapping), observed_disk={"serial": observed},
                          mapping_override_allowed=allow_override,
                          mapping_displaced=bool(moved))


def mapping_fields(mapping: ManualMapping) -> dict[str, str | None]:
    return {"serial": mapping.serial, "device_name": mapping.device_name, "gptid": mapping.gptid,
            "notes": mapping.notes}


def confirmation(slot: SlotView | None, mapping: ManualMapping) -> str | None:
    """A save may confirm only the same assignment against the displayed disk."""
    raw = slot.raw_status if slot else {}
    if not (raw.get("mapping_override_allowed") or raw.get("mapping_override")):
        return None
    if mapping.serial and serial_key(mapping.serial) == serial_key(raw["saved_assignment"]["serial"]):
        return (raw.get("observed_disk") or {}).get("serial") or (raw.get("override_against") or {}).get("serial")
    return None
