"""Sudo writes need a matching receipt; independent transports and CLEAR do not."""
import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import yaml
from fastapi import HTTPException, Request
from fastapi.routing import APIRoute

from admin_service.services.account_bootstrap import ServiceAccountBootstrapService
from app import main, routes
from app.config import HANodeConfig, SSHConfig, SystemConfig, TrueNASConfig, load_settings
from app.models.domain import (
    DiskInventorySyncMode, DiskInventorySyncRequest, DiskInventorySyncResult, InventorySnapshot, LedAction, LedRequest,
    MappingRequest, SlotView, SystemLocatorRequest, SystemSetupBootstrapRequest, SystemSetupRequest,
)
from app.services.bootstrap_grants import _receipt, normalize_ssh_host, recording_bootstrap, write_capability
from app.services.credential_authority import (
    credential_authorities_are_approved,
    same_credential_authorities,
    ssh_credential_authorities,
)
from app.services.ssh_probe import SSHCommandResult, SSHProbe
from app.services.system_setup import PRESERVE_SECRET_SENTINEL, SystemSetupService
from app.services.truenas_ws import TrueNASAPIError, TrueNASRawData
from tests.account_bootstrap_fixture import FakeProbe, SYNTHETIC_PUBLIC_KEY
from tests.test_background_refresh_busy_routes import FakeAppliance, SHELF, build_service


class BootstrapWriteCapabilityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = directory.name
        self.config = str(Path(self.root) / "config.yaml")

    def bootstrap(self, allow, *, probe=FakeProbe, **changes):
        args = dict(platform="scale", host="nas.example.test", bootstrap_user="root",
                    bootstrap_password="fixture-only", service_public_key=SYNTHETIC_PUBLIC_KEY,
                    allow_write_commands=allow)
        return ServiceAccountBootstrapService(self.config, probe_factory=probe).bootstrap_service_account(
            SystemSetupBootstrapRequest(**(args | changes)))

    def reader(self):
        service = build_service(self.root, FakeAppliance())
        service.settings.config_file = self.config
        return service

    def load_config(self, config=None, environment=None):
        if config is not None:
            Path(self.config).write_text(yaml.safe_dump(config), encoding="utf-8")
        with patch.dict(os.environ, {"APP_CONFIG_PATH": self.config}):
            os.environ.pop("SSH_KNOWN_HOSTS_PATH", None)
            os.environ.update(environment or {})
            return load_settings()

    async def test_setup_steps_of_a_new_system_use_the_file_it_gets_when_saved(self):
        from tests.test_admin_auth import ADMIN_TEST_PUBLIC_ORIGIN, create_app, invoke_asgi

        derived, shared, env, own_a, own_b = (
            str(Path(self.root) / name) for name in ("known_hosts", "shared", "env", "own-a", "own-b"))
        app = create_app()
        node_api = AsyncMock()
        node_api.fetch_all.return_value = TrueNASRawData(
            systems=[{"id": "node-a", "name": "Node"}], hw_enclosures=[{"id": "enc-a", "storageSystemId": "node-a"}],
            enclosures=[], disks=[], pools=[], pool_devices=[], ha_groups=[], hw_disks=[],
            disk_temperatures={}, smart_test_results=[])
        node_api.fetch_network_ports.return_value = []
        account = dict(platform="linux", bootstrap_user="root", bootstrap_password="fixture",
                       service_public_key=SYNTHETIC_PUBLIC_KEY)

        for name, top, file_a, file_b, environment, expected in (
            ("neither", None, None, None, {}, derived),
            ("default system has its own", None, own_a, None, {}, derived),
            ("second system has its own", None, None, own_b, {}, derived),
            ("shared file", shared, own_a, own_b, {}, shared),
            ("environment", shared, own_a, None, {"SSH_KNOWN_HOSTS_PATH": env}, env),
        ):
            settings = self.load_config({"ssh": {"known_hosts_path": top}, "default_system_id": "a", "systems": [
                {"id": "a", "ssh": {"host": "NAS-A.example.test", "known_hosts_path": file_a}},
                {"id": "b", "ssh": {"host": "NAS-B.example.test", "known_hosts_path": file_b}},
            ]}, environment)
            # The last two are IDs of saved systems, typed for the new one.
            for system_id, host in ((None, "nas-a.example.test"), (None, "new.example.test"),
                                    ("a", "nas-a.example.test"), ("b", "new.example.test")):
                draft = dict(system_id=system_id, new_system=True)
                host_prep = Mock()
                host_prep.install_package.return_value = {"ok": True}
                host_prep.list_staged_packages.return_value = []

                async def post(route, **payload):
                    status, _, body = await invoke_asgi(
                        app, "/api/admin/" + route, method="POST", origin=ADMIN_TEST_PUBLIC_ORIGIN,
                        request_body=json.dumps(payload | draft).encode())
                    return status, json.loads(body)

                with (self.subTest(name, system_id=system_id, host=host),
                      patch("admin_service.routes.reload_app_settings", return_value=settings),
                      patch("admin_service.routes.ServiceAccountBootstrapService") as accounts,
                      patch("admin_service.routes.get_esxi_host_prep_service", return_value=host_prep),
                      patch("admin_service.routes.QuantastorRESTClient", return_value=node_api),
                      patch("admin_service.route_support.SSHProbe", side_effect=OSError) as probe):
                    accounts.return_value.preflight.return_value = {}
                    accounts.return_value.bootstrap_service_account.return_value = {}
                    accounts.return_value.check_login.return_value = {}
                    replies = [
                        await post("system-setup/preflight", host=host, **account),
                        await post("system-setup/bootstrap", host=host, **account),
                        await post("ssh-keys/trust-host", host=host, port=22, action="trust",
                                   fingerprint="SHA256:" + "A" * 43),
                        await post("ssh-keys/check-login", platform="esxi", host=host, user="root", password="***"),
                        await post("esxi-host-prep/install", host=host, user="root", password="fixture",
                                   upload_token="a" * 32),
                        await post("system-setup/quantastor-nodes", truenas_host="https://vip.example.test",
                                   api_user="admin", api_password="fixture", ssh_enabled=True, ssh_host=host,
                                   ssh_user="jbodmap", ssh_password="fixture"),
                    ]
                    self.assertEqual([status for status, _ in replies], [200] * 6, replies)
                    used = [call.kwargs["known_hosts_path"] for call in accounts.call_args_list]
                    used.append(host_prep.install_package.call_args.kwargs["known_hosts_path"])
                    used += [call.args[0].known_hosts_path for call in probe.call_args_list]
                    self.assertEqual(used, [expected] * 6)
                    # Not the spelling of a saved system.
                    self.assertEqual(accounts.return_value.preflight.call_args.args[0].host, host)
                    self.assertEqual(accounts.return_value.trust_host_key.call_args.args[0], host)
                    # Nor its password: that one belongs with its own trust file.
                    for route, extra in (("esxi-host-prep/install", {"upload_token": "a" * 32}),
                                         ("ssh-keys/check-login", {"platform": "esxi"})):
                        status, _ = await post(route, host=host, user="root", password=PRESERVE_SECRET_SENTINEL, **extra)
                        self.assertEqual(status, 400)

            with self.subTest(name, step="save"):
                SystemSetupService(self.config).save_system(SystemSetupRequest(
                    system_id="c", label="New", platform="linux", truenas_host="new.example.test",
                    ssh_enabled=True, ssh_host="new.example.test", ssh_user="jbodmap"))
                added = self.load_config(environment=environment).systems[-1]
                self.assertEqual((added.id, added.ssh.known_hosts_path), ("c", expected))

    async def test_admin_checks_and_pins_only_the_selected_system_on_a_shared_host(self):
        import paramiko
        from tests.test_admin_auth import ADMIN_TEST_PUBLIC_ORIGIN, create_app, invoke_asgi

        host = "shared.example.test"
        first, second = (Path(self.root) / name for name in ("first", "second"))
        shared = Path(self.root) / "shared"
        # "a" is the default system: the loader makes its ssh section the top-level one.
        settings = self.load_config({"ssh": {"known_hosts_path": str(shared)}, "systems": [
            {"id": name, "ssh": {"host": host, "known_hosts_path": str(path)}}
            for name, path in (("a", first), ("b", second))
        ]})
        key = paramiko.ECDSAKey.generate()
        changed = paramiko.ECDSAKey.generate()
        app = create_app()

        async def post(route, **payload):
            status, _, body = await invoke_asgi(
                app, "/api/admin/" + route, method="POST", origin=ADMIN_TEST_PUBLIC_ORIGIN,
                request_body=json.dumps(dict(host=host, port=22, **payload)).encode(),
            )
            return status, json.loads(body)

        def handshake(client, **kwargs):
            pinned = client.get_host_keys().lookup(host)
            if pinned:
                raise paramiko.BadHostKeyException(host, changed, pinned[key.get_name()])
            client._policy.missing_host_key(client, host, key)

        with (patch("admin_service.routes.reload_app_settings", return_value=settings),
              patch.object(SSHProbe, "_connect_socket"), patch.object(paramiko.SSHClient, "connect", handshake)):
            trust = dict(action="trust", fingerprint=key.fingerprint)
            self.assertEqual((await post("ssh-keys/trust-host", system_id="b", **trust))[0], 200)
            self.assertFalse(first.exists())
            self.assertTrue(paramiko.HostKeys(str(second)).check(host, key))
            # Both setup paths must still read pins from projected files.
            projected = second.rename(second.with_name("projected"))
            second.symlink_to(projected)
            for route in ("preflight", "bootstrap"):
                with self.subTest(route=route):
                    _, report = await post("system-setup/" + route, system_id="b", platform="linux",
                                           bootstrap_user="root", bootstrap_password="fixture",
                                           service_public_key=SYNTHETIC_PUBLIC_KEY)
                    self.assertEqual(report["results"][0]["previous_fingerprint"], key.fingerprint)
            _, report = await post("ssh-keys/check-login", system_id="b", platform="esxi", user="root", password="***")
            self.assertEqual(report["results"][0]["previous_fingerprint"], key.fingerprint)
            for system_id in (None, "removed"):
                with self.subTest(system_id=system_id):
                    status, error = await post("ssh-keys/trust-host", system_id=system_id, **trust)
                    self.assertEqual(status, 409)
                    self.assertIn("saved system", error["detail"])
            self.assertFalse(first.exists())
            # A system that isn't saved yet gets the shared file, so its setup must
            # neither read nor change the files of the saved ones (#2077).
            before = projected.read_bytes()
            draft = dict(system_id=None, new_system=True)
            _, report = await post("system-setup/preflight", platform="linux", bootstrap_user="root",
                                   bootstrap_password="fixture", service_public_key=SYNTHETIC_PUBLIC_KEY, **draft)
            self.assertIsNone(report["results"][0]["previous_fingerprint"])
            self.assertEqual((await post("ssh-keys/trust-host", **draft, **trust))[0], 200)
            self.assertTrue(paramiko.HostKeys(str(shared)).check(host, key))
            self.assertEqual(projected.read_bytes(), before)
            self.assertFalse(first.exists())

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

    async def test_preflight_excess_rights_keeps_saved_write_receipt_and_explains_admin_steps(self):
        self.bootstrap(True, platform="scale")
        req = SystemSetupBootstrapRequest(
            platform="scale", host="nas.example.test", bootstrap_user="root",
            bootstrap_password="fixture-only", service_public_key=SYNTHETIC_PUBLIC_KEY,
            allow_write_commands=True,
        )
        system = SystemConfig(
            id="sys-scale", label="Synthetic scale",
            truenas=TrueNASConfig(host="https://nas.example.test", platform="scale"),
            ssh=SSHConfig(enabled=True, host="nas.example.test", port=22, user="jbodmap"),
        )
        for code in ("scale_admin_group", "scale_account_unverified"):
            with self.subTest(code=code):
                class RefusingProbe(FakeProbe):
                    @contextlib.contextmanager
                    def bootstrap_session(self):
                        def run(command, *, stdin_data=""):
                            return SSHCommandResult(command, False, "", f"TNJ_BOOTSTRAP_REFUSAL={code}\n", exit_code=1)
                        yield run

                report = ServiceAccountBootstrapService(self.config, probe_factory=RefusingProbe).preflight(req)
                self.assertFalse(report["ok"])
                self.assertEqual(report["code"], code)
                detail = str(report["detail"])
                if code == "scale_admin_group":
                    for text in ("more permissions than expected", "Saved write permissions were not changed",
                                 "Check setup", "Set up the user", "Admin"):
                        self.assertIn(text, detail)
                else:
                    self.assertIn("Could not check", detail)
                    self.assertNotIn("more permissions than expected", detail)
                self.assertEqual(_receipt(self.config, "nas.example.test", 22, "jbodmap").read_text(), "scale:write\n")
                self.assertEqual(write_capability(self.config, system).status, "available")
        self.assertEqual((await self.capability(self.reader()))["status"], "available")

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

    async def test_quantastor_ha_excludes_api_vip_ssh_host_and_enforces_ha_node_grants(self):
        ha_nodes = [
            HANodeConfig(system_id="qs-a", label="Node A", host="qs-node-a.example.test"),
            HANodeConfig(system_id="qs-b", label="Node B", host="qs-node-b.example.test"),
        ]
        self.assertTrue(self.bootstrap(True, platform="quantastor", host="qs-node-a.example.test")["ok"])

        partial_system = SystemConfig(
            id="qs-ha",
            label="QuantaStor HA",
            truenas=TrueNASConfig(host="https://qs-vip.example.test:8153", platform="quantastor"),
            ssh=SSHConfig(
                enabled=True,
                host="https://qs-vip.example.test:8153",
                ha_enabled=True,
                ha_nodes=ha_nodes,
                port=22,
                user="jbodmap",
            ),
        )
        self.assertEqual(write_capability(self.config, partial_system).status, "partial")

        # Missing grant on one actual HA node must still refuse LED writes (fail-closed).
        ha_service = self.target("quantastor_sg_ses")
        ha_service.system = partial_system
        with self.assertRaises(HTTPException) as refused:
            await self.led(ha_service, "IDENTIFY")
        self.assertEqual(refused.exception.status_code, 409)
        self.assertEqual((refused.exception.headers or {}).get("X-LED-Dispatch"), "not-started")
        ha_service._set_slot_led_over_ssh.assert_not_awaited()

        # Read-only grant on the second node reports unavailable.
        self.assertTrue(self.bootstrap(False, platform="quantastor", host="qs-node-b.example.test")["ok"])
        self.assertEqual(write_capability(self.config, partial_system).status, "unavailable")

        # Bootstrapping both HA nodes with write grants satisfies write_capability even when
        # ssh.host still holds the auto-copied REST VIP URL, bare VIP hostname, or blank string.
        self.assertTrue(self.bootstrap(True, platform="quantastor", host="qs-node-b.example.test")["ok"])
        for ssh_host, ha_enabled in (
            ("https://qs-vip.example.test:8153", True),
            ("qs-vip.example.test", True),
            ("", True),
            ("https://qs-vip.example.test:8153", False),
        ):
            with self.subTest(ssh_host=ssh_host, ha_enabled=ha_enabled):
                system = partial_system.model_copy(
                    update={"ssh": partial_system.ssh.model_copy(update={"host": ssh_host, "ha_enabled": ha_enabled})}
                )
                self.assertEqual(write_capability(self.config, system).status, "available")

        for vip in ("qs-vip.example.test:8153", "https://qs-vip.example.test:8153/qstorapi"):
            ha_service.system = partial_system.model_copy(update={
                "truenas": partial_system.truenas.model_copy(update={"host": vip}),
                "ssh": partial_system.ssh.model_copy(update={"host": vip}),
            })
            with self.subTest(runtime_vip=vip):
                self.assertTrue(ha_service._ssh_destination_authority_approved(ha_nodes[0].host))
                self.assertFalse(ha_service._ssh_destination_authority_approved(vip))
            with self.subTest(grant_vip=vip):
                self.assertEqual(write_capability(self.config, ha_service.system).status, "available")

        # Explicit extra_hosts and explicit non-VIP fallback ssh.host remain required.
        with_extra = partial_system.model_copy(
            update={"ssh": partial_system.ssh.model_copy(update={"extra_hosts": ["qs-extra.example.test"]})}
        )
        self.assertEqual(write_capability(self.config, with_extra).status, "partial")
        self.assertTrue(self.bootstrap(True, platform="quantastor", host="qs-extra.example.test")["ok"])
        self.assertEqual(write_capability(self.config, with_extra).status, "available")

        with_fallback = partial_system.model_copy(
            update={"ssh": partial_system.ssh.model_copy(update={"host": "qs-fallback.example.test"})}
        )
        self.assertEqual(write_capability(self.config, with_fallback).status, "partial")

        # Fail closed when HA is enabled with no node hosts left after skipping the VIP.
        empty_ha = partial_system.model_copy(
            update={"ssh": partial_system.ssh.model_copy(update={"ha_nodes": []})}
        )
        self.assertEqual(write_capability(self.config, empty_ha).status, "partial")

    def test_single_node_url_ssh_host_and_whitespace_entries_normalize(self):
        for platform, url_host, expected_host in (
            ("core", "https://nas.example.test", "nas.example.test"),
            ("scale", "https://NAS.Example.Test:8443", "nas.example.test"),
            ("quantastor", "https://qs-single.example.test:8153", "qs-single.example.test"),
            ("scale", "https://[2001:db8::1]:8443", "2001:db8::1"),
        ):
            with self.subTest(platform=platform, url_host=url_host):
                self.assertTrue(self.bootstrap(True, platform=platform, host=expected_host)["ok"])
                system = SystemConfig(
                    id=f"single-{platform}",
                    label=f"Single {platform}",
                    truenas=TrueNASConfig(host=url_host, platform=platform),
                    ssh=SSHConfig(
                        enabled=True,
                        host=f"  {url_host}  ",
                        extra_hosts=["", "   "],
                        port=22,
                        user="jbodmap",
                    ),
                )
                self.assertEqual(write_capability(self.config, system).status, "available")

        # Unparseable non-empty host still fails closed.
        malformed = SystemConfig(
            id="malformed-extra",
            label="Malformed Extra",
            truenas=TrueNASConfig(host="https://nas.example.test", platform="scale"),
            ssh=SSHConfig(
                enabled=True,
                host="https://nas.example.test",
                extra_hosts=["[::1"],
                port=22,
                user="jbodmap",
            ),
        )
        self.assertEqual(write_capability(self.config, malformed).status, "partial")

    def test_save_system_normalizes_defaulted_ssh_host_and_avoids_quantastor_ha_vip(self):
        setup = SystemSetupService(self.config)

        for platform in ("core", "scale"):
            with self.subTest(platform=platform):
                saved, _ = setup.save_system(
                    SystemSetupRequest(
                        system_id=f"single-{platform}",
                        label=f"Single {platform}",
                        platform=platform,
                        truenas_host="https://nas.example.test:8443",
                        api_key="synthetic-key",
                        ssh_enabled=True,
                        ssh_host=None,
                        ssh_user="jbodmap",
                    )
                )
                self.assertEqual(saved.ssh.host, "nas.example.test")
                self.assertTrue(self.bootstrap(True, platform=platform, host="nas.example.test")["ok"])
                self.assertEqual(write_capability(self.config, saved).status, "available")

        qs_ha, _ = setup.save_system(
            SystemSetupRequest(
                system_id="qs-ha",
                label="QuantaStor HA",
                platform="quantastor",
                truenas_host="https://qs-vip.example.test:8153",
                api_user="admin",
                api_password="synthetic-password",
                ssh_enabled=True,
                ssh_host=None,
                ssh_user="jbodmap",
                ssh_password="synthetic-ssh-password",
                ha_enabled=True,
                ha_nodes=[
                    {"system_id": "qs-a", "label": "Node A", "host": "qs-node-a.example.test"},
                    {"system_id": "qs-b", "label": "Node B", "host": "qs-node-b.example.test"},
                ],
            )
        )
        self.assertEqual(qs_ha.ssh.host, "")
        self.assertTrue(self.bootstrap(True, platform="quantastor", host="qs-node-a.example.test")["ok"])
        self.assertEqual(write_capability(self.config, qs_ha).status, "partial")
        self.assertTrue(self.bootstrap(True, platform="quantastor", host="qs-node-b.example.test")["ok"])
        self.assertEqual(write_capability(self.config, qs_ha).status, "available")

        # Re-saving the QuantaStor HA system with a preserved SSH password keeps ssh.host blank.
        qs_ha_renamed, replaced = setup.save_system(
            SystemSetupRequest(
                system_id="qs-ha",
                label="QuantaStor HA Renamed",
                platform="quantastor",
                truenas_host="https://qs-vip.example.test:8153",
                api_user="admin",
                api_password=PRESERVE_SECRET_SENTINEL,
                ssh_enabled=True,
                ssh_host=None,
                ssh_user="jbodmap",
                ssh_password=PRESERVE_SECRET_SENTINEL,
                ha_enabled=True,
                ha_nodes=[
                    {"system_id": "qs-a", "label": "Node A", "host": "qs-node-a.example.test"},
                    {"system_id": "qs-b", "label": "Node B", "host": "qs-node-b.example.test"},
                ],
                replace_existing=True,
            )
        )
        self.assertTrue(replaced)
        self.assertEqual(qs_ha_renamed.ssh.host, "")
        self.assertEqual(qs_ha_renamed.ssh.password, "synthetic-ssh-password")

        # Explicit non-VIP fallback ssh_host on QuantaStor HA is preserved.
        qs_ha_explicit, _ = setup.save_system(
            SystemSetupRequest(
                system_id="qs-ha-explicit",
                label="QuantaStor HA Explicit",
                platform="quantastor",
                truenas_host="https://qs-vip.example.test:8153",
                api_user="admin",
                api_password="synthetic-password",
                ssh_enabled=True,
                ssh_host="qs-node-a.example.test",
                ssh_user="jbodmap",
                ha_enabled=True,
                ha_nodes=[
                    {"system_id": "qs-a", "label": "Node A", "host": "qs-node-a.example.test"},
                    {"system_id": "qs-b", "label": "Node B", "host": "qs-node-b.example.test"},
                ],
            )
        )
        self.assertEqual(qs_ha_explicit.ssh.host, "qs-node-a.example.test")

        # Re-saving a legacy config that already stored a URL in ssh.host with a preserved
        # SSH secret keeps the existing authority intact so label-only edits still succeed.
        legacy_config = Path(self.root) / "legacy-url-ssh.yaml"
        legacy_config.write_text(
            json.dumps(
                {
                    "systems": [
                        {
                            "id": "legacy-scale",
                            "label": "Legacy SCALE",
                            "truenas": {"host": "https://nas.example.test", "platform": "scale"},
                            "ssh": {
                                "enabled": True,
                                "host": "https://nas.example.test",
                                "port": 22,
                                "user": "jbodmap",
                                "password": "synthetic-legacy-password",
                            },
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        legacy_saved, legacy_replaced = SystemSetupService(str(legacy_config)).save_system(
            SystemSetupRequest(
                system_id="legacy-scale",
                label="Legacy SCALE Renamed",
                platform="scale",
                truenas_host="https://nas.example.test",
                ssh_enabled=True,
                ssh_host="https://nas.example.test",
                ssh_user="jbodmap",
                ssh_password=PRESERVE_SECRET_SENTINEL,
                replace_existing=True,
            )
        )
        self.assertTrue(legacy_replaced)
        self.assertEqual(legacy_saved.ssh.password, "synthetic-legacy-password")
        self.assertEqual(legacy_saved.ssh.host, "https://nas.example.test")

    def test_malformed_ssh_hosts_fail_closed_and_ssh_probe_resolves_normalized_host(self):
        self.assertTrue(self.bootstrap(True, platform="scale", host="nas.example.test")["ok"])
        malformed_hosts = (
            "nas.example.test:bad-port",
            "nas.example.test:2222",
            "nas.example.test:",
            "https://nas.example.test:bad-port",
            "https://nas.example.test:0",
            "https://nas.example.test:99999",
            "https://nas.example.test:",
            "https://nas.example.test/api",
            "nas.example.test/path",
            "https://nas.example.test?foo=1",
            "https://nas.example.test#frag",
            "user@nas.example.test",
            "https://user:pass@nas.example.test",
            "ftp://nas.example.test",
            "ssh://nas.example.test:2222",
            "nas example.test",
            "[192.0.2.10]",
            "fe80::1%eth0",
            "[::1",
        )
        for bad_host in malformed_hosts:
            with self.subTest(extra_host=bad_host):
                self.assertIsNone(normalize_ssh_host(bad_host))
                system = SystemConfig(
                    id="malformed-extra",
                    label="Malformed Extra",
                    truenas=TrueNASConfig(host="https://nas.example.test", platform="scale"),
                    ssh=SSHConfig(
                        enabled=True,
                        host="nas.example.test",
                        extra_hosts=[bad_host],
                        port=22,
                        user="jbodmap",
                    ),
                )
                self.assertEqual(write_capability(self.config, system).status, "partial")

        for bad_primary in ("nas.example.test:bad-port", "https://nas.example.test/api", "user@nas.example.test"):
            with self.subTest(primary_host=bad_primary):
                system = SystemConfig(
                    id="malformed-primary",
                    label="Malformed Primary",
                    truenas=TrueNASConfig(host="https://nas.example.test", platform="scale"),
                    ssh=SSHConfig(
                        enabled=True,
                        host=bad_primary,
                        port=22,
                        user="jbodmap",
                    ),
                )
                self.assertEqual(write_capability(self.config, system).status, "partial")

        # SSHProbe resolves the same validated hostname as bootstrap_grants for clean URL/IPv6 hosts,
        # and does not silently rewrite malformed host strings to an unrelated granted host.
        for configured_host, expected_connect_host in (
            ("https://NAS.Example.Test:8443", "nas.example.test"),
            ("https://[2001:db8::1]:8443", "2001:db8::1"),
            ("  [2001:db8::1]  ", "2001:db8::1"),
            ("nas.example.test:bad-port", "nas.example.test:bad-port"),
        ):
            with self.subTest(configured_host=configured_host):
                probe = SSHProbe(
                    SSHConfig(
                        enabled=True,
                        host=configured_host,
                        port=22,
                        user="jbodmap",
                        strict_host_key_checking=True,
                        known_hosts_path=str(Path(self.root) / "known_hosts"),
                    )
                )
                fake_client = Mock()
                with patch("app.services.ssh_probe.paramiko.SSHClient", return_value=fake_client):
                    probe._client()
                self.assertEqual(fake_client.connect.call_args.kwargs["hostname"], expected_connect_host)

    def test_label_only_admin_save_preserves_ssh_secrets_for_legacy_url_and_quantastor_ha_vip(self):
        # 1. Legacy URL-shaped ssh.host submitted by Admin UI as bare hostname or None.
        legacy_config = Path(self.root) / "legacy-admin-save.yaml"
        legacy_config.write_text(
            json.dumps(
                {
                    "systems": [
                        {
                            "id": "legacy-scale",
                            "label": "Legacy SCALE",
                            "truenas": {"host": "https://nas.example.test:8443", "platform": "scale"},
                            "ssh": {
                                "enabled": True,
                                "host": "https://nas.example.test:8443",
                                "port": 22,
                                "user": "jbodmap",
                                "password": "test-pass",
                            },
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        setup_legacy = SystemSetupService(str(legacy_config))
        for submitted_host, expected_saved_host in (
            ("nas.example.test", "nas.example.test"),
            ("https://nas.example.test:8443", "https://nas.example.test:8443"),
            (None, "https://nas.example.test:8443"),
        ):
            with self.subTest(legacy_submitted_host=submitted_host):
                # Reset legacy URL on disk before each subcase.
                legacy_config.write_text(
                    json.dumps(
                        {
                            "systems": [
                                {
                                    "id": "legacy-scale",
                                    "label": "Legacy SCALE",
                                    "truenas": {"host": "https://nas.example.test:8443", "platform": "scale"},
                                    "ssh": {
                                        "enabled": True,
                                        "host": "https://nas.example.test:8443",
                                        "port": 22,
                                        "user": "jbodmap",
                                        "password": "test-pass",
                                    },
                                }
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                saved, replaced = setup_legacy.save_system(
                    SystemSetupRequest(
                        system_id="legacy-scale",
                        label="Legacy SCALE Renamed",
                        platform="scale",
                        truenas_host="https://nas.example.test:8443",
                        ssh_enabled=True,
                        ssh_host=submitted_host,
                        ssh_user="jbodmap",
                        ssh_password=PRESERVE_SECRET_SENTINEL,
                        replace_existing=True,
                    )
                )
                self.assertTrue(replaced)
                self.assertEqual(saved.ssh.password, "test-pass")
                self.assertEqual(saved.ssh.host, expected_saved_host)
                self.assertEqual(normalize_ssh_host(saved.ssh.host), "nas.example.test")

        # Changing host or submitting a malformed target still refuses preserved SSH secrets.
        for bad_target in ("other.example.test", "https://nas.example.test/evil", "nas.example.test:bad-port"):
            with self.subTest(rejected_target=bad_target), self.assertRaisesRegex(ValueError, "cannot be reused"):
                setup_legacy.save_system(
                    SystemSetupRequest(
                        system_id="legacy-scale",
                        label="Legacy SCALE Bad Target",
                        platform="scale",
                        truenas_host="https://nas.example.test:8443",
                        ssh_enabled=True,
                        ssh_host=bad_target,
                        ssh_user="jbodmap",
                        ssh_password=PRESERVE_SECRET_SENTINEL,
                        replace_existing=True,
                    )
                )

        # 2. Saved blank QuantaStor HA ssh.host when Admin UI fills the bare VIP on reload.
        setup = SystemSetupService(self.config)
        qs_ha, _ = setup.save_system(
            SystemSetupRequest(
                system_id="qs-ha-vip-admin",
                label="QuantaStor HA",
                platform="quantastor",
                truenas_host="https://qs-vip.example.test:8153",
                api_user="admin",
                api_password="test-api-pass",
                ssh_enabled=True,
                ssh_host=None,
                ssh_user="jbodmap",
                ssh_password="test-pass",
                ha_enabled=True,
                ha_nodes=[
                    {"system_id": "qs-a", "label": "Node A", "host": "qs-node-a.example.test"},
                    {"system_id": "qs-b", "label": "Node B", "host": "qs-node-b.example.test"},
                ],
            )
        )
        self.assertEqual(qs_ha.ssh.host, "")
        for submitted_vip in ("qs-vip.example.test", "https://qs-vip.example.test:8153", None):
            with self.subTest(qs_submitted_vip=submitted_vip):
                renamed, replaced = setup.save_system(
                    SystemSetupRequest(
                        system_id="qs-ha-vip-admin",
                        label="QuantaStor HA Renamed",
                        platform="quantastor",
                        truenas_host="https://qs-vip.example.test:8153",
                        api_user="admin",
                        api_password=PRESERVE_SECRET_SENTINEL,
                        ssh_enabled=True,
                        ssh_host=submitted_vip,
                        ssh_user="jbodmap",
                        ssh_password=PRESERVE_SECRET_SENTINEL,
                        ha_enabled=True,
                        ha_nodes=[
                            {"system_id": "qs-a", "label": "Node A", "host": "qs-node-a.example.test"},
                            {"system_id": "qs-b", "label": "Node B", "host": "qs-node-b.example.test"},
                        ],
                        replace_existing=True,
                    )
                )
                self.assertTrue(replaced)
                self.assertEqual(renamed.ssh.host, "")
                self.assertEqual(renamed.ssh.password, "test-pass")

        # Explicit non-VIP host change on QuantaStor HA still refuses preserved SSH password.
        with self.assertRaisesRegex(ValueError, "cannot be reused"):
            setup.save_system(
                SystemSetupRequest(
                    system_id="qs-ha-vip-admin",
                    label="QuantaStor HA Unapproved Fallback",
                    platform="quantastor",
                    truenas_host="https://qs-vip.example.test:8153",
                    api_user="admin",
                    api_password=PRESERVE_SECRET_SENTINEL,
                    ssh_enabled=True,
                    ssh_host="qs-other.example.test",
                    ssh_user="jbodmap",
                    ssh_password=PRESERVE_SECRET_SENTINEL,
                    ha_enabled=True,
                    ha_nodes=[
                        {"system_id": "qs-a", "label": "Node A", "host": "qs-node-a.example.test"},
                        {"system_id": "qs-b", "label": "Node B", "host": "qs-node-b.example.test"},
                    ],
                    replace_existing=True,
                )
            )

        # 3. Legacy QuantaStor HA config that stored the URL VIP in ssh.host preserves secrets
        # when Admin UI submits the bare VIP on a label-only edit.
        legacy_qs_config = Path(self.root) / "legacy-qs-ha.yaml"
        legacy_qs_config.write_text(
            json.dumps(
                {
                    "systems": [
                        {
                            "id": "legacy-qs",
                            "label": "Legacy QS HA",
                            "truenas": {"host": "https://qs-vip.example.test:8153", "platform": "quantastor"},
                            "ssh": {
                                "enabled": True,
                                "host": "https://qs-vip.example.test:8153",
                                "ha_enabled": True,
                                "ha_nodes": [
                                    {"system_id": "qs-a", "label": "Node A", "host": "qs-node-a.example.test"},
                                    {"system_id": "qs-b", "label": "Node B", "host": "qs-node-b.example.test"},
                                ],
                                "port": 22,
                                "user": "jbodmap",
                                "password": "test-pass",
                            },
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        saved_qs, replaced_qs = SystemSetupService(str(legacy_qs_config)).save_system(
            SystemSetupRequest(
                system_id="legacy-qs",
                label="Legacy QS HA Renamed",
                platform="quantastor",
                truenas_host="https://qs-vip.example.test:8153",
                ssh_enabled=True,
                ssh_host="qs-vip.example.test",
                ssh_user="jbodmap",
                ssh_password=PRESERVE_SECRET_SENTINEL,
                ha_enabled=True,
                ha_nodes=[
                    {"system_id": "qs-a", "label": "Node A", "host": "qs-node-a.example.test"},
                    {"system_id": "qs-b", "label": "Node B", "host": "qs-node-b.example.test"},
                ],
                replace_existing=True,
            )
        )
        self.assertTrue(replaced_qs)
        self.assertEqual(saved_qs.ssh.password, "test-pass")

    def test_ipv6_url_defaulted_ssh_host_preserves_secret_on_subsequent_save(self):
        bare_auth = ssh_credential_authorities(
            platform="scale", hosts=["2001:db8::1"], port=22, username="jbodmap", strict_host_key_checking=True,
        )
        bracketed_auth = ssh_credential_authorities(
            platform="scale", hosts=["[2001:db8::1]"], port=22, username="jbodmap", strict_host_key_checking=True,
        )
        url_auth = ssh_credential_authorities(
            platform="scale",
            hosts=["https://[2001:db8::1]:8443"],
            port=22,
            username="jbodmap",
            strict_host_key_checking=True,
        )
        self.assertTrue(bare_auth)
        self.assertTrue(same_credential_authorities(bare_auth, bracketed_auth))
        self.assertTrue(same_credential_authorities(bare_auth, url_auth))

        setup = SystemSetupService(self.config)
        saved, _ = setup.save_system(
            SystemSetupRequest(
                system_id="ipv6-scale",
                label="IPv6 SCALE",
                platform="scale",
                truenas_host="https://[2001:db8::1]:8443",
                api_key="test-key",
                ssh_enabled=True,
                ssh_host=None,
                ssh_user="jbodmap",
                ssh_password="test-pass",
            )
        )
        self.assertEqual(saved.ssh.host, "2001:db8::1")

        for submitted_host in ("2001:db8::1", None, "[2001:db8::1]"):
            with self.subTest(submitted_host=submitted_host):
                renamed, replaced = setup.save_system(
                    SystemSetupRequest(
                        system_id="ipv6-scale",
                        label="IPv6 SCALE Renamed",
                        platform="scale",
                        truenas_host="https://[2001:db8::1]:8443",
                        api_key=PRESERVE_SECRET_SENTINEL,
                        ssh_enabled=True,
                        ssh_host=submitted_host,
                        ssh_user="jbodmap",
                        ssh_password=PRESERVE_SECRET_SENTINEL,
                        replace_existing=True,
                    )
                )
                self.assertTrue(replaced)
                self.assertEqual(renamed.ssh.host, "2001:db8::1")
                self.assertEqual(renamed.ssh.password, "test-pass")

        with self.assertRaisesRegex(ValueError, "cannot be reused"):
            setup.save_system(
                SystemSetupRequest(
                    system_id="ipv6-scale",
                    label="IPv6 SCALE Different Host",
                    platform="scale",
                    truenas_host="https://[2001:db8::1]:8443",
                    api_key=PRESERVE_SECRET_SENTINEL,
                    ssh_enabled=True,
                    ssh_host="2001:db8::2",
                    ssh_user="jbodmap",
                    ssh_password=PRESERVE_SECRET_SENTINEL,
                    replace_existing=True,
                )
            )

    def test_unrecognized_destination_fails_closed_on_ssh_credential_reuse(self):
        approved = ssh_credential_authorities(
            platform="scale",
            hosts=["nas.example.test"],
            port=22,
            username="jbodmap",
            strict_host_key_checking=True,
        )
        for bad_host in ("fe80::1%eth0", "nas.example.test:", "https://nas.example.test/evil"):
            with self.subTest(bad_host=bad_host):
                authorities = ssh_credential_authorities(
                    platform="scale",
                    hosts=["nas.example.test", bad_host],
                    reject_invalid_hosts=True,
                    port=22,
                    username="jbodmap",
                    strict_host_key_checking=True,
                )
                self.assertEqual(authorities, frozenset())
                self.assertFalse(credential_authorities_are_approved(authorities, approved))
                self.assertFalse(same_credential_authorities(authorities, approved))

        setup = SystemSetupService(self.config)
        setup.save_system(
            SystemSetupRequest(
                system_id="scoped-check",
                label="Scoped Check",
                platform="scale",
                truenas_host="https://nas.example.test",
                api_key="test-key",
                ssh_enabled=True,
                ssh_host="nas.example.test",
                ssh_user="jbodmap",
                ssh_password="test-pass",
            )
        )
        for bad_host in ("fe80::1%eth0", "nas.example.test:"):
            with self.subTest(save_bad_host=bad_host), self.assertRaisesRegex(ValueError, "cannot be reused"):
                setup.save_system(
                    SystemSetupRequest(
                        system_id="scoped-check",
                        label="Scoped Check",
                        platform="scale",
                        truenas_host="https://nas.example.test",
                        api_key=PRESERVE_SECRET_SENTINEL,
                        ssh_enabled=True,
                        ssh_host=bad_host if bad_host.endswith(":") else "nas.example.test",
                        ha_enabled=not bad_host.endswith(":"),
                        ha_nodes=(
                            []
                            if bad_host.endswith(":")
                            else [{"system_id": "scoped-node", "label": "Scoped", "host": bad_host}]
                        ),
                        ssh_user="jbodmap",
                        ssh_password=PRESERVE_SECRET_SENTINEL,
                        replace_existing=True,
                    )
                )

    def test_ssh_probe_preserves_mixed_case_bare_hostname_for_host_key_pins(self):
        import paramiko

        path = Path(self.root) / "known_hosts"
        legacy = "Nas.Example.Test"
        key = paramiko.ECDSAKey.generate()
        pins = paramiko.HostKeys()
        pins.add(legacy, key.get_name(), key)
        pins.save(str(path))
        before = path.read_bytes()
        probe = SSHProbe(SSHConfig(enabled=True, host=legacy, port=22, known_hosts_path=str(path)))
        with patch.object(paramiko.SSHClient, "connect") as connect, probe._client() as client:
            self.assertEqual(connect.call_args.kwargs["hostname"], legacy.lower())
            self.assertEqual(client.get_host_keys().lookup(legacy.lower())[key.get_name()], key)
        self.assertEqual(path.read_bytes(), before)

    def test_quantastor_ha_without_node_hosts_allows_label_only_save_and_rejects_changes(self):
        setup = SystemSetupService(self.config)
        saved, _ = setup.save_system(
            SystemSetupRequest(
                system_id="qs-empty-ha",
                label="QS HA Initial",
                platform="quantastor",
                truenas_host="https://qs-vip.example.test:8153",
                ssh_enabled=True,
                ssh_host=None,
                ssh_user="jbodmap",
                ssh_password="test-pass",
                ha_enabled=True,
                ha_nodes=[],
            )
        )
        self.assertEqual(saved.ssh.host, "")

        renamed, replaced = setup.save_system(
            SystemSetupRequest(
                system_id="qs-empty-ha",
                label="QS HA Renamed",
                platform="quantastor",
                truenas_host="https://qs-vip.example.test:8153",
                ssh_enabled=True,
                ssh_host=None,
                ssh_user="jbodmap",
                ssh_password=PRESERVE_SECRET_SENTINEL,
                ha_enabled=True,
                ha_nodes=[],
                replace_existing=True,
            )
        )
        self.assertTrue(replaced)
        self.assertEqual(renamed.ssh.host, "")
        self.assertEqual(renamed.ssh.password, "test-pass")

        with self.assertRaisesRegex(ValueError, "cannot be reused"):
            setup.save_system(
                SystemSetupRequest(
                    system_id="qs-empty-ha",
                    label="QS HA Renamed",
                    platform="quantastor",
                    truenas_host="https://qs-vip.example.test:8153",
                    ssh_enabled=True,
                    ssh_host=None,
                    ssh_user="otheruser",
                    ssh_password=PRESERVE_SECRET_SENTINEL,
                    ha_enabled=True,
                    ha_nodes=[],
                    replace_existing=True,
                )
            )

        with self.assertRaisesRegex(ValueError, "cannot be reused"):
            setup.save_system(
                SystemSetupRequest(
                    system_id="qs-empty-ha",
                    label="QS HA With Node",
                    platform="quantastor",
                    truenas_host="https://qs-vip.example.test:8153",
                    ssh_enabled=True,
                    ssh_host=None,
                    ssh_user="jbodmap",
                    ssh_password=PRESERVE_SECRET_SENTINEL,
                    ha_enabled=True,
                    ha_nodes=[{"system_id": "qs-a", "label": "Node A", "host": "qs-node-a.example.test"}],
                    replace_existing=True,
                )
            )
