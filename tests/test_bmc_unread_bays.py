"""A BMC bay is empty only if a complete disk list says so (#1979), and the page counts BMC disks (#2039).

The real BMC client, StorCLI parser, bay correlation and History collector, with
a made-up BMC on a local socket and made-up SSH replies.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.config import (
    EnclosureProfileConfig,
    Settings,
    SSHConfig,
    StorageViewBindingConfig,
    StorageViewConfig,
    StorageViewRenderConfig,
    SystemConfig,
    TrueNASConfig,
)
from app.models.domain import ManualMapping, slot_occupancy
from app.services.inventory import MappingSlotDiskUnverifiable
from app.services.profile_registry import SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID as FATTWIN
from app.services.ssh_probe import SSHCommandResult
from app.services.supermicro_bmc import SupermicroBMCService
from history_service.collector import HistoryCollector
from history_service.config import HistorySettings
from history_service.scope_enumeration import scope_skip_reason
from history_service.store import HistoryStore
from tests.bmc_fixtures import DRIVES, FakeBMC, drive
from tests.inventory_fixtures import build_inventory_service

STORCLI = "/opt/lsi/storcli64/storcli64 /c0/eall/sall show all J"
UNNUMBERED = [{"Name": f"Disk {letter}", "Model": "SYN-DISK"} for letter in "ABCD"]
GENERIC = "synthetic-generic-6"
WEB_DOWN = {"/cgi/login.cgi": 503}


def storcli_reply(slots: list[int], *, complete: bool = True, failed: set[int] = frozenset()) -> str:
    rows = [{"EID:Slt": f"252:{slot}", "DID": slot, "State": "Failed" if slot in failed else "JBOD", "Size": "1 TB",
             "Intf": "SAS", "Med": "HDD", "Model": "SYN-DISK", "SN": f"SANITIZED-{slot}"} for slot in slots]
    response = {"Drive Information": rows, **({} if complete else {"Physical Drives": len(slots) + 1})}
    return json.dumps({"Controllers": [{"Command Status": {"Controller": 0, "Status": "Success"}, "Response Data": response}]})


class BmcHost(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def build(self, platform: str, bmc: FakeBMC | None, *, storcli: list[int] | None = None, profile: str | None = FATTWIN,
              complete: bool = True):
        if bmc is not None:
            self.addCleanup(bmc.close)
        ssh = {"ssh": SSHConfig(enabled=True, host="192.0.2.10", user="synthetic", commands=[STORCLI])}
        system = SystemConfig(
            id="synthetic", truenas=TrueNASConfig(platform=platform), default_profile_id=profile,
            **({"bmc": bmc.config()} if bmc is not None else {}), **(ssh if platform == "esxi" else {}),
        )
        probe = AsyncMock()
        probe.run_planned_commands.return_value = [
            SSHCommandResult(command=STORCLI, ok=True, stdout=storcli_reply(storcli or [], complete=complete), exit_code=0),
        ]
        generic = EnclosureProfileConfig(id=GENERIC, label="Synthetic six bays", rows=1, columns=6,
                                         slot_layout=[[0, 1, 2, 3, 4, 5]])
        partly = EnclosureProfileConfig(id="partly-numbered", label="Synthetic four bays", rows=1, columns=4,
                                        slot_layout=[[0, 1, 2, 3]], slot_hints={2: ["bmc-slot:0"], 3: ["bmc-slot:1"]})
        return build_inventory_service(
            Settings(systems=[system], profiles=[generic, partly]), system, AsyncMock(), probe, str(self.root),
            SupermicroBMCService(bmc.config()) if bmc is not None else None,
        )

    async def read(self, service):
        snapshot = await service.get_snapshot(force_refresh=True)
        return "".join({"present": "D", "empty": "-", "unknown": "?"}[slot_occupancy(bay)] for bay in snapshot.slots), snapshot

    def assert_warns(self, snapshot, *parts: str) -> None:
        self.assertTrue(any(all(part in warning for part in parts) for warning in snapshot.warnings), snapshot.warnings)


class NumberedBmcBayTests(BmcHost):
    async def test_new_numbered_system_never_adopts_or_clears_the_previous_systems_notes(self) -> None:
        from app.services.inventory_registry import InventoryRegistry
        from app.config import PathConfig

        bmc = FakeBMC([[0, 1]])
        self.addCleanup(bmc.close)
        old = SystemConfig(id="old", truenas=TrueNASConfig(platform="ipmi"), bmc=bmc.config(),
                           default_profile_id="generic-front-12-3x4")
        new = old.model_copy(update={"id": "replacement", "first_bmc_bay_number": 0})
        paths = PathConfig(**{name: str(self.root / name) for name in PathConfig.model_fields})
        registry = InventoryRegistry(Settings(systems=[old, new], paths=paths))
        store = registry.mapping_store
        for slot, system, shelf in ((0, "old", old.default_profile_id), (1, None, None), (2, None, old.default_profile_id)):
            store.save_mapping(ManualMapping(system_id=system, enclosure_id=shelf, slot=slot,
                                             serial=f"SANITIZED-{slot}", notes="Original"))
        for systems in ([old, new], [new]):
            registry = InventoryRegistry(Settings(systems=systems, paths=paths), previous=registry)
            service = registry.get_service(new.id)
            snapshot = await service.get_snapshot(force_refresh=True)
            self.assertFalse(any(bay.notes for bay in snapshot.slots))
            self.assertFalse((await service.export_mapping_bundle()).mappings)
        service.mapping_store.save_mapping(ManualMapping(system_id=new.id, enclosure_id=new.default_profile_id,
                                                        slot=1, notes="New"))
        service.mapping_store.clear_mapping(new.id, new.default_profile_id, 1)
        self.assertEqual(store.get_mapping(old.id, old.default_profile_id, 1, allow_legacy_fallback=True).notes, "Original")

    async def test_bay_and_light_follow_the_number_not_the_list_index(self) -> None:
        from app.models.domain import LedAction
        for first in (0, 1):
            with self.subTest(first=first):
                bmc = FakeBMC([[first, first + 2, first + 5]])
                service = self.build("ipmi", bmc, profile=GENERIC)
                service.system.first_bmc_bay_number = first
                bays, snapshot = await self.read(service)
                self.assertEqual(bays, "D-D--D")
                self.assertEqual(snapshot.slots[2].serial, f"SANITIZED-{first + 2}")
                bmc.controllers = [[first + 2, first + 5]]
                await service.set_slot_led(2, LedAction.identify, GENERIC)
                self.assertEqual(bmc.lights, [("(0,0)", "1")])
                self.assertEqual((await self.read(service))[0], "--D--D")

    async def test_saved_assignment_does_not_put_an_outside_disk_in_a_hole(self) -> None:
        from app.services.snapshot_redaction import SnapshotRedactor
        service = self.build("ipmi", FakeBMC([[0, 2, 12]]), profile=GENERIC)
        service.system.first_bmc_bay_number = 0
        service.mapping_store.save_mapping(ManualMapping(system_id="synthetic", enclosure_id=GENERIC,
                                                         slot=1, serial="SANITIZED-12", notes="Carrier"))
        bays, snapshot = await self.read(service)
        self.assertEqual(bays, "D-D---")
        self.assertIsNone(snapshot.slots[1].serial)
        self.assertEqual(snapshot.slots[1].notes, "Carrier")
        self.assertIn("carrier", snapshot.slots[1].search_text)
        self.assert_warns(snapshot, "SANITIZED-12", "BMC bay 12")
        self.assertNotIn("SANITIZED-12", SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot).model_dump_json())

    async def test_a_saved_serial_beside_a_disk_that_reports_none_says_so(self) -> None:
        bmc = FakeBMC([[0]])
        service = self.build("ipmi", bmc, profile=GENERIC)
        service.system.first_bmc_bay_number = 0
        service.mapping_store.save_mapping(ManualMapping(system_id=service.system.id, enclosure_id=GENERIC, slot=0,
                                                         serial="SANITIZED-0"))
        text = "No serial read here."
        self.assertFalse([line for line in (await self.read(service))[1].warnings if text in line])
        bmc.fail = {DRIVES: "<IPMI><HDDInfo>" + drive(0, serial="0") + "</HDDInfo></IPMI>"}
        bays, snapshot = await self.read(service)
        self.assertEqual(bays[0], "D")
        self.assertIsNone(snapshot.slots[0].serial)
        self.assert_warns(snapshot, "saved assignment SANITIZED-0", text)

    async def test_unknown_duplicate_and_outside_bays_do_not_get_lights(self) -> None:
        bmc = FakeBMC([[1, 3], [3, 7]])
        service = self.build("ipmi", bmc, profile=GENERIC)
        service.system.first_bmc_bay_number = 1
        bays, snapshot = await self.read(service)
        self.assertEqual(bays, "D-?---")
        self.assertEqual([bay.slot for bay in snapshot.slots if bay.led_supported], [0])
        self.assert_warns(snapshot, "SANITIZED-7", "First BMC bay number")
        bmc.controllers = [[1, 3], None]
        self.assertEqual((await self.read(service))[0], "D?D???")


class UnreadBmcBayTests(BmcHost):
    async def test_a_complete_list_still_shows_disks_and_empty_bays_without_new_warnings(self) -> None:
        for name, service, expected in (
            ("ipmi", self.build("ipmi", FakeBMC([[0, 1], [2, 6]])), "DDD---"),
            ("ipmi, no disks at all", self.build("ipmi", FakeBMC([[]])), "------"),
            ("esxi with BMC", self.build("esxi", FakeBMC([[0, 1, 2]]), storcli=[0, 1, 2]), "DDD---"),
            ("esxi, RAID card reads nothing", self.build("esxi", FakeBMC([[0, 1, 2]])), "DDD---"),
            ("esxi without BMC", self.build("esxi", None, storcli=[0, 1, 2]), "DDD---"),
        ):
            with self.subTest(name):
                bays, snapshot = await self.read(service)
                self.assertEqual(bays, expected)
                self.assertEqual({bay.state.value for bay in snapshot.slots if slot_occupancy(bay) == "empty"}, {"empty"})
                self.assertEqual(snapshot.warnings, [])
                self.assertEqual((snapshot.summary.disk_count, snapshot.summary.mapped_slot_count), (expected.count("D"),) * 2)

    async def test_unread_bays_are_unknown_and_the_warning_names_what_is_missing(self) -> None:
        second_fails, web_fails, silent = (FakeBMC([[0, 1], [2, 3]]), FakeBMC([[0, 1]], redfish_devices=UNNUMBERED),
                                           FakeBMC([[0, 1], None]))
        second_fails.fail, web_fails.fail = {f"{DRIVES} (1,0)": 500}, WEB_DOWN
        for name, service, expected, warning in (
            ("ipmi, second controller fails", self.build("ipmi", second_fails), "DD????",
             ("Bays 02, 03, 04, 05 are unknown, not empty", "disks of RAID controller 1.")),
            ("ipmi, two disks at one number", self.build("ipmi", FakeBMC([[0, 1], [1]])), "D?----",
             ("2 drives at bay number 1",)),
            ("ipmi, second controller sends no list", self.build("ipmi", silent), "DD????", ("RAID controller 1.",)),
            ("ipmi, Redfish without bay numbers", self.build("ipmi", web_fails), "??????", ("4 disks", "no bay number")),
            ("esxi, RAID card list cut short", self.build("esxi", None, storcli=[0, 1], complete=False), "DD????",
             ("the RAID card's disk list was not read completely",)),
        ):
            with self.subTest(name):
                bays, snapshot = await self.read(service)
                self.assertEqual(bays, expected)
                self.assert_warns(snapshot, *warning)
                if expected != "D?----" and service.system.bmc.enabled:
                    self.assertIn("not complete", snapshot.sources["bmc"].message)
                self.assertEqual((snapshot.summary.disk_count, snapshot.summary.mapped_slot_count), (expected.count("D"),) * 2)

    async def test_a_list_with_a_gap_is_marked_partial_even_if_every_bay_has_a_disk(self) -> None:
        six = [0, 1, 2, 3, 4, 5]
        fails, web_fails = FakeBMC([six, [6]]), FakeBMC([six], redfish_devices=UNNUMBERED)
        fails.fail, web_fails.fail = {f"{DRIVES} (1,0)": 500}, WEB_DOWN
        for name, bmc, expected, census in (
            ("complete", FakeBMC([six, [6]]), "DDDDDD", None),
            ("complete, no disks at all", FakeBMC([[]]), "------", None),
            ("second controller fails", fails, "DDDDDD", "partial"),
            ("second controller sends no list", FakeBMC([six, None]), "DDDDDD", "partial"),
            ("Redfish without bay numbers", web_fails, "??????", "partial"),
        ):
            with self.subTest(name):
                bays, snapshot = await self.read(self.build("ipmi", bmc))
                self.assertEqual((bays, snapshot.platform_context.get("disk_census")), (expected, census))

    async def test_a_bmc_list_with_a_gap_does_not_renumber_the_other_disks(self) -> None:
        numbered = [{"Name": f"Physical Drive {slot}", "Model": "SYN-DISK"} for slot in (4, 5)]
        for name, controllers, fail, reason in (
            ("second controller fails", [[4, 5], [0, 1]], {f"{DRIVES} (1,0)": 500}, "RAID controller 1,"),
            ("first controller fails, Redfish answers", [[0, 1], [4, 5]], {f"{DRIVES} (0,0)": 500}, "RAID controllers 0, 1,"),
            ("only an empty controller is read, Redfish answers", [[], [0, 1, 4, 5]], {f"{DRIVES} (1,0)": 500}, "RAID controller 1,"),
            ("UID read fails, Redfish answers", [[0, 1], [4, 5]], {"GET_UID_STATUS.XML": 500}, "RAID controllers 0, 1,"),
        ):
            with self.subTest(name):
                bmc = FakeBMC(controllers, redfish_devices=numbered)
                service = self.build("ipmi", bmc, profile=GENERIC)
                _bays, before = await self.read(service)
                self.assertEqual([bay.serial for bay in before.slots[:4]], [f"SANITIZED-{n}" for n in (0, 1, 4, 5)])
                bmc.fail = fail
                bays, after = await self.read(service)
                self.assertEqual((bays, {bay.serial for bay in after.slots}), ("??????", {None}))
                self.assert_warns(after, reason, "order of the bays")

    async def test_bays_without_a_number_are_never_filled_by_position(self) -> None:
        for name, controllers, serials in (
            ("no other disk", [[0, 1]], [None, None, 0, 1]),
            ("one disk for two bays", [[0, 1, 7]], [None, None, 0, 1]),
            ("a disk for every bay", [[0, 1, 6, 7]], [None, None, 0, 1]),
            ("a numbered bay is empty", [[1, 6, 7]], [None, None, None, 1]),
            ("list with a gap", [[0, 1, 6, 7], None], [None, None, 0, 1]),
        ):
            with self.subTest(name):
                service = self.build("ipmi", FakeBMC(controllers), profile="partly-numbered")
                _bays, snapshot = await self.read(service)
                self.assertEqual([bay.serial for bay in snapshot.slots],
                                 [None if number is None else f"SANITIZED-{number}" for number in serials])
                self.assertEqual([bay.led_supported for bay in snapshot.slots], [number is not None for number in serials])
                self.assertEqual([slot_occupancy(bay) for bay in snapshot.slots[:2]],
                                 ["unknown" if number is None else "present" for number in serials[:2]])

    @unittest.skipUnless(os.name == "posix", "persisting a mapping requires POSIX descriptor modes")
    async def test_a_disk_left_over_beside_numbered_bays_can_be_assigned_by_hand(self) -> None:
        bmc = FakeBMC([[0, 1, 7]])
        service = self.build("ipmi", bmc, profile="partly-numbered")
        self.assert_warns((await self.read(service))[1], "number 7", "assign the bay by hand")
        await service.save_mapping(1, {"serial": "SANITIZED-7"}, "partly-numbered")
        bays, snapshot = await self.read(service)
        self.assertEqual((bays, snapshot.slots[1].serial), ("?DDD", "SANITIZED-7"))

        # The disk is gone from a complete list: the assignment can still be cleared.
        bmc.controllers = [[0, 1]]
        await self.read(service)
        self.assertTrue(await service.clear_mapping(1, "partly-numbered"))

    async def test_a_controller_that_answers_without_a_list_holds_back_no_disk_but_proves_no_bay_empty(self) -> None:
        for name, controllers, numbered, by_order in (
            ("first", [None, [0, 1], [4]], "DD??D?", "DDD???"),
            ("middle", [[0, 1], None, [4]], "DD??D?", "DDD???"),
            ("last", [[0, 1], [4], None], "DD??D?", "DDD???"),
            ("all", [None, None, None], "??????", "??????"),
        ):
            for platform, profile, expected in (("ipmi", FATTWIN, numbered), ("ipmi", GENERIC, by_order), ("esxi", FATTWIN, numbered)):
                with self.subTest(name, platform=platform, profile=profile):
                    bays, snapshot = await self.read(self.build(platform, FakeBMC(controllers), profile=profile))
                    self.assertEqual(bays, expected)
                    self.assert_warns(snapshot, "unknown, not empty", "did not return the disks of RAID controller")
                    if expected == "DDD???":
                        self.assertEqual([bay.serial for bay in snapshot.slots[:3]], [f"SANITIZED-{n}" for n in (0, 1, 4)])
                        self.assert_warns(snapshot, "order isn't certain", "RAID controller")

    async def test_each_layout_is_judged_by_its_own_bay_numbers(self) -> None:
        for name, platform, bmc, storcli, front, rear in (
            ("fits the rear view only", "ipmi", [6, 8, 9, 10], None, "??????", "-D"),
            ("same on esxi", "esxi", [6, 8, 9, 10], [6, 8, 9, 10], "??????", "-D"),
            ("fits the front only", "ipmi", [0, 1, 8], None, "DD----", "??"),
            ("every disk has a bay", "ipmi", [6], None, "------", "-D"),
            ("BMC fits, RAID card doesn't", "esxi", [0, 1], [8, 9], "DD????", "??"),
        ):
            with self.subTest(name):
                service = self.build(platform, FakeBMC([bmc]), storcli=storcli)
                bays, _snapshot = await self.read(service)
                view = next(view for view in (await service.get_storage_view_runtime()).views if view.id == "fat-twin-rear")
                shown = sorted({"present": "D", "empty": "-", "unknown": "?"}[slot_occupancy(slot)] for slot in view.slots)
                self.assertEqual((bays, "".join(shown)), (front, rear))

    async def test_a_bay_of_a_list_with_a_gap_is_not_assignable_even_if_the_listed_disks_fit_nowhere(self) -> None:
        bmc = FakeBMC([[8, 9, 10], [0]])
        bmc.fail = {f"{DRIVES} (1,0)": 500}
        service = self.build("ipmi", bmc)
        bays, snapshot = await self.read(service)
        self.assertEqual(bays, "??????")
        self.assert_warns(snapshot, "3 disks listed by the BMC fit no bay", "Check the enclosure layout in Admin.")
        with self.assertRaises(MappingSlotDiskUnverifiable):
            await service.save_mapping(0, {"serial": "SANITIZED-8"}, FATTWIN)

    @unittest.skipUnless(os.name == "posix", "persisting a mapping requires POSIX descriptor modes")
    async def test_disks_that_fit_no_bay_are_named_and_can_be_assigned_by_hand(self) -> None:
        for lister, bmc in (("the RAID card", None), ("the BMC", FakeBMC([[8, 9, 10]]))):
            with self.subTest(lister):
                self.root = Path(tempfile.mkdtemp(dir=self.root))
                service = self.build("esxi", bmc, storcli=[8, 9, 10])
                bays, snapshot = await self.read(service)
                self.assertEqual(bays, "??????")
                self.assert_warns(snapshot, f"3 disks listed by {lister} fit no bay", "8, 9, 10", "assign the bay by hand")
                await service.save_mapping(0, {"serial": "SANITIZED-8"}, FATTWIN)
                bays, snapshot = await self.read(service)
                bay = snapshot.slots[0]
                self.assertEqual((bays, bay.serial, bay.state.value), ("D?????", "SANITIZED-8", "healthy"))
                self.assert_warns(snapshot, f"2 disks listed by {lister} fit no bay", "9, 10")
                self.assertTrue(service._build_esxi_smart_summary(bay).available)

    @unittest.skipUnless(os.name == "posix", "persisting a mapping requires POSIX descriptor modes")
    async def test_an_assigned_disk_without_a_bay_is_not_shown_empty_beside_disks_that_fit(self) -> None:
        for name, bmc in (("RAID card", None), ("BMC and RAID card", FakeBMC([[0, 8]]))):
            with self.subTest(name):
                service = self.build("esxi", bmc, storcli=[0, 8])
                service.mapping_store.save_mapping(
                    ManualMapping(system_id="synthetic", enclosure_id=FATTWIN, slot=3, serial="SANITIZED-8"))
                bays, snapshot = await self.read(service)
                self.assertEqual((bays, snapshot.slots[3].state.value, snapshot.warnings), ("D--D--", "healthy", []))
                self.assertEqual((snapshot.summary.disk_count, snapshot.summary.mapped_slot_count), (2, 2))

    @unittest.skipUnless(os.name == "posix", "persisting a mapping requires POSIX descriptor modes")
    async def test_an_assignment_to_a_bay_that_the_bmc_reports_empty_adds_no_disk_to_the_counts(self) -> None:
        service = self.build("ipmi", FakeBMC([[0]]))
        service.mapping_store.save_mapping(ManualMapping(system_id="synthetic", enclosure_id=FATTWIN, slot=3, serial="SANITIZED-0"))
        _bays, snapshot = await self.read(service)
        self.assertEqual(snapshot.slots[3].state.value, "empty")
        self.assertEqual((snapshot.summary.disk_count, snapshot.summary.mapped_slot_count), (1, 1))

    async def test_a_saved_view_of_bmc_bays_is_unknown_while_the_bmc_list_has_a_gap(self) -> None:
        for name, bmc, fail, expected in (
            ("complete", FakeBMC([[0], [6]]), {}, ["present", "empty"]),
            ("gap", FakeBMC([[0], [6]]), {f"{DRIVES} (1,0)": 500}, ["unknown", "unknown"]),
        ):
            with self.subTest(name):
                bmc.fail = fail
                service = self.build("ipmi", bmc)
                await self.read(service)
                rear = next(view for view in (await service.get_storage_view_runtime()).views if view.id == "fat-twin-rear")
                self.assertCountEqual([slot_occupancy(slot) for slot in rear.slots], expected)

    async def test_a_hidden_saved_view_neither_hides_unplaced_bmc_warnings_nor_makes_bays_empty(self) -> None:
        rear_profile = EnclosureProfileConfig(
            id="rear-2", label="Rear 2", rows=1, columns=2, slot_layout=[[0, 1]],
            slot_hints={0: ["bmc-slot:6"], 1: ["bmc-slot:7"]},
        )
        hidden_rear = StorageViewConfig(
            id="sv-hidden-rear", label="Hidden Rear", kind="manual", template_id="generic-2bay", enabled=True,
            binding=StorageViewBindingConfig(mode="auto", device_names=["bmc-slot:6", "bmc-slot:7"]),
            render=StorageViewRenderConfig(rows=1, columns=2, slot_layout=[[0, 1]], show_in_main_ui=False),
        )
        esxi = self.build("esxi", FakeBMC([[0, 6, 7]]), storcli=[0])
        esxi.system.storage_views = [hidden_rear]
        bays, snapshot = await self.read(esxi)
        self.assertEqual(bays, "D-----")
        self.assert_warns(snapshot, "2 disks listed by the BMC fit no bay", "6, 7")

        hidden_front = StorageViewConfig(
            id="sv-hidden-front", label="Hidden Front", kind="manual", template_id="generic-2bay", enabled=True,
            binding=StorageViewBindingConfig(mode="auto", device_names=["bmc-slot:0", "bmc-slot:1"]),
            render=StorageViewRenderConfig(rows=1, columns=2, slot_layout=[[0, 1]], show_in_main_ui=False),
        )
        shown_extra = StorageViewConfig(
            id="sv-shown-extra", label="Shown Extra", kind="manual", template_id="fat-twin-rear-2", enabled=True,
            binding=StorageViewBindingConfig(mode="auto", device_names=["bmc-slot:8", "bmc-slot:9"]),
            render=StorageViewRenderConfig(rows=1, columns=2, slot_layout=[[0, 1]], show_in_main_ui=True),
        )
        ipmi = self.build("ipmi", FakeBMC([[0, 1]]), profile="rear-2")
        ipmi.settings.profiles.append(rear_profile)
        ipmi.profile_registry._profiles[rear_profile.id] = rear_profile
        ipmi.system.storage_views = [hidden_front, shown_extra]
        bays, snapshot = await self.read(ipmi)
        self.assertEqual(bays, "??")
        self.assert_warns(snapshot, "2 disks listed by the BMC fit no bay", "0, 1")
        self.assert_warns(snapshot, "Bays 00, 01 are unknown, not empty")
        views = {view.id: view for view in (await ipmi.get_storage_view_runtime()).views}
        self.assertEqual([slot_occupancy(slot) for slot in views["sv-shown-extra"].slots], ["unknown", "unknown"])


class BmcHistoryHost(BmcHost):
    async def history(self, service, *changes):
        """One History pass as the BMC is, and one after each change. The first and last rows, all events, the last page."""
        store = HistoryStore(str(self.root / "history.db"))
        collector = HistoryCollector(HistorySettings(sqlite_path=str(self.root / "history.db")), store)
        scopes = (service.system.default_profile_id, "storage-view:fat-twin-rear")
        recorded = {}
        for number, change in enumerate((None, *changes)):
            if change:
                change()
            snapshot = await service.get_snapshot(force_refresh=True)
            views = await service.get_storage_view_runtime(snapshot=snapshot)
            replies = {"/api/inventory": json.loads(snapshot.model_dump_json()),
                       "/api/storage-views": json.loads(views.model_dump_json())}

            def reply(path, *_args, replies=replies):
                return replies.get(path, {"summaries": []})

            with patch.object(collector, "_fetch_json_sync", side_effect=reply):
                try:
                    await collector.run_once(force_fast=True, force_slow=False, include_due_intervals=False)
                except Exception:  # noqa: BLE001 - a pass that records no scope reports that.
                    self.assertGreater(number, 0)
            recorded["broken" if number else "good"] = {
                (scope, slot): (state.present, state.serial)
                for scope in scopes for slot, state in store.get_slot_states("synthetic", scope).items()
            }
        events = [event for scope in scopes for slot in range(6)
                  for event in store.list_slot_events("synthetic", scope, slot)
                  if event["event_type"] != "slot_state_changed"]
        return recorded, events, replies["/api/inventory"]


class BmcHistoryTests(BmcHistoryHost):
    """History keeps the disks of bays that were not read."""

    async def test_unread_disks_are_not_recorded_as_removed(self) -> None:
        gap = {f"{DRIVES} (1,0)": 500}
        for name, platform, storcli, fail, skipped in (
            ("esxi, BMC down", "esxi", [], {**WEB_DOWN, "/redfish/v1/Systems/1": 503}, "bmc_untrusted"),
            ("esxi, BMC down, RAID card lists some", "esxi", [0, 1], WEB_DOWN, None),
            ("esxi, second controller fails", "esxi", [], gap, None),
            ("ipmi, second controller fails", "ipmi", [], gap, None),
        ):
            with self.subTest(name):
                self.root = Path(tempfile.mkdtemp(dir=self.root))
                bmc = FakeBMC([[0, 1], [2, 3, 6]])
                recorded, events, snapshot = await self.history(
                    self.build(platform, bmc, storcli=storcli), lambda bmc=bmc, fail=fail: setattr(bmc, "fail", fail),
                )
                self.assertEqual(sum(present for present, _serial in recorded["good"].values()), 5)
                self.assertEqual(recorded["broken"], recorded["good"])
                self.assertEqual(events, [])
                self.assertEqual(scope_skip_reason(snapshot), skipped)

    async def test_disks_that_answer_with_other_numbers_are_not_recorded_as_removed(self) -> None:
        bmc = FakeBMC([[0, 1, 2, 6]])
        recorded, events, _snapshot = await self.history(
            self.build("ipmi", bmc), lambda: setattr(bmc, "controllers", [[6, 8, 9, 10]]))
        self.assertEqual((recorded["broken"], events), (recorded["good"], []))

    async def test_bays_that_the_raid_card_lists_are_recorded_without_the_bmc(self) -> None:
        bmc = FakeBMC([[0]])
        bmc.fail = {**WEB_DOWN}
        service = self.build("esxi", bmc, storcli=[0, 1, 2, 3, 4, 5])
        bays, snapshot = await self.read(service)
        self.assertEqual((bays, snapshot.sources["bmc"].ok), ("DDDDDD", False))
        self.assertIsNone(scope_skip_reason(json.loads(snapshot.model_dump_json())))

    async def test_a_layout_guessed_from_the_bmc_stays_while_the_bmc_cannot_be_read(self) -> None:
        down = {**WEB_DOWN, "/redfish/v1/Systems/1": 503}
        redfish = [{"Name": f"Physical Drive {slot}", "Model": "SYN-DISK"} for slot in (0, 1)]
        for name, platform, storcli, fail in (
            ("esxi, BMC down", "esxi", [0, 1], down),
            ("esxi, page fails", "esxi", [0, 1], WEB_DOWN),
            ("ipmi, page fails", "ipmi", None, WEB_DOWN),
        ):
            with self.subTest(name):
                self.root = Path(tempfile.mkdtemp(dir=self.root))
                bmc = FakeBMC([[0, 1], [2, 3, 4, 5, 6, 7]], redfish_devices=redfish)
                service = self.build(platform, bmc, storcli=storcli, profile=None)
                _bays, before = await self.read(service)
                self.assertEqual(before.selected_enclosure_id, FATTWIN)
                bmc.fail = fail
                bays, during = await self.read(service)
                self.assertEqual((during.selected_enclosure_id, bays), (FATTWIN, "DD????"))
                # A complete answer for another chassis ends the guess.
                bmc.fail, bmc.controllers = {}, [[0, 1]]
                _bays, after = await self.read(service)
                self.assertNotEqual(after.selected_enclosure_id, FATTWIN)

    async def test_raid_card_failure_is_recorded_while_the_bmc_is_down(self) -> None:
        bmc = FakeBMC([[0, 1], [2, 3, 4, 5, 6, 7]])
        service = self.build("esxi", bmc, storcli=[0, 1], profile=None)
        store = HistoryStore(str(self.root / "history.db"))
        collector = HistoryCollector(HistorySettings(sqlite_path=str(self.root / "history.db")), store)

        async def run_pass() -> dict:
            snapshot = await service.get_snapshot(force_refresh=True)
            views = await service.get_storage_view_runtime(snapshot=snapshot)
            inventory = json.loads(snapshot.model_dump_json())
            replies = {"/api/inventory": inventory, "/api/storage-views": json.loads(views.model_dump_json())}

            def reply(path, _params=None, _method="GET", body=None, *_args):
                if path.endswith("smart-batch"):
                    slots = json.loads(body.decode()).get("slots") or [] if isinstance(body, (bytes, bytearray)) else []
                    return {"summaries": [
                        {"slot": slot, "summary": json.loads(service._build_esxi_smart_summary(bay).model_dump_json())}
                        for slot in slots if (bay := next((item for item in snapshot.slots if item.slot == slot), None))
                    ]}
                return replies.get(path, {"summaries": []})

            with patch.object(collector, "_fetch_json_sync", side_effect=reply):
                await collector.run_once(force_fast=True, force_slow=False, include_due_intervals=False)
            return inventory

        await run_pass()
        self.assertEqual(collector._failed_disks.summary()[0], 0)
        bmc.fail = {**WEB_DOWN, "/redfish/v1/Systems/1": 503}
        service.ssh_probe.run_planned_commands.return_value = [
            SSHCommandResult(command=STORCLI, ok=True, stdout=storcli_reply([0, 1], failed={0}), exit_code=0),
        ]
        during = await run_pass()
        self.assertEqual(during["selected_enclosure_id"], FATTWIN)
        self.assertIsNone(scope_skip_reason(during))
        self.assertEqual(collector._failed_disks.summary()[0], 1)
        self.assertEqual(store.get_slot_state("synthetic", FATTWIN, 0).state, "fault")
        self.assertEqual((store.get_slot_state("synthetic", FATTWIN, 2).present,
                          store.get_slot_state("synthetic", FATTWIN, 2).serial), (True, "SANITIZED-2"))
        self.assertEqual([e for s in range(6) for e in store.list_slot_events("synthetic", FATTWIN, s)
                          if e["event_type"] == "slot_identity_changed"], [])

    async def test_readings_without_a_serial_keep_faults_unattributed_and_detect_swaps_on_recovery(self) -> None:
        for platform, storcli in (("esxi", [0, 1]), ("ipmi", None)):
            with self.subTest(platform=platform):
                self.root = Path(tempfile.mkdtemp(dir=self.root))
                redfish = [{"Name": f"Physical Drive {slot}", "Model": "SYN-DISK",
                            "Status": {"Health": "Warning" if slot == 2 else "OK"}} for slot in (0, 1, 2, 3, 6)]
                bmc = FakeBMC([[0, 1], [2, 3, 4, 5, 6, 7]], redfish_devices=redfish)
                service = self.build(platform, bmc, storcli=storcli, profile=None)
                store = HistoryStore(str(self.root / "history.db"))
                collector = HistoryCollector(HistorySettings(sqlite_path=str(self.root / "history.db")), store)

                async def run_pass() -> None:
                    snapshot = await service.get_snapshot(force_refresh=True)
                    views = await service.get_storage_view_runtime(snapshot=snapshot)
                    replies = {"/api/inventory": json.loads(snapshot.model_dump_json()),
                               "/api/storage-views": json.loads(views.model_dump_json())}
                    with patch.object(collector, "_fetch_json_sync", side_effect=lambda path, *_a: replies.get(path, {"summaries": []})):
                        await collector.run_once(force_fast=True, force_slow=False, include_due_intervals=False)

                await run_pass()
                bmc.fail = dict(WEB_DOWN)
                await run_pass()
                self.assertEqual((store.get_slot_state("synthetic", FATTWIN, 2).serial,
                                  store.get_slot_state("synthetic", FATTWIN, 2).health), (None, "Warning"))
                bmc.redfish_devices = [{"Name": f"Physical Drive {slot}", "Model": "SYN-DISK",
                                        "Status": {"Health": "Critical" if slot == 2 else "OK"}} for slot in (0, 1, 2, 3, 6)]
                await run_pass()
                self.assertEqual((store.get_slot_state("synthetic", FATTWIN, 2).serial,
                                  store.get_slot_state("synthetic", FATTWIN, 2).health), (None, "Critical"))
                scopes = (FATTWIN, "storage-view:fat-twin-rear")
                self.assertEqual([e for sc in scopes for s in range(6) for e in store.list_slot_events("synthetic", sc, s)
                                  if e["event_type"] == "slot_identity_changed"], [])
                # Recovery with one real swap on bay 2 (SANITIZED-2 -> SANITIZED-92); unchanged bays emit no identity event.
                bmc.fail = {f"{DRIVES} (1,0)": "<IPMI><HDDInfo>" + "".join(
                    drive(slot, serial="SANITIZED-92" if slot == 2 else None) for slot in (2, 3, 4, 5, 6, 7)
                ) + "</HDDInfo></IPMI>"}
                await run_pass()
                swaps = [(sc, s, e["previous_value"], e["current_value"]) for sc in scopes for s in range(6)
                         for e in store.list_slot_events("synthetic", sc, s) if e["event_type"] == "slot_identity_changed"]
                self.assertEqual(swaps, [(FATTWIN, 2, "SANITIZED-2", "SANITIZED-92")])
                health_steps = [(e["serial"], json.loads(e["details_json"]).get("health"))
                                for e in store.list_slot_events("synthetic", FATTWIN, 2)
                                if e["event_type"] == "slot_state_changed"]
                self.assertIn((None, {"label": "Health", "previous": "Warning", "current": "Critical"}), health_steps)

        # Layout without BMC bay numbers: a shorter Redfish list shifts Critical onto bay 0 without blaming SANITIZED-0.
        self.root = Path(tempfile.mkdtemp(dir=self.root))
        redfish = [{"Name": "Physical Drive 4", "Model": "SYN-DISK", "Status": {"Health": "Critical"}},
                   {"Name": "Physical Drive 5", "Model": "SYN-DISK", "Status": {"Health": "OK"}}]
        bmc = FakeBMC([[0, 1], [4, 5]], redfish_devices=redfish)
        service = self.build("ipmi", bmc, profile=GENERIC)
        store = HistoryStore(str(self.root / "history.db"))
        collector = HistoryCollector(HistorySettings(sqlite_path=str(self.root / "history.db")), store)
        for fail in ({}, dict(WEB_DOWN), {}):
            bmc.fail = fail
            snapshot = await service.get_snapshot(force_refresh=True)
            views = await service.get_storage_view_runtime(snapshot=snapshot)
            replies = {"/api/inventory": json.loads(snapshot.model_dump_json()),
                       "/api/storage-views": json.loads(views.model_dump_json())}
            with patch.object(collector, "_fetch_json_sync", side_effect=lambda path, *_a: replies.get(path, {"summaries": []})):
                await collector.run_once(force_fast=True, force_slow=False, include_due_intervals=False)
            if fail:
                self.assertEqual((store.get_slot_state("synthetic", GENERIC, 0).serial,
                                  store.get_slot_state("synthetic", GENERIC, 0).health), (None, "Critical"))
        self.assertEqual([e for s in range(6) for e in store.list_slot_events("synthetic", GENERIC, s)
                          if e["event_type"] == "slot_identity_changed"], [])


if __name__ == "__main__":
    unittest.main()
