"""ESXi bays numbered by the BMC, bays filled by hand, and saved views, from StorCLI text to SMART."""

from __future__ import annotations

import json
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock

from app.config import (
    BMCConfig, EnclosureProfileConfig, SSHConfig, Settings, StorageViewBindingConfig, StorageViewConfig,
    SystemConfig, TrueNASConfig,
)
from app.models.domain import ManualMapping
from app.services.profile_registry import (
    ESXI_AOC_SLG4_2H8M2_PROFILE_ID, SUPERMICRO_FATTWIN_REAR_2_PROFILE_ID, UNIFI_UNVR_G2_FRONT_4_PROFILE_ID,
)
from app.services.ssh_probe import SSHCommandResult
from app.services.supermicro_bmc import BMCDriveRecord, BMCInventory
from tests.inventory_fixtures import build_inventory_service

LIST_COMMAND = "storcli /call/eall/sall show all J"
# Bays 0 and 1 carry other numbers than the layout's own; bay 2 carries none.
SHIFTED = EnclosureProfileConfig(
    id="shifted", label="Shifted", rows=1, columns=3, slot_layout=[[0, 1, 2]],
    slot_hints={0: ["bmc-slot:1"], 1: ["bmc-slot:2"]},
)


def disk(number: int) -> str:
    return f"SANITIZED-{number}"


def drive_list(numbers) -> str:
    """StorCLI's answer; every drive's firmware and error count name the drive."""
    rows, details = [], {}
    for number in numbers:
        path = f"Drive /c0/e252/s{number}"
        rows.append({"EID:Slt": f"252:{number}", "DID": number, "State": "JBOD", "Intf": "SAS", "Size": "1 TB",
                     "Med": "HDD", "SN": disk(number), "Model": "SYNTHETIC"})
        details[f"{path} - Detailed Information"] = {
            f"{path} State": {"Media Error Count": 100 + number},
            f"{path} Device attributes": {"SN": disk(number), "Firmware Revision": f"FW{number}"},
        }
    return json.dumps({"Controllers": [{"Command Status": {"Controller": 0, "Status": "Success"},
                                        "Response Data": {"Drive Information": rows, **details}}]})


class EsxiBayNumberTests(unittest.IsolatedAsyncioTestCase):
    def service(self, profile, card, bmc=None, saved=(), by_hand=()):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        views = [StorageViewConfig(
            id="saved", label="Saved", kind="manual", template_id="fat-twin-rear-2",
            binding=StorageViewBindingConfig(mode="serial", serials=[disk(number) for number in saved]),
        )] if saved else []
        system = SystemConfig(
            id="synthetic-esxi", default_profile_id=profile, truenas=TrueNASConfig(platform="esxi"),
            ssh=SSHConfig(enabled=True, host="esxi.example.test", commands=[LIST_COMMAND]),
            bmc=BMCConfig(enabled=bmc is not None, host="bmc.example.test"), storage_views=views,
        )
        probe = AsyncMock()
        probe.run_planned_commands.return_value = [
            SSHCommandResult(command=LIST_COMMAND, ok=True, exit_code=0, stdout=drive_list(card)),
        ]
        bmc_service = None
        if bmc is not None:
            bmc_service = MagicMock()
            bmc_service.fetch_inventory.return_value = BMCInventory(drives=[
                BMCDriveRecord(controller_id=0, physical_index=number, slot_number=number, enclosure_id="252",
                               serial=disk(number), health="ONLINE")
                for number in bmc
            ])
        service = build_inventory_service(
            Settings(systems=[system], profiles=[SHIFTED]), system, AsyncMock(), probe, directory.name, bmc_service,
        )
        for bay, number in by_hand:
            service.mapping_store.save_mapping(ManualMapping(
                system_id=system.id, enclosure_id=profile, slot=bay, serial=disk(number)))
        return service

    @staticmethod
    def facts(summary):
        return summary.firmware_version, summary.media_errors

    async def test_a_numbered_bay_takes_only_the_drive_with_its_number(self) -> None:
        rear = SUPERMICRO_FATTWIN_REAR_2_PROFILE_ID
        for name, profile, card, bmc, by_hand, expected in (
            ("front drives only", rear, range(6), None, (), [None, None]),
            ("front drives only, with a BMC", rear, range(6), range(6), (), [None, None]),
            ("the BMC alone sees bay 6", rear, range(6), range(7), (), [disk(6), None]),
            ("the card has the rear drives", rear, range(8), range(8), (), [disk(6), disk(7)]),
            ("an assignment whose disk is gone", rear, range(6), None, [(0, 40)], [None, None]),
            ("own numbers in a custom layout", "shifted", [0], None, (), [None, None, None]),
            ("no drive in two bays", "shifted", range(3), None, (), [disk(1), disk(2), None]),
            ("a layout without BMC numbers", ESXI_AOC_SLG4_2H8M2_PROFILE_ID, range(2), None, (), [disk(0), disk(1)]),
        ):
            with self.subTest(name):
                snapshot = await self.service(profile, card, bmc, by_hand=by_hand).get_snapshot()
                # The serial of an assignment without a disk is only a label.
                self.assertEqual([None if slot.serial == disk(40) else slot.serial for slot in snapshot.slots], expected)
                if name == "the BMC alone sees bay 6":
                    self.assertEqual(snapshot.slots[0].led_backend, "supermicro_bmc")
                    self.assertNotIn("bmc_observation", snapshot.slots[0].raw_status)

    async def test_a_disk_placed_by_hand_shows_its_own_smart(self) -> None:
        for profile, card, number in (
            (ESXI_AOC_SLG4_2H8M2_PROFILE_ID, [8, 9], 8),
            (UNIFI_UNVR_G2_FRONT_4_PROFILE_ID, range(4), 3),
        ):
            with self.subTest(profile):
                service = self.service(profile, card, by_hand=[(0, number)])
                snapshot = await service.get_snapshot()
                self.assertEqual((snapshot.slots[0].serial, snapshot.slots[0].led_supported), (disk(number), False))
                self.assertEqual(self.facts(await service.get_slot_smart_summary(0)), (f"FW{number}", 100 + number))
                # The bay that has this number in the layout shows nothing of it.
                for slot in snapshot.slots[1:]:
                    self.assertIsNone(slot.serial)
                    self.assertNotIn("storcli_physical_drive", slot.raw_status)

    async def test_a_saved_view_reads_smart_and_history_of_the_drive_it_shows(self) -> None:
        rear, unvr = SUPERMICRO_FATTWIN_REAR_2_PROFILE_ID, UNIFI_UNVR_G2_FRONT_4_PROFILE_ID
        for name, profile, card, by_hand, saved, bay in (
            ("front drive beside a rear layout", rear, range(8), (), 0, None),
            ("rear drive", rear, range(8), (), 7, 1),
            ("custom layout", "shifted", range(3), (), 1, 0),
            ("placed by hand", unvr, range(4), [(0, 3)], 3, 0),
            ("not placed on a layout filled by hand", unvr, range(4), [(0, 3)], 0, None),
            ("a layout without BMC numbers", ESXI_AOC_SLG4_2H8M2_PROFILE_ID, range(2), (), 1, 1),
        ):
            with self.subTest(name):
                service = self.service(profile, card, by_hand=by_hand, saved=[saved])
                view = next(view for view in (await service.get_storage_view_runtime()).views if view.id == "saved")
                shown = view.slots[0]
                self.assertEqual((shown.serial, shown.snapshot_slot), (disk(saved), bay))
                summary = await service.get_storage_view_slot_smart_summary("saved", shown.slot_index)
                self.assertEqual(
                    self.facts(summary), (None, None) if bay is None else (f"FW{saved}", 100 + saved))
                target = await service.resolve_storage_view_slot_history_target("saved", shown.slot_index)
                self.assertEqual(
                    target, (shown.slot_index, "storage-view:saved") if bay is None else (bay, profile))


if __name__ == "__main__":
    unittest.main()
