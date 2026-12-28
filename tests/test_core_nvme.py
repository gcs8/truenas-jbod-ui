"""CORE controller readings belong only to the disk whose serial was returned."""
import asyncio
import json
import tempfile
from datetime import timedelta
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.config import Settings, SSHConfig, SystemConfig, TrueNASConfig
from app.models.domain import InventorySnapshot, ManualMapping, SlotState, SlotView, StorageViewRuntimeSlot, StorageViewRuntimeView
from app.services.inventory import SmartDetailBatch
from app.services.parsers import ParsedSSHData
from app.services.ssh_probe import SSHCommandResult
from app.services.truenas_ws import TrueNASAPIError, TrueNASWebsocketClient
from tests.inventory_fixtures import build_inventory_service


def reading(serial, passed=True):
    return json.dumps({
        "serial_number": serial, "device": {"name": "/dev/nvme2", "protocol": "NVMe"}, "smart_status": {"passed": passed},
        "nvme_smart_health_information_log": {"percentage_used": 37},
        "nvme_namespaces": [{"id": 1, "eui64": {"oui": 1, "ext_id": 2}}, {"id": 2}],
    })


class CoreNvmeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        system = SystemConfig(id="core", truenas=TrueNASConfig(platform="core", max_concurrent_calls=2),
                              ssh=SSHConfig(enabled=True, host="host.example.test"))
        self.api = AsyncMock(spec=TrueNASWebsocketClient)
        self.api.fetch_disk_smartctl.side_effect = TrueNASAPIError("unavailable")
        self.commands = []

        async def run(command):
            self.commands.append(command)
            return SSHCommandResult(command, False, stderr="sudo: a password is required", exit_code=1)

        self.service = build_inventory_service(Settings(), system, self.api, SimpleNamespace(run_command=run), directory.name)
        self.slots = [SlotView(slot=i, slot_label=str(i), row_index=0, column_index=i, enclosure_id="fixture",
                               device_name=name, serial=serial, present=True, state=SlotState.healthy, temperature_c=31)
                      for i, (name, serial) in enumerate([("nvd7", "TEST-A"), ("nvd3", "TEST-A"), ("nvd9", "TEST-B")])]
        self.snapshot = InventorySnapshot(slots=self.slots, refresh_interval_seconds=30)
        self.service.get_snapshot = AsyncMock(return_value=self.snapshot)

    async def test_namespaces_share_controller_not_namespace_identity(self):
        self.api.smartctl_batch.return_value = [reading("TEST-A", False), reading("TEST-A", False), TrueNASAPIError("absent")]
        items = await self.service.get_slot_smart_summaries([0, 1, 2])
        self.assertEqual([i.summary.smart_health_status for i in items], ["FAILED", "FAILED", None])
        self.assertEqual([i.summary.endurance_used_percent for i in items], [37, 37, None])
        self.assertTrue(all(i.summary.namespace_eui64 is None for i in items))
        self.api.fetch_disk_smartctl.assert_not_awaited()
        self.assertEqual(items[2].summary.temperature_c, 31)
        self.assertEqual(self.commands, [])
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

    async def test_unproven_api_replies_never_enter_export_or_disk_cache(self):
        self.api.smartctl_batch.return_value = [reading(None), reading("test-a"), reading("TEST-A")]
        for item in await self.service.get_slot_smart_summaries([0, 1, 2]):
            self.assertIsNone(item.summary.smart_health_status)
            self.assertIsNone(item.summary.endurance_used_percent)
            self.assertIn("serial", item.summary.message)
        self.assertEqual(self.commands, [])
        self.assertEqual(await self.service.cached_export_smart(dict(enumerate(self.slots))), {})
        self.assertFalse(self.service.slot_detail_store.load_all())

    async def test_api_only_failure_preserves_temperature_without_health(self):
        self.service.system.ssh.enabled = False
        summary = await self.service.get_slot_smart_summary(0)
        self.assertEqual(summary.temperature_c, 31)
        self.assertIsNone(summary.smart_health_status)
        self.assertNotIn("SSH", summary.message)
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

    async def test_single_calls_wait_for_admission_before_their_deadline(self):
        active = peak = 0
        release = asyncio.Event()
        admitted = asyncio.Event()

        async def read(name, args):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == 2:
                admitted.set()
            await release.wait()
            active -= 1
            return reading("TEST-B" if name == "nvd9" else "TEST-A")

        self.api.fetch_disk_smartctl.side_effect = read
        calls = asyncio.gather(*(self.service.get_slot_smart_summary(i) for i in range(3)))
        try:
            await asyncio.wait_for(admitted.wait(), 2)
        finally:
            release.set()
            replies = await calls
        self.assertEqual(peak, 2)
        self.assertEqual([r.smart_health_status for r in replies], ["PASSED"] * 3)

    async def test_nvd_never_reaches_the_ssh_command_builder(self):
        self.assertEqual(self.service._smart_ssh_attempts(["nvd7", "/dev/nvd3"], None), [])

    async def test_batch_timeout_does_not_repeat_the_call_or_suggest_a_sudo_change(self):
        self.api.smartctl_batch.return_value = [TimeoutError()]
        item, = await self.service.get_slot_smart_summaries([0])
        self.assertIn("TrueNAS did not answer in time", item.summary.message)
        self.api.fetch_disk_smartctl.assert_not_awaited()
        self.assertEqual(self.commands, [])

    async def test_failed_attempt_and_last_reading_have_independent_lifetimes(self):
        read = self.service.get_slot_smart_summary
        self.api.fetch_disk_smartctl.side_effect = [reading("TEST-A"), TimeoutError(),
            TrueNASAPIError("denied", category="authentication_failed"), "{}", reading("TEST-B")]
        first = await read(0)
        key = self.service._smart_cache_key(self.slots[0])
        self.service._smart_cache_until[key] -= timedelta(minutes=6)
        deadline = self.service._smart_cache_until[key]
        for reason in ("in time", "authentication", "Health not reported"):
            missed = await read(0, bypass_negative_cache=True)
            self.assertIsNone(missed.smart_health_status)
            self.assertIsNone(missed.health_read_at)
            self.assertIn(reason, missed.message)
            self.assertIs(await read(0), missed)
            stale = await read(0, allow_stale_cache=True)
            self.assertFalse(stale.refresh_pending)
            self.assertEqual(stale.health_read_at, first.health_read_at)
            self.assertEqual(stale.endurance_used_percent, 37)
            self.assertIs(self.service._smart_cache[key], first)
            self.assertEqual(self.service._smart_cache_until[key], deadline)
            self.assertIsNone(first.unavailable_since)
            self.assertIsNotNone(stale.unavailable_since)
        mismatch = await read(0, bypass_negative_cache=True)
        self.assertIn("serial", mismatch.message)
        self.assertIsNone(mismatch.smart_health_status)
        self.assertNotIn(key, self.service._smart_cache)
        self.assertEqual(self.commands, [])

    async def test_api_failover_uses_the_second_nvd_not_the_provider(self):
        self.slots[0].device_name = "multipath/disk0"
        self.slots[0].smart_device_names = ["nvd7", "nvd3"]
        self.api.fetch_disk_smartctl.side_effect = [TrueNASAPIError("absent"), reading("TEST-A")]
        self.assertEqual((await self.service.get_slot_smart_summary(0)).smart_health_status, "PASSED")
        self.assertEqual([c.args[0] for c in self.api.fetch_disk_smartctl.await_args_list], ["nvd7", "nvd3"])
        self.assertEqual(self.commands, [])

    async def test_healthy_stale_hit_is_unmarked_and_replacement_clears_failure_mark(self):
        read = self.service.get_slot_smart_summary
        self.api.fetch_disk_smartctl.side_effect = [reading("TEST-A"), TimeoutError(), reading("TEST-A")]
        first = await read(0)
        key = self.service._smart_cache_key(self.slots[0])
        self.service._smart_cache_until[key] -= timedelta(minutes=6)
        # Healthy stale hit has no unavailable_since on either live or layout-less paths.
        with unittest.mock.patch.object(self.service, "_schedule_background_smart_refresh"):
            healthy_stale = await read(0, allow_stale_cache=True)
        self.assertIsNone(healthy_stale.unavailable_since)
        self.assertIsNone(healthy_stale.temperature_c)  # An older History cannot tell that the cache expired.
        self.assertIsNone(self.service.get_cached_slot_smart_summary_without_layout(0, "fixture").unavailable_since)
        # After a failed attempt leaves the reading in place, stale replies carry unavailable_since only.
        await read(0, bypass_negative_cache=True)
        self.slots[0].temperature_c = 37
        marked = await read(0, allow_stale_cache=True)
        exported = (await self.service.cached_export_smart({0: self.slots[0]}))["0"]
        # The heat map and Storage Fabric use the bay when SMART has no temperature.
        self.assertIsNone(marked.temperature_c)
        self.assertIsNone(exported["temperature_c"])
        self.assertEqual(first.temperature_c, 31)
        self.assertIsNotNone(marked.unavailable_since)
        self.assertIsNone(marked.unavailable_reason)
        self.assertEqual(marked.health_read_at, first.health_read_at)
        self.assertIsNotNone(self.service.get_cached_slot_smart_summary_without_layout(0, "fixture").unavailable_since)
        self.assertIsNotNone((await self.service.cached_export_smart({0: self.slots[0]}))["0"].get("unavailable_since"))
        # A replacement reading clears the failure mark, including on the next healthy stale hit.
        replaced = await read(0, bypass_negative_cache=True)
        self.assertIsNone(replaced.unavailable_since)
        self.assertNotIn("unavailable_since", (await self.service.cached_export_smart({0: self.slots[0]}))["0"])
        self.service._smart_cache_until[key] -= timedelta(minutes=6)
        with unittest.mock.patch.object(self.service, "_schedule_background_smart_refresh"):
            after = await read(0, allow_stale_cache=True)
        self.assertIsNone(after.unavailable_since)

    async def test_queue_timeout_keeps_slot_temperature_and_unavailable_reason(self):
        self.service.system.truenas.timeout_seconds = 0.05
        gate = self.service._core_smart_calls
        await gate.acquire()
        await gate.acquire()
        try:
            timed_out = await self.service.get_slot_smart_summary(0)
        finally:
            gate.release()
            gate.release()
        self.assertFalse(timed_out.available)
        self.assertEqual(timed_out.temperature_c, 31)
        self.assertEqual(timed_out.unavailable_reason, "unavailable")
        self.assertIn("in time", timed_out.message)

    async def test_queue_timeout_is_remembered_after_a_restart(self):
        async def after_restart():
            batch = SmartDetailBatch(self.service.slot_detail_store)
            return self.service._build_persisted_smart_summary(self.slots[0], loaded_entries=await batch.entries())

        payload = {**json.loads(reading("TEST-A")), "power_on_time": {"hours": 5}}
        self.api.fetch_disk_smartctl.side_effect = None
        self.api.fetch_disk_smartctl.return_value = json.dumps(payload)
        await self.service.get_slot_smart_summary(0)
        self.assertIsNone((await after_restart()).unavailable_since)
        self.service.system.truenas.timeout_seconds = 0.05
        key = self.service._smart_cache_key(self.slots[0])
        self.service._smart_cache_until[key] -= timedelta(minutes=6)
        gate = self.service._core_smart_calls
        await gate.acquire()
        await gate.acquire()
        try:
            await self.service.get_slot_smart_summary(0, allow_stale_cache=False)
        finally:
            gate.release()
            gate.release()
        self.assertIsNotNone((await after_restart()).unavailable_since)
