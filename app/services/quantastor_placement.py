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


def _member_identity(disk: DiskRecord) -> tuple | None:
    row = disk.raw
    member = row.get("quantastor_pool_device")
    if not isinstance(member, dict):
        return None
    serial = _text(row.get("serialNumber")) or _text(row.get("serial"))
    scsi = _text(row.get("scsiId"))
    member_serial = _text(member.get("physicalDiskSerialNumber"))
    member_scsi = _text(member.get("physicalDiskScsiId"))
    node = _text(row.get("storageSystemId"))
    if not (node and node == _text(member.get("storageSystemId")) and serial and member_serial
            and serial.casefold() == member_serial.casefold() and scsi and member_scsi
            and scsi.casefold() == member_scsi.casefold() and _text(member.get("physicalDiskId"))):
        return None
    # Group only rows joined to the same actual pool member on this node.
    return (id(member), node, disk.enclosure_id, disk.slot)


def quantastor_bay_claims(records: list[DiskRecord], selected: str, node_view: bool) -> PlacementIndex[DiskRecord]:
    groups = defaultdict(list)
    for disk in records:
        if disk.slot is not None and (key := _member_identity(disk)) is not None:
            groups[key].append(disk)

    aliases = {}
    for group in groups.values():
        if len(group) < 2:
            continue
        # A member can name any layer of a single raw / device-mapper stack.
        # Two plain disks with copied serial and SCSI IDs are still ambiguous.
        paths = [_text(d.raw.get("devicePath")) for d in group]
        if (any(not p or not p.startswith("/dev/") for p in paths) or len(set(paths)) != len(paths)
                or sum(not re.fullmatch(r"/dev/(?:dm-[0-9]+|mapper/[^/]+)", p) for p in paths if p) != 1):
            continue
        named = [d for d in group if _text(d.raw.get("id")) ==
                 _text(d.raw["quantastor_pool_device"].get("physicalDiskId"))]
        if len(named) == 1:
            aliases.update((id(d), named[0]) for d in group)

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
