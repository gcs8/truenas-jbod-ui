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
from app.services.parsers import ParsedSSHData, parse_sg_ses_aes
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
                        warning = warning.removeprefix("Synthetic notice. ")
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

        def make_bundle(shelf_id: str, *, base: int, first_state: str) -> tuple[str, InventorySourceBundle, dict[int, int]]:
            lines = ["  ExampleCo Shelf 0001", sg_aes_header(shelf_id).rstrip("\n"), "  Element type: Array device slot, subenclosure id: 0 [ti=0]"]
            raw = TrueNASRawData(enclosures=[], disks=[], pools=[], disk_temperatures={}, smart_test_results=[])
            for idx in range(24):
                pos = (idx % 6) * 4 + idx // 6
                bay = pos + base
                if pos == 0 and first_state == "missing":
                    continue
                lines.append(f"    Element index: {idx} eiioe=0")
                if pos == 0 and first_state == "invalid":
                    lines.append("      flagged as invalid (no further information)")
                    continue
                sas = "0" if (pos == 0 and first_state == "empty") else ("5" + "e" * 5 + "0" * 6 + f"{bay:04d}")
                dev_type = "no SAS device attached" if sas == "0" else "end device"
                lines.extend([
                    f"      Transport protocol: SAS\n      number of phys: 1, not all phys: 0, device slot number: {bay}",
                    f"      phy index: 0\n        SAS device type: {dev_type}\n        SAS address: 0x{sas}",
                ])
                if sas != "0":
                    raw.disks.append({"name": f"sd{chr(97 + pos)}", "serial": f"SANITIZED-DISK-{chr(65 + pos)}", "lunid": sas})
            aes_text = "\n".join(lines) + "\n"
            enc = parse_sg_ses_aes(aes_text, "sg_ses -p aes /dev/sg27")
            assert isinstance(enc, inventory_module.SESMapEnclosure)
            bundle = InventorySourceBundle(
                raw, {}, False, [],
                {"api": SourceStatus(enabled=True, ok=True), "ssh": SourceStatus(enabled=True, ok=True)},
                ParsedSSHData(ses_enclosures=[enc]), ParsedSSHData(),
            )
            return aes_text, bundle, {s.slot_number: s.element_id for s in enc.slots.values() if s.element_id is not None}

        def make_service(tmp: str, shelf_id: str, base: int, first_state: str):
            aes_text, bundle, slot_to_elem = make_bundle(shelf_id, base=base, first_state=first_state)
            system = SystemConfig(id="scale-test", truenas=TrueNASConfig(platform="scale"), ssh=SSHConfig(enabled=True, host="host.example.test"))
            service = build_inventory_service(Settings(systems=[system]), system, AsyncMock(), AsyncMock(), tmp)
            service.require_bootstrap_writes = Mock(return_value=None)
            service.schedule_led_snapshot_refresh = Mock()
            service._get_inventory_source_bundle = AsyncMock(return_value=bundle)
            cmds: list[str] = []
            lit: set[int] = set()

            async def fake_ssh(cmd: str, *_a: object, **_k: object) -> SSHCommandResult:
                cmds.append(cmd)
                if " -p aes " in cmd:
                    return SSHCommandResult(command=cmd, ok=True, exit_code=0, stdout=aes_text)
                if " -p ec " in cmd:
                    ec = [f"  ExampleCo Shelf 0001\n  Primary enclosure logical identifier (hex): {shelf_id}\nEnclosure status diagnostic page:\n  Element type: Array device slot, subenclosure id: 0 [ti=0]"]
                    ec.extend(f"    Element {i} descriptor:\n      Predicted failure=0, Disabled=0, Swap=0, status: OK\n      Ident={1 if i in lit else 0}" for i in range(24))
                    return SSHCommandResult(command=cmd, ok=True, exit_code=0, stdout="\n".join(ec) + "\n")
                if "--set=ident" in cmd or "--clear=ident" in cmd:
                    elem = slot_to_elem.get(int(cmd.split("--dev-slot-num=", 1)[1].split(" ", 1)[0]))
                    if elem is not None:
                        (lit.add if "--set=ident" in cmd else lit.discard)(elem)
                return SSHCommandResult(command=cmd, ok=True, exit_code=0, stdout="")

            service._run_ssh_command = fake_ssh
            return service, cmds, lit

        async def call_led(service, shelf_id: str, slot: int, action: LedAction, shown: str | None):
            registry = Mock()
            registry.get_service.return_value = service
            with patch.object(routes, "get_inventory_registry", return_value=registry):
                try:
                    resp = await endpoint(request=Request({"type": "http"}), slot=slot, system_id=service.system.id, enclosure_id=shelf_id, payload=LedRequest(action=action, shown_serial=shown))
                    return resp.status_code, json.loads(resp.body), None
                except HTTPException as exc:
                    return exc.status_code, {"detail": exc.detail}, exc.headers

        with tempfile.TemporaryDirectory() as tmp:
            # Warm 0-based permuted shelf keeps 0-based numbering when bay 0 turns invalid or missing; 1-based stays 1-based.
            service, _, _ = make_service(tmp, shelf, 0, "occupied")
            snap0 = await service.get_snapshot(selected_enclosure_id=shelf)
            self.assertEqual((len(snap0.slots), snap0.slots[1].serial, snap0.slots[1].raw_status.get("ses_slot_number")), (24, "SANITIZED-DISK-B", 1))
            for state in ("invalid", "missing"):
                _, lost_bundle, _ = make_bundle(shelf, base=0, first_state=state)
                service._get_inventory_source_bundle = AsyncMock(return_value=lost_bundle)
                snap_warm = await service.get_snapshot(selected_enclosure_id=shelf, force_refresh=True)
                self.assertEqual((len(snap_warm.slots), snap_warm.slots[0].serial, snap_warm.slots[1].serial, snap_warm.slots[1].raw_status.get("ses_slot_number")), (24, None, "SANITIZED-DISK-B", 1))
            for state in ("occupied", "empty", "invalid", "missing"):
                svc_1, _, _ = make_service(tmp, shelf_one, 1, state)
                snap_1 = await svc_1.get_snapshot(selected_enclosure_id=shelf_one)
                self.assertEqual((snap_1.slots[1].serial, snap_1.slots[1].raw_status.get("ses_slot_number")), ("SANITIZED-DISK-B", 2))

            # Cold start after restart: cold Identify stays refused; after snapshot, stale Identify is refused before any command; Clear runs and is unconfirmed.
            cold_svc, cold_cmds, _ = make_service(tmp, shelf, 0, "invalid")
            self.assertEqual((await call_led(cold_svc, shelf, 1, LedAction.identify, "SANITIZED-DISK-B"))[0::2] + (cold_cmds,), (400, {"X-LED-Dispatch": "not-started"}, []))
            self.assertEqual((await cold_svc.get_snapshot(selected_enclosure_id=shelf)).slots[1].serial, "SANITIZED-DISK-C")
            code, body, headers = await call_led(cold_svc, shelf, 1, LedAction.identify, "SANITIZED-DISK-B")
            self.assertEqual((code, headers, cold_cmds), (400, {"X-LED-Dispatch": "not-started"}, []))
            self.assertIn("so no light was turned on", str(body["detail"]))
            code, body, _ = await call_led(cold_svc, shelf, 1, LedAction.clear, "SANITIZED-DISK-B")
            self.assertEqual((code, body["confirmed"], body["identify_active"]), (200, False, None))
            self.assertTrue(any("--dev-slot-num=2 --clear=ident" in c for c in cold_cmds))

            # Same process: Clear on a shifted bay is unconfirmed even without shown_serial, while Clear on the lit position confirms off.
            svc_shift, shift_cmds, lit_elems = make_service(tmp, shelf, 0, "occupied")
            snap_before = await svc_shift.get_snapshot(selected_enclosure_id=shelf)
            self.assertEqual((await call_led(svc_shift, shelf, 1, LedAction.identify, "SANITIZED-DISK-B"))[0], 200)
            self.assertEqual(lit_elems, {6})
            svc_shift._led_slot_targets[(shelf, 1)] = snap_before.slots[2].model_copy(deep=True, update={"slot": 1, "slot_label": "01"})
            svc_shift._led_slot_targets[(shelf, 0)] = snap_before.slots[1].model_copy(deep=True, update={"slot": 0, "slot_label": "00"})
            code, body, _ = await call_led(svc_shift, shelf, 1, LedAction.clear, None)
            self.assertEqual((code, body["confirmed"], body["identify_active"], lit_elems), (200, False, None, {6}))
            self.assertIn("another hardware position", str(body.get("warning")))
            code, body, _ = await call_led(svc_shift, shelf, 0, LedAction.clear, None)
            self.assertEqual((code, body["confirmed"], body["identify_active"], lit_elems), (200, True, False, set()))
            self.assertNotIn("warning", body)
