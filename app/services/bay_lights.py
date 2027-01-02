"""What the hardware itself reports about a bay, and which BMC position is its own.

The locate light belongs to the bay (#2048): its position comes from what the
hardware reads there, never from a saved assignment. Only a bay without any
reading and without another light keeps the light of its assigned disk, and
only while nothing contradicts that assignment.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from typing import TYPE_CHECKING, Any, NamedTuple

from app.models.domain import SlotState, SlotView
from app.services.identifier_search import _PLACEHOLDERS
from app.services.mapping_store import resolve_physical_mapping_scope
from app.services.parsers import (
    ParsedSSHData,
    SESMapEnclosure,
    extract_enclosure_slot_candidates,
    is_ahci_sgpio_enclosure,
    normalize_device_name,
    normalize_hex_identifier,
    normalize_lookup_keys,
    normalize_text,
)

if TYPE_CHECKING:
    from app.services.inventory import DiskRecord
    from app.services.supermicro_bmc import BMCInventory

BMC_POSITION_KEYS = (
    "bmc_controller_id", "bmc_physical_index", "bmc_slot_number", "bmc_enclosure_id", "bmc_identify_active",
)
# Which of the bay's readings describes the position that a light backend uses.
LED_READING_SOURCES = {
    "supermicro_bmc": "bmc", "api": "api", "unifi_fault": "api",
    "ssh": "ses", "scale_sg_ses": "ses", "quantastor_sg_ses": "ses",
}
# Readings used only for lights and notices. A page never shows them as a mapping source.
API_ROW, SERIAL_TEXT = "api-enclosure-row", "serial-text"
# These only say that a disk has this bay's number. The bay's own enclosure didn't read it there.
SLOT_NUMBERS = {"api-slot", "api-slot-fallback", "ses-slot-map", API_ROW}
CHECK_SERIAL = "Check the serial number before you pull a drive."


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


def clearly_placed_disks(readings: Mapping[int, Iterable[BayReading]]) -> dict[int, DiskRecord]:
    """Return the disk of each bay whose readings agree and are not shared with another bay.

    When the API and SES number the bays differently, a bay reads two disks or
    two bays read one. Then nothing says which BMC position belongs to which
    bay, and the bay must use its own API or SES light instead.
    """
    scoped: dict[int, dict[int, DiskRecord]] = {}
    unscoped: dict[int, DiskRecord] = {}
    for slot, bay in readings.items():
        scoped[slot] = {}
        for reading in bay:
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


def _plain(serial: str | None) -> str:
    return "".join(filter(str.isalnum, (serial or "").casefold()))


def _same_disk(one: DiskRecord, other: DiskRecord) -> bool:
    if one is other:
        return True
    if certainly_different(one, other):
        return False  # Two placeholders are alike, too.
    return any(left and left == right for left, right in (
        (_plain(one.serial), _plain(other.serial)),
        (normalize_hex_identifier(one.lunid), normalize_hex_identifier(other.lunid)),
    ))


def _other_serial(reported: str | None, serial: str | None) -> bool:
    """Whether two serials differ in more than punctuation, or in a prefix or suffix that one source leaves out."""
    one, other = _plain(reported), _plain(serial)
    return bool(one and other) and one not in other and other not in one


def _drive_id(text: str | None) -> str | None:
    """A drive's own number (NAA or EUI-64), or None for anything else a source writes there."""
    found = re.fullmatch(r"(?:scsi-3|wwn-0x|naa\.|0x|3|eui\.)?([235][0-9a-f]{15}|6[0-9a-f]{31}|(?<=eui\.)[0-9a-f]{16})",
                         (text or "").strip().lower().replace(":", ""))
    return found[1] if found and found[1].strip("0") else None


def _serial_and_id(text: str | None) -> tuple[str | None, str | None]:
    """The two parts of SERIAL_LUNID, which TrueNAS gives for a disk without a serial number of its own."""
    serial, _, lunid = (text or "").rpartition("_")
    number = _drive_id(lunid) if serial else None
    return (serial, number) if number else (text, None)


def _real_serial(disk: DiskRecord, *, siblings: bool = False) -> str | None:
    """Without a serial number, sources fill in the LUN ID, a word or zeros, or give both as SERIAL_LUNID.

    Some real serial numbers look like a drive ID, or end like one. Beside another ID that is no LUN ID.
    `siblings` says that this disk is compared with another namespace of its NVMe drive.
    """
    number, looks_like = _drive_id(disk.lunid), _drive_id(disk.serial)
    if looks_like:
        return looks_like if siblings and number and number != looks_like and not _says_nothing(looks_like) else None
    serial, end = _serial_and_id(disk.serial)
    text = _plain(serial if end == number else disk.serial)
    filled_in = text == _plain(disk.lunid) or (number and number in text)
    return None if filled_in or _says_nothing(text) else text


def _says_nothing(text: str) -> bool:
    return len(set(text)) < 2 or text in _PLACEHOLDERS | {"unknown", "na", "none", "null"}


def _nvme_siblings(one: DiskRecord, other: DiskRecord) -> bool:
    """Whether these are two namespaces of one NVMe drive, as nvme0n1 and nvme0n2. Each has an ID of its own."""
    names = [disk.device_name or "" for disk in (one, other)]
    drives = [re.fullmatch(r"(nvme\d+)n\d+", name) for name in names]
    return names[0] != names[1] and all(drives) and drives[0][1] == drives[1][1]


def _one_nvme_drive(one: DiskRecord, other: DiskRecord) -> bool:
    return _nvme_siblings(one, other) and not certainly_different(one, other)


def certainly_different(one: DiskRecord, other: DiskRecord, *, namespaces: bool = True) -> bool:
    """Only two real serial numbers, or two real drive IDs, can prove that. Everything else proves nothing.

    The IDs of two namespaces of one NVMe drive prove nothing either, unless `namespaces` is false.
    """
    if one is other or (one.identifier and one.identifier == other.identifier):
        return False
    if any(len(text or "") > 200 for disk in (one, other) for text in (disk.serial, disk.lunid)):
        return False  # No drive has such a name, and every bay would compare it.
    # The names of two namespaces can be out of date. Only then does it take a serial number to tell two drives apart.
    ids, siblings = [_drive_id(disk.lunid) for disk in (one, other)], _nvme_siblings(one, other)
    serials = [_real_serial(disk, siblings=siblings) for disk in (one, other)]
    # The same serial or LUN ID is the same disk, unless both only say that there is none.
    alike = [{_plain(disk.serial) for disk in (one, other)}, {_plain(normalize_hex_identifier(disk.lunid)) for disk in (one, other)}]
    if (ids[0] and ids[0] == ids[1]) or any(len(texts) == 1 and not _says_nothing(*texts) for texts in alike):
        return False
    if all(serials) and _other_serial(*serials):
        # Between two namespaces without any LUN ID, the ends of SERIAL_LUNID prove nothing.
        parts = [_serial_and_id(disk.serial) for disk in (one, other)]
        no_ids = all(_says_nothing(_plain(disk.lunid).removeprefix("0x")) for disk in (one, other))
        return not (siblings and no_ids and all(end for _, end in parts) and _plain(parts[0][0]) == _plain(parts[1][0]))
    if all(serials):
        # Two serial numbers can be alike and still differ. Then the IDs decide where one was taken out of SERIAL_LUNID
        # or looks like an ID, unless it is the serial number that the other source gives.
        plain = [serial == _plain(disk.serial) and not _drive_id(disk.serial) for serial, disk in zip(serials, (one, other))]
        if all(plain) or (any(plain) and serials[0] == serials[1]):
            return False
    return all(ids) and not (namespaces and siblings)


def _short(name: str | None) -> str | None:
    """A name in a notice. Every bay keeps its notices, and a real serial number is far shorter."""
    return name if name is None or len(name) <= 80 else f"{name[:38]}...{name[-39:]}"


def _called(disk: DiskRecord) -> str | None:
    """What a notice calls a disk: its serial number, unless that only says that there is none."""
    serial = None if _says_nothing(_plain(disk.serial)) else disk.serial
    return _short(serial or disk.device_name or disk.lunid or disk.serial)


def _called_apart(one: DiskRecord, other: DiskRecord) -> tuple[str | None, str | None]:
    """What a notice calls two disks. One device name can stand for both, and then their IDs tell them apart."""
    names = _called(one), _called(other)
    return names if names[0] != names[1] else (_short(one.lunid) or names[0], _short(other.lunid) or names[1])


def note_other_disk(
    view: SlotView, source: str, read: Iterable[DiskRecord], shown: DiskRecord | None, others: Iterable[DiskRecord] = (),
) -> None:
    """Remember what to say when this light is turned on at a bay that holds another disk than the page shows.

    `others` are the disks that the rest of the bay's readings name.
    """
    disks = list(read)
    if not view.led_supported or shown is None or not disks or any(_same_disk(disk, shown) for disk in disks):
        return
    # Another namespace of the shown drive needs no notice, unless a reading of this bay names another drive.
    other = next((disk for disk in (*disks, *others) if not _same_disk(disk, shown) and not _one_nvme_drive(disk, shown)), None)
    if other is None:
        return
    found, page = _called_apart(other, shown)
    note_disk_name(view, source, f"disk {found}" if found else "another disk", shown, page)


def note_disk_name(view: SlotView, source: str, found: str, shown: DiskRecord | None, page: str | None = None) -> None:
    page = page or (_called(shown) if shown else _short(view.serial or view.gptid)) or "another disk"
    view.led_notices[source] = (
        f"Bay {view.slot_label}: the hardware reports {found} at this light, but the page shows {page}. {CHECK_SERIAL}"
    )


def is_shelf(name: str | None, label: str | None) -> bool:
    """The motherboard's SATA ports are listed as an enclosure, too, but aren't a shelf."""
    return not is_ahci_sgpio_enclosure(SESMapEnclosure(enclosure_name=name, enclosure_label=label))


def shelf_ids(enclosures: Iterable[SESMapEnclosure]) -> set[str | None]:
    return {item.enclosure_id for item in enclosures if is_shelf(item.enclosure_name, item.enclosure_label)}


def _of_this_shelf(readings: list[BayReading]) -> list[BayReading]:
    """With several shelves, SES's bare slot number can be another one's. What this shelf read comes by name, too.

    TrueNAS's always counts: `bay_readings` leaves out the disks that it files under another shelf.
    """
    return [reading for reading in readings if reading.mapping_source != "ses-slot-map"]


def note_bay_readings(view: SlotView, readings: Iterable[BayReading], shown: DiskRecord | None) -> None:
    """Judge the API's and the enclosure's light each by its own reading: their bay numbers can differ."""
    api: list[DiskRecord] = []
    ses: list[DiskRecord] = []
    for reading in readings:
        (api if reading.mapping_source.startswith("api-") else ses).append(reading.disk)
    note_other_disk(view, "api", api or ses, shown, ses)
    note_other_disk(view, "ses", ses or api, shown, api)


def note_empty_bay(view: SlotView, source: str, shown: DiskRecord | None) -> None:
    """For a bay that this light's own source calls empty, not for one it didn't read."""
    if view.led_supported and (shown is not None or view.serial or view.gptid):
        note_disk_name(view, source, "no disk", shown)


def _api_row_says_empty(row: Mapping[str, Any]) -> bool:
    text = " ".join(str(row.get(key) or "") for key in ("status", "value", "value_raw")).lower()
    return not row.get("device_hint") and any(word in text for word in ("not installed", "empty", "absent"))


def shelf_key(enclosure_id: str | None) -> str:
    """The same for every way to write one shelf's ID."""
    return re.sub("^0[0x]*|[:-]", "", (resolve_physical_mapping_scope(enclosure_id) or "").casefold())


class BayLights:
    """The lights of one shelf, and the disk the page shows in each of its bays."""

    def __init__(
        self,
        slots: Iterable[int],
        bays: Mapping[int, Mapping[str, Any]],
        enclosure_id: str | None,
        disks_by_key: Mapping[str, DiskRecord],
        disks_by_slot: Mapping[tuple[str | None, int], DiskRecord],
        disks_by_sas: Mapping[str, DiskRecord],
        ssh_data: ParsedSSHData,
        platform: str,
        *,
        bmc_drive_of: Callable[[DiskRecord | None], DiskRecord | None],
        api_bays: Mapping[int, Mapping[str, Any]] | None = None,
        api_shelves: Iterable[dict[str, Any]] = (),
        ses_shelves: Iterable[SESMapEnclosure] | None = None,
        other_shelves: Collection[str] | None = None,
        bmc_inventory: BMCInventory | None = None,
    ) -> None:
        self._matched, self._other_shelves = any(bay.get("ses_targets") for bay in bays.values()), other_shelves
        counts = Counter(pos for d in (bmc_inventory.drives if bmc_inventory else ())
                         for pos in _bmc_positions(d.controller_id, d.physical_index, d.slot_number, d.enclosure_id))
        self._shared_bmc_positions = {pos for pos, n in counts.items() if n > 1}
        self._by_key, self._by_slot, self._by_sas = disks_by_key, disks_by_slot, disks_by_sas
        self._ses_shelves = ssh_data.ses_enclosures if ses_shelves is None else ses_shelves
        self._ses_slot_devices, self._api_shelves = ssh_data.ses_slot_to_device, api_shelves
        listed = [row for row in api_shelves if is_shelf(row.get("name"), row.get("label"))]
        self._shares_slots = max(len(shelf_ids(self._ses_shelves)), len(listed)) > 1
        self._enclosure_id = enclosure_id
        self._bmc_drive_of = bmc_drive_of
        self._serial_hints: dict[int, str | None] = {}
        self._by_text: dict[str, list[DiskRecord]] | None = None
        self.readings: dict[int, list[BayReading]] = {}
        for slot in slots:
            bay = bays.get(slot, {})
            self._serial_hints[slot] = normalize_text(bay.get("serial_hint"))
            self.readings[slot] = [] if slot_has_live_empty_evidence(bay) else list(bay_readings(
                slot, enclosure_id or normalize_text(bay.get("enclosure_id")), bay,
                disks_by_key, disks_by_slot, disks_by_sas, ssh_data, platform,
            ))
            if disk := self._by_serial_text(self._serial_hints[slot]):
                self.readings[slot].append(BayReading(disk, SERIAL_TEXT))
        self.placed = {
            slot: disk for slot, disk in clearly_placed_disks(self.readings).items()
            if any(reading.mapping_source != SERIAL_TEXT for reading in self.readings[slot])
        }
        self.drives = {slot: bmc_drive_of(disk) for slot, disk in self.placed.items()}
        self.shown: dict[int, DiskRecord | None] = {}
        self.replaced: list[DiskRecord] = []
        self._shelf_names = {slot: bool(bay.get("device_names_source")) for slot, bay in bays.items() if platform in {"core", "scale"}}
        self._api_empty = {slot for slot, bay in (api_bays or {}).items() if _api_row_says_empty(bay)}
        for slot, bay in (api_bays or {}).items():
            # The merged bay keeps the stronger SES name, or fills in the API's when SES has none.
            # The API's own light goes by the API's name, and the SES light doesn't.
            if slot in self.readings and (disk := self._named(bay.get("device_hint"))):
                from_ses = bool(bays.get(slot, {}).get("device_names_source"))
                self.readings[slot] = [
                    reading for reading in self.readings[slot]
                    if from_ses or reading.disk is not disk or reading.mapping_source not in {"device-name", "device-hint"}
                ] + [BayReading(disk, API_ROW)]

    def _named(self, device: Any) -> DiskRecord | None:
        name = normalize_device_name(device) if isinstance(device, str) else None
        return self._by_key.get(name.lower()) if name else None

    def _by_serial_text(self, serial: str | None) -> DiskRecord | None:
        """The one known disk with these letters and digits. Good enough for a light, never for whose data it is (#987)."""
        text = _plain(serial)
        if not text:
            return None
        if self._by_text is None:
            self._by_text = {}
            for disk in {id(disk): disk for disk in self._by_key.values()}.values():
                self._by_text.setdefault(_plain(disk.serial), []).append(disk)
        known = self._by_text.get(text, [])
        return known[0] if len(known) == 1 else None

    def _placed_elsewhere(self, disk: DiskRecord) -> bool:
        """The disk's own record names a slot, which is not in the unread bay, or another shelf."""
        def shelf(value: str | None) -> str:
            return (resolve_physical_mapping_scope(value) or "").casefold().removeprefix("0x")

        # QuantaStor files a disk without a shelf under its system.
        unshelved = disk.enclosure_id in {None, normalize_text(str(disk.raw.get("storageSystemId") or ""))}
        return disk.slot is not None or (not unshelved and shelf(disk.enclosure_id) != shelf(self._enclosure_id))

    def _read_elsewhere(self) -> set[int]:
        """The disks that an enclosure reads in another bay than the one whose number they have on this shelf.

        The bay with the same number counts only on an enclosure that is certainly another shelf: it can also be this
        very bay, read by the other node. The motherboard's SATA ports never are a shelf.
        """
        several = sum(is_shelf(row.get("name"), row.get("label")) for row in self._api_shelves) > 1
        own = shelf_key(self._enclosure_id)
        read: set[int] = set()
        for shelf in self._ses_shelves:
            key = shelf_key(shelf.enclosure_id)
            certain = key in self._other_shelves if self._other_shelves is not None else key != own if key else self._matched
            if (certain or self._matched or (several and not key)) and not is_ahci_sgpio_enclosure(shelf):
                for number, bay in shelf.slots.items():
                    disks = [*map(self._named, bay.device_names), self._by_serial_text(bay.serial),
                             self._by_sas.get(normalize_hex_identifier(bay.sas_address) or "")]
                    same_bay = None if certain else self.placed.get(number)
                    read |= {id(disk) for disk in disks if disk is not None and disk is not same_bay}
        return read

    def _mark_other_bays(self, views: Iterable[SlotView]) -> None:
        """Identify must not light a disk read on another bay, or a BMC position reported for two disks."""
        lit = [view for view in views if view.led_backend == "supermicro_bmc"]
        elsewhere = self._read_elsewhere() if lit else set()
        for view in lit:
            disk, readings = self.placed.get(view.slot, self.shown.get(view.slot)), self.readings.get(view.slot, [])
            view.lights_other_bay = id(disk) in elsewhere and {reading.mapping_source for reading in readings} <= SLOT_NUMBERS
            view.shared_bmc_position = any(pos in self._shared_bmc_positions for pos in _bmc_positions(
                *(view.raw_status.get(key) for key in BMC_POSITION_KEYS[:4]),
            ))

    def _read_anywhere(self) -> set[int]:
        """Every disk that any API row or SES bay of this system places, on this shelf or another."""
        disks = [reading.disk for bay in self.readings.values() for reading in bay]
        disks += self._by_slot.values()
        disks += map(self._named, self._ses_slot_devices.values())
        for shelf in self._ses_shelves:
            for bay in (*shelf.slots.values(), *shelf.unmapped_slots):
                disks += map(self._named, bay.device_names)
                disks.append(self._by_sas.get(normalize_hex_identifier(bay.sas_address) or ""))
        for shelf in self._api_shelves:
            rows, _meta = extract_enclosure_slot_candidates([shelf], None, 1 << 16, 0)
            disks += (self._named(row.get("device_hint")) for row in rows.values())
        return {id(disk) for disk in disks if disk is not None}

    def finish(self, views: list[SlotView], *, bmc_available: bool) -> None:
        """Add the notices, and keep the assigned disk's light where nothing else is known."""
        unlit: list[tuple[SlotView, DiskRecord]] = []
        for view in views:
            shown = self.shown.get(view.slot)
            if view.led_supported:
                self._note(view, shown)
            elif shown is not None and bmc_available and not self.readings.get(view.slot, True):
                unlit.append((view, shown))
        if unlit:
            self._light_assigned(unlit)
        self._mark_other_bays(views)

    def _light_assigned(self, unlit: list[tuple[SlotView, DiskRecord]]) -> None:
        read = self._read_anywhere()
        shown_in = Counter(id(disk) for disk in self.shown.values() if disk is not None)
        drives = {id(drive): drive for drive in (
            *self.drives.values(), *(self._bmc_drive_of(disk) for disk in self.shown.values()),
        ) if drive is not None}
        shown_in.update(map(id, self.replaced))
        positions = Counter(_position(drive) for drive in drives.values())
        for view, shown in unlit:
            drive, hint = self._bmc_drive_of(shown), self._serial_hints[view.slot]
            if (
                view.slot in self._api_empty
                or drive is None or None in _position(drive) or positions[_position(drive)] != 1
                or id(shown) in read or shown_in[id(shown)] != 1 or self._placed_elsewhere(shown)
                or _other_serial(hint, shown.serial)
            ):
                continue
            point_light_at(view.raw_status, drive, identify_active=view.identify_active)
            view.identify_active = view.raw_status["identify_active"]
            if view.identify_active:
                view.state = SlotState.identify
            view.led_supported, view.led_backend, view.led_reason = True, "supermicro_bmc", None
            view.led_notices["bmc"] = (
                f"Bay {view.slot_label} couldn't be read. Its light follows your saved assignment. {CHECK_SERIAL}"
            )

    def _note(self, view: SlotView, shown: DiskRecord | None) -> None:
        readings, hint = self.readings.get(view.slot, []), self._serial_hints.get(view.slot)
        known = _of_this_shelf(readings) if self._shares_slots else readings
        note_bay_readings(view, known, shown)
        if view.slot in self._api_empty and not any(reading.mapping_source.startswith("api-") for reading in readings):
            note_empty_bay(view, "api", shown)
        if view.slot in self.placed:
            note_other_disk(view, "bmc", [self.placed[view.slot]], shown, [reading.disk for reading in known])
        if hint and not readings and view.slot not in self._api_empty and shown is not None and _other_serial(hint, shown.serial):
            # The bay reported a serial that belongs to no known disk.
            for source in ("api", "ses"):
                note_disk_name(view, source, f"disk {_short(hint)}", shown)
        # Which source is right can't be known, so this only says that they disagree. The light stays as it is.
        listed = [reading for reading in readings if view.slot in self._shelf_names and not reading.unscoped]
        truenas = [reading for reading in listed if reading.mapping_source.startswith("api-")]
        agreed = shown is None or not any(certainly_different(reading.disk, shown) for reading in listed)
        pairs = [(b, a) for a in truenas for b in listed if certainly_different(a.disk, b.disk, namespaces=agreed)]
        # Two drives say more than two namespaces of one drive.
        for other, reading in sorted(pairs, key=lambda pair: not certainly_different(pair[0].disk, pair[1].disk)):
            unclear = other.mapping_source.startswith("device-") and not self._shelf_names[view.slot]
            text = "the sources disagree about this bay: {} or {}" if unclear else "the shelf reports {} here, but TrueNAS reports {}"
            text = "TrueNAS gives two answers for this bay: {} and {}" if other in truenas else text
            text = text.format(*(f"disk {name}" for name in _called_apart(other.disk, reading.disk)))
            for source in ("api", "ses", "bmc"):
                view.led_notices.setdefault(source, f"Bay {view.slot_label}: {text}. {CHECK_SERIAL}")
            break


def _position(drive: DiskRecord) -> tuple[Any, Any]:
    return drive.raw.get("bmc_controller_id"), drive.raw.get("bmc_physical_index")


def _bmc_positions(controller: Any, index: Any, bay: Any, shelf: Any) -> list[tuple[Any, ...]]:
    if type(controller) is not int:
        return []
    return [pos for ok, pos in ((type(index) is int, (controller, index)), (type(bay) is int, (controller, "bay", bay, shelf))) if ok]


def identify_refusal_reason(view: SlotView) -> str | None:
    if view.lights_other_bay:
        return f"Bay {view.slot_label} couldn't be read, and another bay or shelf reports its disk, so no light was turned on."
    if view.shared_bmc_position:
        return f"Bay {view.slot_label}: the BMC reports the same position for two disks, so no light was turned on."
    return None


def led_readback_result(
    requested_active: bool,
    paths: list[dict[str, Any]],
) -> dict[str, Any]:
    observed = [
        path["identify_active"]
        for path in paths
        if isinstance(path.get("identify_active"), bool)
    ]
    every_path_read = bool(observed) and len(observed) == len(paths)
    # One path reading "on" means the light is on. "Off" needs every path:
    # an unread path may still be lighting it, so that state is unknown.
    if any(observed):
        identify_active: bool | None = True
    elif every_path_read:
        identify_active = False
    else:
        identify_active = None
    return {
        "identify_active": identify_active,
        "confirmed": every_path_read and identify_active is requested_active,
        "readback_supported": True,
        "paths": paths,
    }


def withhold_light_off(slot_label: str, result: dict[str, Any], reason: str | None = None) -> None:
    """A node that was not read, or another lit position, may still light the bay, so "off" is not known."""
    if result.get("identify_active") is not True:
        result.update(identify_active=None)
    detail = reason or "one node couldn't be read, so this light may still be on"
    result.update(
        confirmed=False,
        warning=f"Bay {slot_label}: {detail}. Check the light at the bay.",
    )
