"""Physical-bay claims for a selected QuantaStor node or enclosure."""
from __future__ import annotations

import re
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from app.models.domain import SlotState
from app.services.disk_health import assess_disk
from app.services.placement_index import PlacementIndex

if TYPE_CHECKING:
    from app.services.inventory import DiskRecord


def _text(value: object) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


_DM_PATH = re.compile(r"/dev/(?:dm-[0-9]+|mapper/[^/]+|disk/(?:by-dmuuid/[^/]+|by-id/dm-(?:name|uuid)-[^/]+))")


def _identity(node: object, serial: object, scsi: object) -> tuple[str, str, str] | None:
    if (owner := _text(node)) and (number := _text(serial)) and (lun := _text(scsi)):
        return owner, number.casefold(), lun.casefold()
    return None


def _stack_claimant(group: list[DiskRecord], identity: tuple[str, str, str]) -> DiskRecord | None:
    paths = [_text(d.raw.get("devicePath")) for d in group]
    if any(not p or not p.startswith("/dev/") for p in paths) or len(set(paths)) != len(paths):
        return None
    plain = [d for d, path in zip(group, paths) if path and not _DM_PATH.fullmatch(path)]
    # A row without a hardware ID does not confirm the ID that another row reports.
    if len(plain) != 1 or len({_text(d.raw.get("hwDiskId")) for d in group}) > 1:
        return None

    # The passive node has no local pool member. Follow its own links from
    # the raw device to the top, consuming each layer exactly once. A cycle,
    # duplicate ID, dangling link or disconnected row invalidates the stack.
    if any(_text(d.raw.get("multipathParentDiskId")) for d in group):
        remaining = {_text(d.raw.get("id")): d for d in group}
        if None in remaining or len(remaining) != len(group):
            return None
        current = plain[0]
        del remaining[_text(current.raw.get("id"))]
        while parent := _text(current.raw.get("multipathParentDiskId")):
            if parent not in remaining:
                return None
            current = remaining.pop(parent)
        return None if remaining else current

    # Older payloads without links need one corroborating local pool member.
    member = plain[0].raw.get("quantastor_pool_device")
    if not isinstance(member, dict) or any(d.raw.get("quantastor_pool_device") is not member for d in group):
        return None
    member_identity = _identity(member.get("storageSystemId"), member.get("physicalDiskSerialNumber"),
                                member.get("physicalDiskScsiId"))
    named_id = _text(member.get("physicalDiskId"))
    if member_identity != identity or not named_id:
        return None
    named = [d for d in group if _text(d.raw.get("id")) == named_id]
    return named[0] if len(named) == 1 else None


def _row_identity(row: dict[str, Any]) -> tuple[str, str, str] | None:
    serial = _text(row.get("serialNumber")) or row.get("serial")
    return _identity(row.get("storageSystemId"), serial, row.get("scsiId"))


def carry_path_failures(records: list[DiskRecord], node_records: list[DiskRecord]) -> None:
    """Put a failure that any row of a disk reports on all its rows, also from a row without a bay number.

    Only for a disk with one raw path. How QuantaStor reports several is not confirmed (#1844).
    ``node_records`` are the disks of all shelves of the node.
    """
    ids = {_text(disk.raw.get("id")) for disk in node_records}
    joined: dict[Any, Any] = {}

    def stack(disk: DiskRecord) -> Any:
        links = {_text(disk.raw.get(name)) for name in ("id", "multipathParentDiskId")} & ids
        top = None
        for key in filter(None, (*links, _row_identity(disk.raw))):
            while (parent := joined.setdefault(key, key)) != key:
                key = parent
            top = joined[key] = top or key
        return top

    stacks = defaultdict(list)
    for disk in node_records:
        stack(disk)
    for disk in node_records:
        stacks[stack(disk)].append(disk)
    failures = {}
    for top, rows in stacks.items():
        paths = {path for d in rows if (path := _text(d.raw.get("devicePath"))) and not _DM_PATH.fullmatch(path)}
        readings = [assess_disk(d.health, {"disk_raw": d.raw}) for d in rows]
        if top and len(paths) <= 1:
            failures[top] = [[grade, words] for state, grade, words in readings if state == SlotState.fault]
    for disk in records:
        if found := failures.get(stack(disk)):
            disk.raw = {**disk.raw, "stack_faults": found}


def quantastor_bay_claims(records: list[DiskRecord], selected: str, node_view: bool) -> PlacementIndex[DiskRecord]:
    groups = defaultdict(list)
    for disk in records:
        identity = _row_identity(disk.raw)
        if disk.slot is not None and identity:
            groups[identity, disk.enclosure_id, disk.slot].append(disk)

    aliases = {}
    for (identity, _, _), group in groups.items():
        if len(group) > 1 and (representative := _stack_claimant(group, identity)) is not None:
            aliases.update((id(d), representative) for d in group)

    claims: PlacementIndex[DiskRecord] = PlacementIndex()
    for disk in records:
        if disk.slot is None:
            continue
        claimant = aliases.get(id(disk), disk)
        if disk.enclosure_id:
            claims.add("bay", (disk.enclosure_id, disk.slot), id(claimant), claimant)
        if node_view:
            for scope in (selected, None):
                claims.add("bay", (scope, disk.slot), id(claimant), claimant)
    return claims


def merge_ses_candidate(target: dict[str, Any], ses_candidate: Any) -> None:
    if not isinstance(ses_candidate, dict):
        return
    if ses_candidate.get("descriptor"):
        target["descriptor"] = ses_candidate.get("descriptor")
    if ses_candidate.get("status"):
        target["status"] = ses_candidate.get("status")
    if ses_candidate.get("ses_device"):
        target["ses_device"] = ses_candidate.get("ses_device")
    if isinstance(ses_candidate.get("ses_element_id"), int):
        target["ses_element_id"] = ses_candidate.get("ses_element_id")
    if isinstance(ses_candidate.get("ses_targets"), list) and ses_candidate.get("ses_targets"):
        target["ses_targets"] = ses_candidate.get("ses_targets")
    for field_name in ("ses_slot_number", "slot_number_source", "slot_number_warning"):
        if field_name in ses_candidate:
            target[field_name] = ses_candidate[field_name]
    if ses_candidate.get("sas_address_hint"):
        target["sas_address_hint"] = ses_candidate.get("sas_address_hint")
        target["sas_address_source"] = ses_candidate.get("sas_address_source")
    if ses_candidate.get("sas_address_conflict") is True:
        target["sas_address_conflict"] = True
    if ses_candidate.get("sas_device_type"):
        target["sas_device_type"] = ses_candidate.get("sas_device_type")
    if ses_candidate.get("attached_sas_address"):
        target["attached_sas_address"] = ses_candidate.get("attached_sas_address")
    if ses_candidate.get("transport_protocol"):
        target["transport_protocol"] = ses_candidate.get("transport_protocol")
    if ses_candidate.get("phy_identifier"):
        target["phy_identifier"] = ses_candidate.get("phy_identifier")
    if ses_candidate.get("target_port_protocol"):
        target["target_port_protocol"] = ses_candidate.get("target_port_protocol")
    for field_name in (
        "ses_predicted_failure",
        "ses_disabled",
        "ses_hot_spare",
        "ses_swapped",
        "ses_do_not_remove",
        "ses_fault_sensed",
        "ses_fault_requested",
    ):
        if field_name in ses_candidate:
            target[field_name] = ses_candidate.get(field_name)
    if isinstance(ses_candidate.get("identify_active"), bool):
        target["identify_active"] = bool(target.get("identify_active")) or ses_candidate.get("identify_active")
    if isinstance(ses_candidate.get("present"), bool):
        # Occupancy moves as one decision: the value, its source and any
        # equal-strength conflict. Without the source and conflict a weaker
        # zero SAS hint is re-read as live empty evidence (#1214).
        target["present"] = ses_candidate.get("present")
        target["presence_source"] = ses_candidate.get("presence_source")
        target["presence_conflict"] = ses_candidate.get("presence_conflict") is True
