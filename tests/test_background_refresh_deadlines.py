"""A refresh that never finishes must not hang user requests (#1125).

User reloads and bay-assignment saves wait for the app's own background
inventory refresh (#1113, #1121). These tests replace the appliance read with a
call that never answers, and check that every request that waits on it answers
within a bounded wait, that the refresh itself is abandoned after its deadline,
that an abandoned refresh never publishes a late result over newer state, and
that no step exceeds the appliance call budget.

Every id here is synthetic. The appliance call holds a slot of a real
`MiddlewareCallLimiter` until it is answered, even when the caller stops
waiting, as a real sent call keeps its permit until the reply arrives.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock, patch

from app import main as app_main
from app import route_support
from app import routes as app_routes
from app.config import Settings, SystemConfig, TrueNASConfig
from app.settings_reload import SettingsRuntime
from app.models.domain import ManualMapping, SourceStatus
from app.services import inventory as inventory_module
from app.services.parsers import ParsedSSHData
from app.services.truenas_ws import MiddlewareCallLimiter, TrueNASRawData
from tests.wait_bounds import HANG_TIMEOUT_SECONDS
from tests.test_background_refresh_busy_routes import (
    SHELF,
    SSH_OUTPUTS,
    SYSTEM_ID,
    build_service,
    call_app,
    editor_revision,
)

# Short bounds keep the suite fast; production values are module constants.
USER_WAIT_SECONDS = 0.3
REFRESH_DEADLINE_SECONDS = 0.6
# Generous ceiling for "answered within the bound" on a loaded CI runner.
# Waits for work that must happen eventually (a worker reaching a point, a
# released refresh finishing) use HANG_TIMEOUT_SECONDS instead (#1177).
ANSWER_CEILING_SECONDS = 3.0
LATE_MARKER = "synthetic late appliance read"


async def wait_for_condition(condition, *, timeout: float) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        if loop.time() > deadline:
            raise AssertionError("condition was not reached in time")
        await asyncio.sleep(0.01)


class HungAppliance:
    """One appliance whose next call can be made to hang until answered."""

    def __init__(self, limit: int = 1) -> None:
        self.limiter = MiddlewareCallLimiter(limit)
        self.reads = 0
        self.answer = asyncio.Event()
        self.hung = asyncio.Event()
        self.hang_next = False
        # A worker that cannot stop once started (for example a blocked
        # thread) keeps running after cancellation and finishes late.
        self.ignore_cancellation = False
        self.late_finished = asyncio.Event()
        self.calls: list[asyncio.Future] = []

    def bundle(self, *, late: bool = False) -> inventory_module.InventorySourceBundle:
        return inventory_module.InventorySourceBundle(
            raw_data=TrueNASRawData(enclosures=[], disks=[], pools=[], disk_temperatures={}, smart_test_results=[]),
            ssh_outputs=dict(SSH_OUTPUTS),
            ssh_collected=True,
            warnings=[LATE_MARKER] if late else [],
            sources={
                "api": SourceStatus(enabled=True, ok=True),
                "ssh": SourceStatus(enabled=True, ok=True),
            },
            scale_ses_data=ParsedSSHData(),
            quantastor_ses_data=ParsedSSHData(),
        )

    async def _wire_call(self, hang: bool) -> inventory_module.InventorySourceBundle:
        async with self.limiter.slot():
            self.reads += 1
            if hang:
                self.hung.set()
                await self.answer.wait()
            return self.bundle(late=hang)

    async def collect(self) -> inventory_module.InventorySourceBundle:
        hang, self.hang_next = self.hang_next, False
        call = asyncio.ensure_future(self._wire_call(hang))
        self.calls.append(call)
        if not (hang and self.ignore_cancellation):
            # The sent call keeps its permit until answered; only this waiter stops.
            return await inventory_module._await_retained(call)
        while not call.done():
            try:
                await asyncio.wait({call})
            except asyncio.CancelledError:
                pass
        self.late_finished.set()
        return call.result()

    async def settle(self) -> None:
        self.answer.set()
        if self.calls:
            await asyncio.wait_for(asyncio.gather(*self.calls, return_exceptions=True), timeout=HANG_TIMEOUT_SECONDS)


class RefreshDeadlineTests(unittest.IsolatedAsyncioTestCase):
    limit = 1

    async def asyncSetUp(self) -> None:
        for name, value in (
            ("SNAPSHOT_REFRESH_WAIT_SECONDS", USER_WAIT_SECONDS),
            ("BACKGROUND_REFRESH_DEADLINE_SECONDS", REFRESH_DEADLINE_SECONDS),
        ):
            patcher = patch.object(inventory_module, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.appliance = HungAppliance(limit=self.limit)
        self.service = build_service(directory.name, self.appliance)
        registry = Mock()
        registry.get_service.return_value = self.service
        registry.has_system.return_value = True
        settings = Settings(
            systems=[SystemConfig(id=SYSTEM_ID, label="Synthetic SCALE", truenas=TrueNASConfig(platform="scale"))],
            default_system_id=SYSTEM_ID,
        )
        release_service = Mock()
        release_service.snapshot.return_value = {}
        for patcher in (
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "get_settings", return_value=settings),
            patch.object(app_routes, "get_release_status_service", return_value=release_service),
            patch.object(app_routes, "resolve_admin_launch_url", return_value=None),
            patch.object(app_routes, "runtime_warnings_for", return_value=[]),
            patch.object(app_routes.upgrade_notice, "current_notice", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.registry = registry
        self.application = app_main.create_app()
        self.addAsyncCleanup(self.settle)
        # The page has loaded once: the shelf's snapshot and sources are cached.
        await self.service.get_snapshot(force_refresh=True, selected_enclosure_id=SHELF)
        self.assertEqual(self.appliance.reads, 1)

    async def settle(self) -> None:
        await self.appliance.settle()
        tasks = [
            task for task in (
                self.service._source_bundle_refresh_task,
                *self.service._snapshot_refresh_tasks.values(),
                *getattr(self.service, "_background_refresh_workers", {}),
            )
            if task is not None
        ]
        if tasks:
            await asyncio.wait(tasks, timeout=5)

    def expire_snapshot(self) -> None:
        self.service._cache_until[SHELF] = datetime.min.replace(tzinfo=timezone.utc)

    def expire_sources(self) -> None:
        self.service._source_bundle_until = datetime.min.replace(tzinfo=timezone.utc)

    async def start_hung_page_refresh(self) -> None:
        """A stale page read starts the page's own refresh, whose appliance call hangs."""
        self.expire_snapshot()
        self.expire_sources()
        self.appliance.hang_next = True
        await self.service.get_snapshot(selected_enclosure_id=SHELF, allow_stale_cache=True)
        await asyncio.wait_for(self.appliance.hung.wait(), timeout=HANG_TIMEOUT_SECONDS)

    async def start_hung_source_refresh(self) -> None:
        """The page's shared source refresh is running, and its appliance call hangs."""
        self.expire_sources()
        self.appliance.hang_next = True
        self.service._schedule_background_source_bundle_refresh()
        await asyncio.wait_for(self.appliance.hung.wait(), timeout=HANG_TIMEOUT_SECONDS)

    def assert_budget_respected(self) -> None:
        self.assertLessEqual(self.appliance.limiter.peak_active, self.appliance.limiter.limit)


class UserRequestsWaitingOnAHungRefreshTests(RefreshDeadlineTests):
    async def test_twenty_four_concurrent_requests_all_answer_within_the_wait_bound(self) -> None:
        # Long enough that only the user-facing wait bound can answer them.
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
            # Another tab saved a name, so no cached view of the shelf remains
            # and every request below must wait on the hung refresh.
            self.service.invalidate_physical_enclosure_snapshot_cache(reason="test.rename", enclosure_id=SHELF)
            requests = []
            for index in range(24):
                kind = index % 4
                if kind == 0:
                    requests.append(call_app(self.application, "GET", "/", query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}"))
                elif kind == 1:
                    requests.append(call_app(self.application, "GET", "/api/inventory", query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}"))
                elif kind == 2:
                    requests.append(call_app(
                        self.application, "GET", "/api/inventory", query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}&force=true",
                    ))
                else:
                    slot = index // 4
                    revision = editor_revision(self.service, slot)
                    requests.append(call_app(
                        self.application,
                        "POST",
                        f"/api/slots/{slot}/mapping",
                        query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}",
                        body={"expected_revision": revision, "serial": f"SANITIZED-SN-{slot:04d}"},
                    ))
            # The user's Refresh presses (forced reads) join the running
            # refresh instead of answering busy (#1139); the rest stay bounded.
            refreshes = [asyncio.ensure_future(request) for request in requests[2::4]]
            bounded = [request for index, request in enumerate(requests) if index % 4 != 2]
            loop = asyncio.get_running_loop()
            started = loop.time()
            responses = await asyncio.wait_for(asyncio.gather(*bounded), timeout=ANSWER_CEILING_SECONDS)
            elapsed = loop.time() - started

            self.assertLess(elapsed, ANSWER_CEILING_SECONDS)
            for status, headers, content in responses:
                # Nothing cached can stand in, so each answers a clear, retryable busy.
                self.assertEqual(status, 503, content[:300])
                self.assertIn("retry-after", headers)
                self.assertIn("still refreshing", json.loads(content)["detail"])
            # A save whose own pre-write read cannot finish is refused before
            # writing, so it leaves no assignment behind.
            for slot in range(6):
                self.assertIsNone(self.service.mapping_store.get_mapping(SYSTEM_ID, SHELF, slot))
            # Only the hung call reached the appliance; nothing was added behind
            # it, and no joined Refresh started a call of its own meanwhile.
            self.assertEqual(self.appliance.reads, 2)
            self.assertEqual(len(self.appliance.calls), 2)
            self.assertFalse(any(refresh.done() for refresh in refreshes), "a Refresh did not join the running refresh")

            # Once the appliance answers, every joined Refresh gets a fresh view.
            self.appliance.answer.set()
            refreshed = await asyncio.wait_for(asyncio.gather(*refreshes), timeout=ANSWER_CEILING_SECONDS)
        for status, _headers, content in refreshed:
            self.assertEqual(status, 200, content[:300])
        # Concurrent forced reads still take turns, at most one read each, as
        # before #1126; joining adds none and the budget holds.
        self.assertLessEqual(self.appliance.reads, 2 + len(refreshes))
        self.assertEqual(self.appliance.limiter.active, 0)
        self.assert_budget_respected()

    async def test_bay_assignment_save_answers_within_the_bound(self) -> None:
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            # As after a locate press: the page's sources are being re-read and
            # that call hangs, while the shelf's snapshot is still current.
            await self.start_hung_source_refresh()
            revision = editor_revision(self.service, 0)
            status, headers, content = await asyncio.wait_for(call_app(
                self.application,
                "POST",
                "/api/slots/0/mapping",
                query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}",
                body={
                    "expected_revision": revision,
                    "serial": "SANITIZED-SN-0100",
                    "notes": "synthetic",
                    "clear_identify_after_save": False,
                },
            ), timeout=ANSWER_CEILING_SECONDS)

            # The assignment is stored, so the save reports success and says the
            # bay view shown is from before the save rather than answering busy.
            self.assertEqual(status, 200, content[:400])
            self.assertNotIn("retry-after", headers)
            payload = json.loads(content)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["mapping"]["serial"], "SANITIZED-SN-0100")
            self.assertIn("Saved the bay assignment.", payload["warning"])
            self.assertIn("refresh has not finished", payload["warning"])
            self.assertIn(payload["warning"], payload["snapshot"]["warnings"])
            self.assertEqual(self.service.mapping_store.get_mapping(SYSTEM_ID, SHELF, 0).serial, "SANITIZED-SN-0100")
            # The readback added no appliance call behind the hung one.
            self.assertEqual(self.appliance.reads, 2)
            self.assert_budget_respected()

        # Once the appliance answers, a fresh read shows the stored assignment.
        await self.settle()
        snapshot = await self.service.get_snapshot(force_refresh=True, selected_enclosure_id=SHELF)
        bay = next(slot for slot in snapshot.slots if slot.slot == 0)
        self.assertEqual(bay.serial, "SANITIZED-SN-0100")
        self.assertEqual(self.appliance.limiter.active, 0)
        self.assert_budget_respected()

    async def test_bay_assignment_clear_answers_within_the_bound(self) -> None:
        revision = editor_revision(self.service, 0)
        status, _headers, content = await call_app(
            self.application,
            "POST",
            "/api/slots/0/mapping",
            query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}",
            body={"expected_revision": revision, "serial": "SANITIZED-SN-0101"},
        )
        self.assertEqual(status, 200, content[:400])
        reads = self.appliance.reads
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_source_refresh()
            clear_revision = editor_revision(self.service, 0, clear=True)
            status, headers, content = await asyncio.wait_for(call_app(
                self.application,
                "DELETE",
                "/api/slots/0/mapping",
                query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}&expected_revision={clear_revision}",
            ), timeout=ANSWER_CEILING_SECONDS)

        self.assertEqual(status, 200, content[:400])
        self.assertNotIn("retry-after", headers)
        payload = json.loads(content)
        self.assertTrue(payload["ok"])
        self.assertIn("Cleared the bay assignment.", payload["warning"])
        self.assertIn(payload["warning"], payload["snapshot"]["warnings"])
        self.assertIsNone(self.service.mapping_store.get_mapping(SYSTEM_ID, SHELF, 0))
        self.assertEqual(self.appliance.reads, reads + 1)
        self.assert_budget_respected()

    async def test_stale_read_names_the_unfinished_refresh(self) -> None:
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
            # Past the user wait bound the cached view is still served, and says so.
            await asyncio.sleep(USER_WAIT_SECONDS * 1.5)
            status, _headers, content = await asyncio.wait_for(
                call_app(self.application, "GET", "/api/inventory", query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}"),
                timeout=ANSWER_CEILING_SECONDS,
            )
        self.assertEqual(status, 200, content[:300])
        warnings = json.loads(content)["warnings"]
        self.assertTrue(any("inventory refresh" in warning and "read at" in warning for warning in warnings), warnings)
        self.assertEqual(self.appliance.reads, 2)


class UserRefreshDuringARunningRefreshTests(RefreshDeadlineTests):
    """A Refresh pressed while the page's own refresh runs joins it (#1139).

    The running refresh is longer than the user wait bound. Before #1139 the
    forced read answered 503 "still refreshing" at that bound and the page
    showed "Refresh failed".
    """

    async def assert_refresh_joins_the_running_refresh(self, path: str) -> None:
        published_before = self.service._snapshot_published_sequence[SHELF]
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
            pressed_at = datetime.now(timezone.utc)
            refresh = asyncio.ensure_future(call_app(
                self.application, "GET", path, query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}&force=true",
            ))
            # Well past the user wait bound, the Refresh is still waiting for
            # the running refresh rather than answering busy.
            await asyncio.sleep(USER_WAIT_SECONDS * 3)
            self.assertFalse(refresh.done(), refresh.result()[2][:300] if refresh.done() else "")
            # It started no appliance call of its own while that one runs.
            self.assertEqual(len(self.appliance.calls), 2)

            # A page read meanwhile still answers at once from the cached view.
            # (A bay-assignment save meanwhile joins as well, #1141; see
            # MappingWriteDuringARunningRefreshTests.)
            status, _headers, content = await asyncio.wait_for(call_app(
                self.application, "GET", "/api/inventory", query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}",
            ), timeout=ANSWER_CEILING_SECONDS)
            self.assertEqual(status, 200, content[:300])
            self.assertFalse(refresh.done(), refresh.result()[2][:300] if refresh.done() else "")

            # The running refresh finishes; the Refresh answers with a view read
            # after it was pressed, and no error.
            self.appliance.answer.set()
            status, headers, content = await asyncio.wait_for(refresh, timeout=ANSWER_CEILING_SECONDS)
        self.assertEqual(status, 200, content[:300])
        self.assertNotIn("retry-after", headers)
        self.assertNotEqual(json.loads(content).get("ok"), False, content[:300])
        current = self.service._cache[SHELF]
        self.assertGreater(self.service._snapshot_published_sequence[SHELF], published_before)
        self.assertGreaterEqual(current.last_updated.replace(tzinfo=current.last_updated.tzinfo or timezone.utc), pressed_at)
        self.assertIn(LATE_MARKER, current.warnings)
        # Only the setup and the running refresh read the appliance.
        await self.settle()
        self.assertEqual(self.appliance.reads, 2)
        self.assertEqual(self.appliance.limiter.active, 0)
        self.assert_budget_respected()

    async def test_inventory_refresh_joins_a_refresh_longer_than_the_wait_bound(self) -> None:
        await self.assert_refresh_joins_the_running_refresh("/api/inventory")

    async def test_sas_fabric_refresh_joins_a_refresh_longer_than_the_wait_bound(self) -> None:
        await self.assert_refresh_joins_the_running_refresh("/api/sas-fabric")

    async def test_storage_view_refresh_joins_a_refresh_longer_than_the_wait_bound(self) -> None:
        await self.assert_refresh_joins_the_running_refresh("/api/storage-views")

    async def test_refresh_still_fails_when_the_running_refresh_misses_its_deadline(self) -> None:
        # The running refresh's read cannot stop and outlives the deadline.
        self.appliance.ignore_cancellation = True
        loop = asyncio.get_running_loop()
        with self.assertLogs(inventory_module.logger, "WARNING") as logs:
            await self.start_hung_page_refresh()
            started = loop.time()
            status, headers, content = await asyncio.wait_for(call_app(
                self.application, "GET", "/api/inventory",
                query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}&force=true",
            ), timeout=REFRESH_DEADLINE_SECONDS + ANSWER_CEILING_SECONDS)
            elapsed = loop.time() - started
        self.assertTrue(any("did not finish" in line for line in logs.output), logs.output)
        # A real failure is still reported, retryably, once the deadline passes.
        self.assertEqual(status, 503, content[:300])
        self.assertIn("retry-after", headers)
        self.assertLess(elapsed, REFRESH_DEADLINE_SECONDS + ANSWER_CEILING_SECONDS)
        self.assertEqual(len(self.appliance.calls), 2)
        self.assert_budget_respected()

    async def test_refresh_does_not_wait_on_a_refresh_already_past_its_deadline(self) -> None:
        # Joining is bounded by the running refresh's own deadline. One that
        # was abandoned but cannot stop yet is not waited on past the short
        # bound, even if the configured deadline is now much longer.
        self.appliance.ignore_cancellation = True
        with self.assertLogs(inventory_module.logger, "WARNING"):
            await self.start_hung_page_refresh()
            await wait_for_condition(
                lambda: self.service._background_refresh_abandoned_at is not None,
                timeout=REFRESH_DEADLINE_SECONDS + ANSWER_CEILING_SECONDS,
            )
        self.assertTrue(self.service._background_refresh_workers, "the abandoned read should still be running")
        loop = asyncio.get_running_loop()
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            started = loop.time()
            status, headers, _content = await asyncio.wait_for(call_app(
                self.application, "GET", "/api/inventory",
                query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}&force=true",
            ), timeout=ANSWER_CEILING_SECONDS)
        self.assertEqual(status, 503)
        self.assertIn("retry-after", headers)
        self.assertLess(loop.time() - started, ANSWER_CEILING_SECONDS)
        self.assertEqual(len(self.appliance.calls), 2)

    async def test_refresh_joins_for_at_most_one_refresh_deadline_in_total(self) -> None:
        # However late the running refresh's own deadline, a Refresh waits at
        # most BACKGROUND_REFRESH_DEADLINE_SECONDS from its first wait, so
        # successive refreshes cannot keep it waiting.
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
        loop = asyncio.get_running_loop()
        started = loop.time()
        status, headers, _content = await asyncio.wait_for(call_app(
            self.application, "GET", "/api/inventory",
            query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}&force=true",
        ), timeout=ANSWER_CEILING_SECONDS)
        elapsed = loop.time() - started
        self.assertEqual(status, 503)
        self.assertIn("retry-after", headers)
        # Joined past the short bound, then stopped at the total cap.
        self.assertGreaterEqual(elapsed, USER_WAIT_SECONDS)
        self.assertLess(elapsed, ANSWER_CEILING_SECONDS)
        self.assertEqual(len(self.appliance.calls), 2)


class JoinedRefreshOutcomeTests(RefreshDeadlineTests):
    async def test_refresh_lock_wait_uses_the_short_floor_but_not_past_the_total_cap(self) -> None:
        loop = asyncio.get_running_loop()
        # Capture the timer armed at acquisition, without waiting five minutes.
        for user, remaining, cap_left, expected in (
            (True, 1, 300, 5), (True, 17, 300, 17), (True, 1, 2, 2),
            (True, 500, 300, 300), (False, 1, 300, 5), (False, 17, 300, 5),
        ):
            with self.subTest(user=user, remaining=remaining, cap_left=cap_left):
                now = loop.time()
                ticket = inventory_module._BackgroundRefreshTicket(deadline=now + remaining)
                with (patch.dict(self.service._background_refresh_workers, {asyncio.current_task(): ticket}),
                      patch.object(inventory_module, "SNAPSHOT_REFRESH_WAIT_SECONDS", 5),
                      inventory_module.user_refresh(user), patch.object(loop, "time", return_value=now),
                      patch.object(loop, "call_at", wraps=loop.call_at) as arm):
                    budget = inventory_module._snapshot_wait_budget.get()
                    assert budget is not None
                    budget.join_until = now + cap_left
                    async with self.service._wait_for_snapshot_state(asyncio.Lock()):
                        self.assertEqual(arm.call_args.args[0], now + expected)

    async def test_near_deadline_refresh_can_receive_the_workers_publication(self) -> None:
        await self.start_hung_page_refresh()
        worker = self.service._snapshot_refresh_tasks[SHELF]
        # Model the last turn before retirement. Its publication is ready to
        # finish, but the waiting request will need more than that one turn.
        self.service._background_refresh_workers[worker].deadline = asyncio.get_running_loop().time()
        asyncio.get_running_loop().call_soon(self.appliance.answer.set)
        async with asyncio.timeout(ANSWER_CEILING_SECONDS):
            with inventory_module.user_refresh():
                snapshot = await self.service.get_snapshot(force_refresh=True, selected_enclosure_id=SHELF)
        self.assertIn(LATE_MARKER, snapshot.warnings)
        self.assertEqual(self.appliance.reads, 2)

    async def joined_response(self, release):
        request = asyncio.create_task(call_app(
            self.application, "GET", "/api/inventory", query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}&force=true",
        ))
        try:
            await wait_for_condition(lambda: self.service._snapshot_activity.get(SHELF), timeout=HANG_TIMEOUT_SECONDS)
        finally:
            release.set()
        status, headers, body = await asyncio.wait_for(request, timeout=HANG_TIMEOUT_SECONDS)
        self.assertEqual((status, headers.get("retry-after")), (503, "2"), body[:300])
        return json.loads(body)["detail"]

    async def test_join_reports_failed_source_instead_of_a_running_refresh(self) -> None:
        release = asyncio.Event()

        async def fail_source():
            await asyncio.wait_for(release.wait(), timeout=HANG_TIMEOUT_SECONDS)
            raise ConnectionError("synthetic failure")

        with (patch.object(self.service, "_collect_inventory_source_bundle", side_effect=fail_source),
              patch.object(self.service, "_observe_background_snapshot_refresh") as observe,
              self.assertLogs(inventory_module.logger, "ERROR")):
            self.service._schedule_background_snapshot_refresh(SHELF)
            detail = await self.joined_response(release)
        observe.assert_called_once_with("source-unavailable", "source-refresh-failed")
        self.assertIn("refresh failed", detail)
        self.assertNotIn("synthetic failure", detail)

    async def test_join_reports_export_layout_that_published_no_snapshot(self) -> None:
        release = asyncio.Event()

        async def read_layout():
            await asyncio.wait_for(release.wait(), timeout=HANG_TIMEOUT_SECONDS)

        self.service._schedule_background_snapshot_refresh(SHELF, read_layout=read_layout)
        self.assertIn("produced no snapshot", await self.joined_response(release))

    async def test_failed_join_after_a_write_still_acknowledges_the_stored_change(self) -> None:
        service = AsyncMock()
        service.get_snapshot.side_effect = inventory_module.SnapshotRefreshResultUnavailable(inventory_module.SnapshotRefreshOutcome.FAILED)

        async def readback(fallback):
            return await route_support.readback_after_write(
                service, enclosure_id=SHELF, force_refresh=None, change="Restored the bay assignments.", fallback=fallback,
            )

        view, warning = await readback(self.service._cache[SHELF])
        assert warning is not None
        self.assertIn("Restored the bay assignments. The inventory refresh failed", warning)
        self.assertIn("from before this change", warning)
        self.assertEqual(view.warnings[0], warning)
        with self.assertRaises(route_support.HTTPException) as refused:
            await readback(None)
        self.assertEqual((refused.exception.status_code, refused.exception.headers), (503, {"Retry-After": "2"}))
        self.assertIn("Restored the bay assignments. The inventory refresh failed", refused.exception.detail)

    async def test_worker_source_wait_timeout_is_logged_and_counted_as_busy(self) -> None:
        await self.start_hung_source_refresh()
        source = self.service._source_bundle_refresh_task
        self.service._background_refresh_workers[source].deadline = asyncio.get_running_loop().time()
        with (patch.object(self.service, "_observe_background_snapshot_refresh") as observe,
              self.assertLogs(inventory_module.logger, "ERROR") as logs):
            self.service._schedule_background_snapshot_refresh(SHELF)
            await asyncio.wait_for(self.service._snapshot_refresh_tasks[SHELF], timeout=HANG_TIMEOUT_SECONDS)
        observe.assert_called_once_with("busy", "wait-timeout")
        self.assertIn("Background snapshot refresh failed (reason=wait-timeout).", logs.records[0].getMessage())
        self.assertFalse(source.done(), "a wait timeout must not cancel the source")


class MappingWriteDuringARunningRefreshTests(RefreshDeadlineTests):
    """A bay-assignment save or clear during a slow page refresh joins it (#1141).

    The shelf's cached view is present but expired, so the write's strict
    pre-write read waits for the running refresh. Since #1126 it answered 503
    "still refreshing" at the short user bound, before writing; before #1126 it
    waited and the write succeeded. It now joins the running refresh like a
    user Refresh (#1139), within that refresh's deadline and the same total cap,
    then validates against the view the refresh published.
    """

    def save(self, slot: int, serial: str, revision: str | None = None):
        if revision is None:
            revision = editor_revision(self.service, slot)
        return asyncio.ensure_future(call_app(
            self.application,
            "POST",
            f"/api/slots/{slot}/mapping",
            query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}",
            body={"expected_revision": revision, "serial": serial, "clear_identify_after_save": False},
        ))

    def stored_serial(self, slot: int) -> str | None:
        mapping = self.service.mapping_store.get_mapping(SYSTEM_ID, SHELF, slot)
        return None if mapping is None else mapping.serial

    async def test_save_with_an_expired_view_joins_a_slow_refresh_and_is_stored(self) -> None:
        published_before = self.service._snapshot_published_sequence[SHELF]
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
            self.assertIn(SHELF, self.service._cache, "the expired view should still be cached")
            save = self.save(0, "SANITIZED-SN-0300")
            # Well past the user wait bound the save is waiting for the running
            # refresh, has written nothing and started no appliance call.
            await asyncio.sleep(USER_WAIT_SECONDS * 3)
            self.assertFalse(save.done(), save.result()[2][:300] if save.done() else "")
            self.assertIsNone(self.stored_serial(0))
            self.assertEqual(len(self.appliance.calls), 2)

            self.appliance.answer.set()
            status, headers, content = await asyncio.wait_for(save, timeout=ANSWER_CEILING_SECONDS)
        self.assertEqual(status, 200, content[:400])
        self.assertNotIn("retry-after", headers)
        payload = json.loads(content)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["mapping"]["serial"], "SANITIZED-SN-0300")
        self.assertEqual(self.stored_serial(0), "SANITIZED-SN-0300")
        # The save validated against the view the running refresh published,
        # and its readback shows the stored assignment.
        self.assertGreater(self.service._snapshot_published_sequence[SHELF], published_before)
        bay = next(slot for slot in payload["snapshot"]["slots"] if slot["slot"] == 0)
        self.assertEqual(bay["serial"], "SANITIZED-SN-0300")
        # Setup and the running refresh only. Rebuild the saved view from
        # the sources that the pre-write read just joined.
        await self.settle()
        self.assertEqual(self.appliance.reads, 2)
        self.assertEqual(self.appliance.limiter.active, 0)
        self.assert_budget_respected()

    async def test_clear_with_an_expired_view_joins_a_slow_refresh(self) -> None:
        status, _headers, content = await self.save(0, "SANITIZED-SN-0301")
        self.assertEqual(status, 200, content[:400])
        reads = self.appliance.reads
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
            revision = editor_revision(self.service, 0, clear=True)
            clear = asyncio.ensure_future(call_app(
                self.application,
                "DELETE",
                "/api/slots/0/mapping",
                query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}&expected_revision={revision}",
            ))
            await asyncio.sleep(USER_WAIT_SECONDS * 3)
            self.assertFalse(clear.done(), clear.result()[2][:300] if clear.done() else "")
            self.assertEqual(self.stored_serial(0), "SANITIZED-SN-0301")
            self.assertEqual(len(self.appliance.calls), reads + 1)

            self.appliance.answer.set()
            status, headers, content = await asyncio.wait_for(clear, timeout=ANSWER_CEILING_SECONDS)
        self.assertEqual(status, 200, content[:400])
        self.assertNotIn("retry-after", headers)
        self.assertTrue(json.loads(content)["ok"])
        self.assertIsNone(self.stored_serial(0))
        await self.settle()
        # Clearing the local mapping needs only the running refresh.
        self.assertEqual(self.appliance.reads, reads + 1)
        self.assertEqual(self.appliance.limiter.active, 0)
        self.assert_budget_respected()

    async def test_save_still_fails_retryably_when_the_running_refresh_misses_its_deadline(self) -> None:
        # The running refresh's read cannot stop and outlives its deadline.
        self.appliance.ignore_cancellation = True
        loop = asyncio.get_running_loop()
        with self.assertLogs(inventory_module.logger, "WARNING") as logs:
            await self.start_hung_page_refresh()
            started = loop.time()
            status, headers, content = await asyncio.wait_for(
                self.save(0, "SANITIZED-SN-0302"), timeout=REFRESH_DEADLINE_SECONDS + ANSWER_CEILING_SECONDS,
            )
            elapsed = loop.time() - started
        self.assertTrue(any("did not finish" in line for line in logs.output), logs.output)
        self.assertEqual(status, 503, content[:300])
        self.assertIn("retry-after", headers)
        self.assertIn("still refreshing", json.loads(content)["detail"])
        self.assertLess(elapsed, REFRESH_DEADLINE_SECONDS + ANSWER_CEILING_SECONDS)
        # Refused before writing, and no call of its own.
        self.assertIsNone(self.stored_serial(0))
        self.assertEqual(len(self.appliance.calls), 2)
        self.assert_budget_respected()

    async def abandon_the_running_refresh(self) -> None:
        # The running refresh's read cannot stop; it is abandoned at its
        # deadline and is still unwinding afterwards.
        self.appliance.ignore_cancellation = True
        with self.assertLogs(inventory_module.logger, "WARNING"):
            await self.start_hung_page_refresh()
            await wait_for_condition(
                lambda: self.service._background_refresh_abandoned_at is not None,
                timeout=REFRESH_DEADLINE_SECONDS + ANSWER_CEILING_SECONDS,
            )
        self.assertTrue(self.service._background_refresh_workers, "the abandoned read should still be running")

    async def test_pre_write_read_does_not_wait_on_a_refresh_already_past_its_deadline(self) -> None:
        # Called on the service so that only the pre-write read runs: it does
        # not wait past the short bound on an abandoned refresh, even with a
        # much longer configured deadline, and nothing is written.
        await self.abandon_the_running_refresh()
        loop = asyncio.get_running_loop()
        revision = editor_revision(self.service, 0)
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            started = loop.time()
            with self.assertRaises(inventory_module.SnapshotRefreshWaitTimeout):
                await asyncio.wait_for(self.service.save_mapping(
                    0,
                    {"serial": "SANITIZED-SN-0303"},
                    selected_enclosure_id=SHELF,
                    expected_revision=revision,
                    invalidate_snapshot=False,
                ), timeout=ANSWER_CEILING_SECONDS)
            with self.assertRaises(inventory_module.SnapshotRefreshWaitTimeout):
                await asyncio.wait_for(self.service.clear_mapping(
                    0,
                    selected_enclosure_id=SHELF,
                    expected_revision=editor_revision(self.service, 0, clear=True),
                    invalidate_snapshot=False,
                ), timeout=ANSWER_CEILING_SECONDS)
        self.assertLess(loop.time() - started, ANSWER_CEILING_SECONDS)
        self.assertIsNone(self.stored_serial(0))
        self.assertEqual(len(self.appliance.calls), 2)

    async def test_save_after_an_abandoned_refresh_waits_at_most_for_the_next_refresh_deadline(self) -> None:
        # Through the route, the bay check reads the expired view and starts
        # the page's next refresh. That refresh is not abandoned, so the save
        # joins it, but only until its own deadline: its appliance call
        # cannot get a permit while the abandoned call holds the only one.
        await self.abandon_the_running_refresh()
        loop = asyncio.get_running_loop()
        with self.assertLogs(inventory_module.logger, "WARNING"):
            started = loop.time()
            status, headers, content = await asyncio.wait_for(
                self.save(0, "SANITIZED-SN-0307"), timeout=REFRESH_DEADLINE_SECONDS + ANSWER_CEILING_SECONDS,
            )
            elapsed = loop.time() - started
        self.assertEqual(status, 503, content[:300])
        self.assertIn("retry-after", headers)
        self.assertLess(elapsed, REFRESH_DEADLINE_SECONDS + ANSWER_CEILING_SECONDS)
        self.assertIsNone(self.stored_serial(0))
        # Only the abandoned call holds a permit; nothing overlapped it.
        self.assertEqual(self.appliance.limiter.active, 1)
        self.assert_budget_respected()

    async def test_save_joins_for_at_most_one_refresh_deadline_in_total(self) -> None:
        # The running refresh's own deadline is far away; the save still stops
        # at BACKGROUND_REFRESH_DEADLINE_SECONDS from its first wait.
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
        loop = asyncio.get_running_loop()
        started = loop.time()
        status, headers, _content = await asyncio.wait_for(
            self.save(0, "SANITIZED-SN-0304"), timeout=ANSWER_CEILING_SECONDS,
        )
        elapsed = loop.time() - started
        self.assertEqual(status, 503)
        self.assertIn("retry-after", headers)
        self.assertGreaterEqual(elapsed, USER_WAIT_SECONDS)
        self.assertLess(elapsed, ANSWER_CEILING_SECONDS)
        self.assertIsNone(self.stored_serial(0))
        self.assertEqual(len(self.appliance.calls), 2)

    async def test_save_from_a_superseded_view_is_still_refused_after_joining(self) -> None:
        # The editor read the bay at revision r0; while its save waits on the
        # running refresh, another tab stores a different assignment.
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
            save = self.save(0, "SANITIZED-SN-0305", revision=editor_revision(self.service, 0))
            await asyncio.sleep(USER_WAIT_SECONDS * 2)
            self.assertFalse(save.done())
            self.service.mapping_store.save_mapping(
                ManualMapping(system_id=SYSTEM_ID, slot=0, enclosure_id=SHELF, serial="SANITIZED-SN-0306"),
                expected_revision=self.service.mapping_store.save_revision(SYSTEM_ID, SHELF, 0),
            )
            self.appliance.answer.set()
            status, _headers, content = await asyncio.wait_for(save, timeout=ANSWER_CEILING_SECONDS)
        # Joining does not weaken the write's own check (#1121): the editor's
        # superseded view is refused and the other tab's assignment stays.
        self.assertEqual(status, 409, content[:300])
        # The disk did not change, so the refusal names the assignment change.
        self.assertEqual(json.loads(content)["error"], "mapping_revision_conflict")
        self.assertEqual(self.stored_serial(0), "SANITIZED-SN-0306")
        await self.settle()
        self.assertEqual(self.appliance.reads, 2)
        self.assert_budget_respected()

    async def test_concurrent_saves_and_refreshes_join_without_adding_appliance_calls(self) -> None:
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
            # Four tabs save different bays from the same view of the shelf,
            # while two more press Refresh.
            revision = editor_revision(self.service, 0)
            saves = [self.save(slot, f"SANITIZED-SN-{310 + slot:04d}", revision=revision) for slot in range(4)]
            refreshes = [
                asyncio.ensure_future(call_app(
                    self.application, "GET", "/api/inventory",
                    query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}&force=true",
                ))
                for _ in range(2)
            ]
            await asyncio.sleep(USER_WAIT_SECONDS * 3)
            self.assertFalse(any(request.done() for request in saves + refreshes), "a request did not join")
            # Joining adds no appliance call while the running one is held.
            self.assertEqual(len(self.appliance.calls), 2)
            self.assertEqual(self.appliance.limiter.active, 1)
            for slot in range(4):
                self.assertIsNone(self.stored_serial(slot))

            self.appliance.answer.set()
            saved = await asyncio.wait_for(asyncio.gather(*saves), timeout=ANSWER_CEILING_SECONDS * 2)
            refreshed = await asyncio.wait_for(asyncio.gather(*refreshes), timeout=ANSWER_CEILING_SECONDS * 2)
        for status, _headers, content in refreshed:
            self.assertEqual(status, 200, content[:300])
        # The saves share one scope revision, so exactly one is stored. The
        # others were based on a view the first one superseded and are
        # refused before writing, as without a running refresh (#1121).
        stored = [slot for slot in range(4) if self.stored_serial(slot) is not None]
        self.assertEqual(len(stored), 1, [response[:1] for response in saved])
        for slot, (status, headers, content) in enumerate(saved):
            if slot in stored:
                self.assertEqual(status, 200, content[:300])
                self.assertEqual(self.stored_serial(slot), f"SANITIZED-SN-{310 + slot:04d}")
            else:
                self.assertIn(status, (409, 503), content[:300])
                if status == 503:
                    self.assertIn("retry-after", headers)
        await self.settle()
        # The saves and their readback use the same sources as the refreshes.
        self.assertLessEqual(self.appliance.reads, 2 + len(refreshes))
        self.assertEqual(self.appliance.limiter.active, 0)
        self.assert_budget_respected()


class BayDiskSwapTests(RefreshDeadlineTests):
    """Bay 0 holds disk A until a test puts disk B at the same device name."""

    DISK_A = "SANITIZED-SN-0400"
    DISK_B = "SANITIZED-SN-0401"

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.disk_serial = self.DISK_A
        plain_bundle = self.appliance.bundle

        def bundle_with_a_disk(*, late: bool = False) -> inventory_module.InventorySourceBundle:
            # Raw appliance rows only: the build itself decides which disk sits
            # in bay 0, as for a real disk swap at the same device name.
            result = plain_bundle(late=late)
            result.raw_data.disks = [
                {"name": "da0", "serial": self.disk_serial, "model": "Synthetic disk", "size": 1_000_000_000},
            ]
            return result

        self.appliance.bundle = bundle_with_a_disk

    async def open_editor(self, *, saved_notes: str | None = None):
        """The page reads the bay with disk A in it, as the editor shows it."""
        if saved_notes is not None:
            self.service.mapping_store.save_mapping(
                ManualMapping(system_id=SYSTEM_ID, enclosure_id=SHELF, slot=0, notes=saved_notes),
            )
        snapshot = await self.service.get_snapshot(force_refresh=True, selected_enclosure_id=SHELF)
        bay = next(slot for slot in snapshot.slots if slot.slot == 0)
        self.assertEqual(bay.serial, self.DISK_A)
        return bay

    async def write_while_the_running_refresh_reads(self, write, *, release_after: float, serial: str):
        """Send the write while the page's refresh is held, then let it read `serial`."""
        # Each round holds a fresh appliance call.
        self.appliance.answer.clear()
        self.appliance.hung.clear()
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
            request = write()
            await asyncio.sleep(release_after)
            if release_after > USER_WAIT_SECONDS:
                self.assertFalse(request.done(), request.result()[2][:300] if request.done() else "")
            self.disk_serial = serial
            self.appliance.answer.set()
            response = await asyncio.wait_for(request, timeout=ANSWER_CEILING_SECONDS)
        await self.settle()
        return response

    def cached_bay(self):
        return next(slot for slot in self.service._cache[SHELF].slots if slot.slot == 0)


class MappingWriteAfterTheBayDiskChangedTests(BayDiskSwapTests):
    """A bay-assignment write is bound to the disk its editor showed (#1141).

    The editor's save and clear revisions carry the identity of the disk that
    was in the bay. When the write's pre-write read, joined to a running
    refresh or not, finds another disk in that bay, the write is refused with a
    409 that says so and nothing is stored, although no other tab changed the
    saved assignments. Before, the old disk's serial and notes were stored onto
    the bay, or its notes cleared, against the new disk.
    """

    SAVE_DETAIL = "The disk in this bay changed. Reload to see it, then save again."
    CLEAR_DETAIL = "The disk in this bay changed. Reload to see it, then clear again."

    def save_from(self, bay):
        return asyncio.ensure_future(call_app(
            self.application,
            "POST",
            "/api/slots/0/mapping",
            query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}",
            body={
                "expected_revision": bay.mapping_revision,
                "serial": bay.serial,
                "device_name": bay.device_name,
                "notes": "edited against disk A",
                "clear_identify_after_save": False,
            },
        ))

    def clear_from(self, bay):
        return asyncio.ensure_future(call_app(
            self.application,
            "DELETE",
            "/api/slots/0/mapping",
            query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}&expected_revision={bay.mapping_clear_revision}",
        ))

    def assert_disk_change_refused(self, response, detail: str) -> None:
        status, headers, content = response
        self.assertEqual(status, 409, content[:400])
        self.assertNotIn("retry-after", headers)
        payload = json.loads(content)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "mapping_disk_changed")
        self.assertEqual(payload["detail"], detail)
        # The refusing read published disk B; the bay shows it, not A's draft.
        self.assertEqual(self.cached_bay().serial, self.DISK_B)

    async def test_save_is_refused_when_the_joined_refresh_finds_another_disk(self) -> None:
        bay = await self.open_editor()
        response = await self.write_while_the_running_refresh_reads(
            lambda: self.save_from(bay), release_after=USER_WAIT_SECONDS * 3, serial=self.DISK_B,
        )
        self.assert_disk_change_refused(response, self.SAVE_DETAIL)
        self.assertIsNone(self.service.mapping_store.get_mapping(SYSTEM_ID, SHELF, 0))
        self.assertIsNone(self.cached_bay().notes)

    async def test_save_is_refused_when_a_short_wait_finds_another_disk(self) -> None:
        # Inherited before #1142: within the short bound the same stale save
        # was stored as well.
        bay = await self.open_editor()
        response = await self.write_while_the_running_refresh_reads(
            lambda: self.save_from(bay), release_after=0.05, serial=self.DISK_B,
        )
        self.assert_disk_change_refused(response, self.SAVE_DETAIL)
        self.assertIsNone(self.service.mapping_store.get_mapping(SYSTEM_ID, SHELF, 0))

    async def test_save_is_refused_when_an_earlier_refresh_already_replaced_the_disk(self) -> None:
        # The editor stayed open on disk A while a refresh published disk B;
        # the save's pre-write read reuses that current view without waiting.
        bay = await self.open_editor()
        self.disk_serial = self.DISK_B
        await self.service.get_snapshot(force_refresh=True, selected_enclosure_id=SHELF)
        reads = self.appliance.reads
        response = await asyncio.wait_for(self.save_from(bay), timeout=ANSWER_CEILING_SECONDS)
        self.assert_disk_change_refused(response, self.SAVE_DETAIL)
        self.assertIsNone(self.service.mapping_store.get_mapping(SYSTEM_ID, SHELF, 0))
        self.assertEqual(self.appliance.reads, reads)

    async def test_clear_is_refused_when_the_joined_refresh_finds_another_disk(self) -> None:
        bay = await self.open_editor(saved_notes="SANITIZED notes for disk A")
        response = await self.write_while_the_running_refresh_reads(
            lambda: self.clear_from(bay), release_after=USER_WAIT_SECONDS * 3, serial=self.DISK_B,
        )
        self.assert_disk_change_refused(response, self.CLEAR_DETAIL)
        self.assertEqual(
            self.service.mapping_store.get_mapping(SYSTEM_ID, SHELF, 0).notes, "SANITIZED notes for disk A",
        )

    async def test_clear_is_refused_when_a_short_wait_finds_another_disk(self) -> None:
        bay = await self.open_editor(saved_notes="SANITIZED notes for disk A")
        response = await self.write_while_the_running_refresh_reads(
            lambda: self.clear_from(bay), release_after=0.05, serial=self.DISK_B,
        )
        self.assert_disk_change_refused(response, self.CLEAR_DETAIL)
        self.assertEqual(
            self.service.mapping_store.get_mapping(SYSTEM_ID, SHELF, 0).notes, "SANITIZED notes for disk A",
        )

    async def test_save_and_clear_against_the_same_disk_after_a_joined_refresh_are_stored(self) -> None:
        bay = await self.open_editor()
        status, _headers, content = await self.write_while_the_running_refresh_reads(
            lambda: self.save_from(bay), release_after=USER_WAIT_SECONDS * 3, serial=self.DISK_A,
        )
        self.assertEqual(status, 200, content[:400])
        stored = self.service.mapping_store.get_mapping(SYSTEM_ID, SHELF, 0)
        self.assertEqual((stored.serial, stored.notes), (self.DISK_A, "edited against disk A"))

        bay = next(slot for slot in json.loads(content)["snapshot"]["slots"] if slot["slot"] == 0)
        self.assertEqual(bay["serial"], self.DISK_A)
        clear_revision = bay["mapping_clear_revision"]
        status, _headers, content = await self.write_while_the_running_refresh_reads(
            lambda: asyncio.ensure_future(call_app(
                self.application,
                "DELETE",
                "/api/slots/0/mapping",
                query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}&expected_revision={clear_revision}",
            )),
            release_after=USER_WAIT_SECONDS * 3,
            serial=self.DISK_A,
        )
        self.assertEqual(status, 200, content[:400])
        self.assertIsNone(self.service.mapping_store.get_mapping(SYSTEM_ID, SHELF, 0))

    async def test_a_disk_change_and_an_assignment_change_differ_in_the_editor_revision(self) -> None:
        # Swapping the disk changes the bay's save and clear revisions although
        # nothing in the assignment store changed.
        bay_a = await self.open_editor()
        self.disk_serial = self.DISK_B
        snapshot = await self.service.get_snapshot(force_refresh=True, selected_enclosure_id=SHELF)
        bay_b = next(slot for slot in snapshot.slots if slot.slot == 0)
        self.assertEqual(bay_b.serial, self.DISK_B)
        self.assertNotEqual(bay_a.mapping_revision, bay_b.mapping_revision)
        self.assertNotEqual(bay_a.mapping_clear_revision, bay_b.mapping_clear_revision)
        # Another bay with no disk change keeps its revisions.
        other_a = next(slot for slot in self.service._cache[SHELF].slots if slot.slot == 1)
        self.disk_serial = self.DISK_B
        snapshot = await self.service.get_snapshot(force_refresh=True, selected_enclosure_id=SHELF)
        other_b = next(slot for slot in snapshot.slots if slot.slot == 1)
        self.assertEqual(other_a.mapping_revision, other_b.mapping_revision)


class MappingImportAfterTheBayDiskChangedTests(BayDiskSwapTests):
    """A confirmed restore is bound to the disks its preview saw (#1141).

    The preview records the disk in every bay the restore would write and binds
    them into its import digest. The confirmation makes the same strict
    pre-write read a save makes, joined to a running refresh or not; when any of
    those bays now holds another disk, it is refused with a 409 and nothing is
    written. Before, a preview made while disk A was in the bay restored A's
    assignment onto disk B. A preview made after the swap names the mismatch,
    and confirming it then restores the backup on purpose.
    """

    BAYS_CHANGED_DETAIL = "Bays changed since the preview. Preview the import again."

    def bundle_for(self, slot: int, serial: str, notes: str) -> dict:
        return {
            "schema_version": 1,
            "mappings": [{"system_id": SYSTEM_ID, "enclosure_id": SHELF, "slot": slot, "serial": serial,
                          "device_name": "da0", "notes": notes}],
        }

    async def preview(self, bundle: dict) -> dict:
        status, _headers, content = await asyncio.wait_for(call_app(
            self.application, "POST", "/api/mappings/import/preview",
            query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}", body=bundle,
        ), timeout=ANSWER_CEILING_SECONDS)
        self.assertEqual(status, 200, content[:400])
        return json.loads(content)

    def confirm(self, bundle: dict, preview: dict):
        return asyncio.ensure_future(call_app(
            self.application, "POST", "/api/mappings/import",
            query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}",
            body={"bundle": bundle, "expected_revision": preview["revision"],
                  "import_digest": preview["import_digest"], "confirmed": True},
        ))

    def assert_bays_changed_refused(self, response) -> None:
        status, headers, content = response
        self.assertEqual(status, 409, content[:400])
        self.assertNotIn("retry-after", headers)
        payload = json.loads(content)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "mapping_import_bays_changed")
        self.assertEqual(payload["detail"], self.BAYS_CHANGED_DETAIL)
        self.assertIsNone(self.service.mapping_store.get_mapping(SYSTEM_ID, SHELF, 0))
        self.assertEqual(self.cached_bay().serial, self.DISK_B)

    async def preview_of_disk_a(self) -> tuple[dict, dict]:
        await self.open_editor()
        bundle = self.bundle_for(0, self.DISK_A, "SANITIZED notes for disk A")
        return bundle, await self.preview(bundle)

    async def test_import_is_refused_when_the_joined_refresh_finds_another_disk(self) -> None:
        bundle, preview = await self.preview_of_disk_a()
        response = await self.write_while_the_running_refresh_reads(
            lambda: self.confirm(bundle, preview), release_after=USER_WAIT_SECONDS * 3, serial=self.DISK_B,
        )
        self.assert_bays_changed_refused(response)

    async def test_import_is_refused_when_a_short_wait_finds_another_disk(self) -> None:
        bundle, preview = await self.preview_of_disk_a()
        response = await self.write_while_the_running_refresh_reads(
            lambda: self.confirm(bundle, preview), release_after=0.05, serial=self.DISK_B,
        )
        self.assert_bays_changed_refused(response)

    async def published_disk_b_then_confirm(self, bundle: dict, preview: dict, *, release_after: float):
        # A strict read joins the page's refresh, which publishes disk B before
        # the restore is confirmed; nothing in the assignment store changed.
        self.appliance.answer.clear()
        self.appliance.hung.clear()
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
            strict = asyncio.ensure_future(self.service._get_pre_write_snapshot(SHELF))
            await asyncio.sleep(release_after)
            self.disk_serial = self.DISK_B
            self.appliance.answer.set()
            await asyncio.wait_for(strict, timeout=ANSWER_CEILING_SECONDS)
        await self.settle()
        self.assertEqual(self.cached_bay().serial, self.DISK_B)
        reads = self.appliance.reads
        response = await asyncio.wait_for(self.confirm(bundle, preview), timeout=ANSWER_CEILING_SECONDS)
        return response, reads

    async def test_import_is_refused_after_a_short_refresh_already_published_another_disk(self) -> None:
        bundle, preview = await self.preview_of_disk_a()
        response, _reads = await self.published_disk_b_then_confirm(bundle, preview, release_after=0.05)
        self.assert_bays_changed_refused(response)

    async def test_import_is_refused_after_a_joined_refresh_already_published_another_disk(self) -> None:
        bundle, preview = await self.preview_of_disk_a()
        response, reads = await self.published_disk_b_then_confirm(
            bundle, preview, release_after=USER_WAIT_SECONDS * 3,
        )
        self.assert_bays_changed_refused(response)
        # The confirmation's pre-write read reused the current view.
        self.assertEqual(self.appliance.reads, reads)

    async def test_preview_after_the_swap_names_the_other_disk_and_confirming_restores_the_backup(self) -> None:
        await self.open_editor()
        self.disk_serial = self.DISK_B
        await self.service.get_snapshot(force_refresh=True, selected_enclosure_id=SHELF)
        bundle = self.bundle_for(0, self.DISK_A, "SANITIZED notes for disk A")
        preview = await self.preview(bundle)
        self.assertEqual(preview["disk_warnings"], [{
            "enclosure_id": SHELF, "slot": 0, "field": "serial",
            "backup": self.DISK_A, "current": self.DISK_B,
        }])
        status, _headers, content = await asyncio.wait_for(
            self.confirm(bundle, preview), timeout=ANSWER_CEILING_SECONDS,
        )
        # Restoring historical assignments onto the current disk is the user's choice.
        self.assertEqual(status, 200, content[:400])
        stored = self.service.mapping_store.get_mapping(SYSTEM_ID, SHELF, 0)
        self.assertEqual((stored.serial, stored.notes), (self.DISK_A, "SANITIZED notes for disk A"))

    async def test_import_into_unchanged_bays_after_a_joined_refresh_is_stored(self) -> None:
        bundle, preview = await self.preview_of_disk_a()
        # The backup names the disk that is in the bay: nothing to warn about.
        self.assertEqual(preview.get("disk_warnings"), [])
        status, _headers, content = await self.write_while_the_running_refresh_reads(
            lambda: self.confirm(bundle, preview), release_after=USER_WAIT_SECONDS * 3, serial=self.DISK_A,
        )
        self.assertEqual(status, 200, content[:400])
        stored = self.service.mapping_store.get_mapping(SYSTEM_ID, SHELF, 0)
        self.assertEqual((stored.serial, stored.notes), (self.DISK_A, "SANITIZED notes for disk A"))

    async def test_a_disk_change_in_a_bay_the_import_does_not_write_does_not_refuse_it(self) -> None:
        await self.open_editor()
        bundle = self.bundle_for(1, "SANITIZED-SN-0499", "SANITIZED notes for bay 1")
        preview = await self.preview(bundle)
        status, _headers, content = await self.write_while_the_running_refresh_reads(
            lambda: self.confirm(bundle, preview), release_after=USER_WAIT_SECONDS * 3, serial=self.DISK_B,
        )
        self.assertEqual(status, 200, content[:400])
        self.assertEqual(self.service.mapping_store.get_mapping(SYSTEM_ID, SHELF, 1).serial, "SANITIZED-SN-0499")
        self.assertEqual(self.cached_bay().serial, self.DISK_B)

    async def test_a_restore_that_removes_an_assignment_is_refused_after_the_bay_changed(self) -> None:
        # Removing a bay's assignment is a write to it as well, as a clear is.
        await self.open_editor(saved_notes="SANITIZED notes for disk A")
        bundle = {"schema_version": 1, "mappings": []}
        preview = await self.preview(bundle)
        self.assertEqual([item["slot"] for item in preview["removals"]], [0])
        response = await self.write_while_the_running_refresh_reads(
            lambda: self.confirm(bundle, preview), release_after=USER_WAIT_SECONDS * 3, serial=self.DISK_B,
        )
        status, _headers, content = response
        self.assertEqual(status, 409, content[:400])
        self.assertEqual(json.loads(content)["error"], "mapping_import_bays_changed")
        self.assertEqual(
            self.service.mapping_store.get_mapping(SYSTEM_ID, SHELF, 0).notes, "SANITIZED notes for disk A",
        )


class AbandonedRefreshTests(RefreshDeadlineTests):
    limit = 2

    async def test_refresh_past_its_deadline_is_abandoned_reported_and_the_next_one_runs(self) -> None:
        with self.assertLogs(inventory_module.logger, "WARNING") as logs:
            await self.start_hung_page_refresh()
            self.assertIn(SHELF, self.service._snapshot_refresh_tasks)
            # The refresh is abandoned at its deadline although the call never
            # answers, so neither it nor its source read blocks the next one.
            await wait_for_condition(
                lambda: SHELF not in self.service._snapshot_refresh_tasks
                and self.service._source_bundle_refresh_task is None,
                timeout=HANG_TIMEOUT_SECONDS,
            )
        self.assertTrue(any("did not finish" in line for line in logs.output), logs.output)
        self.assertFalse(self.appliance.answer.is_set())
        # The unanswered call still holds its permit.
        self.assertEqual(self.appliance.limiter.active, 1)

        # Record every refresh the next read starts, so the check does not
        # depend on whether that refresh is still running when the read
        # returns on a loaded host (#1177).
        started: list[tuple[str, asyncio.Task]] = []
        start_background_refresh = self.service._start_background_refresh

        def record_start(label, work, **kwargs):
            task = start_background_refresh(label, work, **kwargs)
            started.append((label, task))
            return task

        self.service._start_background_refresh = record_start
        # The deadline under test has already fired above. The next refresh
        # gets a bound that only a hang reaches, so a slow host cannot abandon
        # it as well; it must still run and publish.
        deadline = patch.object(
            inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", HANG_TIMEOUT_SECONDS, create=True,
        )
        deadline.start()
        self.addCleanup(deadline.stop)

        # The next stale read is told why the view is old, and starts a new
        # refresh that completes on the remaining permit.
        status, _headers, content = await asyncio.wait_for(
            call_app(self.application, "GET", "/api/inventory", query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}"),
            timeout=ANSWER_CEILING_SECONDS,
        )
        self.assertEqual(status, 200, content[:300])
        warnings = json.loads(content)["warnings"]
        self.assertTrue(any("did not finish" in warning for warning in warnings), warnings)
        next_refreshes = [task for label, task in started if label == f"snapshot {SHELF}"]
        self.assertEqual(len(next_refreshes), 1, "the next refresh did not start")
        await asyncio.wait_for(asyncio.shield(next_refreshes[0]), timeout=HANG_TIMEOUT_SECONDS)
        self.assertFalse(next_refreshes[0].cancelled(), "the next refresh was abandoned")
        self.assertEqual(self.appliance.reads, 3)
        refreshed = self.service._cache[SHELF]
        self.assertNotIn(LATE_MARKER, refreshed.warnings)

        # Once a refresh has published again, reads no longer carry the warning.
        status, _headers, content = await call_app(
            self.application, "GET", "/api/inventory", query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}",
        )
        self.assertFalse(any("did not finish" in warning for warning in json.loads(content)["warnings"]))

        # The abandoned call's late answer is discarded.
        await self.settle()
        self.assertTrue(self.service._cache[SHELF] is refreshed, "the refreshed snapshot was replaced")
        self.assertNotIn(LATE_MARKER, self.service._source_bundle.warnings)
        self.assertEqual(self.appliance.limiter.active, 0)
        self.assertLessEqual(self.appliance.limiter.peak_active, 2)

    async def test_late_finishing_abandoned_refresh_does_not_overwrite_a_newer_snapshot(self) -> None:
        self.appliance.ignore_cancellation = True
        # The page's own refresh starts with sources that are still fresh, so a
        # later reader can rebuild without waiting on the hung call.
        self.expire_snapshot()
        self.appliance.hang_next = True
        self.service._schedule_background_snapshot_refresh(SHELF)
        await asyncio.wait_for(self.appliance.hung.wait(), timeout=HANG_TIMEOUT_SECONDS)
        await asyncio.sleep(REFRESH_DEADLINE_SECONDS * 1.5)

        # A reader after the deadline publishes a newer snapshot from the cached sources.
        newer = await asyncio.wait_for(
            self.service.get_snapshot(selected_enclosure_id=SHELF), timeout=ANSWER_CEILING_SECONDS,
        )
        self.assertTrue(self.service._cache[SHELF] is newer, "the newer snapshot was replaced")
        sources_before = self.service._source_bundle

        # The abandoned call answers late; its result must not be published.
        self.appliance.answer.set()
        await asyncio.wait_for(self.appliance.late_finished.wait(), timeout=HANG_TIMEOUT_SECONDS)
        await self.settle()
        for _ in range(20):
            await asyncio.sleep(0)

        self.assertTrue(self.service._cache[SHELF] is newer, "the newer snapshot was replaced")
        self.assertNotIn(LATE_MARKER, self.service._cache[SHELF].warnings)
        self.assertTrue(self.service._source_bundle is sources_before, "the late sources were published")
        self.assertEqual(self.appliance.reads, 2)
        self.assert_budget_respected()
        self.assertEqual(self.appliance.limiter.active, 0)

    async def test_rebuild_that_finishes_after_its_deadline_is_not_published(self) -> None:
        # The refresh is rebuilding the shelf (it holds the shelf's state) in
        # work that cannot stop once started, and it outlives its deadline.
        release = asyncio.Event()
        # Release it even if an assertion fails, or the loop could not close.
        self.addCleanup(release.set)
        building = asyncio.Event()
        build_snapshot = self.service._build_snapshot

        async def build_that_cannot_stop(*args, **kwargs):
            if inventory_module._snapshot_background_refresh.get() and not building.is_set():
                building.set()
                while not release.is_set():
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        pass
            return await build_snapshot(*args, **kwargs)

        self.service._build_snapshot = build_that_cannot_stop
        published_before = self.service._snapshot_published_sequence[SHELF]
        cached_before = self.service._cache[SHELF]
        with self.assertLogs(inventory_module.logger, "WARNING"):
            self.service._schedule_background_snapshot_refresh(SHELF)
            await asyncio.wait_for(building.wait(), timeout=HANG_TIMEOUT_SECONDS)
            await wait_for_condition(
                lambda: SHELF not in self.service._snapshot_refresh_tasks,
                timeout=HANG_TIMEOUT_SECONDS,
            )

        # A reader that needs a current view is answered within the bound.
        self.expire_snapshot()
        with self.assertRaises(inventory_module.SnapshotRefreshWaitTimeout):
            await asyncio.wait_for(
                self.service.get_snapshot(selected_enclosure_id=SHELF), timeout=ANSWER_CEILING_SECONDS,
            )

        # The rebuild finishes late; it learns and publishes nothing.
        release.set()
        await wait_for_condition(lambda: not self.service._snapshot_activity.get(SHELF), timeout=HANG_TIMEOUT_SECONDS)
        self.assertTrue(self.service._cache.get(SHELF) is cached_before, "the late rebuild was published")
        self.assertEqual(self.service._snapshot_published_sequence[SHELF], published_before)
        # The refresh's own source read only.
        self.assertEqual(self.appliance.reads, 2)
        self.assert_budget_respected()

    async def test_abandoned_refresh_cannot_commit_late_slot_details_from_a_worker_thread(self) -> None:
        # The refresh reads a new disk, and its slot-detail save runs in a
        # real worker thread that is held there until after the deadline.
        store = self.service.slot_detail_store
        rows_before = store.load_all()
        cached_before = self.service._cache[SHELF]
        plain_bundle = self.appliance.bundle

        def bundle_with_a_new_disk(*, late: bool = False) -> inventory_module.InventorySourceBundle:
            bundle = plain_bundle(late=late)
            bundle.raw_data.disks = [
                {"name": "da0", "serial": "SANITIZED-LATE-DISK", "model": "Synthetic model", "size": 1000000000},
            ]
            return bundle

        self.appliance.bundle = bundle_with_a_new_disk
        save_entries = store.save_entries
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        guard_results: list[bool] = []

        def held_save(entries, *, expected_entries=None, commit_guard=None):
            entered.set()
            if not release.wait(HANG_TIMEOUT_SECONDS):
                raise AssertionError("the held save was never released")
            assert commit_guard is not None
            with commit_guard() as valid:
                guard_results.append(valid)
            return save_entries(entries, expected_entries=expected_entries, commit_guard=commit_guard)

        store.save_entries = held_save
        self.addCleanup(setattr, store, "save_entries", save_entries)
        with self.assertLogs(inventory_module.logger, "WARNING"):
            self.service._schedule_background_snapshot_refresh(SHELF)
            refresh = self.service._snapshot_refresh_tasks[SHELF]
            await wait_for_condition(entered.is_set, timeout=HANG_TIMEOUT_SECONDS)
            # The deadline passes while the thread is still saving.
            await wait_for_condition(
                lambda: SHELF not in self.service._snapshot_refresh_tasks,
                timeout=HANG_TIMEOUT_SECONDS,
            )
        self.assertFalse(refresh.done(), "the save thread should still be held")

        release.set()
        await asyncio.wait_for(asyncio.gather(refresh, return_exceptions=True), timeout=HANG_TIMEOUT_SECONDS)
        # The commit itself refuses, in the worker thread, after the deadline.
        self.assertEqual(guard_results, [False])
        self.assertEqual(store.load_all(), rows_before, "an abandoned refresh saved slot details late")
        self.assertTrue(self.service._cache[SHELF] is cached_before, "the abandoned refresh was published")
        self.assertFalse(self.service._background_refresh_workers)
        self.assertFalse(self.service._snapshot_activity)


class StartupPrewarmTests(RefreshDeadlineTests):
    """Opt-in startup prewarming is background work under the same rules."""

    def cold_service(self) -> inventory_module.InventoryService:
        # As just after startup: nothing has been read or cached yet.
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.service = build_service(directory.name, self.appliance)
        self.registry.get_service.return_value = self.service
        return self.service

    async def test_cold_requests_during_a_hung_prewarm_answer_within_the_wait_bound(self) -> None:
        service = self.cold_service()
        self.appliance.hang_next = True
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            warm = asyncio.create_task(service.prewarm_cache())
            await asyncio.wait_for(self.appliance.hung.wait(), timeout=HANG_TIMEOUT_SECONDS)
            requests = [
                call_app(
                    self.application, "GET", "/" if index % 2 else "/api/inventory",
                    query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}",
                )
                for index in range(24)
            ]
            responses = await asyncio.wait_for(asyncio.gather(*requests), timeout=ANSWER_CEILING_SECONDS)

        for status, headers, content in responses:
            # No snapshot exists yet, so each says so and asks for a retry.
            self.assertEqual(status, 503, content[:300])
            self.assertEqual(headers.get("retry-after"), "2")
            self.assertIn("first inventory read is still running", json.loads(content)["detail"])
        # Only the prewarm's call reached the appliance.
        self.assertEqual(self.appliance.reads, 2)
        self.assert_budget_respected()

        # Once the appliance answers, the prewarm finishes and publishes.
        self.appliance.answer.set()
        await asyncio.wait_for(warm, timeout=HANG_TIMEOUT_SECONDS)
        self.assertIn(SHELF, service._cache)
        self.assertFalse(service._background_refresh_workers)
        self.assertEqual(self.appliance.limiter.active, 0)

    async def test_prewarm_publishes_then_warms_smart_outside_its_deadline(self) -> None:
        service = self.cold_service()
        smart = Mock()

        async def warm_smart(slots, *, selected_enclosure_id=None):
            # SMART warming is ordinary work, not part of the supervised prewarm.
            smart(sorted(slots), selected_enclosure_id, bool(service._background_refresh_workers))
            return []

        with patch.object(service, "get_slot_smart_summaries", new=warm_smart):
            await asyncio.wait_for(service.prewarm_cache(warm_smart=True), timeout=ANSWER_CEILING_SECONDS)
        self.assertIn(SHELF, service._cache)
        self.assertTrue(smart.called)
        warmed_enclosures = {call.args[1] for call in smart.call_args_list}
        self.assertIn(SHELF, warmed_enclosures)
        for call in smart.call_args_list:
            self.assertTrue(call.args[0], "a warmed enclosure had no bays")
            self.assertFalse(call.args[2], "SMART warming ran inside the supervised prewarm")

    async def test_prewarm_past_its_deadline_is_abandoned_and_never_publishes(self) -> None:
        service = self.cold_service()
        # The prewarm's read cannot stop once started and finishes late.
        self.appliance.ignore_cancellation = True
        self.appliance.hang_next = True
        with self.assertLogs(inventory_module.logger, "WARNING") as logs:
            warm = asyncio.create_task(service.prewarm_cache())
            await asyncio.wait_for(self.appliance.hung.wait(), timeout=HANG_TIMEOUT_SECONDS)
            await wait_for_condition(
                lambda: service._background_refresh_abandoned_at is not None,
                timeout=HANG_TIMEOUT_SECONDS,
            )
        self.assertTrue(any("did not finish" in line for line in logs.output), logs.output)
        # Abandonment releases the prewarm caller, even if the worker cannot stop.
        done, _ = await asyncio.wait({warm}, timeout=USER_WAIT_SECONDS)
        self.assertIn(warm, done)
        workers = tuple(service._background_refresh_workers)
        self.assertTrue(workers)

        # A request while the abandoned prewarm still runs is still bounded.
        status, headers, content = await asyncio.wait_for(
            call_app(self.application, "GET", "/api/inventory", query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}"),
            timeout=ANSWER_CEILING_SECONDS,
        )
        self.assertEqual(status, 503, content[:300])
        self.assertIn("retry-after", headers)

        # The detached worker answers late and publishes nothing.
        self.assertIsNone(warm.result())
        self.appliance.answer.set()
        _, pending = await asyncio.wait(workers, timeout=HANG_TIMEOUT_SECONDS)
        self.assertFalse(pending)
        self.assertFalse(service._cache)
        self.assertIsNone(service._source_bundle)
        self.assertFalse(service._background_refresh_workers)
        self.assertEqual(self.appliance.limiter.active, 0)

        # The next read is the first to publish.
        snapshot = await asyncio.wait_for(
            service.get_snapshot(selected_enclosure_id=SHELF), timeout=HANG_TIMEOUT_SECONDS,
        )
        self.assertNotIn(LATE_MARKER, snapshot.warnings)
        self.assertEqual(self.appliance.reads, 3)
        self.assert_budget_respected()


class ReadsDuringARunningRefreshTests(RefreshDeadlineTests):
    """User-facing reads during a background refresh are never a dead end (#1144).

    The release QA crawl found the export dialog's size estimate answering 503
    "still refreshing" whenever the page's own refresh ran past the short user
    bound, and the dialog then showed "Live estimate unavailable" for good.
    Each read below is checked in the three states a running refresh can leave
    the shelf in: a current cached view, an expired but present one, and none
    at all (a cold key). Only the last may answer the retryable 503.
    """

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        settings = Settings(
            systems=[SystemConfig(id=SYSTEM_ID, label="Synthetic SCALE", truenas=TrueNASConfig(platform="scale"))],
            default_system_id=SYSTEM_ID,
        )
        self.exporter = Mock()
        self.exported_snapshots: list = []

        async def estimate(**kwargs):
            self.exported_snapshots.append(kwargs["snapshot"])
            return {"html_size_label": "1.0 MiB", "selected_packaging": "auto", "selected_allowed": True}

        async def build(**kwargs):
            self.exported_snapshots.append(kwargs["snapshot"])
            return Mock(
                content=b"<html></html>", media_type="text/html", filename="synthetic.html", size_bytes=13,
                html_size_bytes=13, packaging="html", redaction="none", size_limit_bytes=1024,
            )

        self.exporter.estimate_enclosure_snapshot_export = estimate
        self.exporter.build_enclosure_snapshot_export = build
        for patcher in (
            patch.object(app_routes, "get_snapshot_export_service", return_value=self.exporter),
            patch.object(route_support, "SETTINGS_RUNTIME", SettingsRuntime(lambda: settings)),
            # SMART is not under test here; the export reads it from its cache.
            patch.object(self.service, "get_slot_smart_summaries", new=AsyncMock(return_value=[])),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        route_support.SNAPSHOT_EXPORT_SOURCE_CACHE.clear()
        self.addCleanup(route_support.SNAPSHOT_EXPORT_SOURCE_CACHE.clear)

    def export(self, path: str = "/api/export/enclosure-snapshot/estimate"):
        return call_app(self.application, "POST", path, query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}", body={})

    async def timed(self, request):
        loop = asyncio.get_running_loop()
        started = loop.time()
        response = await asyncio.wait_for(request, timeout=ANSWER_CEILING_SECONDS)
        return response, loop.time() - started

    async def read_before_source_refresh(self, request):
        refresh = self.service._source_bundle_refresh_task
        # A read that waits for the refresh must not pass by timing out and using the cache.
        with patch.object(inventory_module, "SNAPSHOT_REFRESH_WAIT_SECONDS", HANG_TIMEOUT_SECONDS):
            response = await asyncio.wait_for(request, timeout=ANSWER_CEILING_SECONDS)
        self.assertTrue(refresh is not None and not refresh.done(), "read must finish while the refresh is running")
        return response

    def assert_no_new_appliance_call(self) -> None:
        # Setup, then the running refresh's hung read: nothing was added behind it.
        self.assertEqual(self.appliance.reads, 2)
        self.assertEqual(len(self.appliance.calls), 2)
        self.assert_budget_respected()

    async def test_estimate_does_not_wait_for_smart_or_supply_partial_inputs_to_download(self) -> None:
        from tests.test_snapshot_export import FakeHistoryBackend, SnapshotExportService
        from app.models.domain import SmartBatchItem, SmartSummaryView

        snapshot = self.service._cache[SHELF]
        slot = snapshot.slots[0].model_copy(update={"serial": "preview-disk"})
        snapshot.slots = [slot]
        self.service._observe_smart_disk_identities([slot])
        summary = SmartSummaryView(available=True, temperature_c=37)
        other = slot.model_copy(update={"serial": "previous-disk"})
        other_key = self.service._smart_cache_key(other)
        self.service._smart_cache[other_key] = summary
        self.service._smart_cache_until[other_key] = datetime.max.replace(tzinfo=timezone.utc)
        gate = asyncio.Event()

        async def slow_smart(*args, **kwargs):
            await gate.wait()
            self.service._store_smart_summary_cache(slot, summary)
            return [SmartBatchItem(slot=slot.slot, summary=summary)]

        self.service.get_slot_smart_summaries.side_effect = slow_smart
        history = FakeHistoryBackend()
        exporter = SnapshotExportService(Settings(), history, route_support.templates)
        with patch.object(app_routes, "get_snapshot_export_service", return_value=exporter), patch.object(
            history, "get_scope_history", wraps=history.get_scope_history,
        ) as history_read:
            # The gate stays closed until after the estimate, independent of machine speed.
            (status, _, body), _ = await self.timed(self.export())
            self.assertEqual(status, 200, body[:300])
            partial = json.loads(body)
            self.assertTrue(partial["partial"])
            self.assertEqual(partial["unread_smart_bays"], 1)
            self.assertGreater(partial["metric_sample_count"], 0)
            self.assertFalse(partial["history_omitted"])
            self.assertGreater(partial["html_size_bytes"], 0)
            self.assertFalse(route_support.SNAPSHOT_EXPORT_SOURCE_CACHE)
            self.service.get_slot_smart_summaries.assert_not_awaited()
            history_read.assert_awaited_once_with(system_id=SYSTEM_ID, enclosure_id=SHELF, slots=[slot.slot], window_hours=24)
            gate.set()
            status, headers, artifact = await self.export("/api/export/enclosure-snapshot")
            self.assertEqual(status, 200, artifact[:300])
            self.service.get_slot_smart_summaries.assert_awaited_once()
            history_read.assert_awaited_once()
            status, _, body = await self.export()
            self.assertEqual(status, 200, body[:300])
            warm = json.loads(body)
            self.assertFalse(warm["partial"])
            self.assertEqual(warm["html_size_bytes"], int(headers["x-export-html-size-bytes"]))
            self.assertGreater(warm["metric_sample_count"], 0)
            self.assertGreater(warm["html_size_bytes"], partial["html_size_bytes"])
            with patch.object(exporter, "size_limit_bytes", partial["html_size_bytes"]):
                status, _, _ = await call_app(self.application, "POST", "/api/export/enclosure-snapshot",
                    query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}", body={"packaging": "html"})
                self.assertEqual(status, 413)
            self.service.invalidate_physical_enclosure_snapshot_cache(reason="test.rename", enclosure_id=SHELF)
            status, headers, _ = await self.export()
            self.assertEqual((status, headers.get("retry-after")), (503, "2"))

    async def test_cached_disk_and_confirmed_empty_bay_match_download_without_a_prior_export(self) -> None:
        from app.models.domain import SlotState, SmartSummaryView

        snapshot = self.service._cache[SHELF]
        disk = snapshot.slots[0].model_copy(update={"serial": "preview-disk"})
        empty = next(s for s in snapshot.slots if s.state == SlotState.empty)
        snapshot.slots = [disk, empty]
        self.exporter.estimate_enclosure_snapshot_export = AsyncMock(return_value={"ok": True})
        for platform in ("scale", "quantastor", "esxi"):
            with self.subTest(platform=platform), patch.object(self.service.system.truenas, "platform", platform):
                self.service._observe_smart_disk_identities(snapshot.slots)
                self.service._store_smart_summary_cache(disk, SmartSummaryView(available=True, temperature_c=37))
                status, _, body = await self.export()
                self.assertEqual(status, 200, body[:300])
                self.service.get_slot_smart_summaries.assert_not_awaited()
                self.assertFalse(json.loads(body)["partial"])
                source = self.exporter.estimate_enclosure_snapshot_export.await_args.kwargs["smart_summary_cache"]
                exact = await inventory_module.InventoryService.get_slot_smart_summaries(
                    self.service, [disk.slot, empty.slot], selected_enclosure_id=SHELF, allow_stale_cache=True,
                )
                self.assertEqual(source, {str(item.slot): item.summary.model_dump(mode="json") for item in exact})

    def persisted_preview_fixture(self):
        from app.models.domain import SmartSummaryView

        snapshot = self.service._cache[SHELF]
        disk = snapshot.slots[0].model_copy(update={"serial": "preview-disk"})
        second = disk.model_copy(update={"slot": 1, "serial": "other-disk"})
        snapshot.slots = [disk, second]
        self.service._observe_smart_disk_identities(snapshot.slots)
        store = self.service.slot_detail_store
        old = second.model_copy(update={"serial": "previous-disk"})
        store.save_entries([self.service._build_slot_detail_entry(slot, smart_summary=SmartSummaryView(
            available=True, power_on_hours=hours)) for slot, hours in ((disk, 37), (old, 81))])
        return disk, store

    async def test_estimates_share_one_detail_read_and_reuse_only_valid_readings(self) -> None:
        disk, store = self.persisted_preview_fixture()
        original = self.service.cached_export_smart
        barrier = asyncio.Barrier(3)

        async def together(slots):
            await barrier.wait()
            return await original(slots)

        with patch.object(store, "load_all", wraps=store.load_all) as read:
            with patch.object(self.service, "cached_export_smart", side_effect=together):
                responses = await asyncio.gather(self.export(), self.export(), self.export())
            self.assertEqual([item[0] for item in responses], [200, 200, 200])
            self.assertEqual(read.call_count, 1)
            key = self.service._smart_cache_key(disk)
            self.assertEqual(self.service._smart_cache[key].power_on_hours, 37)
            self.assertLessEqual(self.service._smart_cache_until[key], datetime.now(timezone.utc))
            status, _, body = await self.export()
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["unread_smart_bays"], 1)
            self.assertNotIn(self.service._smart_cache_key(self.service._cache[SHELF].slots[1]), self.service._smart_cache)
            self.assertEqual(read.call_count, 1)
            self.service.get_slot_smart_summaries.assert_not_awaited()

    async def test_cancelled_preview_keeps_one_parse_and_cannot_publish_after_disk_replacement(self) -> None:
        from app.services.snapshot_export import EXPORT_WORK_COORDINATOR as coordinator, SnapshotExportBusyError

        disk, store = self.persisted_preview_fixture()
        entered, release = threading.Event(), threading.Event()
        load_all = store.load_all

        def hold_read():
            rows = load_all()
            entered.set()
            if not release.wait(HANG_TIMEOUT_SECONDS):
                raise TimeoutError("fixture did not release the read")
            return rows

        with patch.object(store, "load_all", side_effect=hold_read) as read:
            waiter = asyncio.create_task(self.service.cached_export_smart({0: disk}))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, HANG_TIMEOUT_SECONDS))
                with patch.object(coordinator, "max_pending_keys", 1), self.assertRaises(SnapshotExportBusyError):
                    await self.service.cached_export_smart({0: disk})
                waiter.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiter
                self.service._observe_smart_disk_identities([disk.model_copy(update={"serial": "replacement"})])
                self.service._observe_smart_disk_identities([disk])
                # Same identity again, but a new generation must neither join nor start a second parse.
                with self.assertRaises(SnapshotExportBusyError):
                    await self.service.cached_export_smart({0: disk})
                self.assertEqual(read.call_count, 1)
            finally:
                release.set()
                await asyncio.gather(waiter, return_exceptions=True)
                await wait_for_condition(lambda: coordinator.pending_key_count == 0, timeout=HANG_TIMEOUT_SECONDS)
            self.assertNotIn(self.service._smart_cache_key(disk), self.service._smart_cache)
            self.assertEqual((await self.service.cached_export_smart({0: disk}))["0"]["power_on_hours"], 37)
            self.assertEqual(read.call_count, 2)

    async def test_busy_export_admission_refuses_preview_before_detail_read(self) -> None:
        from app.services.snapshot_export import EXPORT_WORK_COORDINATOR as coordinator

        _, store = self.persisted_preview_fixture()
        entered, release = asyncio.Event(), asyncio.Event()

        async def occupied():
            entered.set()
            await release.wait()

        with patch.object(coordinator, "max_pending_keys", 1), patch.object(store, "load_all", wraps=store.load_all) as read:
            holder = asyncio.create_task(coordinator.run(key="occupied", retained_bytes=1, work=occupied))
            try:
                await asyncio.wait_for(entered.wait(), timeout=HANG_TIMEOUT_SECONDS)
                status, headers, _ = await self.export()
                self.assertEqual((status, headers.get("retry-after")), (503, "5"))
                read.assert_not_called()
            finally:
                release.set()
                await holder
            self.assertEqual((await self.export())[0], 200)
            read.assert_called_once()

    async def test_saved_view_preview_checks_disk_identity_before_using_a_physical_bay(self) -> None:
        from app.models.domain import SmartSummaryView
        from tests.test_snapshot_export import build_storage_view_runtime

        snapshot = self.service._cache[SHELF]
        slot = snapshot.slots[0].model_copy(update={"serial": "current-disk"})
        snapshot.slots = [slot]
        self.service._observe_smart_disk_identities([slot])
        entry = self.service._build_slot_detail_entry(slot, smart_summary=SmartSummaryView(available=True, power_on_hours=37))
        self.service.slot_detail_store.save_entries([entry])
        runtime = build_storage_view_runtime()
        view = runtime.views[0]
        view.backing_enclosure_id = SHELF
        mapped = view.slots[0]
        mapped.snapshot_slot, mapped.snapshot_enclosure_id = slot.slot, SHELF
        self.exporter.estimate_enclosure_snapshot_export = AsyncMock(return_value={"ok": True})
        with patch.object(self.service, "get_storage_view_runtime", return_value=runtime), patch.object(
            self.service, "get_storage_view_slot_smart_summary", new=AsyncMock(return_value=SmartSummaryView()),
        ) as live_read:
            for serial, unread in (("previous-disk", 1), (slot.serial, 0)):
                mapped.serial = serial
                status, _, body = await call_app(self.application, "POST", "/api/export/enclosure-snapshot/estimate",
                    query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}", body={"include_storage_views": True})
                self.assertEqual(status, 200, body[:300])
                live_read.assert_not_awaited()
                self.assertEqual(json.loads(body)["unread_smart_bays"], unread)
                inputs = self.exporter.estimate_enclosure_snapshot_export.await_args.kwargs
                self.assertEqual(inputs["smart_summary_cache"]["0"]["power_on_hours"], 37)
                cached = inputs["storage_view_smart_summary_cache"][view.id]
                self.assertEqual(cached.get("0", {}).get("power_on_hours"), None if unread else 37)

    async def test_export_estimate_answers_from_the_expired_view_with_a_staleness_note(self) -> None:
        cached = self.service._cache[SHELF]
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
            with patch.object(inventory_module, "SNAPSHOT_REFRESH_WAIT_SECONDS", 0):
                (status, headers, content), elapsed = await self.timed(self.export())
            self.assertEqual(status, 200, content[:300])
            self.assertNotIn("retry-after", headers)
            self.assertLess(elapsed, ANSWER_CEILING_SECONDS)
            payload = json.loads(content)
            # The estimate is built from the cached view and says how old it is.
            self.assertEqual(len(self.exported_snapshots), 1)
            self.assertEqual(self.exported_snapshots[0].last_updated, cached.last_updated)
            self.assertEqual(payload["inventory_read_at"], cached.last_updated.isoformat())
            self.assertEqual(payload["inventory_note"], self.service._refresh_delay_warning(cached, waited=True))
            self.assert_no_new_appliance_call()
            # An older view is never kept as the export's reusable source.
            self.assertFalse(route_support.SNAPSHOT_EXPORT_SOURCE_CACHE)

            # Once the refresh finishes, the next estimate uses the new view.
            self.appliance.answer.set()
            await self.settle()
            status, _headers, content = await asyncio.wait_for(self.export(), timeout=ANSWER_CEILING_SECONDS)
        self.assertEqual(status, 200, content[:300])
        self.assertEqual(json.loads(content)["inventory_read_at"], self.exported_snapshots[-1].last_updated.isoformat())
        self.assertGreater(self.exported_snapshots[-1].last_updated, cached.last_updated)
        self.assertEqual(self.appliance.limiter.active, 0)
        self.assert_budget_respected()

    async def test_export_download_answers_from_the_expired_view_with_a_staleness_note(self) -> None:
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
            (status, headers, content), _elapsed = await self.timed(self.export("/api/export/enclosure-snapshot"))
        self.assertEqual(status, 200, content[:300])
        self.assertEqual(headers.get("content-disposition"), 'attachment; filename="synthetic.html"')
        exported = self.exported_snapshots[0]
        self.assertTrue(any("read at" in warning for warning in exported.warnings), exported.warnings)
        self.assert_no_new_appliance_call()

    async def test_export_estimate_with_a_current_view_answers_at_once(self) -> None:
        current = self.service._cache[SHELF]
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            # The shared source refresh hangs, but the shelf's view is current.
            await self.start_hung_source_refresh()
            status, _headers, content = await self.read_before_source_refresh(self.export())
        self.assertEqual(status, 200, content[:300])
        self.assertEqual(json.loads(content)["inventory_read_at"], current.last_updated.isoformat())
        self.assertIsNone(json.loads(content)["inventory_note"])
        self.assertIs(self.exported_snapshots[0], current)
        self.assert_no_new_appliance_call()

    async def test_estimate_refreshes_an_unvisited_selected_enclosure_once(self) -> None:
        from tests.core_ses_fixtures import sesutil_map

        rear = "500cccc00000111"
        shelves = sesutil_map(("ses0", "Synthetic front", SHELF, 12, {0: "da0"}),
                              ("ses1", "Synthetic rear", rear, 12, {0: "da1"}))

        async def estimate():
            return await call_app(self.application, "POST", "/api/export/enclosure-snapshot/estimate",
                                  query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}",
                                  body={"include_live_enclosures": True, "enclosure_ids": [SHELF, rear]})

        self.exporter.estimate_enclosure_snapshot_export = AsyncMock(return_value={"ok": True})
        with (patch.dict(SSH_OUTPUTS, {"sesutil map": shelves}),
              patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0),
              patch.object(self.service, "get_current_or_cached_snapshot", wraps=self.service.get_current_or_cached_snapshot) as builds):
            front = await self.service.get_snapshot(force_refresh=True, selected_enclosure_id=SHELF)
            self.assertIn(rear, {option.id for option in front.enclosures})
            self.assertNotIn(rear, self.service._cache)
            reads = self.appliance.reads
            self.expire_sources()  # download and estimate both need a read for the new shelf
            self.appliance.hang_next = True
            status, headers, _ = await asyncio.wait_for(estimate(), timeout=ANSWER_CEILING_SECONDS)
            self.assertEqual((status, headers.get("retry-after")), (503, "2"))
            self.assertEqual(set(self.service._snapshot_refresh_tasks), {rear})
            refresh = self.service._snapshot_refresh_tasks[rear]
            await asyncio.wait_for(self.appliance.hung.wait(), timeout=HANG_TIMEOUT_SECONDS)
            cancelled = asyncio.create_task(estimate())
            follower = asyncio.create_task(estimate())
            done, _ = await asyncio.wait({cancelled, follower}, timeout=2 * USER_WAIT_SECONDS)
            self.assertFalse(done, "the estimate did not join the selected enclosure's recovery")
            cancelled.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await cancelled
            self.assertEqual(self.service._snapshot_refresh_tasks, {rear: refresh})
            self.appliance.answer.set()
            status, _, body = await asyncio.wait_for(follower, timeout=ANSWER_CEILING_SECONDS)
            self.assertEqual(self.service._cache[rear].selected_enclosure_id, rear)
            self.assertEqual(status, 200, body[:300])
            builds.assert_awaited_once_with(selected_enclosure_id=rear)
            self.assertEqual(self.appliance.reads, reads + 1)
            self.service.get_slot_smart_summaries.assert_not_awaited()
            scopes = self.exporter.estimate_enclosure_snapshot_export.await_args.kwargs["live_enclosure_snapshots"]
            self.assertEqual(set(scopes), {SHELF, rear})

    async def test_learned_shelf_with_evicted_inventory_estimates_the_download_fallback(self) -> None:
        self.assertIn(SHELF, self.service._canonical_enclosure_options)
        self.service.invalidate_physical_enclosure_snapshot_cache(
            reason="test.outage", enclosure_id=SHELF, invalidate_source_bundle=True,
        )
        self.assertNotIn(SHELF, self.service._cache)
        del self.service._collect_inventory_source_bundle
        self.service.system.ssh.enabled = False
        self.service.truenas_client.fetch_all.side_effect = ConnectionError
        status, _, body = await self.export("/api/export/enclosure-snapshot")
        self.assertEqual(status, 200, body[:300])
        downloaded = self.exported_snapshots[-1]
        self.assertIsNone(downloaded.selected_enclosure_id)
        self.assertTrue(downloaded.slots)
        self.assertFalse(self.service._snapshot_has_trusted_topology(downloaded))
        self.assertNotIn(SHELF, self.service._cache)
        route_support.SNAPSHOT_EXPORT_SOURCE_CACHE.clear()  # cannot pass by borrowing the download cache
        self.service.get_slot_smart_summaries.reset_mock()
        status, headers, body = await self.export()
        if headers.get("retry-after"):
            await self.settle()
            status, headers, body = await self.export()
        self.assertEqual(status, 200, body[:300])
        self.assertTrue(json.loads(body)["partial"])
        self.assertEqual(self.exported_snapshots[-1].slots, downloaded.slots)
        self.assertNotIn(SHELF, self.service._cache)
        self.service.get_slot_smart_summaries.assert_not_awaited()

    async def test_estimate_keeps_the_incomplete_refresh_note_until_inventory_recovers(self) -> None:
        self.expire_snapshot()
        self.expire_sources()
        del self.service._collect_inventory_source_bundle
        self.service.system.ssh.enabled = False
        self.service.truenas_client.fetch_all.side_effect = ConnectionError
        status, _, _ = await self.export("/api/export/enclosure-snapshot")
        self.assertEqual(status, 200)
        retained = self.exported_snapshots[-1]
        note = retained.warnings[0]
        self.assertIn("latest inventory refresh was incomplete", note)
        self.service.get_slot_smart_summaries.reset_mock()
        self.service.truenas_client.fetch_all.reset_mock()
        status, _, body = await self.export()
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["inventory_note"], note)
        self.assertEqual(json.loads(body)["inventory_read_at"], retained.last_updated.isoformat())
        self.service.get_slot_smart_summaries.assert_not_awaited()
        self.service.truenas_client.fetch_all.assert_not_awaited()

        self.service._collect_inventory_source_bundle = self.appliance.collect
        await self.service.get_snapshot(force_refresh=True, selected_enclosure_id=SHELF)
        status, _, body = await self.export()
        self.assertEqual(status, 200)
        self.assertIsNone(json.loads(body)["inventory_note"])

    async def test_estimate_carries_the_download_readers_note_with_its_recovered_layout(self) -> None:
        layout = self.service._cache[SHELF].model_copy(update={"selected_enclosure_id": None})
        self.service.invalidate_physical_enclosure_snapshot_cache(reason="test.outage", enclosure_id=SHELF)
        note = "The latest inventory refresh was incomplete."
        with patch.object(self.service, "get_current_or_cached_snapshot", return_value=(layout, note)) as read:
            self.assertEqual((await self.export())[1].get("retry-after"), "2")
            await self.settle()
            status, _, body = await self.export()
            self.assertEqual(status, 200, body[:300])
            self.assertEqual(json.loads(body)["inventory_note"], note)
            self.assertIs(self.exported_snapshots[-1], layout)
            read.assert_awaited_once_with(selected_enclosure_id=SHELF)
            self.service.get_slot_smart_summaries.assert_not_awaited()

    async def test_preview_recovery_does_not_relabel_a_different_shelf(self) -> None:
        other = self.service._cache[SHELF].model_copy(update={"selected_enclosure_id": "different-shelf"})
        self.service.invalidate_physical_enclosure_snapshot_cache(reason="test.outage", enclosure_id=SHELF)
        with patch.object(self.service, "get_current_or_cached_snapshot", return_value=(other, None)) as read:
            self.assertEqual((await self.export())[1].get("retry-after"), "2")
            await self.settle()
            status, headers, _ = await self.export()
            self.assertEqual((status, headers.get("retry-after")), (503, None))
            read.assert_awaited_once_with(selected_enclosure_id=SHELF)
        self.assertFalse(self.exported_snapshots)

    async def test_renderable_offline_layouts_have_partial_estimate_parity(self) -> None:
        from tests.test_snapshot_export import FakeHistoryBackend, SnapshotExportService

        path = "/api/export/enclosure-snapshot"
        cases = (("scale", False, None), ("scale", False, SHELF), ("scale", True, None),
                 ("scale", True, SHELF), ("quantastor", False, None))
        for platform, learned, selection in cases:
            with self.subTest(platform=platform, learned=learned, selection=selection), tempfile.TemporaryDirectory() as directory:
                service = build_service(directory, self.appliance)
                service.system.truenas.platform = platform
                if learned:
                    await service.get_snapshot(selected_enclosure_id=SHELF)
                    service.invalidate_physical_enclosure_snapshot_cache(
                        reason="test.outage", enclosure_id=SHELF, invalidate_source_bundle=True,
                    )
                service.mapping_store.save_mapping(ManualMapping(system_id=SYSTEM_ID, slot=0, notes="Offline bay note"))
                self.registry.get_service.return_value = service
                del service._collect_inventory_source_bundle
                service.system.ssh.enabled = False
                service.truenas_client.fetch_all.side_effect = ConnectionError
                exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), route_support.templates)
                query = f"system_id={SYSTEM_ID}" + (f"&enclosure_id={selection}" if selection else "")
                options = {"packaging": "html"}
                route_support.SNAPSHOT_EXPORT_SOURCE_CACHE.clear()
                with (patch.object(app_routes, "get_snapshot_export_service", return_value=exporter),
                      patch.object(service, "get_slot_smart_summaries", wraps=service.get_slot_smart_summaries) as smart,
                      patch.object(exporter, "estimate_enclosure_snapshot_export",
                                   wraps=exporter.estimate_enclosure_snapshot_export) as estimate,
                      patch.object(exporter, "build_enclosure_snapshot_export",
                                   wraps=exporter.build_enclosure_snapshot_export) as download):
                    # Start with the preview. Neither a previous download nor its cache can help it.
                    status, headers, body = await call_app(self.application, "POST", path + "/estimate", query=query, body=options)
                    if headers.get("retry-after"):
                        await asyncio.gather(*service._snapshot_refresh_tasks.values())
                        status, headers, body = await call_app(self.application, "POST", path + "/estimate", query=query, body=options)
                    smart.assert_not_awaited()
                    downloaded, _, html = await call_app(self.application, "POST", path, query=query, body=options)
                    self.assertEqual(downloaded, 200, html[:300])
                    self.assertIsNotNone(download.await_args)
                    if platform == "quantastor":
                        self.assertFalse(download.await_args.kwargs["snapshot"].slots)
                    else:
                        self.assertIn(b"Offline bay note", html)
                    self.assertEqual(status, 200, body[:300])
                    self.assertTrue(json.loads(body)["partial"])
                    self.assertIsNotNone(estimate.await_args)
                    self.assertEqual(estimate.await_args.kwargs["snapshot"].slots, download.await_args.kwargs["snapshot"].slots)

    async def test_failed_estimate_refresh_without_a_snapshot_stops_retrying(self) -> None:
        self.service.invalidate_snapshot_cache(reason="test.restore", invalidate_source_bundle=True)
        with patch.object(self.service, "_collect_inventory_source_bundle", side_effect=ConnectionError) as read:
            status, headers, _ = await self.export()
            self.assertEqual((status, headers.get("retry-after")), (503, "2"))
            await self.settle()
            self.assertFalse(self.service._snapshot_refresh_tasks)
            for _ in range(2):
                status, headers, body = await self.export()
                self.assertEqual(status, 503)
                self.assertNotIn("retry-after", headers)
                self.assertIn("refresh", json.loads(body)["detail"].lower())
                self.assertNotIn("still", json.loads(body)["detail"])
                self.assertFalse(self.service._snapshot_refresh_tasks)
            read.assert_awaited_once()
            self.service.get_slot_smart_summaries.assert_not_awaited()
        # A successful inventory read restores the estimate without a restart.
        await self.service.get_snapshot(selected_enclosure_id=SHELF)
        self.assertEqual((await self.export())[0], 200)

    async def test_offline_estimate_uses_download_layout_and_restored_mapping(self) -> None:
        # A restarted service has persisted rows, not an on-disk topology cache.
        store_dir = self.service.slot_detail_store.file_path.parent
        self.service.mapping_store.save_mapping(ManualMapping(system_id=SYSTEM_ID, slot=0, notes="Saved bay note"))
        restored = build_service(store_dir, self.appliance)
        self.registry.get_service.return_value = restored
        restored.system.ssh.enabled = False
        del restored._collect_inventory_source_bundle  # exercise the real collector with an offline transport
        restored.truenas_client.fetch_all.side_effect = ConnectionError
        query = f"system_id={SYSTEM_ID}"
        path = "/api/export/enclosure-snapshot"
        # As in the readiness gate, the inventory page has already read the failed sources.
        fallback = await restored.get_snapshot()
        self.assertFalse(restored._snapshot_has_trusted_topology(fallback))
        self.assertEqual(fallback.slots[0].notes, "Saved bay note")
        self.assertIsNone(fallback.last_updated)  # The saved layout is not a read.
        with patch.object(restored, "get_slot_smart_summaries", return_value=[]) as smart:
            status, headers, body = await call_app(self.application, "POST", path + "/estimate", query=query, body={})
            self.assertEqual(status, 200, body[:300])
            self.assertNotIn("retry-after", headers)
            self.assertTrue(json.loads(body)["partial"])
            self.assertEqual(json.loads(body)["inventory_note"], "TrueNAS API could not be reached.")
            self.assertIsNone(json.loads(body)["inventory_read_at"])
            self.assertIs(self.exported_snapshots[-1], fallback)
            self.assertFalse(restored._snapshot_refresh_tasks)
            smart.assert_not_awaited()
            status, _, _ = await call_app(self.application, "POST", path, query=query, body={})
            self.assertEqual(status, 200)
            self.assertEqual(self.exported_snapshots[-1].slots, fallback.slots)
            smart.assert_awaited_once()
        # Do not borrow the default for an explicit request. Its own inventory
        # read may return an unidentified layout, just as it would for download.
        with patch.object(restored, "get_current_or_cached_snapshot", wraps=restored.get_current_or_cached_snapshot) as read:
            self.assertEqual((await self.export())[0], 503)
            await asyncio.gather(*restored._snapshot_refresh_tasks.values())
            status, _, body = await self.export()
            self.assertEqual(status, 200, body[:300])
            self.assertTrue(json.loads(body)["partial"])
            read.assert_awaited_once_with(selected_enclosure_id=SHELF)
            self.assertIsNot(self.exported_snapshots[-1], fallback)
            self.assertIsNone(self.exported_snapshots[-1].selected_enclosure_id)

    async def test_saved_view_uses_matching_carried_source_after_refresh_failure(self) -> None:
        disk, store = self.persisted_preview_fixture()
        restored = build_service(store.file_path.parent, self.appliance)
        restored.adopt_caches_from(self.service, keep_snapshots=True)
        self.registry.get_service.return_value = restored
        snapshot = restored._cache[SHELF]
        render = AsyncMock(wraps=self.exporter.estimate_enclosure_snapshot_export)
        self.exporter.estimate_enclosure_snapshot_export = render
        # The reload keeps the link to the read. Without one, only the same source publication may stand in.
        self.assertIsNotNone(restored._opening_order_inputs_for(snapshot))
        restored._view_order_read_inputs.clear()
        query = f"system_id={SYSTEM_ID}&enclosure_id={SHELF}"

        async def estimate():
            return await call_app(self.application, "POST", "/api/export/enclosure-snapshot/estimate",
                                  query=query, body={"include_storage_views": True})
        with patch.object(restored, "_collect_inventory_source_bundle", side_effect=ConnectionError) as read:
            self.assertEqual((await estimate())[1].get("retry-after"), "2")
            await asyncio.gather(*restored._snapshot_refresh_tasks.values())
            status, _, body = await estimate()
            self.assertEqual(status, 200, body[:300])
            self.assertIs(self.exported_snapshots[-1], snapshot)
            self.assertEqual(render.await_args.kwargs["smart_summary_cache"][str(disk.slot)]["power_on_hours"], 37)
            read.assert_awaited_once()
            # A different source publication cannot stand in for the saved view.
            restored._snapshot_source_publications.pop(SHELF)
            status, headers, _ = await estimate()
            self.assertEqual(status, 503)
            self.assertNotIn("retry-after", headers)

    async def test_saved_view_missing_inputs_reports_a_finished_refresh_failure(self) -> None:
        self.service._view_order_read_inputs.clear()
        self.service._source_bundle = None
        self.expire_sources()
        query = f"system_id={SYSTEM_ID}&enclosure_id={SHELF}"

        async def estimate():
            return await call_app(self.application, "POST", "/api/export/enclosure-snapshot/estimate",
                                  query=query, body={"include_storage_views": True})
        with patch.object(self.service, "_collect_inventory_source_bundle", side_effect=ConnectionError):
            self.assertEqual((await estimate())[1].get("retry-after"), "2")
            await self.settle()
            status, headers, _ = await estimate()
            self.assertEqual(status, 503)
            self.assertNotIn("retry-after", headers)
            # Asking for only the available live enclosure still works.
            self.assertEqual((await self.export())[0], 200)
            self.service.get_slot_smart_summaries.assert_not_awaited()

    async def test_estimate_recovers_inventory_without_saved_view_inputs(self) -> None:
        # A snapshot carried over a settings reload may have no associated source bundle.
        self.service._view_order_read_inputs.clear()
        self.appliance.hang_next = True
        query = f"system_id={SYSTEM_ID}&enclosure_id={SHELF}"

        async def estimate():
            return await call_app(self.application, "POST", "/api/export/enclosure-snapshot/estimate",
                                  query=query, body={"include_storage_views": True})

        status, headers, _ = await estimate()
        self.assertEqual((status, headers.get("retry-after")), (503, "2"))
        self.assertIn(SHELF, self.service._snapshot_refresh_tasks)
        refresh = self.service._snapshot_refresh_tasks[SHELF]
        self.appliance.answer.set()
        await asyncio.wait_for(refresh, timeout=HANG_TIMEOUT_SECONDS)
        status, _, body = await estimate()
        self.assertEqual(status, 200, body[:300])

    async def test_export_estimate_with_no_cached_view_answers_a_retryable_busy(self) -> None:
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
            # A change dropped the shelf's cached view, so nothing can stand in.
            self.service.invalidate_physical_enclosure_snapshot_cache(reason="test.rename", enclosure_id=SHELF)
            (status, headers, content), elapsed = await self.timed(self.export())
        self.assertEqual(status, 503, content[:300])
        self.assertIn("retry-after", headers)
        self.assertIn("still refreshing", json.loads(content)["detail"])
        self.assertLess(elapsed, ANSWER_CEILING_SECONDS)
        self.assertFalse(self.exported_snapshots)
        self.assert_no_new_appliance_call()

    async def test_reads_in_one_request_share_one_wait_bound(self) -> None:
        # An export of several enclosures reads one view per enclosure. Their
        # waits share one user bound, so the request cannot stack a full bound
        # per enclosure before it answers.
        loop = asyncio.get_running_loop()
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
            started = loop.time()
            with inventory_module.shared_wait_budget():
                results = [
                    await asyncio.wait_for(
                        self.service.get_current_or_cached_snapshot(selected_enclosure_id=SHELF),
                        timeout=ANSWER_CEILING_SECONDS,
                    )
                    for _ in range(3)
                ]
            elapsed = loop.time() - started
        self.assertGreaterEqual(elapsed, USER_WAIT_SECONDS)
        self.assertLess(elapsed, 2 * USER_WAIT_SECONDS)
        for snapshot, note in results:
            # Each read fell back to the cached view and says when it was read.
            self.assertIn("read at", note)
            self.assertIs(snapshot, self.service._cache[SHELF])
        self.assert_no_new_appliance_call()

    def scoped_reads(self):
        query = f"system_id={SYSTEM_ID}&enclosure_id={SHELF}"
        return {
            "inventory": call_app(self.application, "GET", "/api/inventory", query=query),
            "storage-views": call_app(self.application, "GET", "/api/storage-views", query=query),
            "smart-batch": call_app(self.application, "POST", "/api/slots/smart-batch", query=query, body={"slots": [0]}),
        }

    async def start_missing_shelf_refresh(self):
        self.service.invalidate_physical_enclosure_snapshot_cache(
            reason="test.refresh", enclosure_id=SHELF, invalidate_source_bundle=True,
        )
        self.appliance.hang_next = True
        self.service._schedule_background_snapshot_refresh(SHELF)
        await asyncio.wait_for(self.appliance.hung.wait(), timeout=HANG_TIMEOUT_SECONDS)
        self.assertNotIn(SHELF, self.service._cache)

    async def test_missing_scoped_reads_share_the_running_shelf_publication(self) -> None:
        self.patch_history_backend()
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0):
            await self.start_missing_shelf_refresh()
            requests = {**self.scoped_reads(), **{"view-" + k: v for k, v in self.storage_view_reads().items()},
                        "estimate": self.export()}
            followers = {name: asyncio.create_task(request) for name, request in requests.items()}
            done, _ = await asyncio.wait(followers.values(), timeout=2 * USER_WAIT_SECONDS)
            self.assertEqual([name for name, task in followers.items() if task in done], [])
            self.assert_no_new_appliance_call()
            self.appliance.answer.set()
            await asyncio.wait_for(asyncio.gather(*followers.values()), timeout=ANSWER_CEILING_SECONDS)
            for name, task in followers.items():
                with self.subTest(route=name):
                    status, headers, body = task.result()
                    self.assertEqual(status, 200, body[:300])
                    self.assertNotIn("retry-after", headers)
            self.assertIn(LATE_MARKER, json.loads(followers["inventory"].result()[2])["warnings"])
            self.assertIs(self.exported_snapshots[-1], self.service._cache[SHELF])
            self.assertEqual(json.loads(followers["smart-batch"].result()[2])["layout_bounds"], "verified")
            self.assert_no_new_appliance_call()

    async def test_unfinished_shelf_publication_answers_all_waiters_with_retry_after(self) -> None:
        self.appliance.ignore_cancellation = True
        await self.start_missing_shelf_refresh()
        self.patch_history_backend()
        requests = [self.export(), *self.scoped_reads().values(), *self.storage_view_reads().values(),
                    call_app(self.application, "GET", "/api/inventory",
                             query=f"system_id={SYSTEM_ID}&enclosure_id={SHELF}&force=true")]
        responses = await asyncio.wait_for(asyncio.gather(*requests), timeout=ANSWER_CEILING_SECONDS)
        for status, headers, body in responses:
            self.assertEqual((status, headers.get("retry-after")), (503, "2"), body[:300])
        self.assertFalse(self.appliance.answer.is_set())
        self.assert_no_new_appliance_call()

    async def test_scoped_reads_with_an_expired_view_answer_from_it(self) -> None:
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
            for name, request in self.scoped_reads().items():
                with self.subTest(route=name):
                    (status, headers, content), elapsed = await self.timed(request)
                    self.assertEqual(status, 200, content[:300])
                    self.assertNotIn("retry-after", headers)
                    self.assertLess(elapsed, ANSWER_CEILING_SECONDS)
            self.assert_no_new_appliance_call()

    async def test_scoped_reads_with_a_current_view_answer_at_once(self) -> None:
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_source_refresh()
            for name, request in self.scoped_reads().items():
                with self.subTest(route=name):
                    status, _headers, content = await self.read_before_source_refresh(request)
                    self.assertEqual(status, 200, content[:300])
            self.assert_no_new_appliance_call()

    async def test_scoped_reads_with_no_cached_view_answer_retryably_or_from_cache(self) -> None:
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
            self.service.invalidate_physical_enclosure_snapshot_cache(reason="test.rename", enclosure_id=SHELF)
            responses = {name: await self.timed(request) for name, request in self.scoped_reads().items()}
            # Nothing can stand in for the shelf's view: a bounded, retryable
            # busy answer the page retries (#1144).
            for name in ("inventory", "storage-views"):
                with self.subTest(route=name):
                    (status, headers, content), elapsed = responses[name]
                    self.assertEqual(status, 503, content[:300])
                    self.assertIn("retry-after", headers)
                    self.assertIn("still refreshing", json.loads(content)["detail"])
                    self.assertLess(elapsed, ANSWER_CEILING_SECONDS)
            # The SMART batch answers from the SMART cache and says the layout
            # could not be checked, as it does whenever the layout is unknown.
            (status, _headers, content), _elapsed = responses["smart-batch"]
            self.assertEqual(status, 200, content[:300])
            self.assertEqual(json.loads(content)["layout_bounds"], "unavailable")
            self.assert_no_new_appliance_call()

    # Storage-view SMART and history reads resolve the view's slots from the
    # inventory view first. Unlike a physical bay, a view slot cannot be
    # matched to a disk without it, so with no cached view at all they answer
    # the retryable 503 the page retries; with any cached view they answer 200.

    def storage_view_reads(self):
        query = f"system_id={SYSTEM_ID}&enclosure_id={SHELF}&window_hours=24"
        base = "/api/storage-views/primary-chassis"
        return {
            "slot-smart": call_app(self.application, "GET", f"{base}/slots/0/smart", query=query),
            "smart-batch": call_app(self.application, "POST", f"{base}/slots/smart-batch", query=query, body={"slots": [0]}),
            "slot-history": call_app(self.application, "GET", f"{base}/slots/0/history", query=query),
            "view-history": call_app(self.application, "GET", f"{base}/history", query=query),
        }

    def patch_history_backend(self) -> None:
        backend = AsyncMock()
        backend.configured = False
        backend.get_slot_history.return_value = {"configured": False}
        backend.get_scopes_history.return_value = {"configured": False, "scopes": []}
        patcher = patch.object(app_routes, "get_history_backend", return_value=backend)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_storage_view_smart_and_history_with_a_current_view_answer_at_once(self) -> None:
        self.patch_history_backend()
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_source_refresh()
            for name, request in self.storage_view_reads().items():
                with self.subTest(route=name):
                    status, _headers, content = await self.read_before_source_refresh(request)
                    self.assertEqual(status, 200, content[:300])
            self.assert_no_new_appliance_call()

    async def test_storage_view_smart_and_history_with_an_expired_view_answer_from_it(self) -> None:
        self.patch_history_backend()
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
            for name, request in self.storage_view_reads().items():
                with self.subTest(route=name):
                    (status, headers, content), elapsed = await self.timed(request)
                    self.assertEqual(status, 200, content[:300])
                    self.assertNotIn("retry-after", headers)
                    self.assertLess(elapsed, ANSWER_CEILING_SECONDS)
            self.assert_no_new_appliance_call()

    async def test_storage_view_smart_and_history_with_no_cached_view_answer_retryably(self) -> None:
        self.patch_history_backend()
        with patch.object(inventory_module, "BACKGROUND_REFRESH_DEADLINE_SECONDS", 60.0, create=True):
            await self.start_hung_page_refresh()
            self.service.invalidate_physical_enclosure_snapshot_cache(reason="test.rename", enclosure_id=SHELF)
            for name, request in self.storage_view_reads().items():
                with self.subTest(route=name):
                    (status, headers, content), elapsed = await self.timed(request)
                    self.assertEqual(status, 503, content[:300])
                    self.assertIn("retry-after", headers)
                    self.assertIn("still refreshing", json.loads(content)["detail"])
                    self.assertLess(elapsed, ANSWER_CEILING_SECONDS)
            self.assert_no_new_appliance_call()


if __name__ == "__main__":
    unittest.main()
