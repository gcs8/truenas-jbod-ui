"""CORE controller readings belong only to the disk whose serial was returned."""
import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.config import Settings, SSHConfig, SystemConfig, TrueNASConfig
from app.models.domain import InventorySnapshot, ManualMapping, SlotState, SlotView, StorageViewRuntimeSlot, StorageViewRuntimeView
from app.services.parsers import ParsedSSHData
from app.services.ssh_probe import SSHCommandResult
from app.services.truenas_ws import TrueNASAPIError, TrueNASWebsocketClient
from tests.inventory_fixtures import build_inventory_service


def reading(serial, passed=True):
    return json.dumps({
        "serial_number": serial, "device": {"protocol": "NVMe"}, "smart_status": {"passed": passed},
        "nvme_smart_health_information_log": {"percentage_used": 37},
        "nvme_namespaces": [{"id": 1, "eui64": {"oui": 1, "ext_id": 2}}, {"id": 2}],
    })


class CoreNvmeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        system = SystemConfig(id="core", truenas=TrueNASConfig(platform="core"),
                              ssh=SSHConfig(enabled=True, host="host.example.test"))
        self.api = AsyncMock(spec=TrueNASWebsocketClient)
        self.api.fetch_disk_smartctl.side_effect = TrueNASAPIError("unavailable")
        self.commands = []
        self.replies = {}

        async def run(command):
            self.commands.append(command)
            output = self.replies.get(command)
            if output is None:
                return SSHCommandResult(command, False, stderr="sudo: a password is required", exit_code=1)
            status = 8 if '"passed": false' in output else 0
            return SSHCommandResult(command, status == 0, stdout=output, exit_code=status)

        self.service = build_inventory_service(Settings(), system, self.api, SimpleNamespace(run_command=run), directory.name)
        self.slots = [SlotView(slot=i, slot_label=str(i), row_index=0, column_index=i, enclosure_id="fixture",
                               device_name=name, serial=serial, present=True, state=SlotState.healthy, temperature_c=31)
                      for i, (name, serial) in enumerate([("nvd7", "TEST-A"), ("nvd3", "TEST-A"), ("nvd9", "TEST-B")])]
        self.snapshot = InventorySnapshot(slots=self.slots, refresh_interval_seconds=30)
        self.service.get_snapshot = AsyncMock(return_value=self.snapshot)
        self.lookup = "sudo -n /sbin/nvmecontrol nsid "
        self.read = "sudo -n /usr/local/sbin/smartctl -x -j /dev/nvme2"

    async def test_namespaces_share_controller_not_namespace_identity(self):
        self.api.smartctl_batch.return_value = [TrueNASAPIError("unavailable") for _ in self.slots]
        self.replies = {self.lookup + "nvd7": "nvme2\t1\n", self.lookup + "nvd3": "nvme2\t2\n",
                        self.lookup + "nvd9": "", self.read: reading("TEST-A", False)}
        items = await self.service.get_slot_smart_summaries([0, 1, 2])
        self.assertEqual([i.summary.smart_health_status for i in items], ["FAILED", "FAILED", None])
        self.assertEqual([i.summary.endurance_used_percent for i in items], [37, 37, None])
        self.assertTrue(all(i.summary.namespace_eui64 is None for i in items))
        self.assertEqual(items[0].summary.smartctl_status_flags, ["smart_status_failing"])
        self.api.fetch_disk_smartctl.assert_not_awaited()
        self.assertIn("controller", items[2].summary.message)
        self.assertEqual(items[2].summary.temperature_c, 31)
        self.assertCountEqual(self.commands, [*self.replies, self.read])
        exported = await self.service.cached_export_smart(dict(enumerate(self.slots)))
        self.assertEqual([exported[str(i)]["smart_health_status"] for i in (0, 1)], ["FAILED", "FAILED"])
        self.assertIsNone(exported.get("2", {}).get("smart_health_status"))

    async def test_api_only_saved_view_history_and_export(self):
        self.service.system.ssh.enabled = False
        self.api.fetch_disk_smartctl.side_effect = None
        self.api.fetch_disk_smartctl.return_value = reading("TEST-A")
        slot = StorageViewRuntimeSlot(slot_index=0, slot_label="A", occupied=True, state="matched",
                                      source="inventory_candidate", device_name="nvd7", serial="TEST-A")
        view = StorageViewRuntimeView(id="fixture", label="Fixture", kind="boot_devices", template_id="fixture", slots=[slot])
        self.service.get_storage_view_runtime = AsyncMock(return_value=SimpleNamespace(views=[view]))
        items = await self.service.get_storage_view_slot_smart_summaries(view.id, [0])
        self.assertEqual(items[0].summary.smart_health_status, "PASSED")
        detail = await self.service.get_storage_view_slot_smart_summary(view.id, 0)
        self.assertEqual(detail.endurance_used_percent, 37)
        exported = await self.service.cached_storage_view_export_smart(view, [slot], self.snapshot)
        self.assertEqual(exported["0"]["smart_health_status"], "PASSED")
        self.api.fetch_disk_smartctl.assert_awaited_once_with("nvd7", ["-a", "-j"])
        self.assertEqual(self.commands, [])

    async def test_unproven_api_and_ssh_replies_never_enter_export_or_disk_cache(self):
        self.api.smartctl_batch.return_value = [reading(None), reading("test-a"), TrueNASAPIError("unavailable")]
        self.replies = {self.lookup + "nvd9": "nvme2\t1\n", self.read: reading("TEST-A")}
        for item in await self.service.get_slot_smart_summaries([0, 1, 2]):
            self.assertIsNone(item.summary.smart_health_status)
            self.assertIsNone(item.summary.endurance_used_percent)
            self.assertIn("serial", item.summary.message)
        self.assertEqual(self.commands, list(self.replies))
        self.assertEqual(await self.service.cached_export_smart(dict(enumerate(self.slots))), {})
        self.assertFalse(self.service.slot_detail_store.load_all())

    async def test_api_only_failure_preserves_temperature_without_health(self):
        self.service.system.ssh.enabled = False
        summary = await self.service.get_slot_smart_summary(0)
        self.assertEqual(summary.temperature_c, 31)
        self.assertIsNone(summary.smart_health_status)
        self.assertIn("SSH", summary.message)
        self.assertEqual(self.commands, [])

    async def test_lun_or_manual_assignment_is_not_an_inventory_serial(self):
        self.api.fetch_disk_smartctl.side_effect = None
        self.api.fetch_disk_smartctl.return_value = reading("TEST-A")
        for identifiers in ({"lunid": "TEST-A"}, {}):
            disk, = self.service._build_disk_records([{"devname": "nvd7", **identifiers}], ParsedSSHData(), {}, {})
            self.snapshot.slots = [self.service._build_slot_view(
                0, 0, 0, {"id": "fixture"}, {}, disk, ManualMapping(slot=0, serial="TEST-A"), ParsedSSHData(), {}, set(),
            )]
            summary = await self.service.get_slot_smart_summary(0)
            self.assertIsNone(summary.smart_health_status)
            self.assertIn("serial", summary.message)
        self.api.fetch_disk_smartctl.assert_not_awaited()

    async def test_missing_inventory_serial_does_not_reuse_previous_read(self):
        self.api.fetch_disk_smartctl.side_effect = None
        self.api.fetch_disk_smartctl.return_value = reading("TEST-A")
        self.slots[0].gptid = "fixture-gpt"
        self.assertEqual((await self.service.get_slot_smart_summary(0)).smart_health_status, "PASSED")
        self.slots[0].serial = None
        summary = await self.service.get_slot_smart_summary(0, allow_stale_cache=True)
        self.assertIsNone(summary.smart_health_status)
        self.assertIn("serial", summary.message)
        self.assertFalse(await self.service.cached_export_smart({0: self.slots[0]}))

    async def test_refused_or_ambiguous_lookup_never_tries_a_disk_number(self):
        for output in [None, "nvme2 1\nnvme3 2", "nvme1 0", "nvme2;bad 1"]:
            self.replies[self.lookup + "nvd7"] = output
            summary = await self.service.get_slot_smart_summary(0, bypass_negative_cache=True)
            self.assertIsNone(summary.smart_health_status)
            self.assertEqual(summary.temperature_c, 31)
            if output is None:
                self.assertIn("Set up the user", summary.message)
        self.assertEqual(self.commands, [self.lookup + "nvd7"] * 4)
