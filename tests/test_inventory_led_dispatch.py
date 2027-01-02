from __future__ import annotations

import json
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException, Request

from app import routes
from app.config import Settings, SSHConfig, SystemConfig, TrueNASConfig
from app.models.domain import LedAction, LedRequest, SlotView, SourceStatus
from app.services import inventory as inventory_module
from app.services.inventory_sources import InventorySourceBundle
from app.services.parsers import ParsedSSHData
from app.services.ssh_probe import SSHCommandResult
from app.services.truenas_ws import TrueNASAPIError, TrueNASRawData
from tests.inventory_fixtures import InventoryLedFixtures, build_inventory_service, sg_aes_header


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
                        if action == LedAction.identify and warning is not None:
                            with self.assertRaises(HTTPException) as refused:
                                await endpoint(
                                    request=Request({"type": "http"}), slot=0, system_id=service.system.id, enclosure_id="shelf-a",
                                    payload=LedRequest.model_validate({"action": action, "shown_serial": shown}),
                                )
                            service.truenas_client.set_slot_status.assert_not_awaited()
                            self.assertEqual(refused.exception.status_code, 400)
                            self.assertEqual(refused.exception.headers, {"X-LED-Dispatch": "not-started"})
                            expected_detail = warning.removeprefix("Synthetic notice. ").replace(
                                "for that bay.", "for that bay, so no light was turned on."
                            )
                            self.assertEqual(refused.exception.detail, expected_detail)
                            continue
                        response = await endpoint(
                            request=Request({"type": "http"}), slot=0, system_id=service.system.id, enclosure_id="shelf-a",
                            payload=LedRequest.model_validate({"action": action, "shown_serial": shown}),
                        )
                    reply = json.loads(response.body)
                    service.truenas_client.set_slot_status.assert_awaited_once_with("shelf-a", 1, action.value)
                    if action == LedAction.clear and warning:
                        warning = warning.removeprefix("Synthetic notice. ").replace(
                            "for that bay.", "for that bay, so the light may still be on."
                        )
                        self.assertIs(reply.get("confirmed"), False)
                        self.assertIsNone(reply.get("identify_active"))
                    self.assertEqual(reply.get("warning"), warning)

    async def test_the_disk_is_the_one_read_before_the_command_not_one_that_arrives_meanwhile(self) -> None:
        def bay(serial: str) -> SlotView:
            return SlotView(
                slot=0, slot_label="00", row_index=0, column_index=0, enclosure_id="shelf-a",
                led_supported=True, led_backend="api", present=True, serial=serial,
            )

        for action, shown, warning in (
            (LedAction.identify, "SER-B", None),
            (LedAction.identify, "SER-A", "it showed disk SER-A in bay 00. When you pressed, the last reading had disk SER-B"),
            (LedAction.clear, "SER-A", "it showed disk SER-A in bay 00. When you pressed, the last reading had disk SER-B"),
        ):
            with self.subTest(action=action.value, shown=shown):
                service = self.led_service("core", bay("SER-B"))

                async def newer_reading(*_: object, service=service) -> None:
                    service._resolve_led_slot = Mock(return_value=bay("SER-C"))

                service.truenas_client.set_slot_status.side_effect = newer_reading
                if action == LedAction.identify and warning is not None:
                    with self.assertRaises(TrueNASAPIError) as refused:
                        await service.set_slot_led(0, action, "shelf-a", invalidate_snapshot=False, shown_serial=shown)
                    self.assertTrue(refused.exception.not_dispatched)
                    service.truenas_client.set_slot_status.assert_not_awaited()
                    self.assertIn(warning, str(refused.exception))
                    self.assertNotIn("SER-C", str(refused.exception))
                    continue
                reply = await service.set_slot_led(0, action, "shelf-a", invalidate_snapshot=False, shown_serial=shown)
                self.assertIn(warning or "", reply.get("warning", ""))
                self.assertNotIn("SER-C", str(reply))

    async def test_ses_bay_zero_invalid_keeps_slot_base_and_guards_stale_identify_and_clear(self) -> None:
        endpoint = next(route.endpoint for route in routes.build_router().routes if getattr(route, "path", "") == "/api/slots/{slot}/led")
        shelf, shelf_one = "5" + "e" * 7 + "0" * 6 + "24", "5" + "e" * 7 + "0" * 6 + "25"
        ok_sources = {"api": SourceStatus(enabled=True, ok=True), "ssh": SourceStatus(enabled=True, ok=True)}

        def make_sg_bundle(shelf_id: str, *, base: int, first_state: str) -> tuple[str, InventorySourceBundle]:
            lines = ["  ExampleCo Shelf 0001", sg_aes_header(shelf_id).rstrip("\n"), "  Element type: Array device slot, subenclosure id: 0 [ti=0]"]
            disks = []
            for idx in range(24):
                pos = (idx % 6) * 4 + idx // 6
                bay = pos + base
                if pos == 0 and first_state == "missing":
                    continue
                lines.append(f"    Element index: {idx} eiioe=0")
                if pos == 0 and first_state == "invalid":
                    lines.append("      flagged as invalid (no further information)")
                    continue
                sas = "0" if (pos == 0 and first_state == "empty") else f"5eeeee000000{bay:04d}"
                lines.append(
                    f"      Transport protocol: SAS\n      number of phys: 1, not all phys: 0, device slot number: {bay}\n"
                    f"      phy index: 0\n        SAS device type: {'no SAS device attached' if sas == '0' else 'end device'}\n        SAS address: 0x{sas}"
                )
                if sas != "0":
                    disks.append({"name": f"sd{chr(97 + pos)}", "serial": f"SANITIZED-DISK-{chr(65 + pos)}", "lunid": sas})
            aes = "\n".join(lines) + "\n"
            return aes, InventorySourceBundle(TrueNASRawData([], disks, [], {}, []), {"sg_ses -p aes /dev/sg27": aes}, True, [], ok_sources, ParsedSSHData(), ParsedSSHData())

        def make_core_bundle(shelf_id: str, *, include_zero: bool) -> InventorySourceBundle:
            lines = ["ses0:", "  Enclosure Name: ExampleCo Shelf 0001", f"  Enclosure ID: {shelf_id}"]
            disks = []
            for pos in range(0 if include_zero else 1, 24):
                lines.append(f"  Element {pos}, Type: Array Device Slot\n    Status: OK (0x01 0x00 0x00 0x00)\n    Description: Slot{pos:02d}\n    Device Names: da{pos}")
                disks.append({"name": f"da{pos}", "serial": f"SANITIZED-DISK-{chr(65 + pos)}"})
            return InventorySourceBundle(TrueNASRawData([], disks, [], {}, []), {"sesutil map": "\n".join(lines) + "\n"}, True, [], ok_sources, ParsedSSHData(), ParsedSSHData())

        def make_service(tmp: str, shelf_id: str, base: int, first_state: str, *, platform: str = "scale", host: str = "host.example.test"):
            aes, bundle = make_sg_bundle(shelf_id, base=base, first_state=first_state)
            system = SystemConfig(id=f"{platform}-test", truenas=TrueNASConfig(platform=platform), ssh=SSHConfig(enabled=True, host=host))
            service = build_inventory_service(Settings(systems=[system]), system, AsyncMock(), AsyncMock(), tmp)
            service.require_bootstrap_writes, service.schedule_led_snapshot_refresh = Mock(return_value=None), Mock()
            service._get_inventory_source_bundle = AsyncMock(return_value=bundle)
            ec_text = "\n".join([
                f"  ExampleCo Shelf 0001\n  Primary enclosure logical identifier (hex): {shelf_id}\nEnclosure status diagnostic page:\n  Element type: Array device slot, subenclosure id: 0 [ti=0]",
                *(f"    Element {i} descriptor:\n      Predicted failure=0, Disabled=0, Swap=0, status: OK\n      Ident=0" for i in range(24)),
            ]) + "\n"
            cmds: list[str] = []

            async def fake_ssh(cmd: str, *_a: object, **_k: object) -> SSHCommandResult:
                cmds.append(cmd)
                return SSHCommandResult(command=cmd, ok=True, exit_code=0, stdout=aes if " -p aes " in cmd else ec_text if " -p ec " in cmd else "")

            service._run_ssh_command = fake_ssh
            return service, cmds

        async def call_led(service, shelf_id: str, slot: int, action: LedAction, shown: str | None):
            registry = Mock(get_service=Mock(return_value=service))
            with patch.object(routes, "get_inventory_registry", return_value=registry):
                try:
                    resp = await endpoint(request=Request({"type": "http"}), slot=slot, system_id=service.system.id, enclosure_id=shelf_id, payload=LedRequest(action=action, shown_serial=shown))
                    return resp.status_code, json.loads(resp.body), None
                except HTTPException as exc:
                    return exc.status_code, {"detail": exc.detail}, exc.headers

        with tempfile.TemporaryDirectory() as tmp:
            # SCALE: warm 0-based permuted shelf keeps 0-based numbering when bay 0 turns invalid or missing; 1-based stays 1-based.
            service, _ = make_service(tmp, shelf, 0, "occupied")
            snap0 = await service.get_snapshot(selected_enclosure_id=shelf)
            self.assertEqual((len(snap0.slots), snap0.slots[1].serial, snap0.slots[1].raw_status.get("ses_slot_number")), (24, "SANITIZED-DISK-B", 1))
            for state in ("invalid", "missing"):
                service._get_inventory_source_bundle = AsyncMock(return_value=make_sg_bundle(shelf, base=0, first_state=state)[1])
                snap_warm = await service.get_snapshot(selected_enclosure_id=shelf, force_refresh=True)
                self.assertEqual((len(snap_warm.slots), snap_warm.slots[0].serial, snap_warm.slots[1].serial, snap_warm.slots[1].raw_status.get("ses_slot_number")), (24, None, "SANITIZED-DISK-B", 1))
            for state in ("occupied", "empty", "invalid", "missing"):
                snap_1 = await make_service(tmp, shelf_one, 1, state)[0].get_snapshot(selected_enclosure_id=shelf_one)
                self.assertEqual((snap_1.slots[1].serial, snap_1.slots[1].raw_status.get("ses_slot_number")), ("SANITIZED-DISK-B", 2))

            # QuantaStor overlay path and CORE sesutil map keep the remembered 0-based numbering the same way.
            qs_svc, _ = make_service(tmp, shelf, 0, "occupied", platform="quantastor")
            for state in ("occupied", "invalid", "missing"):
                overlay, _ = await qs_svc._fetch_sg_ses_host_overlay(
                    "host.example.test", ["/dev/sg27"], failure_prefix="Quantastor SSH SES",
                    command_results=[SSHCommandResult(command="sudo -n /usr/bin/sg_ses -p aes /dev/sg27", ok=True, exit_code=0, stdout=make_sg_bundle(shelf, base=0, first_state=state)[0])],
                )
                self.assertEqual(overlay.ses_slot_candidates[1]["ses_slot_number"], 1)
            core_svc, _ = make_service(tmp, shelf, 0, "occupied", platform="core")
            for include_zero in (True, False):
                core_svc._get_inventory_source_bundle = AsyncMock(return_value=make_core_bundle(shelf, include_zero=include_zero))
                core_snap = await core_svc.get_snapshot(selected_enclosure_id=shelf, force_refresh=True)
                self.assertEqual((len(core_snap.slots), core_snap.slots[1].serial, core_snap.slots[1].raw_status.get("ses_slot_number")), (24, "SANITIZED-DISK-B", 1))

            # Settings change to another host must not inherit the old shelf's remembered base.
            reloaded, _ = make_service(tmp, shelf, 0, "invalid", host="other.example.test")
            reloaded.adopt_caches_from(service, keep_snapshots=False)
            self.assertEqual((await reloaded.get_snapshot(selected_enclosure_id=shelf)).slots[1].serial, "SANITIZED-DISK-C")

            # Cold start after restart: cold and stale Identify are refused before any command; stale Clear runs unconfirmed with notice; fresh Clear confirms off.
            cold_svc, cold_cmds = make_service(tmp, shelf, 0, "invalid")
            self.assertEqual((await call_led(cold_svc, shelf, 1, LedAction.identify, "SANITIZED-DISK-B"))[0::2] + (cold_cmds,), (400, {"X-LED-Dispatch": "not-started"}, []))
            self.assertEqual((await cold_svc.get_snapshot(selected_enclosure_id=shelf)).slots[1].serial, "SANITIZED-DISK-C")
            code, body, headers = await call_led(cold_svc, shelf, 1, LedAction.identify, "SANITIZED-DISK-B")
            self.assertEqual((code, headers, cold_cmds), (400, {"X-LED-Dispatch": "not-started"}, []))
            self.assertIn("so no light was turned on", str(body["detail"]))
            code, body, _ = await call_led(cold_svc, shelf, 1, LedAction.clear, "SANITIZED-DISK-B")
            self.assertEqual((code, body["confirmed"], body["identify_active"]), (200, False, None))
            self.assertIn("so the light may still be on", str(body.get("warning")))
            self.assertTrue(any("--dev-slot-num=2 --clear=ident" in c for c in cold_cmds))
            code, body, _ = await call_led(cold_svc, shelf, 1, LedAction.clear, "SANITIZED-DISK-C")
            self.assertEqual((code, body["confirmed"], body["identify_active"]), (200, True, False))
            self.assertNotIn("warning", body)
