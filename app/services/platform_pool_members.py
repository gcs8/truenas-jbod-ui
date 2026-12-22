"""Pool and vdev aliases reported by Linux and ESXi disk inventory."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

from app.config import normalize_value_text
from app.services.parsers import ZpoolMember, normalize_lookup_keys, normalize_text
from app.services.placement_index import AliasClaims

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.models.domain import SlotView
    from app.services.inventory import DiskRecord


def build_linux_topology_members(disk_records: list[DiskRecord]) -> dict[str, ZpoolMember]:
    members: AliasClaims[ZpoolMember] = AliasClaims()
    for disk in disk_records:
        top_array_name = normalize_text(disk.raw.get("top_array_name"))
        top_mountpoint = normalize_text(disk.raw.get("top_mountpoint"))
        role = normalize_text(disk.raw.get("top_role")) or "data"
        if not top_array_name and not top_mountpoint:
            continue
        pool_name = normalize_text(disk.pool_name) or top_mountpoint or top_array_name or "linux"
        topology_parts = [pool_name]
        if top_array_name and top_array_name != pool_name:
            topology_parts.append(top_array_name)
        topology_parts.append(role)
        topology_label = " > ".join(filter(None, topology_parts))
        member = ZpoolMember(
            pool_name=pool_name,
            vdev_class=role,
            vdev_name=top_array_name or pool_name or disk.device_name,
            topology_label=topology_label,
            health=disk.health,
            raw_name=disk.device_name or "",
            raw_path=f"/dev/{disk.path_device_name or disk.device_name}" if (disk.path_device_name or disk.device_name) else None,
        )
        for value in (disk.device_name, disk.path_device_name, disk.identifier, *disk.smart_devices):
            for key in normalize_lookup_keys(value):
                members.add(key, id(disk), member)
    return members.unique()


def build_esxi_topology_members(disk_records: list[DiskRecord]) -> dict[str, ZpoolMember]:
    members: AliasClaims[ZpoolMember] = AliasClaims()
    for disk in disk_records:
        slot_key = normalize_text(disk.raw.get("storcli_slot")) or normalize_text(disk.device_name)
        storcli_state = normalize_text(
            disk.raw.get("storcli_state")
            or (
                disk.raw.get("storcli_physical_drive", {}).get("state")
                if isinstance(disk.raw.get("storcli_physical_drive"), dict)
                else None
            )
        )
        is_jbod_member = (storcli_state or "").upper() == "JBOD" and not normalize_text(
            " + ".join(disk.raw.get("virtual_drive_names") or [])
            if isinstance(disk.raw.get("virtual_drive_names"), list)
            else None
        )
        if is_jbod_member:
            pool_name = normalize_text(disk.pool_name) or "ESXi local JBOD"
            topology_label = " > ".join(
                filter(
                    None,
                    [
                        "ESXi local Enc",
                        f"slot {slot_key}" if slot_key else None,
                        "direct disk",
                    ],
                )
            )
            vdev_class = "JBOD"
        else:
            pool_name = normalize_text(disk.pool_name) or "ESXi local RAID"
            raw_raid_levels = disk.raw.get("virtual_drive_raid_levels")
            raid_levels = [
                level
                for level in dict.fromkeys(
                    normalize_value_text(value)
                    for value in (
                        raw_raid_levels
                        if isinstance(raw_raid_levels, list)
                        else []
                    )
                )
                if level and level.upper() not in {"NA", "N/A", "JBOD"}
            ]
            fallback_raid_level = normalize_text(disk.raw.get("esxi_raid_level"))
            if (
                not raid_levels
                and fallback_raid_level
                and fallback_raid_level.upper() not in {"NA", "N/A", "JBOD"}
            ):
                raid_levels.append(fallback_raid_level)
            raid_label = " + ".join(raid_levels) if raid_levels else "RAID"
            topology_label = " > ".join(
                filter(
                    None,
                    [
                        pool_name,
                        f"{raid_label} member",
                        f"slot {slot_key}" if slot_key else None,
                    ],
                )
            )
            vdev_class = (
                re.sub(r"[^a-z0-9]+", "", raid_levels[0].lower())
                if len(raid_levels) == 1
                else "raid"
            )
        member = ZpoolMember(
            pool_name=pool_name,
            vdev_class=vdev_class,
            vdev_name=slot_key or disk.device_name,
            topology_label=topology_label,
            health=disk.health,
            raw_name=disk.device_name or "",
            raw_path=None,
        )
        disk_keys: set[str] = set()
        for value in (
            disk.device_name,
            disk.serial,
            disk.identifier,
            disk.raw.get("connector_name"),
            disk.raw.get("connected_port"),
            disk.raw.get("storcli_slot"),
            disk.raw.get("storcli_controller_slot"),
        ):
            disk_keys.update(normalize_lookup_keys(str(value) if value is not None else None))
        for key in disk_keys:
            members.add(key, id(disk), member)
    return members.unique()


def storcli_printed_bays(slots: Iterable[SlotView]) -> dict[str, str]:
    """The number printed on the bay of each StorCLI drive, by its "enclosure:slot".

    Only where the controller's own slot is that bay's index. Elsewhere, as on
    the FatTwin rear bays, the two count differently and the drive keeps the
    controller's number.
    """
    return {
        key: view.slot_label
        for view in slots
        if (key := normalize_text(view.raw_status.get("storcli_slot"))) and key.rpartition(":")[2] == str(view.slot)
    }
