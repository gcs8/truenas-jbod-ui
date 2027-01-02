from __future__ import annotations

import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import Request

from app import routes
from app.models.domain import LedAction, LedRequest, SlotView
from app.services import inventory as inventory_module
from app.services.ssh_probe import SSHCommandResult
from app.services.truenas_ws import TrueNASAPIError
from tests.inventory_fixtures import InventoryLedFixtures, sg_aes_header


class InventoryLedDispatchTests(InventoryLedFixtures, unittest.IsolatedAsyncioTestCase):
    async def test_ses_preflight_not_dispatched_tracks_whether_any_locate_ran(self) -> None:
        # CORE failed shelf read stops at preflight with not_dispatched=True.
        core_slot = SlotView(
            slot=7, slot_label="07", row_index=0, column_index=0, enclosure_id="shelf-a",
            led_supported=True, led_backend="ssh",
            ssh_ses_targets=[{"ses_device": "/dev/ses0", "ses_element_id": 7, "enclosure_id": "synthetic-shelf-a"}],
        )
        core_session = self.scripted_session({})
        core_session.run_command_owned.side_effect = lambda command, **_kwargs: SSHCommandResult(
            command=command, ok=False, stderr="synthetic map failure", exit_code=1,
        )
        core_service = self.ssh_led_service("core", core_slot, core_session)
        with self.assertRaises(TrueNASAPIError) as core_refused:
            await core_service.set_slot_led(7, LedAction.identify, "shelf-a", invalidate_snapshot=False)
        self.assertTrue(core_refused.exception.not_dispatched)

        # Multi-host sg_ses: when every host stops at preflight, not_dispatched stays True;
        # once any host attempts --set=ident, not_dispatched must become False.
        dual_cases = (
            ("both_preflight_read_fail", TrueNASAPIError, True, False, False),
            ("preflight_read_fail_then_moved", inventory_module.LedTargetMovedError, True, False, True),
            ("locate_fail_then_preflight_read_fail", TrueNASAPIError, False, True, False),
            ("locate_fail_then_moved", inventory_module.LedTargetMovedError, False, True, True),
        )
        for label, expected_exc, expected_not_dispatched, host_a_passes_preflight, host_b_moved in dual_cases:
            with self.subTest(case=label):
                slot = self.sg_slot(enclosure_id="synthetic-shelf-a")
                slot.ssh_ses_targets = [
                    {**slot.ssh_ses_targets[0], "ssh_host": "node-a.example.test"},
                    {**slot.ssh_ses_targets[0], "ssh_host": "node-b.example.test", "ses_device": "/dev/sg9"},
                ]
                slot.led_backend = "quantastor_sg_ses"
                service = self.led_service("quantastor", slot)
                service.schedule_led_snapshot_refresh = Mock()

                async def run_seq(
                    target_host: str | None,
                    commands: list[str],
                    *,
                    then=None,
                    reads_first=False,
                    _a_ok: bool = host_a_passes_preflight,
                    _b_moved: bool = host_b_moved,
                ) -> list[tuple[SSHCommandResult, float]]:
                    out: list[tuple[SSHCommandResult, float]] = []
                    pending = list(commands)
                    while pending:
                        for cmd in pending:
                            if " -p aes " in cmd:
                                if target_host == "node-a.example.test":
                                    res = (
                                        SSHCommandResult(command=cmd, ok=True, stdout=sg_aes_header("synthetic-shelf-a"), exit_code=0)
                                        if _a_ok
                                        else SSHCommandResult(command=cmd, ok=False, stderr="aes fail", exit_code=1)
                                    )
                                elif _b_moved:
                                    res = SSHCommandResult(command=cmd, ok=True, stdout=sg_aes_header("synthetic-shelf-b"), exit_code=0)
                                else:
                                    res = SSHCommandResult(command=cmd, ok=False, stderr="aes fail", exit_code=1)
                            else:
                                res = SSHCommandResult(command=cmd, ok=False, stderr="locate failed", exit_code=1)
                            out.append((res, 0.0))
                        if then is None:
                            break
                        pending, then = then([r for r, _d in out]), None
                    return out

                service._run_led_ssh_sequence = AsyncMock(side_effect=run_seq)
                with self.assertRaises(expected_exc) as refused:
                    await service.set_slot_led(0, LedAction.identify, "shelf-a", invalidate_snapshot=False)
                self.assertEqual(refused.exception.not_dispatched, expected_not_dispatched)

        # API fallback to SES preflight refusal must stay not_dispatched=False because API ran first.
        api_slot = self.sg_slot(enclosure_id="synthetic-shelf-a")
        api_slot.led_backend = "api"
        api_slot.ssh_ses_device, api_slot.ssh_ses_element_id = "/dev/sg27", 0
        api_session = self.scripted_session({
            "-p aes /dev/sg27": self.SG_AES_SHELF_A.replace("synthetic-shelf-a", "synthetic-shelf-b"),
        })
        api_service = self.ssh_led_service("scale", api_slot, api_session)
        api_service.truenas_client.set_slot_status = AsyncMock(side_effect=TrueNASAPIError("API failed"))
        with self.assertRaises(inventory_module.LedTargetMovedError) as api_refused:
            await api_service.set_slot_led(0, LedAction.identify, "shelf-a", invalidate_snapshot=False)
        self.assertFalse(api_refused.exception.not_dispatched)

    async def test_a_press_from_an_outdated_page_lights_the_bay_and_names_the_disk_there_now(self) -> None:
        endpoint = next(route.endpoint for route in routes.build_router().routes if getattr(route, "path", "") == "/api/slots/{slot}/led")
        disk = {"present": True, "device_name": "da7", "serial": "SER-B"}
        now_b = "The page was out of date: it showed disk SER-A in bay 00. When you pressed, the last reading had disk SER-B (da7) for that bay. Use Refresh to update the page."
        cases = (
            ("another disk", "SER-A", disk, now_b),
            ("another disk, no name", "SER-A", {**disk, "device_name": None}, "The page was out of date: it showed disk SER-A in bay 00. When you pressed, the last reading had disk SER-B for that bay. Use Refresh to update the page."),
            ("another disk and a notice of the light", "SER-A", {**disk, "led_notices": {"api": "Synthetic notice."}}, f"Synthetic notice. {now_b}"),
            ("empty bay", "SER-A", {"present": False}, "The page was out of date: it showed disk SER-A in bay 00. When you pressed, the last reading had no disk for that bay. Use Refresh to update the page."),
            ("same disk", "ser-b ", disk, None),
            ("same disk, written by another source", "SERB", disk, None),
            ("perhaps the same, one is longer", "SER-B7", disk, None),
            ("no real serial on the page", "unknown", disk, None),
            ("no real serial on the page, empty bay", "N/A", {"present": False}, None),
            ("disk without a serial", "SER-A", {"present": True, "device_name": "da7"}, None),
            ("bay not read", "SER-A", {"present": False, "presence_known": False}, None),
            ("no serial on the page", None, disk, None),
        )
        for label, shown, bay, warning in cases:
            for action in (LedAction.identify, LedAction.clear):
                with self.subTest(case=label, action=action.value):
                    service = self.led_service("core", SlotView(
                        slot=0, slot_label="00", row_index=0, column_index=0, enclosure_id="shelf-a",
                        led_supported=True, led_backend="api", **bay,
                    ))
                    service.schedule_led_snapshot_refresh = Mock()
                    registry = Mock()
                    registry.get_service.return_value = service
                    with patch.object(routes, "get_inventory_registry", return_value=registry):
                        response = await endpoint(
                            request=Request({"type": "http"}), slot=0, system_id=service.system.id, enclosure_id="shelf-a",
                            payload=LedRequest.model_validate({"action": action, "shown_serial": shown}),
                        )
                    reply = json.loads(response.body)
                    service.truenas_client.set_slot_status.assert_awaited_once_with("shelf-a", 1, action.value)
                    if action == LedAction.clear and warning:
                        warning = warning.removeprefix("Synthetic notice. ")
                    self.assertEqual(reply.get("warning"), warning)

    async def test_the_disk_is_the_one_read_before_the_command_not_one_that_arrives_meanwhile(self) -> None:
        def bay(serial: str) -> SlotView:
            return SlotView(
                slot=0, slot_label="00", row_index=0, column_index=0, enclosure_id="shelf-a",
                led_supported=True, led_backend="api", present=True, serial=serial,
            )

        for shown, warning in (("SER-B", None), ("SER-A", "it showed disk SER-A in bay 00. When you pressed, the last reading had disk SER-B")):
            with self.subTest(shown=shown):
                service = self.led_service("core", bay("SER-B"))

                async def newer_reading(*_: object, service=service) -> None:
                    service._resolve_led_slot = Mock(return_value=bay("SER-C"))

                service.truenas_client.set_slot_status.side_effect = newer_reading
                reply = await service.set_slot_led(0, LedAction.identify, "shelf-a", invalidate_snapshot=False, shown_serial=shown)
                self.assertIn(warning or "", reply.get("warning", ""))
                self.assertNotIn("SER-C", str(reply))

    async def test_cold_start_locate_bounds_only_new_named_read_and_fills_cache(self) -> None:
        import asyncio
        import tempfile
        from app.config import Settings, SystemConfig, TrueNASConfig
        from app.models.domain import EnclosureOption, InventorySnapshot, SourceStatus
        from app.services import inventory_led_dispatch as dispatch
        from tests.inventory_fixtures import build_inventory_service

        def shelf_snap(shelf_id: str, **slot_updates: object) -> InventorySnapshot:
            bay = SlotView(
                slot=0, slot_label="00", row_index=0, column_index=0,
                enclosure_id=shelf_id, led_supported=True, led_backend="api", **slot_updates,
            )
            return InventorySnapshot(
                slots=[bay], refresh_interval_seconds=30, selected_enclosure_id=shelf_id,
                enclosures=[EnclosureOption(id=shelf_id, label=shelf_id)],
                sources={"api": SourceStatus(enabled=True, ok=True)},
            )

        with tempfile.TemporaryDirectory() as tmp:
            # 1. Cold start with named shelf reads inventory and lights the bay.
            service = build_inventory_service(Settings(), SystemConfig(id="cold", truenas=TrueNASConfig(platform="core")), AsyncMock(), AsyncMock(), tmp)
            service._build_snapshot = AsyncMock(return_value=shelf_snap("shelf-a"))
            await service.set_slot_led(0, LedAction.identify, "shelf-a", invalidate_snapshot=False)
            service.truenas_client.set_slot_status.assert_awaited_once_with("shelf-a", 1, "IDENTIFY")

            # 2. Cold start when shelf-a is gone refuses and never lights shelf-b.
            gone = build_inventory_service(Settings(), SystemConfig(id="gone", truenas=TrueNASConfig(platform="core")), AsyncMock(), AsyncMock(), tmp)
            gone._build_snapshot = AsyncMock(return_value=shelf_snap("shelf-b"))
            with self.assertRaises(TrueNASAPIError) as refused:
                await gone.set_slot_led(0, LedAction.identify, "shelf-a", invalidate_snapshot=False)
            self.assertTrue(refused.exception.not_dispatched)
            gone.truenas_client.set_slot_status.assert_not_awaited()

            # 3. Timeout refuses cleanly, leaves the read filling the cache, lights nothing later, and next press works.
            slow = build_inventory_service(Settings(), SystemConfig(id="slow", truenas=TrueNASConfig(platform="core")), AsyncMock(), AsyncMock(), tmp)
            release = asyncio.Event()

            async def delayed_build(**_kwargs):
                await release.wait()
                return shelf_snap("shelf-a")

            slow._build_snapshot = AsyncMock(side_effect=delayed_build)
            with patch.object(dispatch, "LED_COLD_START_READ_TIMEOUT_SECONDS", 0.05):
                with self.assertRaisesRegex(TrueNASAPIError, "Timed out") as timed_out:
                    await slow.set_slot_led(0, LedAction.identify, "shelf-a", invalidate_snapshot=False)
            self.assertTrue(timed_out.exception.not_dispatched)
            release.set()
            await asyncio.gather(*list(slow._cold_led_reads.values()))
            slow.truenas_client.set_slot_status.assert_not_awaited()
            await slow.set_slot_led(0, LedAction.identify, "shelf-a", invalidate_snapshot=False)
            slow.truenas_client.set_slot_status.assert_awaited_once_with("shelf-a", 1, "IDENTIFY")
            self.assertEqual(slow._build_snapshot.await_count, 1)

            # 3b. A press arriving while the timed-out read is still running joins it and succeeds once ready.
            joining = build_inventory_service(Settings(), SystemConfig(id="join", truenas=TrueNASConfig(platform="core")), AsyncMock(), AsyncMock(), tmp)
            release_join = asyncio.Event()

            async def delayed_join(**_kwargs):
                await release_join.wait()
                return shelf_snap("shelf-a")

            joining._build_snapshot = AsyncMock(side_effect=delayed_join)
            with patch.object(dispatch, "LED_COLD_START_READ_TIMEOUT_SECONDS", 0.05):
                with self.assertRaisesRegex(TrueNASAPIError, "Timed out"):
                    await joining.set_slot_led(0, LedAction.identify, "shelf-a", invalidate_snapshot=False)
            second_press = asyncio.create_task(joining.set_slot_led(0, LedAction.identify, "shelf-a", invalidate_snapshot=False))
            await asyncio.wait({second_press}, timeout=0)
            release_join.set()
            await second_press
            joining.truenas_client.set_slot_status.assert_awaited_once_with("shelf-a", 1, "IDENTIFY")
            self.assertEqual(joining._build_snapshot.await_count, 1)

            # 4. Existing main reads (default shelf and remembered target needing reread) have no cold-start timeout.
            for label, enc_id, seed_reread in (("default-shelf", None, False), ("remembered-reread", "shelf-a", True)):
                with self.subTest(case=label):
                    existing = build_inventory_service(Settings(), SystemConfig(id=label, truenas=TrueNASConfig(platform="core")), AsyncMock(), AsyncMock(), tmp)
                    if seed_reread:
                        reread_snap = shelf_snap("shelf-a", ssh_ses_device="/dev/ses0", ssh_ses_element_id=0)
                        existing._remember_led_snapshot("shelf-a", reread_snap)
                    ready = asyncio.Event()

                    async def slow_existing(**_kwargs):
                        asyncio.get_running_loop().call_later(0.05, ready.set)
                        await ready.wait()
                        return shelf_snap("shelf-a")

                    existing._build_snapshot = AsyncMock(side_effect=slow_existing)
                    with patch.object(dispatch, "LED_COLD_START_READ_TIMEOUT_SECONDS", 0.01):
                        await existing.set_slot_led(0, LedAction.identify, enc_id, invalidate_snapshot=False)
                    existing.truenas_client.set_slot_status.assert_awaited_once_with("shelf-a", 1, "IDENTIFY")

            # 5. Lease requests stay cache-only and never call get_snapshot.
            leased = build_inventory_service(Settings(), SystemConfig(id="lease", truenas=TrueNASConfig(platform="core")), AsyncMock(), AsyncMock(), tmp)
            leased.get_snapshot = AsyncMock(side_effect=AssertionError("lease must stay cache-only"))
            for enc_id in ("shelf-a", None):
                with self.subTest(lease_enclosure=enc_id), dispatch.led_cache_only(True), self.assertRaises(TrueNASAPIError) as lease_err:
                    await leased.set_slot_led(0, LedAction.clear, enc_id, invalidate_snapshot=False)
                self.assertTrue(lease_err.exception.not_dispatched)
            leased.get_snapshot.assert_not_awaited()
