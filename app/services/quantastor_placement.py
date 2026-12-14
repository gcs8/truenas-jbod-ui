"""Physical-bay claims for a selected QuantaStor node or enclosure."""
from __future__ import annotations

import re
from collections import defaultdict
from typing import TYPE_CHECKING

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
    hardware_ids = {hw for d in group if (hw := _text(d.raw.get("hwDiskId")))}
    if len(plain) != 1 or len(hardware_ids) > 1:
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


def quantastor_bay_claims(records: list[DiskRecord], selected: str, node_view: bool) -> PlacementIndex[DiskRecord]:
    groups = defaultdict(list)
    for disk in records:
        row = disk.raw
        serial = _text(row.get("serialNumber")) or row.get("serial")
        identity = _identity(row.get("storageSystemId"), serial, row.get("scsiId"))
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
