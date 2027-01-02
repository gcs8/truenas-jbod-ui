"""The locate light belongs to the bay, and says so when the page shows another disk there (#2048)."""

from __future__ import annotations

import itertools
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.config import Settings, SSHConfig, SystemConfig, TrueNASConfig
from app.models.domain import InventorySnapshot, LedAction, ManualMapping
from app.services.bay_lights import BayLights, BayReading, certainly_different, note_bay_readings, note_disk_name
from app.services.parsers import ParsedSSHData, SESMapEnclosure, SESMapSlot, parse_ssh_outputs
from app.services.profile_registry import SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID, UNIFI_UNVR_FRONT_4_PROFILE_ID
from app.services.ssh_probe import SSHCommandResult
from app.services.supermicro_bmc import BMCDriveRecord, BMCInventory
from app.services.truenas_ws import TrueNASAPIError, TrueNASRawData
from tests.inventory_fixtures import build_inventory_service

SHELF = "shelf-a"
PROFILES = {
    "linux": UNIFI_UNVR_FRONT_4_PROFILE_ID,
    "quantastor": "supermicro-ssg-2028r-shared-front-24",
    "esxi": SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID,
    "ipmi": SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID,
}
BMC_INDEX = 7  # Bay 0 is BMC drive 7, bay 1 is drive 8, so an index is never mistaken for a bay number.
ASSIGNMENTS = {
    "none": {},
    "right": {0: "SER-A", 1: "SER-B"},
    "disk gone": {0: "SER-GONE"},
    "disk of the next bay": {0: "SER-B"},
    "disks swapped": {0: "SER-B", 1: "SER-A"},
}


def sas(letter: str) -> str:
    return "aaaa" + format(ord(letter), "x")


def naa(letter: str) -> str:
    """A made-up drive ID of the usual form."""
    return "5" + format(ord(letter), "015x")


class BayLightTests(unittest.IsolatedAsyncioTestCase):
    """Disk A is in bay 0 and disk B in bay 1. `ses` and `api` say what each source reads there."""

    def bays(self, platform, assigned=None, *, ses="AB", api="", bmc=True, ssh=True, listed=False, lit="", other_shelf="", no_shelf="",
             serial_text=False, bay_1=None, letters="AB", assigned_id=None, first_shelf="", saved_as="serial", serials=None, lun=None, path="sdz",
             rows="", twin=False, names=None, ids=(), two_shelves=False):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        system = SystemConfig(
            id="synthetic", default_profile_id=PROFILES.get(platform),
            truenas=TrueNASConfig(platform=platform), ssh=SSHConfig(enabled=ssh),
        )
        self.service = service = build_inventory_service(
            Settings(systems=[system]), system, AsyncMock(), MagicMock(), directory.name, bmc_service=MagicMock(),
        )
        service.require_bootstrap_writes = MagicMock(return_value=None)
        self.shelf = PROFILES[platform] if platform in {"linux", "esxi", "ipmi"} else SHELF
        for slot, serial in (assigned or {}).items():
            service.mapping_store.save_mapping(ManualMapping(
                system_id=system.id, enclosure_id=self.shelf, slot=slot, notes=f"note {slot}", **{"gptid": assigned_id, saved_as: serial}))

        raw = TrueNASRawData(enclosures=[], disks=[], pools=[], disk_temperatures={}, smart_test_results=[])
        data, overlay = ParsedSSHData(), ParsedSSHData()
        for bay, letter in enumerate(first_shelf):  # sesutil's first shelf fills the bare slot list of every shelf.
            raw.disks.append(dict(name=f"sd{letter.lower()}", serial=f"SER-{letter}"))
            data.ses_slot_to_device[bay] = f"sd{letter.lower()}"
        if two_shelves:
            name = "AHCI SGPIO Enclosure 2.00" if two_shelves == "mainboard" else None
            data.ses_enclosures.append(SESMapEnclosure(ses_device="/dev/ses9", enclosure_id="FIRST", enclosure_name=name, slots={
                bay: SESMapSlot(slot_number=bay, element_id=bay + 10, ses_device="/dev/ses9", present=True, device_names=[f"sd{letter.lower()}"])
                for bay, letter in enumerate(first_shelf)}))
        for bay, letter in enumerate(letters):
            name, serial = f"sd{letter.lower()}", f"SER-{letter}"
            if platform in {"core", "scale"}:
                raw.disks.append(dict(name=name, serial=serial))
                if letter in api:
                    raw.disks[-1]["enclosure"] = dict(id=None if letter in no_shelf else SHELF, slot=api.index(letter) + 1)
            elif platform == "quantastor":
                raw.disks.append(dict(
                    id=letter, serialNumber=serial, devicePath=f"/dev/{name}", storageSystemId="node",
                    enclosureId="shelf-b" if letter in other_shelf else None if letter in no_shelf else SHELF, sasAddress=sas(letter), isBlinking=letter in lit))
                if letter in api:
                    raw.disks[-1]["slot"] = api.index(letter)
            elif platform == "linux":
                data.linux_blockdevices.append(dict(name=name, type="disk", path=f"/dev/{name}", serial=serial))
                data.ubntstorage_disks.append(dict(slot=2, state=bay_1) if bay_1 and bay else dict(
                    node=name, slot=bay + 1, state="normal"))
            elif platform == "esxi" and letter in ses:
                data.esxi_storcli_physical_drives.append(
                    dict(slot=bay, slot_key=f"252:{bay}", enclosure_id="252", serial=serial, state="Onln"))
        device = "/dev/ses0" if platform == "core" else "/dev/sg0"
        if ses.strip() and platform in {"core", "scale", "quantastor"}:
            target = overlay if platform == "quantastor" else data
            target.ses_enclosures.append(SESMapEnclosure(ses_device=device, enclosure_id=SHELF, slots={
                bay: SESMapSlot(
                    slot_number=bay, element_id=bay + 10, ses_device=device, present=letter != "-" if letter != " " else None,
                    **({} if letter == " " else dict(presence_source="sesutil_show") if letter == "-" else dict(sas_address=sas(letter)) if platform == "quantastor"
                       else dict(serial=f"SER_{letter}") if serial_text else dict(
                           device_names=[f"sd{letter.lower()}"], device_names_source="sesutil_show" if rows else None)),
                ) for bay, letter in enumerate(ses)}))
        for disk in raw.disks:
            if serials and disk.get("serial", "")[-1:] in serials:
                disk["serial"] = serials[disk["serial"][-1:]]
        if lun:  # A second record, "sdz", with this LUN ID and no serial number. Disk A has the first one.
            raw.disks[0]["lunid"] = lun[0]
            raw.disks.append(dict(name=path, lunid=lun[1]))
        if listed or (platform == "core" and not ses.strip()):
            raw.enclosures.append(dict(id=SHELF, label="Shelf", elements=[dict(slot=2, status=bay_1)] if bay_1 else []))
        if twin:  # The second path to disk A, read without a serial number.
            raw.disks[0]["lunid"], second = twin if isinstance(twin, tuple) else (sas("A"), sas("A"))
            raw.disks.append(dict(name="sdz", lunid=second, serial=(serials or {}).get("Z")))
        if rows:  # TrueNAS's own bay list. `disk.query` can leave the shelf out all the same.
            raw.enclosures = [dict(id=SHELF, label="Shelf", elements=[
                dict(slot=bay + 1, status="OK", **({} if letter == " " else dict(dev=f"sd{letter.lower()}")))
                for bay, letter in enumerate(rows)])]
        if names:  # Rows of `disk.query`. The first one has the slot of bay 0, where TrueNAS's own bay list names the last but one.
            for disk, name in zip(raw.disks if len(names) == 3 else (raw.disks[0], raw.disks[-1]), names):
                disk["name"] = name
            for disk, lunid in zip(raw.disks, ids):
                disk["lunid"] = lunid
            raw.disks[0]["enclosure"] = dict(id=SHELF, slot=1)
            raw.enclosures = [dict(id=SHELF, label="Shelf", elements=[dict(slot=1, status="OK", dev=names[-2])])]
        if platform == "quantastor":
            raw.systems = [dict(id="node", name="Node")]
            raw.hw_enclosures = [dict(id=name, name=name, logicalId=name, storageSystemId="node") for name in (SHELF, "shelf-b")]
        inventory = BMCInventory(drives=[BMCDriveRecord(
            controller_id=2, physical_index=BMC_INDEX + bay, slot_number=bay, enclosure_id="252",
            serial=f"SER-{letter}", model=f"BMC-{letter}", identify_active=letter in lit,
        ) for bay, letter in enumerate(letters)]) if bmc else None
        self.warnings: list[str] = []
        slots = service._correlate(
            raw, data, self.warnings, self.shelf, bmc_inventory=inventory, quantastor_ses_data=overlay)[0]
        self.snapshot = InventorySnapshot(slots=slots, selected_enclosure_id=self.shelf, refresh_interval_seconds=30)
        service._remember_led_snapshot(self.shelf, self.snapshot)
        service.get_snapshot = AsyncMock(return_value=self.snapshot)
        return slots

    async def commands(self, slot: int, *, api_fails: bool = False, actions=(LedAction.identify, LedAction.clear),
                       readback="", sudo_denied=False) -> list:
        """Run Identify and Clear for real and return what each one sent."""
        service, sent = self.service, []
        self.replies = []

        async def session(_host, commands, *, then=None, reads_first=False):
            shelves = {target.get("ses_device"): target.get("enclosure_id") for target in self.snapshot.slots[slot].ssh_ses_targets}

            def answer(command):
                known = {device: shelf for device, shelf in shelves.items() if shelf}
                text = "".join(f"  Primary enclosure logical identifier (hex): {shelf}\n" for shelf in known.values()) \
                    if "sg_ses" in command else "".join(
                        f"{device[5:]}:\n\tEnclosure Name: Synthetic\n"
                        + (f"\tEnclosure ID: {shelf}\n" if shelf else "") + readback for device, shelf in shelves.items())
                if sudo_denied and "locate" in command:
                    return SSHCommandResult(command=command, ok=False, stderr="sudo: a password is required", exit_code=1)
                return SSHCommandResult(command=command, ok=True, stdout=text, exit_code=0)

            results = [(answer(command), 0.0) for command in commands]
            if then is not None:
                commands = [*commands, *then([result for result, _ in results])]
                results = [(answer(command), 0.0) for command in commands]
            sent.extend(command for command in commands if any(word in command for word in ("locate", "ident", "set_fault")))
            return results

        service._run_led_ssh_sequence = session
        service.bmc_service.set_drive_identify.side_effect = lambda *args, bay=None: sent.append(args)
        service.truenas_client.set_slot_status.side_effect = lambda shelf, number, action: sent.append((shelf, number, action))
        if api_fails:
            service.truenas_client.set_slot_status.side_effect = TrueNASAPIError("synthetic API failure")
        for action in actions:
            self.replies.append(await service.set_slot_led(slot, action, self.shelf, invalidate_snapshot=False))
        return sent

    OFF = ("  Element 10, Type: Array Device Slot\n"
           "    Status: Not Installed (0x05 0x00 0x00 0x00)\n    Description: Slot00\n")

    async def test_core_clear_reaches_only_the_element_used_by_identify_after_api_recovery(self):
        # TrueNAS numbers the bays one later than the shelf.
        self.bays("core", bmc=False, listed=True, api=" AB")
        self.assertEqual(await self.commands(0, api_fails=True, actions=[LedAction.identify]),
                         ["sudo -n /usr/sbin/sesutil locate -u /dev/ses0 10 on"])
        self.service._remember_led_snapshot(SHELF, self.snapshot.model_copy(deep=True))
        self.service.require_bootstrap_writes.side_effect = AssertionError("Clear needs no sudo grant check")
        self.assertEqual(await self.commands(1, actions=[LedAction.clear]), [(SHELF, 2, "CLEAR")])
        self.assertEqual(await self.commands(0, actions=[LedAction.clear]),
                         [(SHELF, 1, "CLEAR"), "sudo -n /usr/sbin/sesutil locate -u /dev/ses0 10 off"])
        self.assertFalse(self.replies[0]["confirmed"])
        self.assertIn("may still be on", self.replies[0]["warning"])

        self.assertEqual(len(await self.commands(0, actions=[LedAction.clear], readback=self.OFF)), 2)
        self.assertTrue(self.replies[0]["confirmed"])
        self.assertNotIn("warning", self.replies[0])
        self.assertEqual(await self.commands(0, actions=[LedAction.clear]), [(SHELF, 1, "CLEAR")])
        self.assertNotIn("warning", self.replies[0])
        self.assertIsNone(self.replies[0]["confirmed"])

    async def test_no_warning_where_the_api_never_switches_lights_and_the_shelf_says_off(self):
        # Many CORE systems: every press falls back to the shelf. Also after a restart, when nothing is remembered.
        for actions in ([LedAction.identify], []):
            self.bays("core", bmc=False, listed=True)
            await self.commands(0, api_fails=True, actions=actions)
            await self.commands(0, api_fails=True, actions=[LedAction.clear], readback=self.OFF)
            self.assertTrue(self.replies[0]["confirmed"])
            self.assertNotIn("warning", self.replies[0])
            await self.commands(0, api_fails=True, actions=[LedAction.clear])  # No fallback left to verify.
            self.assertNotIn("warning", self.replies[0])

    async def test_core_clear_follows_the_same_element_across_paths(self):
        for paths, api_fails in (([1, 0], False), ([1], True)):
            slot = self.bays("core", bmc=False, listed=True)[0]
            targets = [dict(ses_device=f"/dev/ses{i}", ses_element_id=10, enclosure_id=SHELF) for i in (0, 1)]
            slot.ssh_ses_targets = targets
            self.service._remember_led_snapshot(SHELF, self.snapshot)
            await self.commands(0, api_fails=True, actions=[LedAction.identify])
            slot.ssh_ses_targets = [targets[i] for i in paths]
            self.service._remember_led_snapshot(SHELF, self.snapshot)
            sent = await self.commands(0, api_fails=api_fails, actions=[LedAction.clear], readback=self.OFF)
            self.assertIn("sesutil locate -u /dev/ses1 10 off", sent[-1])
            self.assertNotIn("warning", self.replies[0])
            self.assertEqual(await self.commands(0, actions=[LedAction.clear]), [(SHELF, 1, "CLEAR")])

    async def test_sudo_refusal_does_not_create_a_second_clear(self):
        self.bays("core", bmc=False, listed=True)
        with self.assertRaises(TrueNASAPIError):
            await self.commands(0, api_fails=True, actions=[LedAction.identify], sudo_denied=True)
        self.assertEqual(await self.commands(0, actions=[LedAction.clear]), [(SHELF, 1, "CLEAR")])
        self.assertNotIn("warning", self.replies[0])

    async def test_core_clear_does_not_guess_after_a_target_change_or_restart(self):
        slot = self.bays("core", bmc=False, listed=True)[0]
        await self.commands(0, api_fails=True, actions=[LedAction.identify])
        slot.ssh_ses_targets[0]["ses_element_id"] = slot.ssh_ses_element_id = 11
        self.service._remember_led_snapshot(SHELF, self.snapshot)
        self.assertEqual(await self.commands(0, actions=[LedAction.clear]), [(SHELF, 1, "CLEAR")])
        self.assertIn("may still be on", self.replies[0]["warning"])
        # The ordinary fallback still clears today's bay, never yesterday's element.
        sent = await self.commands(0, api_fails=True, actions=[LedAction.clear])
        self.assertIn("sesutil locate -u /dev/ses0 11 off", sent[0])
        self.assertIn("may still be on", self.replies[0]["warning"])

        self.bays("core", bmc=False, listed=True)
        self.assertEqual(await self.commands(0, actions=[LedAction.clear]), [(SHELF, 1, "CLEAR")])
        self.assertNotIn("warning", self.replies[0])
        self.assertIsNone(self.replies[0]["confirmed"])

    async def test_every_light_names_its_own_bay_whatever_is_assigned(self) -> None:
        def bmc(bay):
            return [(2, BMC_INDEX + bay, True), (2, BMC_INDEX + bay, False)]

        def sg_ses(bay):
            return [f"sudo -n /usr/bin/sg_ses --dev-slot-num={bay} --{verb}=ident /dev/sg0" for verb in ("set", "clear")]

        paths = [
            ("core BMC", "core", {}, bmc),
            ("scale BMC", "scale", {}, bmc),
            ("quantastor BMC", "quantastor", {}, bmc),
            ("quantastor BMC, API slots", "quantastor", dict(ses="", api="AB", ssh=False), bmc),
            ("esxi BMC", "esxi", {}, bmc),
            ("esxi BMC, no StorCLI rows", "esxi", dict(ses=""), bmc),
            ("ipmi BMC", "ipmi", {}, bmc),
            ("core API", "core", dict(bmc=False, listed=True),
             lambda bay: [(SHELF, bay + 1, "IDENTIFY"), (SHELF, bay + 1, "CLEAR")]),
            ("core SES", "core", dict(bmc=False),
             lambda bay: [f"sudo -n /usr/sbin/sesutil locate -u /dev/ses0 {bay + 10} {state}" for state in ("on", "off")]),
            ("scale SES", "scale", dict(bmc=False), sg_ses),
            ("quantastor SES", "quantastor", dict(bmc=False), sg_ses),
            ("UniFi", "linux", dict(bmc=False), lambda bay: [f"set_fault({bay + 1}, {on})" for on in (True, False)]),
        ]
        noticed: set[tuple[str, str, int]] = set()
        for label, platform, setup, expected in paths:
            for case, assigned in ASSIGNMENTS.items():
                slots = self.bays(platform, assigned, **setup)
                for bay in (0, 1):
                    with self.subTest(path=label, assignment=case, bay=bay):
                        sent = await self.commands(bay)
                        if platform == "linux":
                            self.assertEqual([want in got for want, got in zip(expected(bay), sent, strict=True)], [True, True])
                        else:
                            self.assertEqual(sent, expected(bay))
                        # Only a light at another disk than the page shows says so, and only when turned on.
                        shown, held = slots[bay].serial, f"SER-{'AB'[bay]}"
                        self.assertEqual(self.replies[0].get("warning"), None if shown == held else (
                            f"Bay {slots[bay].slot_label}: the hardware reports disk {held} at this light, but the page shows {shown}. "
                            "Check the serial number before you pull a drive."))
                        self.assertNotIn("warning", self.replies[1])
                        if bay == 0 and case == "disk of the next bay":
                            self.assertIn("SER-B", slots[bay].raw_status["assignment_warning"])
                        noticed.add((label, case, bay)) if shown != held else None

        # A StorCLI or BMC row outranks an assignment on ESXi and BMC-only hosts, so the page shows the bay's disk.
        for label, *_ in paths:
            if label not in {"esxi BMC", "esxi BMC, no StorCLI rows", "ipmi BMC"}:
                for case, bay in (("disks swapped", 0), ("disks swapped", 1)):
                    self.assertIn((label, case, bay), noticed)
        self.assertFalse([entry for entry in noticed if entry[1] in {"none", "right", "disk gone"}])

    async def test_the_notice_goes_by_the_reading_behind_the_light_in_use(self) -> None:
        # SES and the page agree that bay 1 holds B. The API calls the place of disk A bay 1, and the notice says only that.
        disagree = "Bay 01: the sources disagree about this bay: disk SER-B or disk SER-A. Check the serial number before you pull a drive."
        setup = dict(api=" AB", bmc=False)
        for platform in ("core", "scale"):
            with self.subTest(platform=platform):
                slot = self.bays(platform, {1: "SER-B"}, **setup)[1]
                await self.commands(1)
                self.assertEqual((slot.serial, self.replies[0].get("warning")), ("SER-B", disagree))
        self.bays("core", {1: "SER-B"}, listed=True, **setup)
        self.assertEqual((await self.commands(1))[0], (SHELF, 2, "IDENTIFY"))
        self.assertIn("reports disk SER-A at this light, but the page shows SER-B", self.replies[0]["warning"])
        # SES names disk B with other punctuation, and the page follows the API's number.
        slot = self.bays("core", api=" AB", bmc=False, serial_text=True)[1]
        await self.commands(1)
        self.assertEqual((slot.serial, slot.led_backend), ("SER-A", "ssh"))
        self.assertIn("reports disk SER-B at this light, but the page shows SER-A", self.replies[0]["warning"])
        # When the API call fails and SES switches the light, the SES reading counts.
        self.bays("core", {1: "SER-B"}, listed=True, **setup)
        sent = await self.commands(1, api_fails=True)
        self.assertIn("sesutil locate -u /dev/ses0 11 on", sent[0])
        self.assertEqual(self.replies[0]["warning"], disagree)

    async def test_the_sources_disagree_and_every_light_stays_where_it_was(self) -> None:
        """The targets are those of main. Which source is right can't be known, so there is only a notice."""
        def bmc(bay):
            return [(2, BMC_INDEX + bay, True), (2, BMC_INDEX + bay, False)]

        def api(bay):
            return [(SHELF, bay + 1, "IDENTIFY"), (SHELF, bay + 1, "CLEAR")]

        shelf, twice = "the shelf reports disk {} here, but TrueNAS reports disk {}.", "TrueNAS gives two answers for this bay: disk {} and disk {}."
        page = "the hardware reports disk {} at this light, but the page shows {}."
        six = dict(ses="ABCDEF", letters="ABCDEF")
        saved = {bay: f"SER-{letter}" for bay, letter in enumerate("ABCDEF")}
        for platform in ("core", "scale"):
            for case, assigned, setup, bay, light, notice in (
                # TrueNAS numbers the bays one further on, or one less. Then its light is one off too.
                ("later", {}, dict(rows=" ABCDE", **six), 1, bmc, shelf.format("SER-B", "SER-A")),
                ("later, assigned", saved, dict(rows=" ABCDE", **six), 1, bmc, shelf.format("SER-B", "SER-A")),
                ("base 0", {}, dict(rows="BCDEF", **six), 0, bmc, shelf.format("SER-A", "SER-B")),
                ("swapped", {}, dict(rows="BAC", ses="ABC", letters="ABC"), 0, bmc, shelf.format("SER-A", "SER-B")),
                ("the page shows neither", {0: "SER-C"}, dict(rows="B C", ses="AB ", letters="ABC"), 0, bmc, page.format("SER-A", "SER-C")),
                ("no BMC", {}, dict(rows="BAC", ses="ABC", letters="ABC", bmc=False), 0, None, None if platform == "core" else shelf.format("SER-A", "SER-B")),
                ("only TrueNAS", {}, dict(rows="B", ses=" ", api="A", ssh=False), 0, api, twice.format("SER-B", "SER-A")),
                # The shelf read nothing in this bay, and TrueNAS lists nothing else for it.
                ("unread", {}, dict(rows=" A", ses=" B", api="A"), 0, bmc, None),
                ("they agree", {}, dict(rows="ABC", ses="ABC", letters="ABC"), 0, bmc, None),
            ):
                with self.subTest(platform=platform, case=case):
                    self.bays(platform, assigned, **setup)
                    sent = await self.commands(bay)
                    if light:
                        self.assertEqual(sent, light(bay))
                    elif platform == "core":
                        self.assertEqual(sent, api(bay))
                    else:
                        self.assertEqual(sent, [f"sudo -n /usr/bin/sg_ses --dev-slot-num=0 --{verb}=ident /dev/sg0" for verb in ("set", "clear")])
                    if notice:
                        self.assertEqual(self.replies[0]["warning"], f"Bay {bay:02d}: {notice} Check the serial number before you pull a drive.")
                    elif case != "no BMC":
                        self.assertNotIn("warning", self.replies[0])
                    self.assertNotIn("warning", self.replies[1])

    async def test_a_failed_and_recovered_api_does_not_move_the_light(self) -> None:
        self.bays("core", rows=" ABCDE", ses="ABCDEF", letters="ABCDEF")
        for api_fails in (True, False):
            self.assertEqual(await self.commands(1, api_fails=api_fails), [(2, BMC_INDEX + 1, True), (2, BMC_INDEX + 1, False)])

    async def test_two_names_of_one_disk_are_no_dispute(self) -> None:
        for platform in ("core", "scale"):
            self.bays(platform, rows="ZB", twin=True)
            for bay in (0, 1):
                self.assertEqual((await self.commands(bay))[0], (2, BMC_INDEX + bay, True))
                self.assertNotIn("warning", self.replies[0])

    async def test_no_bmc_is_needed_to_say_that_the_sources_disagree(self) -> None:
        for bmc in (True, False):
            slot = self.bays("scale", rows="BA", bmc=bmc)[0]
            self.assertEqual(slot.led_backend, "supermicro_bmc" if bmc else "scale_sg_ses")
            await self.commands(0)
            self.assertIn("the shelf reports disk SER-A here, but TrueNAS reports disk SER-B", self.replies[0]["warning"])
        # The second path to disk A is still disk A, however each source spells the LUN ID.
        lun = naa("A")
        # What sources write when they know nothing, and names that aren't a drive's own number.
        nothing = [(first, second) for first in (None, lun) for second in (
            "0" * 16, "0X0", "naa." + "0" * 16, "scsi-3" + "0" * 16, "N/A", "unknown", "none", "To Be Filled By O.E.M.", "-", "1", "mpath3")]
        for spelled in (True, *nothing, *itertools.product((lun, f"0X{lun.upper()}", f"naa.{lun}", f"wwn-0x{lun}", f"0x{lun}", f"scsi-3{lun}", f"3{lun}"), repeat=2)):
            with self.subTest(spelled=spelled):
                self.bays("scale", rows="ZB", twin=spelled, bmc=False)
                await self.commands(0)
                self.assertNotIn("warning", self.replies[0])
        self.bays("scale", rows="ZB", twin=(f"naa.{lun}", f"naa.{naa('B')}"), bmc=False)
        await self.commands(0)
        self.assertIn("the shelf reports disk SER-A here", self.replies[0]["warning"])

    async def test_a_notice_tells_two_disks_apart(self) -> None:
        long = "S" * 90
        for case, setup, names in (
            ("no serial numbers", dict(rows="ZB", twin=(naa("A"), naa("B")), serials=dict(A="unknown", Z="unknown")), ("sda", "sdz")),
            ("one serial number", dict(rows="ZB", twin=(naa("A"), naa("B")), serials=dict(A="0000", Z=None)), ("sda", naa("B"))),
            ("long serial numbers", dict(rows="BA", serials=dict(A=f"{long}1", B=f"{long}2")), (f"{'S' * 38}...{'S' * 38}1", f"{'S' * 38}...{'S' * 38}2")),
        ):
            with self.subTest(case=case):
                self.bays("scale", bmc=False, **setup)
                await self.commands(0)
                self.assertIn("the shelf reports disk {} here, but TrueNAS reports disk {}.".format(*names), self.replies[0]["warning"])
        # The page shows an assigned disk without a serial number, and the shelf reads another one.
        self.bays("scale", {0: "sdz"}, saved_as="device_name", bmc=False, twin=(naa("A"), naa("B")), serials=dict(A="unknown", Z="unknown"))
        await self.commands(0)
        self.assertIn("reports disk sda at this light, but the page shows sdz.", self.replies[0]["warning"])

    async def test_two_ids_under_one_nvme_name_give_a_notice_and_two_namespaces_give_none(self) -> None:
        a, b = naa("A"), naa("B")
        for serials, names in (
            (dict(A="SER-A", Z=None), {"SER-A", b}), (dict(A=None, Z="SER-Z"), {a, "SER-Z"}),
            (dict(A="unknown", Z="SER-Z"), {"nvme0n1", "SER-Z"}), (dict(A="unknown", Z="unknown"), {a, b}),
            (dict(A=f"SN1234_{a}", Z="SN12345"), {f"SN1234_{a}", "SN12345"}),
        ):
            for saved in ({}, {0: "nvme0n1"}, {0: "nvme0n2"}):
                setup = dict(saved_as="device_name", bmc=False, ses=" B", twin=(a, b), serials=serials)
                with self.subTest(serials=serials, saved=saved):
                    self.bays("scale", saved, names=("nvme0n1", "nvme0n1"), **setup)
                    await self.commands(0)
                    self.assertRegex(self.replies[0].get("warning") or "", "|".join(
                        f"TrueNAS gives two answers for this bay: disk {one} and disk {other}[.]" for one, other in itertools.permutations(names)))
                    # Two namespaces of one drive share its serial number and its light.
                    self.bays("scale", saved, names=("nvme0n1", "nvme0n2"), **setup)
                    await self.commands(0)
                    self.assertNotIn("warning", self.replies[0])

    async def test_a_third_reading_that_names_another_drive_keeps_the_notice(self) -> None:
        setup = dict(saved_as="device_name", bmc=False, ses=" ", letters="ABC")
        for listed, serial, said in (("nvme1n1", "SER-A", "SER-A"), ("nvme1n1", "unknown", "nvme1n1"), ("nvme0n3", None, None)):
            with self.subTest(listed=listed, serial=serial):
                # The disk list has one disk in this bay, the bay list another one, and the page shows the saved one.
                self.bays("scale", {0: "nvme0n2"}, names=(listed, "nvme0n1", "nvme0n2"), serials=dict(A=serial, B=None), **setup)
                await self.commands(0)
                warning = self.replies[0].get("warning") or ""
                if said:
                    self.assertIn(f"reports disk {said} at this light, but the page shows SER-C.", warning)
                else:
                    self.assertEqual(warning, "")
        # The bay list agrees with the page, and the disk list has another drive under the name that the page shows.
        self.bays("scale", {0: "SER-C"}, names=("nvme0n1", "nvme0n2", "nvme0n1"), ids=(naa("A"), naa("B"), naa("B")),
                  serials=dict(A=None, B=None), **setup | dict(saved_as="serial"))
        await self.commands(0)
        self.assertIn(f"TrueNAS gives two answers for this bay: disk {naa('B')} and disk {naa('A')}.", self.replies[0].get("warning") or "")

    async def test_two_drives_are_named_before_two_namespaces_of_one_drive(self) -> None:
        a, b, c = naa("A"), naa("B"), naa("C")
        for serials, said in ((dict(A=None, B=None, C="SER-C"), "SER-C"), (dict(A="unknown", B="unknown", C="unknown"), "nvme1n1")):
            for order in itertools.permutations(range(3)):
                rows = [(("nvme0n1", "nvme0n2", "nvme1n1")[i], (a, b, c)[i], tuple(serials.values())[i]) for i in order]
                with self.subTest(said=said, names=[name for name, *_ in rows]):
                    disks = [SimpleNamespace(device_name=name, lunid=lunid, serial=serial, identifier=name) for name, lunid, serial in rows]
                    view = SimpleNamespace(slot=0, led_supported=True, slot_label="00", led_notices={})
                    lights = SimpleNamespace(
                        readings={0: [BayReading(disk, source) for disk, source in zip(disks, ("api-slot", "device-name", "api-enclosure-row"))]},
                        _shares_slots=False, _serial_hints={}, _api_empty=set(), placed={}, _shelf_names={0: True})
                    BayLights._note(lights, view, next(disk for disk in disks if disk.device_name == "nvme0n1"))
                    self.assertIn(f"disk {said}", view.led_notices["bmc"])

    def test_the_other_drive_counts_for_each_light_of_the_bay(self) -> None:
        def disk(name, serial=None):
            return SimpleNamespace(device_name=name, serial=serial, lunid=None, identifier=name)

        shown, namespace, other = disk("nvme0n2", "SER-C"), disk("nvme0n1"), disk("nvme1n1", "SER-A")
        for readings, lights in (
            ((("api-slot", other), ("device-name", namespace)), {"api", "ses"}),
            ((("api-slot", namespace), ("device-name", other)), {"api", "ses"}),
            ((("api-slot", namespace), ("device-name", namespace)), set()),
            ((("api-slot", shown), ("device-name", other)), {"ses"}),  # The API's light has the page's own disk.
        ):
            with self.subTest(readings=[(source, read.device_name) for source, read in readings]):
                view = SimpleNamespace(led_supported=True, slot_label="1", led_notices={})
                note_bay_readings(view, [BayReading(read, source) for source, read in readings], shown)
                self.assertEqual(set(view.led_notices), lights)
                for notice in view.led_notices.values():
                    self.assertIn("reports disk SER-A at this light, but the page shows SER-C.", notice)

    def test_a_bare_slot_number_can_be_that_of_another_shelf(self) -> None:
        """Only on a system with more than one shelf. Then it names no disk, also where nothing else is read."""
        def disk(name, serial=None):
            return SimpleNamespace(device_name=name, serial=serial, lunid=None, identifier=name)

        shown, namespace, elsewhere, other = disk("nvme0n2", "SER-C"), disk("nvme0n1"), disk("sda", "SER-A"), disk("sdb", "SER-B")
        foreign = BayReading(elsewhere, "ses-slot-map", unscoped=True)
        for readings, said in (
            ([BayReading(namespace, "api-slot"), foreign], ({"api": "SER-A", "ses": "SER-A"}, {})),
            ([BayReading(shown, "api-slot"), foreign], ({"ses": "SER-A"}, {})),
            ([BayReading(other, "api-slot"), foreign], ({"api": "SER-B", "ses": "SER-A"}, {"api": "SER-B", "ses": "SER-B"})),
            ([foreign], ({"api": "SER-A", "ses": "SER-A"}, {})),
            # TrueNAS's own slot number stays, also where the row leaves out the shelf.
            ([BayReading(shown, "device-name"), BayReading(other, "api-slot-fallback", unscoped=True)], ({"api": "SER-B"},) * 2),
            ([BayReading(shown, "device-name"), BayReading(other, "api-slot-fallback", unscoped=True), foreign], ({"api": "SER-B"},) * 2),
        ):
            for shares_slots in (False, True):
                with self.subTest(readings=[reading.disk.device_name for reading in readings], shares_slots=shares_slots):
                    view = SimpleNamespace(slot=0, led_supported=True, slot_label="1", led_notices={})
                    lights = SimpleNamespace(readings={0: readings}, _shares_slots=shares_slots, _serial_hints={}, _api_empty=set(), placed={}, _shelf_names={})
                    BayLights._note(lights, view, shown)
                    self.assertEqual(set(view.led_notices), set(said[shares_slots]))
                    for light, serial in said[shares_slots].items():
                        self.assertIn(f"reports disk {serial} at this light, but the page shows SER-C.", view.led_notices[light])

    async def test_a_disk_in_the_same_slot_of_another_shelf_is_not_named(self) -> None:
        # The enclosure read nothing in bay 0. TrueNAS knows its disk, and the bare slot list has one of the first shelf.
        for platform in ("core", "scale"):
            for bmc in (True, False):
                with self.subTest(platform=platform, bmc=bmc):
                    slot = self.bays(platform, first_shelf="Y", two_shelves=True, ses=" B", api="A", bmc=bmc)[0]
                    self.assertEqual(slot.serial, "SER-A")
                    self.assertEqual(slot.led_notices, {})
                    sent = await self.commands(0)
                    self.bays(platform, ses=" B", api="A", bmc=bmc)
                    self.assertEqual(sent, await self.commands(0))  # The other shelf changes nothing about the light.
                    slot = self.bays(platform, {0: "SER-C"}, first_shelf="Y", two_shelves=True, ses=" B", api="A", letters="ABC", bmc=bmc)[0]
                    self.assertEqual(set(slot.led_notices), {"api", "ses", "bmc"})
                    for notice in slot.led_notices.values():
                        self.assertIn("reports disk SER-A at this light, but the page shows SER-C.", notice)

    async def test_a_disk_that_sesutil_reads_in_another_shelf_is_not_named(self) -> None:
        """Before a shelf is selected, the parser keeps the larger one, and the page shows the first one of TrueNAS."""
        def show(device, shelf, bays, disk):
            rows = [f"Slot00  {disk}  -  -  {'Unknown' if disk == '-' else 'OK'}"] + [f"Slot{bay:02}  -  -  -  Not Installed" for bay in range(1, bays)]
            return "\n".join([f"{device}:  <ExampleCo SynthShelf 0001>; ID: {shelf}", "Desc  Device  Model  Serial  Status", *rows, ""])

        def element(device, shelf, disk):
            return (f"{device}:\n  Enclosure Name: ExampleCo SynthShelf\n  Enclosure ID: {shelf}\n  Element 1, Type: Array Device Slot\n"
                    f"    Status: OK\n    Description: Slot00\n" + ("" if disk == "-" else f"    Device Names: {disk},pass0\n"))

        for read, said in (("-", None), ("da0", None), ("da1", "the shelf reports disk SER-B here, but TrueNAS reports disk SER-A")):
            for selected, other_bays in itertools.product((None, SHELF), (8, 24)):
                with self.subTest(read=read, selected=selected, other_bays=other_bays):
                    self.bays("core", bmc=False, listed=True)
                    disks = [("da0", "SER-A", SHELF), ("da9", "SER-Y", "shelf-b"), ("da1", "SER-B", None)]
                    raw = TrueNASRawData(
                        enclosures=[dict(id=shelf, label=shelf, elements=[dict(slot=1, status="OK", dev=name)]) for name, _, shelf in disks[:2]],
                        disks=[dict(name=name, serial=serial, **(dict(enclosure=dict(id=shelf, slot=1)) if shelf else {})) for name, serial, shelf in disks],
                        pools=[], disk_temperatures={}, smart_test_results=[])
                    data = parse_ssh_outputs({
                        "sesutil map": element("ses0", SHELF, read) + element("ses1", "shelf-b", "da9"),
                        "sesutil show": show("ses0", SHELF, 12, read) + show("ses1", "shelf-b", other_bays, "da9"),
                    }, 24, None, selected)
                    slots = self.service._correlate(raw, data, [], selected)[0]
                    self.snapshot = InventorySnapshot(slots=slots, selected_enclosure_id=SHELF, refresh_interval_seconds=30)
                    self.service._remember_led_snapshot(SHELF, self.snapshot)
                    self.service.get_snapshot = AsyncMock(return_value=self.snapshot)
                    self.assertEqual(slots[0].serial, "SER-A")
                    self.assertEqual(await self.commands(0), [(SHELF, 1, "IDENTIFY"), (SHELF, 1, "CLEAR")])
                    self.assertEqual(self.replies[0].get("warning"), said and f"Bay 00: {said}. Check the serial number before you pull a drive.")
                    # When TrueNAS's call fails, the shelf's own element is switched.
                    self.assertEqual(await self.commands(0, api_fails=True, actions=[LedAction.identify]), ["sudo -n /usr/sbin/sesutil locate -u /dev/ses0 1 on"])

    async def test_a_shelf_without_an_id_counts_as_this_one_only_if_it_is_the_only_one(self) -> None:
        nameless = "ses1:\n" + "".join(
            f"  Element {bay + 101}, Type: Array Device Slot\n    Status: OK\n    Description: Slot{bay:02}\n    Device Names: da{9 - bay}\n" for bay in (0, 1))
        listed = (f"ses0:\n  Enclosure ID: {SHELF}\n  Element 1, Type: Array Device Slot\n    Description: ArrayDevice\n",
                  f"ses0:  <ExampleCo SynthShelf 0001>; ID: {SHELF}\nSlot00  -  -  -  Unknown\n")
        mainboard = "ses2:\n  Enclosure Name: AHCI SGPIO Enclosure 2.00\n  Enclosure ID: 300a\n  Element 1, Type: Array Device Slot\n    Description: Slot 00\n"
        for outputs, said in (
            ({"sesutil map": nameless}, "reports disk SER-Y at this light"),
            ({"sesutil map": nameless + mainboard}, "reports disk SER-Y at this light"),  # Its SATA ports aren't a shelf.
            ({"sesutil map": mainboard + "    Device Names: da9\n"}, None),
            ({"sesutil map": listed[0] + nameless, "sesutil show": listed[1]}, None),
        ):
            with self.subTest(outputs=outputs):
                self.bays("core", {0: "SER-C"}, bmc=False, listed=True)
                raw = TrueNASRawData(
                    enclosures=[dict(id=SHELF, label="Shelf", elements=[dict(slot=1, status="OK")])], pools=[], disk_temperatures={}, smart_test_results=[],
                    disks=[dict(name="da3", serial="SER-C"), dict(name="da9", serial="SER-Y")])
                slots = self.service._correlate(raw, parse_ssh_outputs(outputs, 24, None, None), [], None)[0]
                self.snapshot = InventorySnapshot(slots=slots, selected_enclosure_id=SHELF, refresh_interval_seconds=30)
                self.service._remember_led_snapshot(SHELF, self.snapshot)
                self.assertEqual(await self.commands(0), [(SHELF, 1, "IDENTIFY"), (SHELF, 1, "CLEAR")])
                self.assertIn(said or "", self.replies[0].get("warning") or "")
                self.assertEqual("warning" in self.replies[0], bool(said))
                with self.assertRaisesRegex(TrueNASAPIError, "synthetic API failure"):  # It never switches the other shelf's element.
                    await self.commands(0, api_fails=True)

    def test_the_enclosure_of_the_mainboard_hides_no_disk_that_truenas_has_in_the_bay(self) -> None:
        # The shelf reads disk C in bay 0. TrueNAS has disk A in this slot and doesn't say which shelf it means.
        for two_shelves, first_shelf in ((False, ""), ("mainboard", ""), ("mainboard", "Y")):
            with self.subTest(two_shelves=two_shelves, first_shelf=first_shelf):
                slot = self.bays("core", two_shelves=two_shelves, first_shelf=first_shelf, ses="CB", api="A", no_shelf="A", letters="ABC", bmc=False)[0]
                self.assertEqual(slot.serial, "SER-C")
                self.assertEqual(set(slot.led_notices), {"api"})
                self.assertIn("reports disk SER-A at this light, but the page shows SER-C.", slot.led_notices["api"])

    async def test_an_empty_bay_with_an_assigned_disk_that_nobody_finds_says_so(self) -> None:
        for platform, status, assigned, said in [
            ("core", "Not Installed", {1: "SER-GONE"}, True), ("linux", "nodisk", {1: "SER-GONE"}, True),
            ("core", "Unknown", {1: "SER-GONE"}, False), ("linux", " ", {1: "SER-GONE"}, False),
            ("core", "Not Installed", {}, False), ("linux", "nodisk", {}, False),
        ]:
            with self.subTest(platform=platform, status=status, assigned=assigned):
                slot = self.bays(platform, assigned, ses="", bmc=False, listed=platform == "core", bay_1=status)[1]
                await self.commands(1)
                self.assertEqual(self.replies[0].get("warning"), (
                    f"Bay {slot.slot_label}: the hardware reports no disk at this light, but the page shows SER-GONE. "
                    "Check the serial number before you pull a drive.") if said else None)
                self.assertNotIn("warning", self.replies[1])

    async def test_a_light_at_an_empty_bay_says_so_only_when_the_hardware_does(self) -> None:
        for platform, status, empty in [
            ("core", "Not Installed", True), ("core", "Unknown", False), ("core", None, False),
            ("linux", "nodisk", True), ("linux", " ", False),
        ]:
            with self.subTest(platform=platform, status=status):
                slot = self.bays(platform, {1: "SER-A"}, ses="", bmc=False, listed=platform == "core", bay_1=status)[1]
                await self.commands(1)
                self.assertEqual(slot.serial, "SER-A")
                self.assertEqual(self.replies[0].get("warning"), (
                    f"Bay {slot.slot_label}: the hardware reports no disk at this light, but the page shows SER-A. "
                    "Check the serial number before you pull a drive.") if empty else None)
                self.assertNotIn("warning", self.replies[1])
                # The assignment names a disk, but no reading places it here: a press from an old page must not say it is here.
                self.assertEqual(
                    self.service.changed_disk_notice(slot, "SER-OLD"),
                    f"The page was out of date: it showed disk SER-OLD in bay {slot.slot_label}. When you pressed, the last reading had disk SER-A (sda) for that bay. Use Refresh to update the page.")
        # Without a disk on the page there is nothing to compare.
        self.bays("core", ses="", bmc=False, listed=True, bay_1="Not Installed")
        await self.commands(1)
        self.assertNotIn("warning", self.replies[0])

    def test_a_missing_name_in_common_does_not_make_two_disks_one(self) -> None:
        def disk(serial, lunid, name=None):
            return SimpleNamespace(serial=serial, lunid=lunid, device_name=name, identifier=f"synthetic-{serial}-{lunid}")

        zeros, bare, a, b = "0" * 16, "00112233" + "0" * 7, naa("A"), naa("B")
        for one, other, different in (
            (disk("SER-A1", zeros), disk("SER-B2", zeros), True),
            (disk("SER-A1", zeros), disk("SER-B2", None), True),
            (disk("N/A", a), disk("N/A", b), True),
            (disk("unknown", a), disk("unknown", b), True),
            (disk("SER-A1", a), disk("SER-A1", b), False),
            (disk("SER-A1", a), disk("SER-B2", a), False),
            (disk("N/A", zeros), disk("N/A", zeros), False),
            (disk("N/A", a), disk("SER-B2", None), False),
            # Namespaces of one NVMe drive have IDs of their own.
            (disk("N/A", a, "nvme0n1"), disk("N/A", b, "nvme0n2"), False),
            (disk("SER-A1", a, "nvme0n1"), disk(None, b, "nvme0n2"), False),
            # One name with two IDs is no pair of namespaces.
            (disk("N/A", a, "nvme0n1"), disk("N/A", b, "nvme0n1"), True),
            (disk("SER-A1", a, "nvme0n1"), disk(None, b, "nvme0n1"), True),
            # A source that was read before a swap can still give the old drive's name.
            (disk("SER-A1", a, "nvme0n1"), disk("SER-B2", b, "nvme0n2"), True),
            (disk("N/A", a, "nvme0n1"), disk("N/A", b, "nvme1n1"), True),
            (disk("N/A", a, "nvme1n1"), disk("N/A", b, "nvme11n1"), True),
            # So can one whose serial number looks like a drive ID. It counts beside another ID.
            (disk(naa("C"), a, "nvme0n1"), disk(naa("D"), b, "nvme0n2"), True),
            (disk(naa("C"), a, "nvme0n1"), disk("SER-B2", b, "nvme0n2"), True),
            (disk(naa("C"), a, "nvme0n1"), disk(naa("C"), b, "nvme0n2"), False),
            (disk(a, a, "nvme0n1"), disk(f"naa.{b}", b, "nvme0n2"), False),
            (disk(naa("C"), None, "nvme0n1"), disk(naa("D"), None, "nvme0n2"), False),
            (disk("2" * 16, a, "nvme0n1"), disk("5" * 16, b, "nvme0n2"), False),
            (disk("2" * 16, a, "nvme0n1"), disk("SER-B2", b, "nvme0n2"), False),
            # Without a serial number of its own, a row has SERIAL_LUNID there.
            (disk(f"SER-A1_{a}", a, "nvme0n1"), disk(f"SER-B2_{b}", b, "nvme0n2"), True),
            (disk(f"SER-A1_{a}", None), disk(f"SER-B2_{b}", None), True),
            (disk(f"SER-A1_{a}", None), disk("SER-B2", None), True),
            (disk(f"SER-A1_{a}", a, "nvme0n1"), disk(f"SER-A1_{b}", b, "nvme0n2"), False),
            (disk(f"SER-A1_{a}", None, "nvme0n1"), disk(f"SER-A1_{b}", None, "nvme0n2"), False),
            (disk(f"SER_A1_naa.{a}", a), disk("SER_A1", None), False),
            (disk(f"unknown_{a}", a, "nvme0n1"), disk(f"unknown_{b}", b, "nvme0n2"), False),
            # A serial number can end like that by itself. The end is the disk's ID only if they match.
            (disk(f"MAKER_{naa('C')}", a), disk(f"MAKER_{naa('D')}", b), True),
            (disk(f"MAKER_{naa('C')}", a, "nvme0n1"), disk(f"MAKER_{naa('D')}", b, "nvme0n2"), True),
            (disk(f"MAKER_{naa('C')}", a), disk(f"MAKER_{naa('C')}", b), False),
            (disk(f"MAKER_{naa('C')}", None, "sda"), disk(f"MAKER_{naa('D')}", None, "sdb"), True),
            (disk(f"MAKER_{naa('C')}", a), disk(f"MAKER_{naa('D')}", None), True),
            # Without its ID, a serial number can begin like another one. Then the IDs decide, unless one drive is there in both forms.
            (disk(f"SN1234_{a}", a, "nvme0n1"), disk("SN12345", b, "nvme0n1"), True),
            (disk(f"SN1234_{a}", a, "nvme0n1"), disk(f"SN12345_{b}", b, "nvme0n1"), True),
            (disk(f"SN1234_{a}", a, "nvme0n1"), disk("SN12345", None, "nvme0n1"), False),
            (disk(f"SN1234_{a}", a, "nvme0n1"), disk("SN1234", a, "nvme0n1"), False),
            (disk(f"SN1234_{a}", a, "nvme0n1"), disk("SN1234", b, "nvme0n1"), False),
            (disk(f"SN1234_{a}", a, "nvme0n1"), disk("SN1234", b, "nvme0n2"), False),
            (disk(f"MAKER_{a}", a), disk(f"MAKER_{b}", b), True),
            # An ID that isn't recognized is an ID, too. Only two disks without any have nothing but their serial numbers.
            *((disk(f"AB_{naa('C')}", lun, "nvme0n1"), disk(f"AB_{naa('D')}", other_lun, "nvme0n2"), different) for lun, other_lun, different in (
                (bare + "1", bare + "2", True), (f"eui.{bare}1", f"eui.{bare}2", True), (bare + "1", None, True), (a, None, True), (None, None, False), ("", "unknown", False), (zeros, f"0x{zeros}", False),
            )),
            (disk(f"SN1234_{naa('C')}", None, "nvme0n1"), disk(f"SN12345_{naa('D')}", None, "nvme0n2"), True),
            # No drive has such a name. Every bay would compare it and keep it in its notices.
            (disk("SER-A1" * 99, a), disk("SER-B2" * 99, b), False),
        ):
            with self.subTest(one=one, other=other):
                self.assertIs(bool(certainly_different(one, other)), different)
                self.assertIs(bool(certainly_different(other, one)), different)
        view = SimpleNamespace(slot_label="00", led_notices={}, serial=None, gptid=None)
        note_disk_name(view, "api", "no disk", disk("S" * 50_000, None))
        self.assertLess(len(view.led_notices["api"]), 300)

    def test_notices_stay_out_of_snapshots(self) -> None:
        slot = self.bays("core", ASSIGNMENTS["disks swapped"])[0]
        self.assertTrue(slot.led_notices)
        self.assertNotIn("led_notices", slot.model_dump())
        self.assertNotIn("led_notices", self.snapshot.model_dump_json())

    async def test_an_unread_bay_without_another_light_keeps_the_light_of_its_assigned_disk(self) -> None:
        unread = dict(ses="", ssh=False)
        for no_shelf in ("", "A"):
            slot = self.bays("quantastor", {0: "SER-A"}, no_shelf=no_shelf, **unread)[0]
            self.assertEqual((slot.serial, slot.led_backend), ("SER-A", "supermicro_bmc"))
            self.assertEqual(await self.commands(0), [(2, BMC_INDEX, True), (2, BMC_INDEX, False)])
        self.assertEqual(
            self.replies[0]["warning"],
            "Bay 00 couldn't be read. Its light follows your saved assignment. "
            "Check the serial number before you pull a drive.")
        self.assertNotIn("warning", self.replies[1])
        for case, assigned, setup in [
            ("another bay reads the disk", {0: "SER-A"}, dict(api=" A")),
            ("two bays are assigned the disk", {0: "SER-A", 1: "SER-A"}, {}),
            ("the appliance places the disk on another shelf", {0: "SER-A"}, dict(other_shelf="A")),
            ("the disk has no BMC position", {0: "SER-A"}, dict(bmc=False)),
            ("nothing is assigned", {}, {}),
        ]:
            with self.subTest(case=case):
                slot = self.bays("quantastor", assigned, **unread, **setup)[0]
                self.assertEqual((slot.led_supported, slot.led_backend), (False, None))
                self.assertIn("SSH is disabled", slot.led_reason)

    def test_offset_api_numbers_do_not_hide_the_disks_in_their_correct_bays(self):
        letters = "ABCDEF"
        saved = {i: f"SER-{letter}" for i, letter in enumerate(letters)}
        for platform in ("scale", "core"):
            with self.subTest(platform=platform):
                bays = self.bays(platform, saved, ses=letters, api=" " + letters, letters=letters, bmc=False)
                # Synthetic bay-light fixtures omit health readings, so the base state is unknown.
                self.assertEqual([(s.serial, s.state.value) for s in bays[:6]], [(v, "unknown") for v in saved.values()])
                self.assertTrue(any("SER-A" in text and "SER-B" in text for text in self.warnings))
                self.assertNotIn("assignment_warning", bays[0].raw_status)

    def test_one_duplicate_gives_way_to_the_missing_disk_and_its_own_readings(self):
        from history_service.domain import SlotStateRecord

        for platform in ("core", "scale", "quantastor", "linux", "esxi", "ipmi"):
            with self.subTest(platform=platform):
                hardware_first = platform in {"esxi", "ipmi"}
                bays = self.bays(platform, {0: "SER-B"}, assigned_id=None if hardware_first else "gptid/old-label")
                self.assertNotIn("old-label", bays[0].gptid or "")
                self.assertEqual([s.serial for s in bays[:2]], ["SER-A", "SER-B"])
                first = bays[0]
                self.assertEqual(SlotStateRecord.from_snapshot_slot({}, first.model_dump()).serial, "SER-A")
                self.assertNotIn("sdb", self.service._smart_candidate_devices(first))
                self.assertTrue(any("SER-A" in text and "SER-B" in text for text in self.warnings))
                self.assertEqual(first.raw_status["saved_assignment"]["serial"], "SER-B")
                if platform not in {"linux", "esxi", "ipmi"}:  # A fault that the BMC reports must stay visible.
                    self.assertEqual([bay.raw_status["bmc_serial"] for bay in bays[:2]], ["SER-A", "SER-B"])

    def test_bare_slot_numbers_of_the_first_shelf_say_nothing_about_another_shelf(self):
        for platform in ("core", "scale"):
            with self.subTest(platform=platform):
                bays = self.bays(platform, ASSIGNMENTS["right"], first_shelf="YZ")
                self.assertEqual([bay.serial for bay in bays[:2]], ["SER-A", "SER-B"])
                self.assertEqual([text for text in self.warnings if "saved assignment" in text], [])
                bays = self.bays(platform, ASSIGNMENTS["disk of the next bay"], first_shelf="YZ")
                self.assertEqual([bay.serial for bay in bays[:2]], ["SER-A", "SER-B"])

    def assignment_warnings(self) -> list[str]:
        return [text for text in self.warnings if "assignment" in text or "mapping" in text]

    def test_an_assignment_by_device_name_or_id_warns_when_the_hardware_names_another_disk(self) -> None:
        said = "saved assignment sdb. Reported here: SER-A. This page shows SER-B."
        for platform in ("core", "scale", "quantastor", "linux"):
            for saved_as in ("device_name", "gptid"):
                with self.subTest(platform=platform, saved_as=saved_as):
                    slot = self.bays(platform, {0: "sdb"}, saved_as=saved_as)[0]
                    self.assertEqual(slot.serial, "SER-B")  # The picture stays.
                    self.assertEqual(self.assignment_warnings(), [f"Bay {slot.slot_label}: {said} The note was saved for sdb."])
                    self.assertEqual(slot.raw_status["assignment_warning"], self.assignment_warnings()[0])
                    self.assertEqual(slot.raw_status["assignment_readings"], {"serials": ["SER-A"]})
        # The right disk, an unread bay, or an API and an enclosure that contradict each other: not certain, so no warning.
        for case, assigned, setup in (
            ("right", {0: "sda", 1: "sdb"}, {}), ("unread", {0: "sda"}, dict(ses=" B")),
            ("two readings", {0: "sdb"}, dict(ses="AC", api="CA", letters="ABC")), ("only a bare number", {0: "sdb"}, dict(ses=" ", first_shelf="YZ")),
        ):
            for platform in ("core", "scale"):
                with self.subTest(case=case, platform=platform):
                    self.bays(platform, assigned, saved_as="device_name", **setup)
                    self.assertEqual(self.assignment_warnings(), [])

    def test_a_second_path_to_the_disk_in_the_bay_is_no_other_disk(self) -> None:
        for platform in ("core", "scale"):
            for case, lun in (("same LUN ID", (naa("A"), naa("A"))), ("written differently", (naa("A"), f"0x{naa('A').upper()}")),
                              ("0X on both", (f"0X{naa('A').upper()}",) * 2), ("naa. on both", (f"naa.{naa('A')}",) * 2),
                              ("nothing to compare", (None, naa("B"))), ("a LUN ID of zeros", (None, "0" * 16)), ("zeros on both", ("0X" + "0" * 16,) * 2),
                              ("another name for it", (naa("A"), f"scsi-3{naa('A')}")), ("no answer", (naa("A"), "N/A")),
                              ("no ID at all", (None, None))):
                with self.subTest(platform=platform, case=case):
                    slot = self.bays(platform, {0: "sdz"}, saved_as="device_name", lun=lun)[0]
                    self.assertEqual(slot.device_name, "sdz")
                    self.assertEqual(self.assignment_warnings(), [])
                    # The summary line counts a disk that a bay reports but the page doesn't show from this.
                    self.assertNotIn("assignment_readings", slot.raw_status)
            # The other way round: the bay reads the second path, and the first one is assigned.
            self.bays(platform, {0: "sda"}, saved_as="device_name", ses="ZB", lun=(naa("A"), naa("A")))
            self.assertEqual(self.assignment_warnings(), [])
            slot = self.bays(platform, {0: "sdz"}, saved_as="device_name", lun=(naa("A"), naa("B")))[0]
            self.assertEqual(slot.raw_status["assignment_readings"], {"serials": ["SER-A"]})
            self.assertEqual(len(self.assignment_warnings()), 1)
        self.bays("core", {0: "nvd0"}, saved_as="device_name", lun=(naa("A"), naa("B")), path="nvd0")  # CORE reads no serial for it.
        self.assertIn("Reported here: SER-A. This page shows nvd0.", self.assignment_warnings()[0])

    def test_esxi_warns_when_storcli_leaves_out_the_bay_and_the_bmc_names_another_disk(self) -> None:
        for assigned, warned in (("SER-B", True), ("SER-A", False)):
            slot = self.bays("esxi", {0: assigned}, ses=" B")[0]
            found = [text for text in self.assignment_warnings() if "Reported here: SER-A. This page shows SER-B." in text]
            self.assertEqual(len(found), warned)
            self.assertEqual(slot.raw_status.get("assignment_warning"), found[0] if warned else None)
        self.bays("esxi", {0: "SER-B"}, ses=" B", bmc=False)
        self.assertEqual(self.assignment_warnings(), [])

    def test_an_empty_bay_with_an_assignment_warns_once_on_the_page_and_in_its_details(self) -> None:
        for platform in ("core", "scale", "quantastor"):
            for saved_as, value, more in (("serial", "SER-GONE", " The saved serial was not found."),
                                          ("serial", "SER-B", " The saved disk is reported in bay 01."),
                                          ("device_name", "sdz", ""), ("gptid", "gptid/gone", "")):
                with self.subTest(platform=platform, value=value):
                    slot = self.bays(platform, {0: value}, ses="-B", saved_as=saved_as, bmc=False)[0]
                    self.assertEqual((slot.state.value, slot.serial), ("empty", None))
                    # The form starts with the person's own note, not with the sentence that the page adds to it.
                    self.assertIn("assigned by hand, but the enclosure reports it empty", slot.notes)
                    self.assertEqual(slot.raw_status["saved_assignment"]["notes"], "note 0")
                    self.assertEqual(self.assignment_warnings(), [
                        f"Bay 00: saved assignment {value}. This bay is shown as empty.{more} The note was saved for {value}."])
                    self.assertEqual(slot.raw_status["assignment_warning"], self.assignment_warnings()[0])

    def test_an_assignment_still_decides_which_disk_is_shown(self) -> None:
        # With no second copy or a full swap, the assignment still wins.
        for saved, ses in [({0: "SER-B"}, "A "), ({0: "SER-B", 1: "SER-A"}, "AB")]:
            bays = self.bays("scale", saved, ses=ses)
            self.assertEqual([bays[i].serial for i in saved], list(saved.values()))
            self.assertTrue(any("SER-A" in text and "SER-B" in text for text in self.warnings))

    async def test_an_unread_bay_uses_its_own_api_or_ses_light_first(self) -> None:
        for platform, setup, backend, sent in [
            ("core", dict(ses=" B"), "ssh", "sesutil locate -u /dev/ses0 10 on"),
            ("core", dict(ses=" B", listed=True), "api", 1),
            ("scale", dict(ses=" B"), "scale_sg_ses", "--dev-slot-num=0 --set=ident"),
            ("quantastor", dict(ses=" B"), "quantastor_sg_ses", "--dev-slot-num=0 --set=ident"),
        ]:
            with self.subTest(platform=platform, backend=backend):
                slot = self.bays(platform, {0: "SER-A"}, **setup)[0]
                self.assertEqual((slot.serial, slot.led_backend), ("SER-A", backend))
                self.assertIn(sent, (await self.commands(0))[0])

    async def test_api_and_ses_numbers_one_apart_use_the_ses_light(self) -> None:
        # SES: A in bay 0, B in bay 1. The API counts from one bay further on.
        for platform, backend in (("scale", "scale_sg_ses"), ("quantastor", "quantastor_sg_ses"), ("core", "ssh")):
            for case, assigned in ASSIGNMENTS.items():
                slots = self.bays(platform, assigned, api=" AB")
                for bay in (0, 1):
                    with self.subTest(platform=platform, assignment=case, bay=bay):
                        self.assertEqual(slots[bay].led_backend, backend)
                        element = f" {bay + 10} on" if platform == "core" else f"--dev-slot-num={bay} --set=ident"
                        self.assertIn(element, (await self.commands(bay))[0])

    async def test_identify_refuses_a_disk_that_another_shelf_reads_and_clear_stays(self) -> None:
        from app.services.inventory import InventoryService

        correlate = InventoryService._correlate
        # The API gives disk A the number of bay 0. " B": this shelf couldn't read that bay.
        for platform, ses, other, number, refused in (
            ("core", " B", "shelf-b", 0, True), ("scale", " B", "shelf-b", 0, True), ("quantastor", " B", "shelf-b", 5, True),
            ("core", " B", None, 0, True),  # An enclosure without an ID, beside the one of this shelf.
            ("quantastor", " B", "peer", 0, False),  # The other node can read this very bay.
            ("core", "AB", "shelf-b", 0, False),  # This shelf reads the disk itself. Two paths can look like two shelves.
            ("core", " B", "shelf-a", 0, False),  # One shelf that names its disk twice.
        ):
            def with_second(service, raw, data, *args, **kwargs):
                device = "/dev/ses1" if platform == "core" else "/dev/sg1"
                (kwargs["quantastor_ses_data"] if platform == "quantastor" else data).ses_enclosures.append(SESMapEnclosure(
                    ses_device=device, enclosure_id=other, slots={number: SESMapSlot(
                        slot_number=number, element_id=10, ses_device=device, present=True, serial="SER_A")}))
                return correlate(service, raw, data, *args, **kwargs)

            with self.subTest(platform=platform, ses=ses, other=other), patch.object(InventoryService, "_correlate", with_second):
                self.assertTrue(self.bays(platform, ses=ses, api="AB")[0].led_supported)
                if refused:
                    with self.assertRaisesRegex(TrueNASAPIError, "another bay or shelf reports its disk, so no light was turned on") as caught:
                        await self.commands(0, actions=[LedAction.identify])
                    self.assertTrue(caught.exception.not_dispatched)
                    self.service.bmc_service.set_drive_identify.assert_not_called()
                else:
                    self.assertEqual(await self.commands(0, actions=[LedAction.identify]), [(2, BMC_INDEX, True)])
                self.assertEqual(await self.commands(0, actions=[LedAction.clear]), [(2, BMC_INDEX, False)])

    async def test_identify_refuses_a_shared_bmc_position_across_shelves_and_clear_stays(self) -> None:
        from app.services.inventory import InventoryService

        correlate = InventoryService._correlate
        for case, extra, refused in (
            ("same controller and bay on another shelf", BMCDriveRecord(controller_id=2, physical_index=19, slot_number=0, enclosure_id="252", serial="SER-X"), True),
            ("same controller and index on another shelf", BMCDriveRecord(controller_id=2, physical_index=BMC_INDEX, slot_number=1, enclosure_id="253", serial="SER-X"), True),
            ("other shelf with its own enclosure id", BMCDriveRecord(controller_id=2, physical_index=19, slot_number=0, enclosure_id="253", serial="SER-X"), False),
            ("second controller with same bay", BMCDriveRecord(controller_id=3, physical_index=BMC_INDEX, slot_number=0, enclosure_id="252", serial="SER-X"), False),
        ):
            def with_extra(service, raw, data, *args, **kwargs):
                kwargs["bmc_inventory"].drives.append(extra)
                return correlate(service, raw, data, *args, **kwargs)

            for platform in ("core", "scale", "quantastor"):
                with self.subTest(case=case, platform=platform), patch.object(InventoryService, "_correlate", with_extra):
                    slot = self.bays(platform)[0]
                    self.assertEqual((slot.led_supported, slot.led_backend), (True, "supermicro_bmc"))
                    self.assertNotIn("shared_bmc_position", slot.model_dump())
                    if refused:
                        with self.assertRaisesRegex(TrueNASAPIError, "same position for two disks, so no light was turned on") as caught:
                            await self.commands(0, actions=[LedAction.identify])
                        self.assertTrue(caught.exception.not_dispatched)
                        self.service.bmc_service.set_drive_identify.assert_not_called()
                    else:
                        self.assertEqual(await self.commands(0, actions=[LedAction.identify]), [(2, BMC_INDEX, True)])
                    self.assertEqual(await self.commands(0, actions=[LedAction.clear]), [(2, BMC_INDEX, False)])

        # Direct-attach drives without bay numbers on one controller keep their own lights.
        def no_slot_numbers(service, raw, data, *args, **kwargs):
            for drive in kwargs["bmc_inventory"].drives:
                drive.slot_number = None
                drive.enclosure_id = None
            return correlate(service, raw, data, *args, **kwargs)

        with patch.object(InventoryService, "_correlate", no_slot_numbers):
            self.bays("core")
            self.assertEqual(await self.commands(0), [(2, BMC_INDEX, True), (2, BMC_INDEX, False)])

        # An unread bay using its saved assignment also refuses Identify when another shelf shares its BMC position.
        def with_shared_assigned(service, raw, data, *args, **kwargs):
            kwargs["bmc_inventory"].drives.append(BMCDriveRecord(controller_id=2, physical_index=19, slot_number=0, enclosure_id="252", serial="SER-X"))
            return correlate(service, raw, data, *args, **kwargs)

        with patch.object(InventoryService, "_correlate", with_shared_assigned):
            slot = self.bays("quantastor", {0: "SER-A"}, ses="", ssh=False)[0]
            self.assertEqual(slot.led_backend, "supermicro_bmc")
            with self.assertRaisesRegex(TrueNASAPIError, "same position for two disks, so no light was turned on") as caught:
                await self.commands(0, actions=[LedAction.identify])
            self.assertTrue(caught.exception.not_dispatched)
            self.assertEqual(await self.commands(0, actions=[LedAction.clear]), [(2, BMC_INDEX, False)])

    def test_the_page_shows_the_light_of_the_bay_not_of_the_assigned_disk(self) -> None:
        for platform in ("core", "scale", "quantastor"):
            for lit, expected in (("A", [True, False]), ("B", [False, True])):
                with self.subTest(platform=platform, lit=lit):
                    slots = self.bays(platform, {0: "SER-B"}, lit=lit)[:2]
                    self.assertEqual([slot.identify_active for slot in slots], expected)
                    # Synthetic bay-light fixtures omit health readings, so the base state is unknown.
                    self.assertEqual([slot.non_identify_state for slot in slots], ["unknown", "unknown"])


if __name__ == "__main__":
    unittest.main()
