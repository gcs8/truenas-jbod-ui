"""Refreshes pressed together share one appliance read (#1987).

The real routes and inventory service run against a synthetic appliance that
counts its reads. The first read of each test is held, so every later request
arrives while it is running. Every id here is made up.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from app import main as app_main
from app import routes as app_routes
from app.config import Settings, SystemConfig, TrueNASConfig
from app.models.domain import LedAction, SourceStatus
from app.services import inventory as inventory_module
from app.services.truenas_ws import TrueNASAPIError
from tests import core_ses_fixtures as fx
from tests.test_background_refresh_busy_routes import (
    SHELF,
    SYSTEM_ID,
    FakeAppliance,
    build_service,
    call_app,
    editor_revision,
)
from tests.wait_bounds import HANG_TIMEOUT_SECONDS, wait_until

OTHER_SHELF = "500cccc00000220"
OTHER_SYSTEM_ID = "synthetic-other"
PRESS = f"system_id={SYSTEM_ID}&enclosure_id={SHELF}&force=true"
AUTO_REFRESH = f"system_id={SYSTEM_ID}&enclosure_id={SHELF}&force=false"


class TwoShelfAppliance(FakeAppliance):
    """Bay 0 holds the disk that was there when the read began."""

    disk = "da0"
    failing = False

    async def collect(self) -> inventory_module.InventorySourceBundle:
        disk, failing = self.disk, self.failing
        bundle = await super().collect()
        bundle.ssh_outputs = {} if failing else {"sesutil map": fx.sesutil_map(
            ("ses0", "ExampleCo Shelf 0100", SHELF, 12, {0: disk}),
            ("ses1", "ExampleCo Shelf 0200", OTHER_SHELF, 12, {0: "da90"}),
        )}
        if failing:
            bundle.sources["api"] = SourceStatus(enabled=True, ok=False, message="API unreachable")
            bundle.sources["ssh"] = SourceStatus(enabled=True, ok=False, message="SSH timed out")
        return bundle


class SharedRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.appliances: dict[str, TwoShelfAppliance] = {}
        self.services: dict[str, inventory_module.InventoryService] = {}
        for system_id in (SYSTEM_ID, OTHER_SYSTEM_ID):
            directory = tempfile.TemporaryDirectory()
            self.addCleanup(directory.cleanup)
            self.appliances[system_id] = TwoShelfAppliance()
            self.services[system_id] = build_service(directory.name, self.appliances[system_id])
        self.appliance = self.appliances[SYSTEM_ID]
        self.service = self.services[SYSTEM_ID]
        registry = Mock()
        registry.get_service.side_effect = lambda system_id=None: self.services[system_id or SYSTEM_ID]
        registry.has_system.return_value = True
        settings = Settings(
            systems=[SystemConfig(id=SYSTEM_ID, label="Synthetic", truenas=TrueNASConfig(platform="scale"))],
            default_system_id=SYSTEM_ID,
        )
        for patcher in (
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "get_settings", return_value=settings),
            patch.object(app_routes, "runtime_warnings_for", return_value=[]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.application = app_main.create_app()
        for service in self.services.values():
            await service.get_snapshot(force_refresh=True, selected_enclosure_id=SHELF)
        self.release = asyncio.Event()
        self.appliance.hold = self.release
        for appliance in self.appliances.values():
            appliance.reads = 0

    async def asyncTearDown(self) -> None:
        for appliance in self.appliances.values():
            self.assertEqual((appliance.limiter.active, appliance.peak_in_flight), (0, 1))

    def get(self, query: str, path: str = "/api/inventory") -> asyncio.Task:
        return asyncio.create_task(call_app(self.application, "GET", path, query=query))

    async def reading(self) -> None:
        await asyncio.wait_for(self.appliance.holding.wait(), HANG_TIMEOUT_SECONDS)

    async def arrived(self, requests: int, shelf: str = SHELF) -> None:
        await wait_until(lambda: self.service._snapshot_activity.get(shelf, 0) >= requests)

    async def first_press(self) -> asyncio.Task:
        press = self.get(PRESS)
        await self.reading()
        return press

    async def answers(self, *requests: asyncio.Task) -> list[dict]:
        self.release.set()
        replies = await asyncio.wait_for(asyncio.gather(*requests), HANG_TIMEOUT_SECONDS)
        self.assertEqual([status for status, _headers, _body in replies], [200] * len(requests))
        return [json.loads(body) for _status, _headers, body in replies]

    @staticmethod
    def disk_in_bay_0(snapshot: dict) -> str | None:
        return next(slot["device_name"] for slot in snapshot["slots"] if slot["slot"] == 0)

    async def test_presses_during_a_read_share_it(self) -> None:
        for presses in (1, 2, 5):
            with self.subTest(presses=presses):
                self.appliance.reads = 0
                self.appliance.holding.clear()
                self.release = self.appliance.hold = asyncio.Event()
                with patch.object(self.service, "_build_snapshot", wraps=self.service._build_snapshot) as builds:
                    requests = [await self.first_press()]
                    requests += [self.get(PRESS) for _ in range(presses - 1)]
                    await self.arrived(presses)
                    await self.answers(*requests)
                self.assertEqual((self.appliance.reads, builds.await_count), (1, 1))

    async def test_two_tabs_and_history_share_a_press(self) -> None:
        # History reads the default shelf by force, then its siblings and the
        # saved views from the same sources; the second tab shows Storage Fabric.
        press = await self.first_press()
        tab = self.get(PRESS, "/api/sas-fabric")
        history = self.get(f"system_id={SYSTEM_ID}&force=true")
        await self.arrived(3)
        await self.answers(press, tab, history)
        await self.answers(
            self.get(f"system_id={SYSTEM_ID}&enclosure_id={OTHER_SHELF}&force=true&reuse_sources=true"),
            self.get(f"system_id={SYSTEM_ID}&force=true&reuse_sources=true", "/api/storage-views"),
        )
        self.assertEqual(self.appliance.reads, 1)

    async def test_auto_refresh_and_a_press_share_one_read_in_either_order(self) -> None:
        for first, second in ((AUTO_REFRESH, PRESS), (PRESS, AUTO_REFRESH)):
            with self.subTest(first=first):
                self.appliance.reads = 0
                self.appliance.holding.clear()
                self.release = self.appliance.hold = asyncio.Event()
                self.service._cache_until[SHELF] = datetime.min.replace(tzinfo=timezone.utc)
                self.service._source_bundle_until = datetime.min.replace(tzinfo=timezone.utc)
                requests = [self.get(first)]
                await self.reading()
                requests += [self.get(second), self.get(PRESS)]
                await self.arrived(2)
                await self.answers(*requests)
                self.assertEqual(self.appliance.reads, 1)

    async def test_a_press_after_the_read_finished_reads_again(self) -> None:
        await self.answers(await self.first_press())
        self.appliance.disk = "da5"
        [snapshot] = await self.answers(self.get(PRESS))
        self.assertEqual((self.appliance.reads, self.disk_in_bay_0(snapshot)), (2, "da5"))

    async def test_a_press_during_an_ordinary_read_still_lists_the_sg_devices_again(self) -> None:
        self.service._cache_until[SHELF] = datetime.min.replace(tzinfo=timezone.utc)
        self.service._source_bundle_until = datetime.min.replace(tzinfo=timezone.utc)
        ordinary = asyncio.create_task(self.service.get_snapshot(selected_enclosure_id=SHELF))
        await self.reading()
        self.service._sg_ses_device_cache["nas.example.test"] = (["/dev/sg9"], datetime.max.replace(tzinfo=timezone.utc))
        press = self.get(PRESS)
        await self.arrived(2)
        await self.answers(press)
        await ordinary
        self.assertEqual((self.appliance.reads, self.service._sg_ses_device_cache), (2, {}))

    async def test_a_press_after_an_assignment_gets_a_read_that_started_after_it(self) -> None:
        before = await self.first_press()
        revision = editor_revision(self.service, 0)
        save = asyncio.create_task(call_app(
            self.application, "POST", "/api/slots/0/mapping",
            query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}",
            body={"expected_revision": revision, "notes": "synthetic"},
        ))
        # Saved, and waiting for the read that began before the save.
        await wait_until(lambda: self.service._snapshot_invalidated_at.get(SHELF, 0) > 0)
        await self.arrived(2)
        self.appliance.disk = "da5"
        presses = [self.get(PRESS), self.get(PRESS)]
        await self.arrived(4)
        saved, *pressed = await self.answers(save, *presses)
        self.assertEqual((await before)[0], 503)
        for snapshot in (saved["snapshot"], *pressed):
            self.assertEqual(self.disk_in_bay_0(snapshot), "da5")
        # The old read, and one new read that the save and both presses share.
        self.assertEqual(self.appliance.reads, 2)

    async def test_a_press_after_a_light_command_gets_a_read_that_started_after_it(self) -> None:
        for failure in (None, TrueNASAPIError("synthetic: result unknown")):
            with self.subTest(failure=failure):
                self.appliance.reads = 0
                self.appliance.disk = "da0"
                self.appliance.holding.clear()
                self.release = self.appliance.hold = asyncio.Event()
                bay = next(slot for slot in self.service._cache[SHELF].slots if slot.slot == 0).model_copy(
                    update={"led_supported": True, "led_backend": "api", "ssh_ses_device": None},
                )
                before = await self.first_press()
                self.service.truenas_client.set_slot_status.side_effect = failure
                with patch.object(self.service, "_resolve_led_slot", return_value=bay), \
                        patch.object(self.service, "_led_target_needs_snapshot_reread", return_value=False):
                    try:
                        await self.service.set_slot_led(0, LedAction.identify, SHELF)
                    except TrueNASAPIError as exc:
                        self.assertIs(exc, failure)
                self.appliance.disk = "da5"
                press = self.get(PRESS)
                await self.arrived(2)
                [snapshot] = await self.answers(press)
                await before
                self.assertEqual((self.appliance.reads, self.disk_in_bay_0(snapshot)), (2, "da5"))

    async def test_a_failed_read_is_shared_with_its_error(self) -> None:
        self.appliance.failing = True
        requests = [await self.first_press(), self.get(PRESS), self.get(PRESS)]
        await self.arrived(3)
        for snapshot in await self.answers(*requests):
            self.assertIn("latest inventory refresh was incomplete", snapshot["stale_notice"])
            self.assertFalse(snapshot["sources"]["ssh"]["ok"])
        self.assertEqual(self.appliance.reads, 1)
        # The next press tries again and clears the error.
        self.appliance.failing = False
        [snapshot] = await self.answers(self.get(PRESS))
        self.assertIsNone(snapshot.get("stale_notice"))
        self.assertEqual(self.appliance.reads, 2)

    async def test_a_cancelled_first_press_does_not_cancel_the_others(self) -> None:
        first = await self.first_press()
        others = [self.get(PRESS), self.get(PRESS)]
        await self.arrived(3)
        first.cancel()
        await asyncio.wait({first}, timeout=HANG_TIMEOUT_SECONDS)
        self.assertTrue(first.cancelled())
        await self.answers(*others)
        # The cancelled read, and one that both others share.
        self.assertEqual(self.appliance.reads, 2)

    async def test_other_shelves_and_systems_get_their_own_answer(self) -> None:
        press = await self.first_press()
        second_read = self.appliance.hold = asyncio.Event()
        other_shelf = self.get(f"system_id={SYSTEM_ID}&enclosure_id={OTHER_SHELF}&force=true")
        await self.arrived(1, OTHER_SHELF)
        # Another system does not wait for this one's read.
        status, _headers, body = await asyncio.wait_for(
            self.get(f"system_id={OTHER_SYSTEM_ID}&enclosure_id={SHELF}&force=true"), HANG_TIMEOUT_SECONDS,
        )
        self.assertEqual((status, json.loads(body)["selected_system_id"]), (200, SYSTEM_ID))
        self.assertEqual(self.appliances[OTHER_SYSTEM_ID].reads, 1)
        [here] = await self.answers(press)
        second_read.set()
        [there] = await self.answers(other_shelf)
        self.assertEqual((here["selected_enclosure_id"], self.disk_in_bay_0(here)), (SHELF, "da0"))
        self.assertEqual((there["selected_enclosure_id"], self.disk_in_bay_0(there)), (OTHER_SHELF, "da90"))
        self.assertEqual(self.appliance.reads, 2)


if __name__ == "__main__":
    unittest.main()
