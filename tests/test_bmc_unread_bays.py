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

from app.config import EnclosureProfileConfig, Settings, SSHConfig, SystemConfig, TrueNASConfig
from app.models.domain import ManualMapping, slot_occupancy
from app.services.profile_registry import SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID as FATTWIN
from app.services.ssh_probe import SSHCommandResult
from app.services.supermicro_bmc import SupermicroBMCService
from history_service.collector import HistoryCollector
from history_service.config import HistorySettings
from history_service.scope_enumeration import scope_skip_reason
from history_service.store import HistoryStore
from tests.bmc_fixtures import DRIVES, FakeBMC
from tests.inventory_fixtures import build_inventory_service

STORCLI = "/opt/lsi/storcli64/storcli64 /c0/eall/sall show all J"
UNNUMBERED = [{"Name": f"Disk {letter}", "Model": "SYN-DISK"} for letter in "ABCD"]
GENERIC = "synthetic-generic-6"
WEB_DOWN = {"/cgi/login.cgi": 503}


def storcli_reply(slots: list[int], *, complete: bool = True) -> str:
    rows = [{"EID:Slt": f"252:{slot}", "DID": slot, "State": "JBOD", "Size": "1 TB", "Intf": "SAS", "Med": "HDD",
             "Model": "SYN-DISK", "SN": f"SANITIZED-{slot}"} for slot in slots]
    response = {"Drive Information": rows, **({} if complete else {"Physical Drives": len(slots) + 1})}
    return json.dumps({"Controllers": [{"Command Status": {"Controller": 0, "Status": "Success"}, "Response Data": response}]})


class BmcHost(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def build(self, platform: str, bmc: FakeBMC | None, *, storcli: list[int] | None = None, profile: str = FATTWIN,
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
        return build_inventory_service(
            Settings(systems=[system], profiles=[generic]), system, AsyncMock(), probe, str(self.root),
            SupermicroBMCService(bmc.config()) if bmc is not None else None,
        )

    async def read(self, service):
        snapshot = await service.get_snapshot(force_refresh=True)
        return "".join({"present": "D", "empty": "-", "unknown": "?"}[slot_occupancy(bay)] for bay in snapshot.slots), snapshot

    def assert_warns(self, snapshot, *parts: str) -> None:
        self.assertTrue(any(all(part in warning for part in parts) for warning in snapshot.warnings), snapshot.warnings)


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

    async def test_a_bmc_list_with_a_gap_does_not_renumber_the_other_disks(self) -> None:
        bmc = FakeBMC([[4, 5], [0, 1]])
        service = self.build("ipmi", bmc, profile=GENERIC)
        _bays, before = await self.read(service)
        self.assertEqual([bay.serial for bay in before.slots[:4]], [f"SANITIZED-{n}" for n in (0, 1, 4, 5)])
        bmc.fail = {f"{DRIVES} (1,0)": 500}
        bays, after = await self.read(service)
        self.assertEqual((bays, {bay.serial for bay in after.slots}), ("??????", {None}))
        self.assert_warns(after, "RAID controller 1", "order of the bays")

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


class BmcHistoryTests(BmcHost):
    """History keeps the disks of bays that were not read."""

    async def history(self, service, break_bmc):
        store = HistoryStore(str(self.root / "history.db"))
        collector = HistoryCollector(HistorySettings(sqlite_path=str(self.root / "history.db")), store)
        recorded = {}
        for step in ("good", "broken"):
            if step == "broken":
                break_bmc()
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
                    self.assertEqual(step, "broken")
            recorded[step] = {
                (scope, slot): (state.present, state.serial)
                for scope in (FATTWIN, "storage-view:fat-twin-rear")
                for slot, state in store.get_slot_states("synthetic", scope).items()
            }
        events = [event for scope in (FATTWIN, "storage-view:fat-twin-rear") for slot in range(6)
                  for event in store.list_slot_events("synthetic", scope, slot)
                  if event["event_type"] != "slot_state_changed"]
        return recorded, events, replies["/api/inventory"]

    async def test_unread_disks_are_not_recorded_as_removed(self) -> None:
        gap = {f"{DRIVES} (1,0)": 500}
        for name, platform, storcli, fail, skipped in (
            ("esxi, BMC down", "esxi", [], {**WEB_DOWN, "/redfish/v1/Systems/1": 503}, "bmc_untrusted"),
            ("esxi, BMC down, RAID card lists some", "esxi", [0, 1], WEB_DOWN, "bmc_untrusted"),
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

    async def test_bays_that_the_raid_card_lists_are_recorded_without_the_bmc(self) -> None:
        bmc = FakeBMC([[0]])
        bmc.fail = {**WEB_DOWN}
        service = self.build("esxi", bmc, storcli=[0, 1, 2, 3, 4, 5])
        bays, snapshot = await self.read(service)
        self.assertEqual((bays, snapshot.sources["bmc"].ok), ("DDDDDD", False))
        self.assertIsNone(scope_skip_reason(json.loads(snapshot.model_dump_json())))


if __name__ == "__main__":
    unittest.main()
