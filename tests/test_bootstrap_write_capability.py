"""Sudo writes need a matching receipt; independent transports and CLEAR do not."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from fastapi import HTTPException, Request
from fastapi.routing import APIRoute

from admin_service.services.account_bootstrap import ServiceAccountBootstrapService
from app import main, routes
from app.models.domain import (
    DiskInventorySyncMode, DiskInventorySyncRequest, DiskInventorySyncResult, InventorySnapshot, LedAction, LedRequest,
    MappingRequest, SlotView, SystemLocatorRequest, SystemSetupBootstrapRequest,
)
from app.services.bootstrap_grants import _receipt, recording_bootstrap
from app.services.truenas_ws import TrueNASAPIError
from tests.test_account_bootstrap import FakeProbe
from tests.test_background_refresh_busy_routes import FakeAppliance, SHELF, build_service


class BootstrapWriteCapabilityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = directory.name
        self.config = str(Path(self.root) / "config.yaml")

    def bootstrap(self, allow, *, probe=FakeProbe, **changes):
        args = dict(platform="scale", host="nas.example.test", bootstrap_user="root",
                    bootstrap_password="fixture-only", service_public_key="ssh-ed25519 fixture",
                    allow_write_commands=allow)
        return ServiceAccountBootstrapService(self.config, probe_factory=probe).bootstrap_service_account(
            SystemSetupBootstrapRequest(**(args | changes)))

    def reader(self):
        service = build_service(self.root, FakeAppliance())
        service.settings.config_file = self.config
        return service

    async def capability(self, service):
        snapshot = await service.get_snapshot(force_refresh=True, selected_enclosure_id=SHELF)
        capabilities = snapshot.model_dump(mode="json")["capabilities"]
        self.assertIn("write_rules_installed", capabilities)
        return capabilities["write_rules_installed"]

    async def test_persisted_evidence_is_bound_to_target_and_account(self):
        for installed, status in ((None, "partial"), (True, "available"), (False, "unavailable")):
            with self.subTest(installed=installed):
                if installed is not None:
                    self.assertTrue(self.bootstrap(installed)["ok"])
                cap = await self.capability(self.reader())
                self.assertEqual(cap["status"], status)
                if installed is not True:
                    self.assertIn("bootstrap", cap["summary"].lower())
        self.bootstrap(True)
        for changed in ({"host": "other.example.test"}, {"port": 2222}, {"user": "other"},
                        {"extra_hosts": ["peer.example.test"]}):
            with self.subTest(changed=changed):
                reader = self.reader()
                reader.system.ssh = reader.system.ssh.model_copy(update=changed)
                self.assertEqual((await self.capability(reader))["status"], "partial")

    async def test_unverified_rebootstrap_drops_old_proof(self):
        class Partial(FakeProbe):
            def run_command_sync(self, *args, **kwargs):
                result = super().run_command_sync(*args, **kwargs)
                result.stdout = "BOOTSTRAP_SUDO_RULES_INSTALLED=0"
                return result

        self.bootstrap(True)
        self.assertFalse(self.bootstrap(False, probe=Partial)["ok"])
        self.assertEqual((await self.capability(self.reader()))["status"], "partial")

    def test_mapping_still_clears_by_default(self):
        self.assertTrue(MappingRequest(expected_revision="a" * 64).clear_identify_after_save)
        self.assertFalse(MappingRequest(expected_revision="a" * 64, clear_identify_after_save=False).clear_identify_after_save)

    @unittest.skipIf(os.name == "nt", "Open-file replacement semantics are POSIX-specific")
    def test_rebootstrap_publishes_whole_receipts_under_one_lock(self):
        args = (self.config, "nas.example.test", 22, "jbodmap")
        path = _receipt(*args)
        self.bootstrap(True)
        with path.open("rb") as previous, recording_bootstrap(*args, "scale") as record:
            self.assertEqual(path.read_bytes(), b"scale:unverified\n", "invalidate stale opt-in without exposing an empty file")
            with self.assertRaisesRegex(ValueError, "lock"), recording_bootstrap(*args, "scale"):
                self.fail("a second writer entered during bootstrap")
            record(False)
            self.assertEqual(path.read_bytes(), b"scale:read\n")
            self.assertEqual(previous.read(), b"scale:write\n", "replacement changed an existing reader's inode")
            with self.assertRaisesRegex(ValueError, "lock"), recording_bootstrap(*args, "scale"):
                self.fail("publishing replaced the writer lock")

    def target(self, backend, *, ssh_enabled=True):
        service = self.reader()
        service.system.ssh.enabled = ssh_enabled
        slot = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, enclosure_id=SHELF,
                        led_supported=True, led_backend=backend, ssh_ses_device="/dev/ses0", ssh_ses_element_id=0,
                        ssh_ses_targets=[{"enclosure_id": SHELF}], raw_status={"bmc_controller_id": 0, "bmc_physical_index": 0})
        snapshot = InventorySnapshot(slots=[slot], selected_enclosure_id=SHELF, refresh_interval_seconds=30)
        service.get_snapshot = AsyncMock(return_value=snapshot)
        service.peek_cached_snapshot = Mock(return_value=snapshot)
        service._cache[SHELF] = snapshot
        service._set_slot_led_over_ssh = AsyncMock(return_value={})
        service._set_unifi_slot_led_over_ssh = AsyncMock(return_value={})
        service.bmc_service = Mock()
        service.schedule_led_snapshot_refresh = Mock()
        return service

    async def post(self, service, path, **kwargs):
        registry = Mock()
        registry.get_service.return_value = service
        with patch.object(routes, "get_inventory_registry", return_value=registry):
            endpoint = next(r.endpoint for r in main.app.routes if isinstance(r, APIRoute) and r.path == path and "POST" in r.methods)
            return await endpoint(system_id=service.system.id, **kwargs)

    async def led(self, service, action, **lease):
        return await self.post(service, "/api/slots/{slot}/led", slot=0, enclosure_id=SHELF,
                               request=Request({"type": "http"}), payload=LedRequest(action=action, **lease))

    async def test_non_sudo_identify_does_not_need_ssh_bootstrap(self):
        for backend in ("api", "unifi_fault", "supermicro_bmc"):
            with self.subTest(backend=backend):
                service = self.target(backend, ssh_enabled=False)
                await self.led(service, "IDENTIFY")
                if backend == "api":
                    service.truenas_client.set_slot_status.assert_awaited_once()
                elif backend == "unifi_fault":
                    service._set_unifi_slot_led_over_ssh.assert_awaited_once()
                else:
                    service.bmc_service.set_drive_identify.assert_called_once_with(0, 0, True)
                service._set_slot_led_over_ssh.assert_not_awaited()

    async def test_ssh_disabled_capability_does_not_recommend_bootstrap(self):
        reader = self.reader()
        reader.system.ssh.enabled = False
        cap = await self.capability(reader)
        self.assertEqual(cap["status"], "unsupported")
        self.assertNotIn("bootstrap", cap["summary"].lower())

    async def test_issue_validates_target_before_checking_sudo_receipt(self):
        service = self.target("ssh")
        for known, status in ((False, 404), (True, 409)):
            with self.subTest(known=known), self.assertRaises(HTTPException) as refused:
                await self.post(service, "/api/slots/{slot}/led", slot=0 if known else 99, enclosure_id=SHELF,
                                request=Request({"type": "http"}), payload=LedRequest(action=LedAction.issue, lease_generation=uuid4()))
            self.assertEqual(refused.exception.status_code, status)
            self.assertEqual((refused.exception.headers or {}).get("X-LED-Dispatch"), "not-started")
            self.assertEqual("bootstrap" in refused.exception.detail.lower(), known)
        service._set_slot_led_over_ssh.assert_not_awaited()

    async def test_bmc_system_locator_does_not_need_ssh_bootstrap(self):
        service = self.target("supermicro_bmc", ssh_enabled=False)
        service.system.bmc.enabled = True
        service.bmc_service.set_uid_active.return_value = True
        result = await self.post(service, "/api/system-locator", payload=SystemLocatorRequest(active=True))
        self.assertTrue(result.active)
        service.bmc_service.set_uid_active.assert_called_once_with(True)

    async def test_clear_with_unknown_receipt_still_dispatches(self):
        service = self.target("scale_sg_ses")
        await self.led(service, "CLEAR")
        service._set_slot_led_over_ssh.assert_awaited_once()

    async def test_active_lease_clear_after_receipt_lost(self):
        self.bootstrap(True)
        service = self.target("scale_sg_ses")
        lease = {"lease_generation": uuid4()}
        issued = await self.led(service, "ISSUE", **lease)
        lease["lease_boot_epoch"] = json.loads(issued.body)["lease_boot_epoch"]
        await self.led(service, "IDENTIFY", **lease)
        _receipt(self.config, "nas.example.test", 22, "jbodmap").unlink()
        cleared = await self.led(service, "CLEAR", **lease)
        self.assertFalse(json.loads(cleared.body)["requested_active"])
        self.assertEqual(service._set_slot_led_over_ssh.await_count, 2)

    async def test_api_failure_does_not_authorize_sudo_fallback(self):
        service = self.target("api")
        service.truenas_client.set_slot_status.side_effect = TrueNASAPIError("API identify failed")
        with self.assertRaises(HTTPException) as refused:
            await self.led(service, "IDENTIFY")
        service.truenas_client.set_slot_status.assert_awaited_once()
        service._set_slot_led_over_ssh.assert_not_awaited()
        self.assertEqual(refused.exception.status_code, 409)
        self.assertIn("SSH fallback", refused.exception.detail)
        self.assertNotIn("X-LED-Dispatch", refused.exception.headers or {})  # API was attempted.
        self.bootstrap(True)
        await self.led(service, "IDENTIFY")
        service._set_slot_led_over_ssh.assert_awaited_once()

    async def test_sudo_routes_still_require_current_proof(self):
        reader = self.target("ssh")
        reader.sync_disk_inventory = AsyncMock(return_value=DiskInventorySyncResult(
            mode="full", state="SUCCESS", elapsed_seconds=1, message="done"))
        for installed in (None, True, False):
            if installed is not None:
                self.bootstrap(installed)
            for backend in ("ssh", "scale_sg_ses", "quantastor_sg_ses", "disk-sync"):
                with self.subTest(installed=installed, backend=backend):
                    if backend == "disk-sync":
                        operation = reader.sync_disk_inventory
                        action = self.post(reader, "/api/systems/{system_id}/disk-inventory-sync",
                                           payload=DiskInventorySyncRequest(mode=DiskInventorySyncMode.full, confirm=True))
                    else:
                        bay = self.target(backend)
                        operation = bay._set_slot_led_over_ssh
                        action = self.led(bay, "IDENTIFY")
                    operation.reset_mock()
                    if installed is True:
                        await action
                        operation.assert_awaited_once()
                    else:
                        with self.assertRaises(HTTPException) as refused:
                            await action
                        self.assertEqual(refused.exception.status_code, 409)
                        self.assertIn("bootstrap", refused.exception.detail.lower())
                        if backend != "disk-sync":
                            self.assertEqual((refused.exception.headers or {}).get("X-LED-Dispatch"), "not-started")
                        operation.assert_not_awaited()
