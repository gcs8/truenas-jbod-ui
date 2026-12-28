"""Old SMART readings are refreshed after the inventory read, not in competition with it.

A CORE appliance gives the UI two request slots. The background inventory read
asks for the temperature of every disk (``disk.temperatures``)
and can hold both slots longer than one SMART call may take. Twelve SMART
refreshes started beside it used up their time limit in the queue, asked again
under names that CORE does not know (code 14), and then read over SSH.
The appliance is a loopback fake that follows the public CORE 13.0 source.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.config import (
    EnclosureProfileConfig, PathConfig, Settings, SSHConfig, StorageViewBindingConfig, StorageViewConfig, SystemConfig,
    TrueNASConfig, proxmox_token_secret_path,
)
from app.models.domain import SmartSummaryView
from app.services.inventory_refresh_waits import SnapshotStateBusyError
from app.services.inventory_registry import InventoryRegistry, read_due_overviews
from app.services.truenas_ws import TrueNASWebsocketClient
from tests import fake_truenas_middleware
from tests.fake_truenas_middleware import API_KEY, DDP_BUSY_ERROR, FakeMiddleware
from tests.inventory_fixtures import build_inventory_service

DISKS = 14
LIMIT = 1  # seconds for one call


class CoreAppliance(FakeMiddleware):
    """``disk.smartctl`` knows the names of ``disk.query`` only, not the second path or the multipath name."""

    def __init__(self) -> None:
        super().__init__()
        self.whole_shelf_seconds = 0.0
        self.fail_whole_shelf = False
        self.failing: set[str] = set()
        self.slow_text: set[str] = set()
        self.busy_text = False
        self.passed = True
        self.text_reply: str | None = None
        self.asked: list[str] = []
        self.asked_calls: list[tuple[str, tuple[str, ...]]] = []
        self.active_smart = 0
        self.peak_smart = 0

    async def _call(self, ws, app, message, jsonrpc) -> None:
        method = message["method"]
        if method == "disk.smartctl":
            name, args = message["params"][0], tuple(message["params"][1])
            self.asked.append(name)
            self.asked_calls.append((name, args))
            known = name.startswith("da") and int(name[2:]) < DISKS and name not in self.failing
            self.active_smart += 1
            self.peak_smart = max(self.peak_smart, self.active_smart)
            try:
                if args == ("-x",) and name in self.slow_text:
                    await asyncio.sleep(LIMIT + 0.5)
                else:
                    await asyncio.sleep(0.02)
            finally:
                self.active_smart -= 1
            if args == ("-x",) and self.busy_text:
                await self._reply(ws, message, jsonrpc, error=DDP_BUSY_ERROR)
                return
            if args == ("-x",) and self.text_reply is not None and known:
                await self._reply(ws, message, jsonrpc, result=self.text_reply)
                return
            await self._reply(ws, message, jsonrpc, **({"result": json.dumps({
                "smart_status": {"passed": self.passed}, "power_on_time": {"hours": 321}, "temperature": {"current": 31},
                "device": {"protocol": "SCSI"}, "serial_number": f"SANITIZED-{int(name[2:]):02d}",
            })} if known else {"error": {"error": 14, "reason": "synthetic"}}))
            return
        if method in ("smart.test.results", "disk.temperatures"):
            await asyncio.sleep(self.whole_shelf_seconds)
            if self.fail_whole_shelf:
                self.method_calls.append(method)
                await self._reply(ws, message, jsonrpc, error={"error": 5, "reason": "synthetic"})
                return
        await super()._call(ws, app, message, jsonrpc)


class BackgroundSmartQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for active in (
            patch.dict(os.environ, {"APP_SERVICE_ROLE": "ui"}),
            patch.dict(fake_truenas_middleware.RESULTS, {
                "enclosure.query": [{"id": "shelf", "label": "Shelf", "elements": [
                    {"slot": bay + 1, "dev": f"/dev/da{bay}", "status": "OK"} for bay in range(DISKS)
                ]}],
                "disk.query": [{
                    "name": f"da{bay}", "serial": f"SANITIZED-{bay:02d}", "status": "ONLINE",
                    "devname": f"multipath/disk{bay}", "multipath_name": f"disk{bay}",
                    "multipath_member": f"da{bay + 100}", "enclosure": {"id": "shelf", "slot": bay + 1},
                } for bay in range(DISKS)],
                "disk.temperatures": {},
            }),
        ):
            active.start()
            self.addCleanup(active.stop)
        self.appliance = await CoreAppliance().__aenter__()
        self.addAsyncCleanup(self.appliance.__aexit__)
        profile = EnclosureProfileConfig(
            id="synthetic", label="Synthetic", rows=1, columns=DISKS, slot_layout=[list(range(DISKS))],
        )
        system = SystemConfig(
            id="core-lab", default_profile_id=profile.id,
            truenas=TrueNASConfig(host=self.appliance.host, api_key=API_KEY, platform="core", timeout_seconds=LIMIT),
            ssh=SSHConfig(enabled=True, host="nas.example.test", user="reader", commands=[]),
        )
        self.service = build_inventory_service(
            Settings(systems=[system], profiles=[profile]), system,
            TrueNASWebsocketClient(system.truenas), AsyncMock(), temp.name,
        )
        self.service._run_ssh_commands = AsyncMock(return_value=[])
        self.over_ssh = self.service._fetch_smart_summary_over_ssh = AsyncMock(
            # A new answer each time: the service adds to it.
            side_effect=lambda *_args, **_options: (SmartSummaryView(available=True, power_on_hours=1), None))
        await self.read()
        self.appliance.asked.clear()

    async def read(self, **options: bool):
        return await self.service.get_slot_smart_summaries(list(range(DISKS)), "shelf", **options)

    def make_old(self) -> None:
        """Five minutes later: the inventory and every SMART reading are past their time."""
        for until in (self.service._smart_cache_until, self.service._cache_until):
            for key in until:
                until[key] -= timedelta(minutes=30)
        self.service._source_bundle_until -= timedelta(minutes=30)

    async def background_work(self) -> None:
        while tasks := [*self.service._smart_refresh_tasks.values(), *self.service._snapshot_refresh_tasks.values()]:
            await asyncio.wait_for(asyncio.wait(tasks), 30)
            await asyncio.sleep(0)

    async def test_overview_is_idle_only_dated_and_does_not_follow_a_reused_name(self) -> None:
        from types import SimpleNamespace
        from app.services.inventory_registry import read_due_overviews

        service = self.service
        registry = SimpleNamespace(_services={service.system.id: service})
        status = {"collection_running": True}
        history = SimpleNamespace(get_status=AsyncMock(return_value={"collector": status}))
        rows = fake_truenas_middleware.RESULTS["disk.query"]

        async def poll():
            await read_due_overviews(lambda: registry, lambda: history)

        async def label():
            snapshot = await service.get_snapshot(force_refresh=True, selected_enclosure_id="shelf")
            return snapshot.slots[0].smart_test_overview

        self.assertEqual(await label(), "not read")
        await poll()
        self.assertNotIn("smart.test.results", self.appliance.method_calls)
        status["collection_running"] = False
        async with service._source_bundle_lock:
            await poll()
        self.assertNotIn("smart.test.results", self.appliance.method_calls)
        with patch.dict(fake_truenas_middleware.RESULTS, {"smart.test.results": [
            {"disk": "da0", "tests": [{"description": "Long", "status": "Success", "lifetime": 88}]},
        ]}):
            await asyncio.gather(poll(), poll())
        first = await label()
        self.assertIn("Long: Success", first)
        self.assertIn("88h", first)
        self.assertIn("Overview", first)
        await poll()
        self.assertEqual(self.appliance.method_calls.count("smart.test.results"), 1)
        service.truenas_client.call_limiter.overview_due.clear()
        self.appliance.fail_whole_shelf = True
        await poll()
        self.appliance.fail_whole_shelf = False
        await poll()
        self.assertEqual(self.appliance.method_calls.count("smart.test.results"), 2)
        self.assertEqual(await label(), first)
        with patch.dict(rows[0], serial="SANITIZED-REPLACEMENT"):
            self.assertEqual(await label(), "not read")

    async def test_a_drawer_uses_its_cache_or_waits_outside_the_smart_deadline(self):
        from types import SimpleNamespace
        from app.services.inventory_registry import read_due_overviews

        service = self.service
        registry = SimpleNamespace(_services={service.system.id: service})
        history = SimpleNamespace(get_status=AsyncMock(return_value={"collector": {}}))
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.appliance._call

        async def blocking(ws, app, message, jsonrpc):
            if message["method"] == "smart.test.results":
                entered.set()
                await release.wait()
            await original(ws, app, message, jsonrpc)

        self.appliance._call = blocking
        overview = asyncio.create_task(read_due_overviews(lambda: registry, lambda: history))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            for key in service._smart_cache_until:
                service._smart_cache_until[key] -= timedelta(minutes=30)
            cached = await asyncio.wait_for(service.get_slot_smart_summary(0, "shelf", allow_stale_cache=True), LIMIT)
            self.assertEqual(cached.power_on_hours, 321)
            # A bay without any reading: the page's own limit is 15 s, so it gets a retryable answer before.
            real_wait = asyncio.wait

            async def short_wait(tasks, *, timeout=None, **kwargs):
                return await real_wait(tasks, timeout=0.01 if timeout == 8 else timeout, **kwargs)

            service._remove_smart_cache_keys(list(service._smart_cache))
            with (patch.object(service, "_build_persisted_smart_summary", return_value=None),
                  patch("app.services.inventory.asyncio.wait", new=short_wait),
                  self.assertRaises(SnapshotStateBusyError)):
                await service.get_slot_smart_summary(2, "shelf", allow_stale_cache=True)
            fresh = asyncio.create_task(service.get_slot_smart_summary(1, "shelf"))
            self.assertFalse((await asyncio.wait({fresh}, timeout=LIMIT * 1.2))[0])
            self.assertEqual(self.appliance.asked, [])
        finally:
            release.set()
            await overview
        self.assertEqual((await asyncio.wait_for(fresh, 3)).power_on_hours, 321)
        await self.background_work()
        self.over_ssh.assert_not_awaited()

    @asynccontextmanager
    async def overview_running(self, registry):
        """The self-test list is being read. Leaving the block lets TrueNAS answer."""
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.appliance._call

        async def blocking(ws, app, message, jsonrpc):
            if message["method"] == "smart.test.results":
                entered.set()
                await release.wait()
            await original(ws, app, message, jsonrpc)

        real_wait = asyncio.wait

        async def short_wait(tasks, *, timeout=None, **kwargs):  # 0.3 s instead of the 8 s before the early answer.
            return await real_wait(tasks, timeout=0.3 if timeout == 8 else timeout, **kwargs)

        self.appliance._call = blocking
        poll = asyncio.create_task(self.poll(registry))
        with patch("app.services.inventory.asyncio.wait", new=short_wait), patch.dict(
            fake_truenas_middleware.RESULTS, {"smart.test.results": [
                {"disk": "da0", "tests": [{"description": "Long", "status": "Success", "lifetime": 88}]}]},
        ):
            try:
                await asyncio.wait_for(entered.wait(), 3)
                yield
            finally:
                release.set()
                await poll
                self.appliance._call = original

    async def poll(self, registry) -> None:
        history = SimpleNamespace(get_status=AsyncMock(return_value={"collector": {}}))
        await read_due_overviews(lambda: getattr(registry, "current", registry), lambda: history)

    def forget_readings(self) -> None:
        self.service._remove_smart_cache_keys(list(self.service._smart_cache))
        store = self.service.slot_detail_store
        os.unlink(store.file_path)
        self.assertEqual(store.load_all(), {})

    async def test_a_forced_read_that_joins_an_ordinary_one_keeps_waiting(self) -> None:
        self.forget_readings()
        async with self.overview_running(SimpleNamespace(_services={"core-lab": self.service})):
            ordinary = asyncio.create_task(self.service.get_slot_smart_summary(2, "shelf", allow_stale_cache=True))
            while not self.service._smart_load_tasks:
                await asyncio.sleep(0)
            forced = asyncio.create_task(self.service.get_slot_smart_summary(2, "shelf", bypass_negative_cache=True))
            with self.assertRaises(SnapshotStateBusyError):
                await ordinary
            self.assertFalse((await asyncio.wait({forced}, timeout=0.3))[0])
            self.assertEqual(self.appliance.asked, [])
        self.assertEqual((await asyncio.wait_for(forced, 3)).power_on_hours, 321)

    async def ordinary(self, read) -> tuple[dict[int, SmartSummaryView], float]:
        """An ordinary batch read during a list that goes on. Nothing may be asked or logged."""
        started = asyncio.get_running_loop().time()
        with self.assertNoLogs("app.services.inventory", "WARNING"):
            items = await asyncio.wait_for(read, 5)
        self.assertEqual(self.appliance.asked, [])
        return {item.slot: item.summary for item in items}, asyncio.get_running_loop().time() - started

    def assert_not_yet(self, *summaries: SmartSummaryView) -> None:
        for summary in summaries:
            self.assertEqual((summary.available, summary.unavailable_reason), (False, "unavailable"))
            self.assertIn("Not available yet", summary.message)

    async def test_a_saved_view_answers_without_the_disks_that_were_never_read(self) -> None:
        # Bays 10 to 13 are outside the shelf. One read at a time: the bays must not wait one after another.
        self.service._smart_operation_limit = 1
        self.service.system.storage_views = [StorageViewConfig(
            id="mixed", label="Mixed", kind="nvme_carrier", template_id="nvme-carrier-4",
            binding=StorageViewBindingConfig(mode="serial", serials=[f"SANITIZED-{bay}" for bay in (10, 11, 12, 13)]),
        )]
        shelf = fake_truenas_middleware.RESULTS["enclosure.query"][0]
        rows = [{**row, "enclosure": None} if int(row["name"][2:]) > 9 else row
                for row in fake_truenas_middleware.RESULTS["disk.query"]]
        with patch.dict(fake_truenas_middleware.RESULTS, {
            "enclosure.query": [{**shelf, "elements": shelf["elements"][:10]}], "disk.query": rows,
        }):
            await self.service.get_snapshot(force_refresh=True, selected_enclosure_id="shelf")
            bays = (await self.service.get_storage_view_runtime()).views[0].slots
            self.assertEqual([(bay.serial, bay.snapshot_slot) for bay in bays],
                             [(f"SANITIZED-{bay}", None) for bay in (10, 11, 12, 13)])
            self.forget_readings()
            await self.service.get_storage_view_slot_smart_summary("mixed", 3, "shelf")
            self.appliance.asked.clear()

            def read(**options):
                return self.service.get_storage_view_slot_smart_summaries("mixed", [0, 1, 2, 3], "shelf", **options)

            async with self.overview_running(SimpleNamespace(_services={"core-lab": self.service})):
                found, seconds = await self.ordinary(read(allow_stale_cache=True))
                self.assertLess(seconds, 0.3)
                self.assertEqual(found.pop(3).power_on_hours, 321)
                self.assert_not_yet(*found.values())
                # Nothing in the view was ever read: it waits 8 s, once for all its bays.
                self.forget_readings()
                found, seconds = await self.ordinary(read(allow_stale_cache=True))
                self.assertLess(seconds, 0.6)
                self.assert_not_yet(*found.values())
            self.assertEqual([item.summary.power_on_hours for item in await read()], [321] * 4)

    async def test_a_shelf_answers_without_the_bay_that_was_never_read(self) -> None:
        def forget(*bays: int) -> None:
            for bay in bays:
                key = next(key for key in self.service._smart_cache if key[3] == bay)
                self.service._remove_smart_cache_keys([key])
            path = self.service.slot_detail_store.file_path
            with open(path, encoding="utf-8") as handle:
                saved = json.load(handle)
            entries = saved["slot_details"]
            for bay in bays:
                del entries[f"core-lab:shelf:{bay}"]
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(saved, handle)

        registry = SimpleNamespace(_services={"core-lab": self.service})
        for name, joined in (("alone", False), ("joins a single read", True)):
            with self.subTest(name):
                self.service.truenas_client.call_limiter.overview_due.clear()
                forget(2, 5)
                async with self.overview_running(registry):
                    if joined:
                        single = asyncio.create_task(self.service.get_slot_smart_summary(2, "shelf", allow_stale_cache=True))
                        while not self.service._smart_load_tasks:
                            await asyncio.sleep(0)
                    found, seconds = await self.ordinary(self.read(allow_stale_cache=True))
                    self.assertLess(seconds, 0.3)
                    self.assert_not_yet(found.pop(2), found.pop(5))
                    self.assertEqual([summary.power_on_hours for summary in found.values()], [321] * (DISKS - 2))
                    if joined:
                        with self.assertRaises(SnapshotStateBusyError):  # The page asks again.
                            await single
                self.assertEqual([item.summary.power_on_hours for item in await self.read()], [321] * DISKS)
                self.appliance.asked.clear()

    async def test_a_shelf_that_was_never_read_waits_for_the_list(self) -> None:
        self.service.system.storage_views = [StorageViewConfig(id="chassis", label="Chassis", kind="ses_enclosure", template_id="ses-auto")]
        self.forget_readings()
        async with self.overview_running(SimpleNamespace(_services={"core-lab": self.service})):
            found, seconds = await self.ordinary(self.service.get_storage_view_slot_smart_summaries(
                "chassis", [0, 1], "shelf", allow_stale_cache=True))
            self.assertLess(seconds, 0.6)  # A saved view of the shelf keeps to its 8 s.
            self.assert_not_yet(*found.values())
            single = asyncio.create_task(self.service.get_slot_smart_summary(2, "shelf", allow_stale_cache=True))
            await asyncio.sleep(0.05)
            shelf = asyncio.create_task(self.read(allow_stale_cache=True))
            self.assertFalse((await asyncio.wait({shelf}, timeout=0.6))[0])
            with self.assertRaises(SnapshotStateBusyError):
                await single
        self.assertEqual([item.summary.power_on_hours for item in await shelf], [321] * DISKS)

    def registry(self, *systems: SystemConfig, previous: InventoryRegistry | None = None) -> InventoryRegistry:
        folder = self.enterContext(tempfile.TemporaryDirectory())
        paths = previous.settings.paths if previous else PathConfig(
            **{name: os.path.join(folder, name) for name in PathConfig.model_fields})
        return InventoryRegistry(Settings(systems=list(systems), profiles=self.service.settings.profiles, paths=paths),
                                 previous=previous)

    async def start(self, registry: InventoryRegistry) -> None:
        for system in registry.settings.systems:
            await registry.get_service(system.id).get_snapshot(force_refresh=True, selected_enclosure_id="shelf")

    async def test_settings_reloaded_during_the_read_do_not_lose_the_list_for_six_hours(self) -> None:
        system = self.service.system.model_copy(update={"ssh": SSHConfig()})
        changed = system.model_copy(update={"truenas": system.truenas.model_copy(update={"timeout_seconds": 2})})
        for name, after, opened in (("renamed", system.model_copy(update={"label": "New"}), True),
                                    ("other connection settings", changed, False)):
            with self.subTest(name):
                self.service.truenas_client.call_limiter.overview_due.clear()
                holder = SimpleNamespace(current=self.registry(system))
                await self.start(holder.current)
                async with self.overview_running(holder):
                    holder.current = self.registry(after, previous=holder.current)
                    if opened:
                        holder.current.get_service("core-lab")
                await self.start(holder.current)
                with patch.dict(fake_truenas_middleware.RESULTS, {"smart.test.results": [
                    {"disk": "da0", "tests": [{"description": "Long", "status": "Success", "lifetime": 88}]}]}):
                    await self.poll(holder)
                self.assertIn("Long: Success", holder.current.get_service("core-lab").test_overview["da0", "SANITIZED-00"])

    async def test_a_long_inventory_read_costs_no_smart_reading(self) -> None:
        self.appliance.whole_shelf_seconds = 1.6 * LIMIT
        self.make_old()
        started = asyncio.get_running_loop().time()
        items = await self.read(allow_stale_cache=True)
        self.assertLess(asyncio.get_running_loop().time() - started, LIMIT, "the page must not wait for the refresh")
        self.assertEqual([item.summary.power_on_hours for item in items], [321] * DISKS)
        await self.background_work()
        # Every disk once per kind of call, always under the name that CORE knows.
        self.assertEqual(sorted(set(self.appliance.asked)), sorted(f"da{bay}" for bay in range(DISKS)))
        self.over_ssh.assert_not_awaited()
        self.assertEqual({summary.power_on_hours for summary in self.service._smart_cache.values()}, {321})
        self.assertGreater(min(self.service._smart_cache_until.values()), max(self.service._cache_until.values()))

    async def test_a_reading_that_somebody_waits_for_does_not_wait_for_the_inventory(self) -> None:
        endless = asyncio.create_task(asyncio.Event().wait())
        self.service._snapshot_refresh_tasks["shelf"] = endless
        try:
            for key in self.service._smart_cache_until:
                self.service._smart_cache_until[key] -= timedelta(minutes=30)
            await asyncio.wait_for(self.read(allow_stale_cache=True), 10)
            self.assertEqual(self.appliance.asked, [])
            self.assertEqual(len(self.service._smart_refresh_tasks), DISKS)
            items = await asyncio.wait_for(self.read(), 10)
            self.assertEqual([item.summary.power_on_hours for item in items], [321] * DISKS)
            self.assertTrue(self.appliance.asked)
        finally:
            self.service._snapshot_refresh_tasks.pop("shelf")
            endless.cancel()
        # The background work finds the readings of that request and asks nothing again.
        asked = len(self.appliance.asked)
        await self.background_work()
        self.assertEqual(len(self.appliance.asked), asked)

    async def test_the_log_names_the_system_and_counts_the_disks(self) -> None:
        self.appliance.failing = {"da2", "da5", "da9"}
        self.make_old()
        with self.assertLogs("app.services.inventory", level="WARNING") as logs:
            await self.read(allow_stale_cache=True)
            await self.background_work()
        lines = [record.getMessage() for record in logs.records]
        self.assertEqual(
            [line for line in lines if line.startswith("Disks with")],
            ["Disks with a failed disk.smartctl call: 3 (system=core-lab)."],
        )
        calls = [line for line in lines if line.startswith("SMART API collection failed")]
        self.assertTrue(calls)
        self.assertTrue(all(line.endswith("system=core-lab)") for line in calls), calls)
        self.assertNotIn("SANITIZED", "\n".join(lines))

        # A request that waits for its readings ends with the same line.
        self.make_old()
        with self.assertLogs("app.services.inventory", level="WARNING") as logs:
            await self.read(bypass_negative_cache=True)
            await asyncio.sleep(0)
        self.assertEqual(sum("disk.smartctl call: " in record.getMessage() for record in logs.records), 1)

    async def test_failed_cancelled_and_cooldown_inventory_reads_do_not_block(self) -> None:
        # Failed inventory read.
        self.appliance.fail_whole_shelf = True
        self.make_old()
        await self.read(allow_stale_cache=True)
        await self.background_work()
        self.assertEqual(sorted(set(self.appliance.asked)), sorted(f"da{bay}" for bay in range(DISKS)))
        self.over_ssh.assert_not_awaited()
        self.appliance.fail_whole_shelf = False

        # Cancelled inventory read and a short post-timeout limiter cooldown.
        self.appliance.asked.clear()
        cancelled = asyncio.create_task(asyncio.Event().wait())
        self.service._snapshot_refresh_tasks["shelf"] = cancelled
        self.service._core_api_inventory_tasks.add(cancelled)
        cancelled.add_done_callback(self.service._core_api_inventory_tasks.discard)
        limiter = self.service.truenas_client.call_limiter
        limiter.note_busy()
        self.make_old()
        await self.read(allow_stale_cache=True)
        await asyncio.sleep(0.02)
        cancelled.cancel()
        await asyncio.gather(cancelled, return_exceptions=True)
        self.service._snapshot_refresh_tasks.pop("shelf", None)
        await self.background_work()
        self.assertEqual(sorted(set(self.appliance.asked)), sorted(f"da{bay}" for bay in range(DISKS)))
        self.over_ssh.assert_not_awaited()
        self.assertEqual(self.service._smart_background_semaphore._value, limiter.limit)

    async def test_stuck_inventory_read_stops_waiting_at_deadline(self) -> None:
        # A reply takes about 0.05 s here. Leave room for a garbage collection in between.
        self.service.system.truenas.timeout_seconds = 0.3
        endless = asyncio.create_task(asyncio.Event().wait())
        self.service._source_bundle_refresh_task = endless
        try:
            for key in self.service._smart_cache_until:
                self.service._smart_cache_until[key] -= timedelta(minutes=30)
            started = asyncio.get_running_loop().time()
            await self.read(allow_stale_cache=True)
            await asyncio.wait_for(asyncio.wait(list(self.service._smart_refresh_tasks.values())), 5)
            elapsed = asyncio.get_running_loop().time() - started
            self.assertLess(elapsed, 4.0)
            self.assertEqual(sorted(set(self.appliance.asked)), sorted(f"da{bay}" for bay in range(DISKS)))
            self.over_ssh.assert_not_awaited()
        finally:
            self.service._source_bundle_refresh_task = None
            endless.cancel()
            await asyncio.gather(endless, return_exceptions=True)

    async def test_foreground_inventory_read_and_views_stay_within_slot_limit(self) -> None:
        self.appliance.whole_shelf_seconds = 0.3
        limiter = self.service.truenas_client.call_limiter
        self.make_old()
        await self.read(allow_stale_cache=True)
        # Trigger a foreground CORE API inventory task alongside background SMART.
        foreground = asyncio.create_task(self.service._collect_inventory_source_bundle())
        await asyncio.sleep(0.05)
        self.assertTrue(self.service._core_api_inventory_tasks)
        await foreground
        await self.background_work()
        self.assertLessEqual(self.appliance.peak_smart, limiter.limit)
        self.assertEqual(sorted(set(self.appliance.asked)), sorted(f"da{bay}" for bay in range(DISKS)))
        self.over_ssh.assert_not_awaited()

    async def test_non_core_platforms_do_not_wait_on_inventory_read(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        profile = EnclosureProfileConfig(
            id="synthetic", label="Synthetic", rows=1, columns=1, slot_layout=[[0]],
        )
        for platform in ("scale", "quantastor", "esxi", "proxmox"):
            with self.subTest(platform=platform):
                truenas = (
                    TrueNASConfig(
                        host="https://fixture.invalid:8006", verify_ssl=True, platform=platform,
                        token_id="viewer@pve!inventory", tls_leaf_sha256="a" * 64,
                        token_secret_file=proxmox_token_secret_path("https://fixture.invalid:8006", "viewer@pve!inventory", "a" * 64),
                        timeout_seconds=LIMIT,
                    )
                    if platform == "proxmox"
                    else TrueNASConfig(host=self.appliance.host, api_key=API_KEY, platform=platform, timeout_seconds=LIMIT)
                )
                system = SystemConfig(
                    id=f"{platform}-lab",
                    default_profile_id=None if platform == "proxmox" else profile.id,
                    truenas=truenas,
                )
                service = build_inventory_service(
                    Settings(systems=[system], profiles=[profile]), system,
                    TrueNASWebsocketClient(system.truenas), AsyncMock(), temp.name,
                )
                self.assertIsNone(service._smart_background_semaphore)
                endless = asyncio.create_task(asyncio.Event().wait())
                service._snapshot_refresh_tasks["shelf"] = endless
                called = asyncio.Event()

                async def fake_read(*_args, **_kwargs):
                    called.set()
                    return SmartSummaryView(available=True, power_on_hours=10)

                service._get_slot_smart_summary_for_slot_view = fake_read
                try:
                    slot = (await self.service.get_snapshot(selected_enclosure_id="shelf")).slots[0]
                    await asyncio.wait_for(
                        service._background_refresh_smart_summary(("k",), slot, (0,)), timeout=1.0,
                    )
                    self.assertTrue(called.is_set())
                finally:
                    service._snapshot_refresh_tasks.pop("shelf", None)
                    endless.cancel()
                    await asyncio.gather(endless, return_exceptions=True)

    async def test_timed_out_text_enrichment_is_not_repeated_in_same_batch(self) -> None:
        self.appliance.slow_text = {"da3"}
        self.appliance.asked_calls.clear()
        self.make_old()
        with self.assertLogs("app.services.inventory", level="WARNING") as logs:
            items = await self.read(bypass_negative_cache=True)
        self.assertEqual([item.summary.power_on_hours for item in items], [321] * DISKS)
        self.assertEqual(self.appliance.asked_calls.count(("da3", ("-x",))), 1)
        enrichment_logs = [
            record.getMessage() for record in logs.records
            if record.getMessage().startswith("SMART API enrichment failed")
        ]
        self.assertEqual(len(enrichment_logs), 1, enrichment_logs)
        self.assertIn("category=timeout", enrichment_logs[0])
        self.assertTrue(enrichment_logs[0].endswith("system=core-lab)"), enrichment_logs[0])

        # The next read still attempts -x normally when the disk answers again.
        self.appliance.slow_text.clear()
        self.appliance.asked_calls.clear()
        self.make_old()
        await self.read(bypass_negative_cache=True)
        self.assertEqual(self.appliance.asked_calls.count(("da3", ("-x",))), 1)

    async def test_busy_text_enrichment_is_not_repeated_and_keeps_known_details(self) -> None:
        self.appliance.text_reply = (
            "Transport protocol:   SAS (SPL-4)\n"
            "Read Cache is:        Enabled\n"
            "Writeback Cache is:   Disabled\n"
        )
        self.appliance.passed = False
        self.make_old()
        first = await self.read(bypass_negative_cache=True)
        self.assertEqual({item.summary.smart_health_status for item in first}, {"FAILED"})
        self.assertTrue(all(item.summary.read_cache_enabled is True for item in first))
        self.assertTrue(all(item.summary.writeback_cache_enabled is False for item in first))

        self.appliance.busy_text = True
        self.appliance.passed = True
        self.appliance.asked_calls.clear()
        self.make_old()
        with patch.object(
            self.service.truenas_client, "fetch_disk_smartctl", wraps=self.service.truenas_client.fetch_disk_smartctl,
        ) as single_fetch:
            items = await self.read(bypass_negative_cache=True)
        self.assertEqual(single_fetch.await_count, 0)
        x_calls = [call for call in self.appliance.asked_calls if call[1] == ("-x",)]
        self.assertLessEqual(len(x_calls), self.service.truenas_client.call_limiter.limit)
        self.assertEqual({item.summary.smart_health_status for item in items}, {"PASSED"})  # not what was saved
        self.assertEqual([item.summary.power_on_hours for item in items], [321] * DISKS)
        self.assertTrue(all(item.summary.read_cache_enabled is True for item in items))
        self.assertTrue(all(item.summary.writeback_cache_enabled is False for item in items))
        stored = self.service.slot_detail_store.get_entry(self.service.system.id, "shelf", 0)
        self.assertIsNotNone(stored)
        self.assertIs(stored.smart_fields.get("read_cache_enabled"), True)
        self.assertIs(stored.smart_fields.get("writeback_cache_enabled"), False)


if __name__ == "__main__":
    unittest.main()
