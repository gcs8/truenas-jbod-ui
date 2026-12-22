"""The locate light belongs to the bay, not to the disk assigned there (#2048)."""

from __future__ import annotations

import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock

from app.config import Settings, SSHConfig, SystemConfig, TrueNASConfig
from app.models.domain import InventorySnapshot, LedAction, ManualMapping
from app.services.parsers import ParsedSSHData, SESMapEnclosure, SESMapSlot
from app.services.profile_registry import SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID, UNIFI_UNVR_FRONT_4_PROFILE_ID
from app.services.ssh_probe import SSHCommandResult
from app.services.supermicro_bmc import BMCDriveRecord, BMCInventory
from app.services.truenas_ws import TrueNASRawData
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


class BayLightTests(unittest.IsolatedAsyncioTestCase):
    """Disk A is in bay 0 and disk B in bay 1. `ses` and `api` say what each source reads there."""

    def bays(self, platform, assigned=None, *, ses="AB", api="", bmc=True, ssh=True, listed=False, lit=""):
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
                system_id=system.id, enclosure_id=self.shelf, slot=slot, serial=serial, notes=f"note {slot}"))

        raw = TrueNASRawData(enclosures=[], disks=[], pools=[], disk_temperatures={}, smart_test_results=[])
        data, overlay = ParsedSSHData(), ParsedSSHData()
        for bay, letter in enumerate("AB"):
            name, serial = f"sd{letter.lower()}", f"SER-{letter}"
            if platform in {"core", "scale"}:
                raw.disks.append(dict(name=name, serial=serial))
                if letter in api:
                    raw.disks[-1]["enclosure"] = dict(id=SHELF, slot=api.index(letter) + 1)
            elif platform == "quantastor":
                raw.disks.append(dict(
                    id=letter, serialNumber=serial, devicePath=f"/dev/{name}", storageSystemId="node",
                    enclosureId=SHELF, sasAddress=sas(letter), isBlinking=letter in lit))
                if letter in api:
                    raw.disks[-1]["slot"] = api.index(letter)
            elif platform == "linux":
                data.linux_blockdevices.append(dict(name=name, type="disk", path=f"/dev/{name}", serial=serial))
                data.ubntstorage_disks.append(dict(node=name, slot=bay + 1, state="normal"))
            elif platform == "esxi" and letter in ses:
                data.esxi_storcli_physical_drives.append(
                    dict(slot=bay, slot_key=f"252:{bay}", enclosure_id="252", serial=serial, state="Onln"))
        device = "/dev/ses0" if platform == "core" else "/dev/sg0"
        if ses.strip() and platform in {"core", "scale", "quantastor"}:
            target = overlay if platform == "quantastor" else data
            target.ses_enclosures.append(SESMapEnclosure(ses_device=device, enclosure_id=SHELF, slots={
                bay: SESMapSlot(
                    slot_number=bay, element_id=bay + 10, ses_device=device, present=True if letter != " " else None,
                    **({} if letter == " " else dict(sas_address=sas(letter)) if platform == "quantastor"
                       else dict(device_names=[f"sd{letter.lower()}"])),
                ) for bay, letter in enumerate(ses)}))
        if listed or (platform == "core" and not ses.strip()):
            raw.enclosures.append(dict(id=SHELF, label="Shelf", elements=[]))
        if platform == "quantastor":
            raw.systems = [dict(id="node", name="Node")]
            raw.hw_enclosures = [dict(id=name, name=name, logicalId=name, storageSystemId="node") for name in (SHELF, "shelf-b")]
        inventory = BMCInventory(drives=[BMCDriveRecord(
            controller_id=2, physical_index=BMC_INDEX + bay, slot_number=bay, enclosure_id="252",
            serial=f"SER-{letter}", model=f"BMC-{letter}", identify_active=letter in lit,
        ) for bay, letter in enumerate("AB")]) if bmc else None
        self.warnings: list[str] = []
        slots = service._correlate(
            raw, data, self.warnings, self.shelf, bmc_inventory=inventory, quantastor_ses_data=overlay)[0]
        self.snapshot = InventorySnapshot(slots=slots, selected_enclosure_id=self.shelf, refresh_interval_seconds=30)
        service._remember_led_snapshot(self.shelf, self.snapshot)
        service.get_snapshot = AsyncMock(return_value=self.snapshot)
        return slots

    async def commands(self, slot: int) -> list:
        """Run Identify and Clear for real and return what each one sent."""
        service, sent = self.service, []

        async def session(_host, commands, *, then=None):
            shelves = {target.get("ses_device"): target.get("enclosure_id") for target in self.snapshot.slots[slot].ssh_ses_targets}

            def answer(command):
                known = {device: shelf for device, shelf in shelves.items() if shelf}
                text = "".join(f"  Primary enclosure logical identifier (hex): {shelf}\n" for shelf in known.values()) \
                    if "sg_ses" in command else "".join(
                        f"{device[5:]}:\n\tEnclosure Name: Synthetic\n"
                        + (f"\tEnclosure ID: {shelf}\n" if shelf else "") for device, shelf in shelves.items())
                return SSHCommandResult(command=command, ok=True, stdout=text, exit_code=0)

            results = [(answer(command), 0.0) for command in commands]
            if then is not None:
                commands = [*commands, *then([result for result, _ in results])]
                results = [(answer(command), 0.0) for command in commands]
            sent.extend(command for command in commands if any(word in command for word in ("locate", "ident", "set_fault")))
            return results

        service._run_led_ssh_sequence = session
        service.bmc_service.set_drive_identify.side_effect = lambda *args: sent.append(args)
        service.truenas_client.set_slot_status.side_effect = lambda shelf, number, action: sent.append((shelf, number, action))
        for action in (LedAction.identify, LedAction.clear):
            await service.set_slot_led(slot, action, self.shelf, invalidate_snapshot=False)
        return sent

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
        for label, platform, setup, expected in paths:
            for case, assigned in ASSIGNMENTS.items():
                self.bays(platform, assigned, **setup)
                for bay in (0, 1):
                    with self.subTest(path=label, assignment=case, bay=bay):
                        sent = await self.commands(bay)
                        if platform == "linux":
                            self.assertEqual([want in got for want, got in zip(expected(bay), sent, strict=True)], [True, True])
                        else:
                            self.assertEqual(sent, expected(bay))

    def test_an_assignment_still_decides_which_disk_is_shown(self) -> None:
        for platform in ("core", "scale", "quantastor"):
            with self.subTest(platform=platform):
                slot = self.bays(platform, {0: "SER-B"})[0]
                self.assertEqual((slot.serial, slot.mapping_source, slot.notes), ("SER-B", "manual", "note 0"))
                self.assertEqual(slot.raw_status["bmc_serial"], "SER-B")
                self.assertEqual(self.warnings, [])

    async def test_a_bay_without_a_reading_never_uses_the_assigned_disks_bmc_position(self) -> None:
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
        slot = self.bays("quantastor", {0: "SER-A"}, ses="", ssh=False)[0]
        self.assertEqual((slot.serial, slot.led_supported), ("SER-A", False))
        self.assertIn("SSH is disabled", slot.led_reason)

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

    def test_the_page_shows_the_light_of_the_bay_not_of_the_assigned_disk(self) -> None:
        for platform in ("core", "scale", "quantastor"):
            for lit, expected in (("A", [True, False]), ("B", [False, True])):
                with self.subTest(platform=platform, lit=lit):
                    slots = self.bays(platform, {0: "SER-B"}, lit=lit)[:2]
                    self.assertEqual([slot.identify_active for slot in slots], expected)
                    self.assertEqual([slot.non_identify_state for slot in slots], ["healthy", "healthy"])


if __name__ == "__main__":
    unittest.main()
