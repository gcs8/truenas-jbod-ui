"""Saved bay assignment dispute detection and reconciliation (#1957).

Saved manual mappings keep their documented precedence when nothing contradicts
them (including on bays with no hardware evidence). When the enclosure reports
a different disk in the bay, when the assigned disk is reported in another bay,
or when two saved assignments claim the same disk, the saved-assignment bay is
marked disputed instead of silently choosing one disk.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, TypeVar

from app.models.domain import ManualMapping, SlotState, SlotView, slot_occupancy
from app.services.inventory_accounting import (
    logical_disk_identity_tokens,
    slot_identity_tokens,
)
from app.services.parsers import normalize_lookup_keys, normalize_text

RecordT = TypeVar("RecordT")


@dataclass(frozen=True, slots=True)
class DiskResolution:
    disk: Any | None
    source: str
    stale_manual_mapping: bool = False
    disputed_manual_mapping: bool = False
    disputed_manual_disk: Any | None = None
    disputed_hardware_disk: Any | None = None
    disputed_hardware_source: str | None = None


def manual_mapping_has_identity(mapping: ManualMapping | None) -> bool:
    """True when a saved assignment carries at least one disk identifier."""
    if mapping is None:
        return False
    return bool(
        normalize_text(mapping.serial)
        or normalize_text(mapping.gptid)
        or normalize_text(mapping.device_name)
    )


def match_manual_mapping(
    mapping: ManualMapping | None,
    lookup_map: Mapping[str, RecordT],
) -> RecordT | None:
    """Resolve a saved assignment without falling back from a missing serial to a device name."""
    if mapping is None:
        return None
    serial = normalize_text(mapping.serial)
    gptid = normalize_text(mapping.gptid)
    device_name = normalize_text(mapping.device_name)
    if serial:
        for key in normalize_lookup_keys(serial):
            match = lookup_map.get(key)
            if match is not None:
                return match
        if gptid:
            expected_serial = serial.casefold()
            for key in normalize_lookup_keys(gptid):
                match = lookup_map.get(key)
                if match is None:
                    continue
                match_serial = normalize_text(getattr(match, "serial", None))
                if not match_serial or match_serial.casefold() == expected_serial:
                    return match
        return None
    for candidate in (gptid, device_name):
        if not candidate:
            continue
        for key in normalize_lookup_keys(candidate):
            match = lookup_map.get(key)
            if match is not None:
                return match
    return None


def _tokens_for_record(record: Any) -> frozenset[str]:
    if record is None:
        return frozenset()
    device_names: list[Any] = [
        getattr(record, "device_name", None),
        getattr(record, "path_device_name", None),
        *(getattr(record, "smart_devices", None) or ()),
    ]
    return logical_disk_identity_tokens(
        serial=getattr(record, "serial", None),
        logical_unit_id=getattr(record, "lunid", None) or getattr(record, "logical_unit_id", None),
        gptid=getattr(record, "identifier", None) or getattr(record, "gptid", None),
        device_names=device_names,
    )


def same_disk_identity(
    left_tokens: frozenset[str],
    right_tokens: frozenset[str],
) -> bool:
    """Return True when two namespaced token sets name the same disk without conflicting stable IDs."""
    if not left_tokens or not right_tokens:
        return False
    left_serials = {token for token in left_tokens if token.startswith("serial:")}
    right_serials = {token for token in right_tokens if token.startswith("serial:")}
    if left_serials and right_serials and not (left_serials & right_serials):
        return False
    left_luns = {token for token in left_tokens if token.startswith("lun:")}
    right_luns = {token for token in right_tokens if token.startswith("lun:")}
    if left_luns and right_luns and not (left_luns & right_luns):
        return False
    return bool(left_tokens & right_tokens)


def same_disk_record(left: Any, right: Any) -> bool:
    if left is right:
        return True
    return same_disk_identity(_tokens_for_record(left), _tokens_for_record(right))


def finalize_slot_resolution(
    mapping: ManualMapping | None,
    manual_disk: Any | None,
    hardware: DiskResolution,
) -> DiskResolution:
    """Compare a saved bay assignment against hardware evidence for the same bay."""
    if not manual_mapping_has_identity(mapping):
        return hardware
    assert mapping is not None
    if manual_disk is not None:
        if hardware.disk is None or same_disk_record(manual_disk, hardware.disk):
            return DiskResolution(disk=manual_disk, source=mapping.source or "manual")
        return DiskResolution(
            disk=None,
            source="disputed",
            disputed_manual_mapping=True,
            disputed_manual_disk=manual_disk,
            disputed_hardware_disk=hardware.disk,
            disputed_hardware_source=hardware.source,
        )
    if hardware.disk is not None:
        return DiskResolution(
            disk=None,
            source="disputed",
            disputed_manual_mapping=True,
            disputed_manual_disk=None,
            disputed_hardware_disk=hardware.disk,
            disputed_hardware_source=hardware.source,
        )
    return DiskResolution(disk=None, source="unknown")


def disk_summary_dict(
    disk: Any | None,
    mapping: ManualMapping | None = None,
) -> dict[str, str | None]:
    if disk is not None:
        return {
            "device_name": normalize_text(getattr(disk, "device_name", None)),
            "serial": normalize_text(getattr(disk, "serial", None)),
            "gptid": normalize_text(getattr(disk, "identifier", None) or getattr(disk, "gptid", None)),
        }
    return {
        "device_name": normalize_text(mapping.device_name if mapping else None),
        "serial": normalize_text(mapping.serial if mapping else None),
        "gptid": normalize_text(mapping.gptid if mapping else None),
    }


def _tokens_for_summary(info: Mapping[str, Any] | None) -> frozenset[str]:
    if not isinstance(info, Mapping):
        return frozenset()
    return logical_disk_identity_tokens(
        serial=info.get("serial"),
        gptid=info.get("gptid"),
        device_names=(info.get("device_name"),),
    )


def format_disk_label(info: Mapping[str, Any] | None) -> str:
    if not isinstance(info, Mapping):
        return "unknown disk"
    device = normalize_text(info.get("device_name"))
    serial = normalize_text(info.get("serial"))
    gptid = normalize_text(info.get("gptid"))
    if device and serial:
        return f"{device} ({serial})"
    return serial or device or gptid or "unknown disk"


def dispute_led_reason(slot_label: str) -> str:
    return (
        f"Locate is off for bay {slot_label} because its saved assignment conflicts with the enclosure. "
        "Update or clear the saved assignment to settle it."
    )


def apply_resolution_to_raw_status(
    raw_status: dict[str, Any],
    resolution: DiskResolution,
    mapping: ManualMapping | None,
    *,
    preserve_source_on_unknown: bool = False,
) -> None:
    if preserve_source_on_unknown and resolution.source == "unknown":
        raw_status["mapping_resolution_source"] = (
            normalize_text(raw_status.get("mapping_resolution_source")) or "unknown"
        )
    else:
        raw_status["mapping_resolution_source"] = resolution.source
    raw_status["stale_manual_mapping"] = resolution.stale_manual_mapping
    if resolution.disputed_manual_mapping:
        raw_status["mapping_disputed"] = True
        raw_status["disputed_manual_disk"] = disk_summary_dict(resolution.disputed_manual_disk, mapping)
        if resolution.disputed_hardware_disk is not None:
            raw_status["disputed_hardware_disk"] = disk_summary_dict(resolution.disputed_hardware_disk)
        raw_status["disputed_hardware_source"] = resolution.disputed_hardware_source


def _append_note(existing: str | None, addition: str) -> str:
    if existing:
        if addition in existing:
            return existing
        return f"{existing}\n{addition}"
    return addition


def _append_search_terms(existing: str, terms: list[str | None]) -> str:
    extra = [term.lower() for term in terms if term]
    if not extra:
        return existing
    parts = existing.split() if existing else []
    for term in extra:
        if term not in parts:
            parts.append(term)
    return " ".join(parts)


def _format_bay_list(labels: list[str]) -> str:
    if len(labels) == 1:
        return f"bay {labels[0]}"
    if len(labels) == 2:
        return f"bay {labels[0]} and bay {labels[1]}"
    return "bays " + ", ".join(labels[:-1]) + f", and {labels[-1]}"


def _occupancy_flags(raw_status: Mapping[str, Any]) -> tuple[bool, bool]:
    occ = slot_occupancy(raw_status)
    if occ == "present":
        return True, True
    if occ == "empty":
        return False, True
    return False, False


def _mark_slot_disputed(
    slot: SlotView,
    *,
    reason: str,
    manual_info: dict[str, str | None],
    other_labels: list[str],
) -> SlotView:
    raw_status = dict(slot.raw_status)
    raw_status["mapping_disputed"] = True
    raw_status["mapping_dispute_reason"] = reason
    raw_status["disputed_manual_disk"] = manual_info
    raw_status["disputed_other_slots"] = list(other_labels)
    present_flag, known_flag = _occupancy_flags(slot.raw_status)
    search_text = _append_search_terms(
        slot.search_text,
        ["disputed", manual_info.get("serial"), manual_info.get("device_name")],
    )
    return slot.model_copy(
        update={
            "present": present_flag,
            "presence_known": known_flag,
            "state": SlotState.identify if slot.identify_active else SlotState.unmapped,
            "non_identify_state": SlotState.unmapped.value,
            "device_name": None,
            "smart_device_names": [],
            "serial": None,
            "model": None,
            "size_bytes": None,
            "size_human": None,
            "gptid": None,
            "persistent_id_label": None,
            "pool_name": None,
            "vdev_name": None,
            "vdev_class": None,
            "topology_label": None,
            "health": None,
            "multipath": None,
            "temperature_c": None,
            "logical_unit_id": None,
            "mapping_source": "disputed",
            "led_supported": False,
            "led_backend": None,
            "led_reason": dispute_led_reason(slot.slot_label),
            "notes": _append_note(slot.notes, reason),
            "search_text": search_text,
            "raw_status": raw_status,
        }
    )


def reconcile_enclosure_mapping_disputes(
    slot_views: list[SlotView],
    slot_mappings: Mapping[int, ManualMapping],
    warnings: list[str],
) -> list[SlotView]:
    """Finalize per-bay and cross-bay saved-assignment disputes for an enclosure."""
    if not slot_mappings:
        return slot_views

    updated = list(slot_views)
    tokens_by_index = [slot_identity_tokens(slot) for slot in updated]
    is_disputed = [slot.raw_status.get("mapping_disputed") is True for slot in updated]

    def _is_manual_slot(index: int) -> bool:
        slot = updated[index]
        mapping = slot_mappings.get(slot.slot)
        if not manual_mapping_has_identity(mapping) or is_disputed[index]:
            return False
        assert mapping is not None
        return slot.mapping_source == (mapping.source or "manual")

    # Pass 1: annotate bays already flagged disputed during single-bay resolution.
    for index, slot in enumerate(updated):
        if not is_disputed[index]:
            continue
        raw_status = dict(slot.raw_status)
        manual_info = (
            raw_status.get("disputed_manual_disk")
            if isinstance(raw_status.get("disputed_manual_disk"), dict)
            else disk_summary_dict(None, slot_mappings.get(slot.slot))
        )
        hw_info = (
            raw_status.get("disputed_hardware_disk")
            if isinstance(raw_status.get("disputed_hardware_disk"), dict)
            else None
        )
        manual_label = format_disk_label(manual_info)
        hw_label = format_disk_label(hw_info)
        manual_tokens = _tokens_for_summary(manual_info)
        other_labels = [
            other.slot_label
            for other_index, other in enumerate(updated)
            if other_index != index
            and not is_disputed[other_index]
            and same_disk_identity(manual_tokens, tokens_by_index[other_index])
        ]
        if other_labels:
            reason = (
                f"Bay {slot.slot_label} is assigned to {manual_label}, but the enclosure reports "
                f"{hw_label} here and {manual_label} in {_format_bay_list(other_labels)}. "
                f"Locate is off on bay {slot.slot_label} until the saved assignment is updated or cleared."
            )
        else:
            reason = (
                f"Bay {slot.slot_label} is assigned to {manual_label}, but the enclosure reports "
                f"{hw_label} here. "
                f"Locate is off on bay {slot.slot_label} until the saved assignment is updated or cleared."
            )
        raw_status["mapping_dispute_reason"] = reason
        raw_status["disputed_other_slots"] = other_labels
        if reason not in warnings:
            warnings.append(reason)
        search_text = _append_search_terms(
            slot.search_text,
            [
                "disputed",
                manual_info.get("serial"),
                manual_info.get("device_name"),
                hw_info.get("serial") if hw_info else None,
                hw_info.get("device_name") if hw_info else None,
            ],
        )
        updated[index] = slot.model_copy(
            update={
                "notes": _append_note(slot.notes, reason),
                "search_text": search_text,
                "raw_status": raw_status,
            }
        )

    # Pass 2: catch saved assignments whose disk also appears in another bay.
    manual_vs_manual_warned: set[tuple[int, ...]] = set()
    to_dispute: dict[int, tuple[str, dict[str, str | None], list[str]]] = {}
    for index, slot in enumerate(updated):
        if not _is_manual_slot(index):
            continue
        my_tokens = tokens_by_index[index]
        if not my_tokens:
            continue
        other_indices = [
            other_index
            for other_index in range(len(updated))
            if other_index != index
            and not is_disputed[other_index]
            and same_disk_identity(my_tokens, tokens_by_index[other_index])
        ]
        if not other_indices:
            continue
        manual_info = disk_summary_dict(slot, slot_mappings.get(slot.slot))
        disk_label = format_disk_label(manual_info)
        hardware_others = [oi for oi in other_indices if not _is_manual_slot(oi)]
        if hardware_others:
            other_labels = [updated[oi].slot_label for oi in hardware_others]
            reason = (
                f"Bay {slot.slot_label} is assigned to {disk_label}, which the enclosure reports in "
                f"{_format_bay_list(other_labels)}. "
                f"Locate is off on bay {slot.slot_label} until the saved assignment is updated or cleared."
            )
            to_dispute[index] = (reason, manual_info, other_labels)
        else:
            group = tuple(sorted([index, *other_indices]))
            group_labels = [updated[gi].slot_label for gi in group]
            if len(group) == 2:
                reason = (
                    f"{_format_bay_list(group_labels).capitalize()} are both assigned to {disk_label}. "
                    "Locate is off until the saved assignments are updated or cleared."
                )
            else:
                reason = (
                    f"{_format_bay_list(group_labels).capitalize()} are all assigned to {disk_label}. "
                    "Locate is off until the saved assignments are updated or cleared."
                )
            if group not in manual_vs_manual_warned:
                manual_vs_manual_warned.add(group)
                if reason not in warnings:
                    warnings.append(reason)
            other_labels = [updated[oi].slot_label for oi in other_indices]
            to_dispute[index] = (reason, manual_info, other_labels)

    for index, (reason, manual_info, other_labels) in to_dispute.items():
        if reason not in warnings:
            warnings.append(reason)
        updated[index] = _mark_slot_disputed(
            updated[index],
            reason=reason,
            manual_info=manual_info,
            other_labels=other_labels,
        )

    return updated
