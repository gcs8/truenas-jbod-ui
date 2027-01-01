"""Indexes of disk observations admitted to physical placement."""
from __future__ import annotations

import re
from collections.abc import Collection, Hashable, Iterable
from typing import TYPE_CHECKING

from app.services.bay_lights import _plain, _says_nothing
from app.services.parsers import normalize_hex_identifier, normalize_lookup_keys
from app.services.placement_index import AliasClaims

if TYPE_CHECKING:
    from app.services.inventory import DiskRecord


def index_disks_by_sas(entries: Iterable[tuple[DiskRecord, set[str], set[str]]]) -> dict[str, DiskRecord]:
    """Prefer an exact identity; withhold a tie even if a weaker alias exists."""
    claims: AliasClaims[DiskRecord] = AliasClaims()
    for disk, exact, shifted in entries:
        for rank, aliases in enumerate((shifted, exact)):
            for alias in aliases:
                claims.add(alias, id(disk), disk, rank)
    return claims.unique()


def _drive(disk: DiskRecord) -> Hashable:
    """The drive a record describes. Two paths to it have one serial and one ID, and NVMe namespaces one controller."""
    serial = _plain(disk.serial)
    namespace = re.fullmatch(r"(nvme\d+)n\d+", disk.device_name or "")
    lun = namespace[1] if namespace else normalize_hex_identifier(disk.lunid) or disk.identifier
    return (serial, lun) if lun and not _says_nothing(serial) else id(disk)


def index_disks_by_key(disks: Iterable[DiskRecord], preferred: Collection[int] = ()) -> dict[str, DiskRecord]:
    """Find a disk by any of its names, the same one in every order of ``disks``.

    A disk's own names outrank names it only borrows, such as another path's or a neighbouring LUN ID.
    A name that two drives claim finds neither. Among the records of one drive, those in ``preferred`` go first.
    """
    def order(disk: DiskRecord) -> tuple:
        names = (disk.device_name, disk.path_device_name, disk.serial, disk.lunid, disk.identifier, disk.enclosure_id, disk.slot)
        return (id(disk) not in preferred, *("" if name is None else str(name) for name in names))

    claims: AliasClaims[DiskRecord] = AliasClaims()
    first: dict[tuple[Hashable, str, bool], DiskRecord] = {}
    for disk in sorted(disks, key=order):
        drive = _drive(disk)
        own = {normalize_hex_identifier(disk.lunid)}.union(*map(normalize_lookup_keys, (
            disk.device_name, disk.path_device_name, disk.serial, disk.identifier)))
        for key in disk.lookup_keys:
            is_own = key in own
            claims.add(key, drive, first.setdefault((drive, key, is_own), disk), rank=int(is_own))
    return claims.unique()
