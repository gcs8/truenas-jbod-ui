"""Indexes of disk observations admitted to physical placement."""
from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from itertools import combinations
from typing import TYPE_CHECKING, Any

from app.services.bay_lights import _one_nvme_drive, _plain, _says_nothing, certainly_different
from app.services.parsers import normalize_device_name, normalize_hex_identifier, normalize_lookup_keys
from app.services.placement_index import AliasClaims
from app.services.quantastor_placement import row_order

if TYPE_CHECKING:
    from app.models.domain import ManualMapping
    from app.services.inventory import DiskRecord


def index_disks_by_sas(entries: Iterable[tuple[DiskRecord, set[str], set[str]]]) -> dict[str, DiskRecord]:
    """Prefer an exact identity; withhold a tie even if a weaker alias exists."""
    claims: AliasClaims[DiskRecord] = AliasClaims()
    for disk, exact, shifted in entries:
        for rank, aliases in enumerate((shifted, exact)):
            for alias in aliases:
                claims.add(alias, id(disk), disk, rank)
    return claims.unique()


def same_drive(one: DiskRecord, other: DiskRecord) -> bool:
    """Whether two records describe one drive, such as two paths to it, or a second record without a serial number."""
    if one is other:
        return True
    if certainly_different(one, other, namespaces=False) and not _one_nvme_drive(one, other):
        return False
    if one.device_name and one.device_name == other.device_name:
        # A device name counts only on its own host.
        return one.raw.get("storageSystemId") == other.raw.get("storageSystemId")
    return any(left == right and not _says_nothing(left) for left, right in (
        (_plain(one.serial), _plain(other.serial)),
        (_plain(normalize_hex_identifier(one.lunid)), _plain(normalize_hex_identifier(other.lunid))),
        (_plain(one.identifier), _plain(other.identifier)),
    ))


def index_disks_by_key(disks: Iterable[DiskRecord], preferred: Collection[int] = ()) -> dict[str, DiskRecord]:
    """Find a disk by any of its names, the same one in every order of ``disks``.

    A disk's own names outrank names it only borrows, such as another path's or a neighbouring LUN ID.
    A name that two drives claim finds neither. Among the records of one drive, those in ``preferred`` go first.
    """
    def order(disk: DiskRecord) -> tuple:
        names = (disk.device_name, disk.path_device_name, disk.serial, disk.lunid, disk.identifier, disk.enclosure_id, disk.slot)
        unproven = (_says_nothing(_plain(disk.serial)), not disk.lunid)  # The record that tells most about the drive goes first.
        return (id(disk) not in preferred, *unproven, *("" if name is None else str(name) for name in names))

    own: dict[str, list[DiskRecord]] = {}
    borrowed: dict[str, list[DiskRecord]] = {}
    for disk in sorted(disks, key=order):
        names = {normalize_hex_identifier(disk.lunid)}.union(*map(normalize_lookup_keys, (
            disk.device_name, disk.path_device_name, disk.serial, disk.identifier)))
        for key in disk.lookup_keys:
            (own if key in names else borrowed).setdefault(key, []).append(disk)
    return {
        key: claimants[0] for key, claimants in {**borrowed, **own}.items()
        if all(same_drive(*pair) for pair in combinations(claimants, 2))
    }


def index_disks_by_vendor_slot(disks: Iterable[DiskRecord], enclosure_id: str) -> dict[tuple[str | None, int], DiskRecord]:
    """The disk of each bay number that the UniFi storage service gives, unless two drives have that number."""
    bays: dict[int, list[DiskRecord]] = {}
    for disk in sorted(disks, key=lambda disk: disk.device_name or ""):
        if isinstance(slot := disk.raw.get("vendor_slot"), int):
            bays.setdefault(slot, []).append(disk)
    return {
        (scope, slot): found[0] for slot, found in bays.items() for scope in (enclosure_id, None)
        if all(same_drive(found[0], disk) for disk in found)
    }


def settle_disputed_rows(bays: Mapping[int, dict[str, Any]], disks_by_key: Mapping[str, DiskRecord]) -> None:
    """Rows that name two disks for one bay dispute it only if these are two drives, not two paths to one."""
    for bay in bays.values():
        rows = sorted(bay.pop("disputed", ()), key=lambda row: str(row["device_hint"]))
        known = [(row, disk) for row in rows if (disk := disks_by_key.get(row["device_hint"].lower()))]
        if known and all(same_drive(one, other) for (_, one), (_, other) in combinations(known, 2)):
            bay.update(known[0][0])


def settle_vendor_rows(
    rows: Iterable[dict[str, Any]],
    slot_of: Callable[[Any], int | None],
    disks_by_key: Mapping[str, DiskRecord],
    saved: Mapping[int, ManualMapping],
) -> dict[int, dict[str, Any] | None]:
    """The UniFi storage service's row for each bay, or None for a bay with rows of two disks.

    A disk that it lists in several bays is in the one where it is assigned, or in the only one without another
    assigned disk. Otherwise, its rows lose their disk.
    """
    def disk_of(*names: Any) -> str:
        names = tuple(str(name).strip().lower() for name in names if name)
        disk = next((disk for name in names if (disk := disks_by_key.get(name))), None)
        serial = _plain(disk.serial) if disk else ""
        return serial if serial and not _says_nothing(serial) else next(iter(names), "")

    bays: dict[int, list[tuple[str, dict[str, Any]]]] = {}
    for row in sorted(rows, key=row_order):
        if (slot := slot_of(row.get("slot"))) is not None:
            bays.setdefault(slot, []).append((disk_of(row.get("serial"), normalize_device_name(row.get("node"))), row))
    assigned = {bay: disk_of(mapping.serial, mapping.device_name) for bay, mapping in saved.items()}
    settled: dict[int, dict[str, Any] | None] = {}
    for slot, claims in bays.items():
        disk, row = claims[0]
        listed = {bay for bay, others in bays.items() if any(other == disk for other, _ in others)}
        listed = {bay for bay in listed if assigned.get(bay) == disk} or {bay for bay in listed if bay not in assigned}
        if len({other for other, _ in claims}) > 1:
            settled[slot] = None
        elif disk and slot not in assigned and listed != {slot}:
            settled[slot] = {**row, "node": None, "serial": None, "model": None, "size": None}
        else:
            settled[slot] = row
    return settled


def vendor_row_of_each_disk(rows: Iterable[dict[str, Any]], slot_of: Callable[[Any], int | None]) -> dict[str, dict[str, Any]]:
    """The UniFi storage service's row by device name. One that it lists in several bays keeps its details, but no bay."""
    found: dict[str, dict[str, Any]] = {}
    for row in sorted(rows, key=lambda row: (slot_of(row.get("slot")) is None, row_order(row))):
        if name := normalize_device_name(row.get("node")):
            held, slot = found.setdefault(name.lower(), row), slot_of(row.get("slot"))
            if slot is not None and slot != slot_of(held.get("slot")):
                found[name.lower()] = {**held, "slot": None}
    return found
