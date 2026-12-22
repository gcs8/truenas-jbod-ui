"""What the hardware itself reports about a bay, and which BMC position is its own.

The locate light belongs to the bay (#2048). Nothing here reads a saved
assignment, so an assignment can never pick, move or disable a light.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from typing import TYPE_CHECKING, Any, NamedTuple

from app.services.mapping_store import resolve_physical_mapping_scope
from app.services.parsers import (
    ParsedSSHData,
    normalize_device_name,
    normalize_hex_identifier,
    normalize_lookup_keys,
    normalize_text,
)

if TYPE_CHECKING:
    from app.services.inventory import DiskRecord

BMC_POSITION_KEYS = (
    "bmc_controller_id", "bmc_physical_index", "bmc_slot_number", "bmc_enclosure_id", "bmc_identify_active",
)


class BayReading(NamedTuple):
    disk: DiskRecord
    mapping_source: str
    # A slot number that does not say which shelf it belongs to.
    unscoped: bool = False


def bay_readings(
    slot: int,
    enclosure_id: str | None,
    raw_slot_status: Mapping[str, Any],
    disks_by_key: Mapping[str, DiskRecord],
    disks_by_slot: Mapping[tuple[str | None, int], DiskRecord],
    disks_by_sas: Mapping[str, DiskRecord],
    ssh_data: ParsedSSHData,
    platform: str,
) -> Iterator[BayReading]:
    """Yield each disk the hardware names for this bay, in order of precedence."""
    sas_address_hint = normalize_hex_identifier(raw_slot_status.get("sas_address_hint"))
    by_sas = disks_by_sas.get(sas_address_hint) if sas_address_hint else None
    if by_sas and platform == "quantastor" and sas_address_hint != "0":
        yield BayReading(by_sas, mapping_source="sas-address")

    direct = disks_by_slot.get((enclosure_id, slot)) if enclosure_id is not None else None
    if direct:
        yield BayReading(direct, mapping_source="api-slot")

    for candidate in raw_slot_status.get("device_names", []) or []:
        normalized = normalize_device_name(candidate)
        hinted = disks_by_key.get(normalized.lower()) if normalized else None
        if hinted:
            device_source = normalize_text(raw_slot_status.get("device_names_source"))
            source = "enclosure-sysfs" if device_source == "enclosure_sysfs" else "device-name"
            yield BayReading(hinted, source)

    # Bare slots are admitted only when unambiguous. A known foreign
    # owner can never be weakened into evidence for this physical bay.
    direct = disks_by_slot.get((None, slot))
    if direct and (
        direct.enclosure_id is None
        or resolve_physical_mapping_scope(direct.enclosure_id) == resolve_physical_mapping_scope(enclosure_id)
    ):
        yield BayReading(direct, mapping_source="api-slot-fallback", unscoped=True)

    for source, field in (
        ("device-hint", "device_hint"),
        ("serial-hint", "serial_hint"),
        ("gptid-hint", "gptid_hint"),
    ):
        candidate = raw_slot_status.get(field)
        for key in normalize_lookup_keys(str(candidate) if candidate is not None else None):
            hinted = disks_by_key.get(key)
            if hinted:
                yield BayReading(hinted, source)

    if by_sas:
        yield BayReading(by_sas, mapping_source="sas-address")

    ssh_device_hint = ssh_data.ses_slot_to_device.get(slot)
    hinted = disks_by_key.get(ssh_device_hint.lower()) if ssh_device_hint else None
    if hinted:
        yield BayReading(hinted, mapping_source="ses-slot-map", unscoped=True)


def slot_has_live_empty_evidence(raw_slot_status: Mapping[str, Any]) -> bool:
    if bool(raw_slot_status.get("presence_conflict")):
        return False
    presence_source = normalize_text(raw_slot_status.get("presence_source"))
    has_ses_evidence = bool(
        presence_source in {
            "sesutil_show",
            "sg_ses_ec",
            "sesutil_map",
            "sg_ses_aes",
            "sg_ses_join",
        }
        or normalize_text(raw_slot_status.get("ses_device"))
        or (
            isinstance(raw_slot_status.get("ses_targets"), list)
            and raw_slot_status.get("ses_targets")
        )
    )
    if not has_ses_evidence:
        return False
    raw_present = (
        raw_slot_status.get("present")
        if isinstance(raw_slot_status.get("present"), bool)
        else None
    )
    if presence_source and raw_present is not None:
        return raw_present is False
    sas_address_hint = normalize_hex_identifier(raw_slot_status.get("sas_address_hint"))
    sas_device_type = normalize_text(raw_slot_status.get("sas_device_type"))
    return bool(
        raw_present is False
        or sas_address_hint == "0"
        or (
            sas_device_type
            and "no sas device attached" in sas_device_type.lower()
        )
    )


def clearly_placed_disks(
    slots: Iterable[int],
    bays: Mapping[int, Mapping[str, Any]],
    enclosure_id: str | None,
    disks_by_key: Mapping[str, DiskRecord],
    disks_by_slot: Mapping[tuple[str | None, int], DiskRecord],
    disks_by_sas: Mapping[str, DiskRecord],
    ssh_data: ParsedSSHData,
    platform: str,
) -> dict[int, DiskRecord]:
    """Return the disk of each bay whose readings agree and are not shared with another bay.

    When the API and SES number the bays differently, a bay reads two disks or
    two bays read one. Then nothing says which BMC position belongs to which
    bay, and the bay must use its own API or SES light instead.
    """
    scoped: dict[int, dict[int, DiskRecord]] = {}
    unscoped: dict[int, DiskRecord] = {}
    for slot in slots:
        scoped[slot] = {}
        bay = bays.get(slot, {})
        if slot_has_live_empty_evidence(bay):
            continue
        for reading in bay_readings(
            slot, enclosure_id or normalize_text(bay.get("enclosure_id")), bay,
            disks_by_key, disks_by_slot, disks_by_sas, ssh_data, platform,
        ):
            if reading.unscoped:
                unscoped.setdefault(slot, reading.disk)
            else:
                scoped[slot][id(reading.disk)] = reading.disk
    placed = {key for disks in scoped.values() for key in disks}
    for slot, disk in unscoped.items():
        if not scoped[slot] and id(disk) not in placed:
            scoped[slot] = {id(disk): disk}
    bays = Counter(key for disks in scoped.values() for key in disks)
    return {
        slot: disk
        for slot, disks in scoped.items() if len(disks) == 1
        for key, disk in disks.items() if bays[key] == 1
    }


def point_light_at(raw_slot_status: dict[str, Any], drive: DiskRecord | None, *, identify_active: Any) -> None:
    """Give the bay the BMC position of its own drive, or none when that is unknown."""
    raw_slot_status.update({key: drive.raw.get(key) if drive else None for key in BMC_POSITION_KEYS})
    raw_slot_status["identify_active"] = bool(identify_active) or bool(raw_slot_status["bmc_identify_active"])
