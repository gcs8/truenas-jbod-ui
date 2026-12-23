"""Old SMART readings are refreshed after the inventory read, not in competition with it.

A CORE appliance gives the UI two request slots. The background inventory read
asks for the state of every disk (``smart.test.results``, ``disk.temperatures``)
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
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from app.config import EnclosureProfileConfig, Settings, SSHConfig, SystemConfig, TrueNASConfig
from app.models.domain import SmartSummaryView
from app.services.truenas_ws import TrueNASWebsocketClient
from tests import fake_truenas_middleware
from tests.fake_truenas_middleware import API_KEY, FakeMiddleware
from tests.inventory_fixtures import build_inventory_service

DISKS = 14
LIMIT = 1  # seconds for one call


class CoreAppliance(FakeMiddleware):
    """``disk.smartctl`` knows the names of ``disk.query`` only, not the second path or the multipath name."""

    def __init__(self) -> None:
        super().__init__()
        self.whole_shelf_seconds = 0.0
        self.failing: set[str] = set()
        self.asked: list[str] = []

    async def _call(self, ws, app, message, jsonrpc) -> None:
        method = message["method"]
        if method == "disk.smartctl":
            name = message["params"][0]
            self.asked.append(name)
            known = name.startswith("da") and int(name[2:]) < DISKS and name not in self.failing
            await asyncio.sleep(0.02)
            await self._reply(ws, message, jsonrpc, **({"result": json.dumps({
                "smart_status": {"passed": True}, "power_on_time": {"hours": 321}, "temperature": {"current": 31},
                "device": {"protocol": "SCSI"}, "serial_number": f"SANITIZED-{int(name[2:]):02d}",
            })} if known else {"error": {"error": 14, "reason": "synthetic"}}))
            return
        if method in ("smart.test.results", "disk.temperatures"):
            await asyncio.sleep(self.whole_shelf_seconds)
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
            return_value=(SmartSummaryView(available=True, power_on_hours=1), None))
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


if __name__ == "__main__":
    unittest.main()
