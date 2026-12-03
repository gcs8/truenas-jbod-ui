"""Only a verified bootstrap for this SSH account admits appliance writes."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException, Request

from admin_service.services.account_bootstrap import ServiceAccountBootstrapService
from app import main, routes
from app.models.domain import (
    DiskInventorySyncRequest, DiskInventorySyncResult, LedRequest, MappingRequest, SystemLocatorRequest,
    SystemSetupBootstrapRequest,
)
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

    async def test_mapping_with_led_clear_is_refused_before_either_write(self):
        self.bootstrap(False)
        service = self.reader()
        service.save_mapping = AsyncMock(side_effect=AssertionError("mapping committed before LED grant check"))
        registry = Mock()
        registry.get_service.return_value = service
        route = next(r for r in main.app.routes if getattr(r, "path", None) == "/api/slots/{slot}/mapping" and "POST" in r.methods)
        with (patch.object(routes, "get_inventory_registry", return_value=registry),
              patch.object(routes, "ensure_slot_bounds", new=AsyncMock()), self.assertRaises(HTTPException) as refused):
            await route.endpoint(slot=0, payload=MappingRequest(expected_revision="a" * 64, clear_identify_after_save=True))
        self.assertEqual(refused.exception.status_code, 409)
        self.assertEqual(refused.exception.headers["X-LED-Dispatch"], "not-started")
        service.save_mapping.assert_not_awaited()

    async def test_routes_check_current_proof_before_lease_or_dispatch(self):
        reader = self.reader()
        reader.set_slot_led = AsyncMock(return_value={"slot": 0})
        reader.schedule_led_snapshot_refresh = Mock()
        reader.set_system_locator = AsyncMock(return_value={"active": True})
        reader.sync_disk_inventory = AsyncMock(return_value=DiskInventorySyncResult(
            mode="full", state="SUCCESS", elapsed_seconds=1, message="done"))
        registry = Mock()
        registry.get_service.return_value = reader
        request = Request({"type": "http"})
        for installed in (None, True, False):
            if installed is not None:
                self.bootstrap(installed)
            for path, kwargs, operation in (
                ("/api/slots/{slot}/led", dict(slot=0, payload=LedRequest(action="IDENTIFY"), request=request), reader.set_slot_led),
                ("/api/system-locator", dict(payload=SystemLocatorRequest(active=True)), reader.set_system_locator),
                ("/api/systems/{system_id}/disk-inventory-sync", dict(payload=DiskInventorySyncRequest(mode="full", confirm=True)), reader.sync_disk_inventory),
            ):
                with self.subTest(installed=installed, path=path), patch.object(routes, "get_inventory_registry", return_value=registry):
                    operation.reset_mock()
                    endpoint = next(r.endpoint for r in main.app.routes if getattr(r, "path", None) == path and "POST" in r.methods)
                    if installed is True:
                        await endpoint(system_id=reader.system.id, **kwargs)
                        operation.assert_awaited_once()
                    else:
                        with self.assertRaises(HTTPException) as refused:
                            await endpoint(system_id=reader.system.id, **kwargs)
                        self.assertEqual(refused.exception.status_code, 409)
                        self.assertIn("bootstrap", refused.exception.detail.lower())
                        if path.endswith("/led"):
                            self.assertEqual(refused.exception.headers["X-LED-Dispatch"], "not-started")
                        operation.assert_not_awaited()
