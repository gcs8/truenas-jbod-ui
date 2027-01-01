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
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple

from app.models.domain import SlotState, SlotView
from app.services.identifier_search import _PLACEHOLDERS
from app.services.mapping_store import resolve_physical_mapping_scope
from app.services.parsers import (
    ParsedSSHData,
    SESMapEnclosure,
    SESMapSlot,
    extract_enclosure_slot_candidates,
    is_ahci_sgpio_enclosure,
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


def _real_serial(disk: DiskRecord) -> str | None:
    """Without a serial number, sources fill in the LUN ID, a word or zeros."""
    text = _plain(disk.serial)
    number = _drive_id(disk.lunid)
    filled_in = text == _plain(disk.lunid) or _drive_id(disk.serial) or (number and number in text)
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
    ids, serials = [_drive_id(disk.lunid) for disk in (one, other)], [_real_serial(disk) for disk in (one, other)]
    # The same serial or LUN ID is the same disk, unless both only say that there is none.
    alike = [{_plain(disk.serial) for disk in (one, other)}, {_plain(normalize_hex_identifier(disk.lunid)) for disk in (one, other)}]
    if (ids[0] and ids[0] == ids[1]) or any(len(texts) == 1 and not _says_nothing(*texts) for texts in alike):
        return False
    if all(serials):
        return _other_serial(*serials)
    return all(ids) and not (namespaces and _nvme_siblings(one, other))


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


def _shelf_key(enclosure_id: str | None) -> str:
    return (resolve_physical_mapping_scope(enclosure_id) or "").casefold().removeprefix("0x")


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
        other_shelves: Collection[str | None] = (),
        lit: Mapping[tuple[str | None, int], Any] = MappingProxyType({}),
    ) -> None:
        self._lit = lit
        self._by_key, self._by_slot, self._by_sas = disks_by_key, disks_by_slot, disks_by_sas
        self._ses_shelves = ssh_data.ses_enclosures if ses_shelves is None else ses_shelves
        self._ses_slot_devices, self._api_shelves = ssh_data.ses_slot_to_device, api_shelves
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
        self._misplaced = self._read_elsewhere(platform, bays.values(), other_shelves) if any(self.drives.values()) else set()
        for slot in self._misplaced:
            del self.placed[slot], self.drives[slot]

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
        # QuantaStor files a disk without a shelf under its system.
        unshelved = disk.enclosure_id in {None, normalize_text(str(disk.raw.get("storageSystemId") or ""))}
        return disk.slot is not None or (not unshelved and _shelf_key(disk.enclosure_id) != _shelf_key(self._enclosure_id))

    def _read_elsewhere(self, platform: str, bays: Iterable[Mapping[str, Any]], other_shelves: Collection[str | None]) -> set[int]:
        """The bays that have their disk only from a slot number, while an enclosure reads it in another bay.

        Until an enclosure is matched to this shelf, only one that is certainly another shelf counts. One without an ID
        can be another shelf if TrueNAS lists several, but its bay with the same number can also be this very bay.
        The motherboard's SATA ports never are a shelf.
        A bay whose own enclosure reads the disk keeps it: two paths to one bay can look like two shelves.
        """
        matched = any(bay.get("ses_targets") for bay in bays)
        own = _shelf_key(self._enclosure_id)
        listed = [row for row in self._api_shelves if not is_ahci_sgpio_enclosure(
            SESMapEnclosure(enclosure_name=row.get("name"), enclosure_label=row.get("label")))]
        read: set[int] = set()
        for shelf in self._ses_shelves:
            key = _shelf_key(shelf.enclosure_id)
            is_other = shelf.enclosure_id in other_shelves if platform == "quantastor" else key != own if key else len(listed) > 1
            if is_ahci_sgpio_enclosure(shelf) or not (matched or is_other):
                continue
            for number, bay in shelf.slots.items():
                disks = {id(disk) for disk in self._read_in([bay])}
                if not matched and not key:
                    disks.discard(id(self.placed.get(number)))
                read |= disks
        return {
            slot for slot, disk in self.placed.items()
            if id(disk) in read and {reading.mapping_source for reading in self.readings[slot]} <= SLOT_NUMBERS
        }

    def _read_in(self, bays: Iterable[SESMapSlot]) -> Iterator[DiskRecord | None]:
        """The disks that an enclosure names in these bays, also by serial number alone."""
        for bay in bays:
            yield from map(self._named, bay.device_names)
            yield self._by_sas.get(normalize_hex_identifier(bay.sas_address) or "")
            yield self._by_serial_text(bay.serial)

    def _read_anywhere(self) -> set[int]:
        """Every disk that any API row or SES bay of this system places, on this shelf or another."""
        disks = [reading.disk for bay in self.readings.values() for reading in bay]
        disks += self._by_slot.values()
        disks += map(self._named, self._ses_slot_devices.values())
        for shelf in self._ses_shelves:
            disks += self._read_in((*shelf.slots.values(), *shelf.unmapped_slots))
        for shelf in self._api_shelves:
            rows, _meta = extract_enclosure_slot_candidates([shelf], None, 1 << 16, 0)
            disks += (self._named(row.get("device_hint")) for row in rows.values())
        return {id(disk) for disk in disks if disk is not None}

    def finish(self, views: Iterable[SlotView], *, bmc_available: bool) -> None:
        """Add the notices, and keep the assigned disk's light where nothing else is known."""
        unlit: list[tuple[SlotView, DiskRecord]] = []
        for view in views:
            shown = self.shown.get(view.slot)
            if view.led_supported:
                self._note(view, shown)
            elif view.slot in self._misplaced and view.slot in self.shown:
                view.led_reason = "Bay lights are unavailable: this bay couldn't be read, and another bay or shelf reports its disk."
            elif self.drives.get(view.slot) and view.slot in self.shown:
                view.led_reason = "Bay lights are unavailable: the BMC reports the same position for two disks."
            elif shown is not None and bmc_available and not self.readings.get(view.slot, True):
                unlit.append((view, shown))
            if not view.led_supported and self._lit.get((view.enclosure_id, view.slot)):
                # Clear still reaches the light that Identify turned on. Another Identify is refused with the reason.
                view.led_supported, view.led_backend = True, "supermicro_bmc"
            view.other_light = bmc_available if view.led_backend != "supermicro_bmc" else bool(self._api_shelves and not view.ssh_ses_targets)
        if not unlit:
            return
        read = self._read_anywhere()
        shown_in = Counter(id(disk) for disk in self.shown.values() if disk is not None)
        shown_in.update(map(id, self.replaced))
        for view, shown in unlit:
            drive, hint = self._bmc_drive_of(shown), self._serial_hints[view.slot]
            if (
                view.slot in self._api_empty
                or drive is None or drive.raw.get("bmc_physical_index") is None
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
        note_bay_readings(view, readings, shown)
        if view.slot in self._api_empty and not any(reading.mapping_source.startswith("api-") for reading in readings):
            note_empty_bay(view, "api", shown)
        if view.slot in self.placed:
            note_other_disk(view, "bmc", [self.placed[view.slot]], shown, [reading.disk for reading in readings])
        if hint and not readings and view.slot not in self._api_empty and shown is not None and _other_serial(hint, shown.serial):
            # The bay reported a serial that belongs to no known disk.
            for source in ("api", "ses"):
                note_disk_name(view, source, f"disk {_short(hint)}", shown)
        # Which source is right can't be known, so this only says that they disagree. The light stays as it is.
        listed = [reading for reading in readings if view.slot in self._shelf_names and not reading.unscoped]
        truenas = [reading for reading in listed if reading.mapping_source.startswith("api-")]
        agreed = shown is None or not any(certainly_different(reading.disk, shown) for reading in listed)
        for other, reading in ((b, a) for a in truenas for b in listed if certainly_different(a.disk, b.disk, namespaces=agreed)):
            unclear = other.mapping_source.startswith("device-") and not self._shelf_names[view.slot]
            text = "the sources disagree about this bay: {} or {}" if unclear else "the shelf reports {} here, but TrueNAS reports {}"
            text = "TrueNAS gives two answers for this bay: {} and {}" if other in truenas else text
            text = text.format(*(f"disk {name}" for name in _called_apart(other.disk, reading.disk)))
            for source in ("api", "ses", "bmc"):
                view.led_notices.setdefault(source, f"Bay {view.slot_label}: {text}. {CHECK_SERIAL}")
            break


def without_shared_positions(drives: Iterable[DiskRecord]) -> list[DiskRecord]:
    """All drives of a BMC. Those that it gives the same list place or the same bay have no position to light."""
    def positions(drive: DiskRecord) -> list[tuple[Any, ...]]:
        controller, index, bay, shelf = (drive.raw.get(key) for key in BMC_POSITION_KEYS[:4])
        return [(controller, index), *([(controller, "bay", bay, shelf)] if bay is not None else [])]

    drives = list(drives)
    counts = Counter(position for drive in drives for position in positions(drive))
    shared = [drive for drive in drives if any(counts[position] > 1 for position in positions(drive))]
    for drive in shared:
        drive.raw["bmc_physical_index"] = None
    return drives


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


def withhold_light_off(
    slot_label: str, result: dict[str, Any], why: str = "one node couldn't be read, so this light may still be on",
) -> None:
    """Another node or another light may still light the bay, so "off" is not known."""
    if result["identify_active"] is not True:
        result.update(identify_active=None)
    result.update(
        confirmed=False,
        warning=f"Bay {slot_label}: {why}. Check the light at the bay.",
    )
