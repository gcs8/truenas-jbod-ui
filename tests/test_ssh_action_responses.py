"""Synthetic SSH failures through the registered action and admin handlers."""
from __future__ import annotations

import errno
import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException, Request

import tests.admin_test_env  # noqa: F401 - establish the synthetic origin before importing admin.main
from admin_service.main import app as admin_app
from admin_service.services.account_bootstrap import CORE_SERVICE_HOME_EXAMPLE
from admin_service.services.esxi_host_prep import ESXiHostPrepService
from admin_service.services.linux_account import setup_notes
from app.config import SSHConfig, Settings, SystemConfig, TrueNASConfig
from app.main import app
from app.models.domain import (
    DiskInventorySyncRequest, ESXiHostPrepInstallRequest, LedRequest,
    QuantastorNodeDiscoveryRequest, SystemSetupBootstrapRequest,
)
from app.services.ssh_probe import (
    SSH_DESTINATION_REFUSAL_MESSAGE, SSH_INTERNAL_ERROR_SENTENCE, SSHCommandResult, SSHLocalFailure, SSHProbe,
)
from app.services.truenas_ws import TrueNASRawData
from tests.inventory_fixtures import build_inventory_service
from tests.test_inventory import partial_locate_fixture
from tests.account_bootstrap_fixture import FakeProbe as BootstrapProbe, SYNTHETIC_PUBLIC_KEY
from tests.test_esxi_host_prep import FakeClient, FakeProbe


COMMAND = "SYNTHETIC-PRIVATE-COMMAND"
STDOUT = "SYNTHETIC-PRIVATE-STDOUT"
STDERR = "SYNTHETIC-PRIVATE-STDERR"
EXCEPTION = "SYNTHETIC-PRIVATE-EXCEPTION"


def failures():
    return (
        (SSHCommandResult(COMMAND, False, STDOUT, f"permission denied: {STDERR}", 23), "permission_denied", 23),
        (SSHCommandResult(COMMAND, False, STDOUT, EXCEPTION, 255, SSHLocalFailure("auth_failed")), "auth_failed", 255),
        (ValueError(EXCEPTION), "internal_error", None),
        (ConnectionRefusedError(errno.ECONNREFUSED, EXCEPTION), "connection_refused", None),
    )


def endpoint(application, name):
    return next(route.endpoint for route in application.routes if route.name == name)


class SSHActionResponseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.settings = Settings(config_file=str(Path(self.directory) / "config.yaml"))
        self.enterContext(patch("admin_service.routes.reload_app_settings", return_value=self.settings))

    def bind_inventory(self, service):
        registry = Mock()
        registry.get_service.return_value = service
        return patch("app.routes.get_inventory_registry", return_value=registry)

    def assert_safe(self, body):
        for marker in (COMMAND, STDOUT, STDERR, EXCEPTION):
            self.assertNotIn(marker, body)

    async def test_locate_total_and_partial_action_failures(self):
        for failed, reason, code in failures():
            for partial in (False, True):
                with self.subTest(reason=reason, partial=partial):
                    service, _sent = partial_locate_fixture(
                        self, failure="action" if partial else "all_actions", failure_result=failed,
                    )
                    with self.bind_inventory(service):
                        call = endpoint(app, "set_slot_led")(
                            request=Request({"type": "http"}), slot=0, payload=LedRequest(action="IDENTIFY"),
                            system_id=service.system.id, enclosure_id="shelf-a",
                        )
                        if partial and not isinstance(failed, Exception):
                            reply = await call
                            body = json.loads(reply.body)
                            self.assertTrue(body["partial"])
                            text = body["failures"][0]
                        else:
                            with self.assertRaises(HTTPException) as caught:
                                await call
                            self.assertEqual(caught.exception.status_code, 400)
                            body = text = caught.exception.detail
                    self.assert_safe(json.dumps(body))
                    self.assertIn("SSH LED action", text)
                    if partial and not isinstance(failed, Exception):
                        self.assertIn("/dev/sg9, element 0", text)
                    self.assertIn(f"{reason}; exit {code if code is not None else 'unknown'}", text)

    async def test_disk_sync_start_and_status(self):
        ssh = AsyncMock()
        system = SystemConfig(id="sync-test", truenas=TrueNASConfig(platform="core"), ssh=SSHConfig(enabled=True))
        service = build_inventory_service(self.settings, system, AsyncMock(), ssh, self.directory)
        service.require_bootstrap_writes = Mock()
        service._disk_inventory_sync_sleep = AsyncMock()
        with self.bind_inventory(service):
            refused = SSHCommandResult(COMMAND, False, STDOUT, STDERR, 255, SSHLocalFailure("destination_not_approved"))
            for failed, reason, code in (*failures(), (refused, "destination_not_approved", 255)):
                with self.subTest(reason=reason):
                    ssh.run_command = AsyncMock(return_value=failed, side_effect=failed if isinstance(failed, Exception) else None)
                    with self.assertRaises(HTTPException) as caught:
                        await endpoint(app, "sync_disk_inventory")(
                            system_id=system.id, payload=DiskInventorySyncRequest(mode="multipath", confirm=True),
                        )
                    suffix = f"{reason}; exit {code if code is not None else 'unknown'}"
                    if reason == "internal_error":
                        suffix += f" {SSH_INTERNAL_ERROR_SENTENCE}"
                    elif reason == "destination_not_approved":
                        suffix += f" {SSH_DESTINATION_REFUSAL_MESSAGE}"
                    self.assertEqual(caught.exception.detail, f"TrueNAS could not rebuild its multipath table: {suffix}")
                    reply = await endpoint(app, "disk_inventory_sync_status")(system_id=system.id, job_id=7)
                    body = json.loads(reply.body)
                    self.assert_safe(reply.body.decode())
                    self.assertEqual(body["state"], "UNKNOWN")
                    self.assertEqual(body["error"], f"TrueNAS could not report disk sync job 7: {suffix}")

    async def test_preflight_sudo_refusal_stops_both_routes_without_exposing_stderr(self):
        payload = SystemSetupBootstrapRequest(
            platform="linux", host="node.example.test", bootstrap_user="installer", bootstrap_password="synthetic",
            service_user="reader", service_public_key=SYNTHETIC_PUBLIC_KEY,
        )
        for action, status in (("preflight_service_account", 200), ("bootstrap_service_account", 400)):
            run = Mock(return_value=SSHCommandResult(COMMAND, False, STDOUT, STDERR, 1))
            with patch.object(SSHProbe, "bootstrap_session", return_value=nullcontext(run)):
                reply = await endpoint(admin_app, action)(payload)
            self.assertEqual(reply.status_code, status)
            row, = json.loads(reply.body)["results"]
            self.assertEqual((row["host"], row["code"]), (payload.host, "sudo_password_required"))
            self.assert_safe(reply.body.decode())
            run.assert_called_once_with("sudo -n true")
        # A channel closed without a status is not evidence of a sudo refusal.
        run = Mock(return_value=SSHCommandResult(COMMAND, False, STDOUT, "password is required", -1))
        with patch.object(SSHProbe, "bootstrap_session", return_value=nullcontext(run)):
            reply = await endpoint(admin_app, "preflight_service_account")(payload)
        self.assertEqual(json.loads(reply.body)["code"], "ssh_transport_failed")

    async def test_account_bootstrap_failure(self):
        payload = SystemSetupBootstrapRequest(
            platform="linux", host="node.example.test", bootstrap_user="root", bootstrap_password="synthetic",
            service_user="reader", service_public_key=SYNTHETIC_PUBLIC_KEY, install_sudo_rules=False,
        )
        for failed, reason, code in failures():
            with (
                self.subTest(reason=reason),
                patch.object(SSHProbe, "bootstrap_session", BootstrapProbe.bootstrap_session),
                patch.object(SSHProbe, "run_command_sync", side_effect=[failed]),
            ):
                with self.assertRaises(HTTPException) as caught:
                    await endpoint(admin_app, "bootstrap_service_account")(payload)
                self.assertEqual(caught.exception.status_code, 400)
                self.assert_safe(caught.exception.detail)
                expected = f"SSH account setup failed: {reason}; exit {code if code is not None else 'unknown'}"
                if reason == "internal_error":
                    expected += f" {SSH_INTERNAL_ERROR_SENTENCE}"
                expected += setup_notes("", "linux", "reader", refused=False)
                self.assertIn("Setup may have stopped halfway", expected)
                self.assertEqual(caught.exception.detail, expected)

    async def test_bootstrap_refusal_codes_only_select_fixed_local_guidance(self):
        payload = SystemSetupBootstrapRequest(
            platform="core", host="node.example.test", bootstrap_user="root", bootstrap_password="synthetic",
            service_user="reader", service_public_key=SYNTHETIC_PUBLIC_KEY,
        )
        missing = "TNJ_BOOTSTRAP_REFUSAL=core_account_missing"
        policy = "TNJ_BOOTSTRAP_REFUSAL=sudo_visudo_required"
        generic = "SSH account setup failed: ssh_command_failed; exit 1" + setup_notes("", "core", "reader", refused=False)
        for stderr, expected in (
            (f"{STDERR}\n{missing}\n{EXCEPTION}",
             "The TrueNAS CORE service account does not exist. Nothing was changed on the host. "
             f"Fill in Home directory with a folder on a pool, for example {CORE_SERVICE_HOME_EXAMPLE}. "
             "Or create the account in Accounts > Users with a home directory under /mnt, shell sh, "
             "Disable Password on and this app's SSH public key pasted in. Then run this setup again."),
            (f"{missing} {STDERR}\n{policy}\n{EXCEPTION}", "Unable to verify sudo policy: visudo is required. Check the sudo package and root PATH."),
            (f"TNJ_BOOTSTRAP_REFUSAL=arbitrary-secret\n{STDERR}", generic),
            ("TNJ_BOOTSTRAP_REFUSAL=platform_mismatch", generic),
            (f"{EXCEPTION}{missing}\n{policy} {STDERR}", generic),
        ):
            failed = SSHCommandResult(COMMAND, False, f"{STDOUT}\n{missing}", stderr, 1)
            with (
                self.subTest(stderr=stderr),
                patch.object(SSHProbe, "bootstrap_session", BootstrapProbe.bootstrap_session),
                patch.object(SSHProbe, "run_command_sync", return_value=failed),
            ):
                with self.assertRaises(HTTPException) as caught:
                    await endpoint(admin_app, "bootstrap_service_account")(payload)
                self.assertEqual(caught.exception.status_code, 400)
                self.assert_safe(caught.exception.detail)
                self.assertEqual(caught.exception.detail, expected)

    async def test_service_authored_refusal_and_sudo_guidance(self):
        service, _ = partial_locate_fixture(self)
        service._ssh_destination_authority_approved = lambda _host: False
        with self.bind_inventory(service), self.assertRaises(HTTPException) as refused:
            await endpoint(app, "set_slot_led")(
                request=Request({"type": "http"}), slot=0, payload=LedRequest(action="IDENTIFY"),
                system_id=service.system.id, enclosure_id="shelf-a",
            )
        self.assertIn("destination_not_approved; exit 255", refused.exception.detail)
        self.assertIn("SSH target is not an operator-approved destination for this credential authority.", refused.exception.detail)

        payload = SystemSetupBootstrapRequest(
            platform="linux", host="node.example.test", bootstrap_user="installer", bootstrap_password="synthetic",
            bootstrap_sudo_password=EXCEPTION, service_user="reader", service_public_key=SYNTHETIC_PUBLIC_KEY,
        )
        with patch.object(SSHProbe, "run_command_sync") as run, self.assertRaises(HTTPException) as refused:
            await endpoint(admin_app, "bootstrap_service_account")(payload)
        run.assert_not_called()
        self.assertIn("Log in as root, or as a user with passwordless sudo, and leave the sudo password blank.", refused.exception.detail)
        self.assert_safe(refused.exception.detail)

    async def test_cluster_node_discovery_failure(self):
        payload = QuantastorNodeDiscoveryRequest(
            truenas_host="https://cluster.example.test", api_user="reader", api_password="synthetic",
            ssh_enabled=True, ssh_host="node.example.test", ssh_user="reader", ssh_password="synthetic",
        )
        rest = AsyncMock()
        rest.fetch_all.return_value = TrueNASRawData(
            enclosures=[], disks=[], pools=[], disk_temperatures={}, smart_test_results=[], systems=[{"id": "node-a"}],
        )
        rest.fetch_network_ports.return_value = []
        with patch("admin_service.routes.QuantastorRESTClient", return_value=rest):
            for failed, reason, code in failures():
                returned = failed if isinstance(failed, Exception) else [failed]
                with self.subTest(reason=reason), patch.object(SSHProbe, "run_commands", side_effect=[returned]):
                    reply = await endpoint(admin_app, "discover_quantastor_nodes")(payload)
                    self.assert_safe(reply.body.decode())
                    discovery = json.loads(reply.body)["host_discovery"]
                    self.assertFalse(discovery["ok"])
                    hint = "; see admin logs" if isinstance(failed, Exception) else ""
                    self.assertEqual(discovery["failures"], [
                        f"node.example.test: SSH interface discovery failed: {reason}; exit {code if code is not None else 'unknown'}{hint}"
                    ])

    async def test_esxi_pre_upload_refusal_and_cleanup_exception(self):
        service = ESXiHostPrepService(self.directory, probe_factory=FakeProbe)
        self.enterContext(patch("admin_service.routes.get_esxi_host_prep_service", return_value=service))
        client = self.enterContext(patch.object(FakeProbe, "next_client", FakeClient({})))
        ok = SSHCommandResult(COMMAND, True, STDOUT, STDERR, 0)
        for refuse_preflight in (True, False):
            with self.subTest(refuse_preflight=refuse_preflight):
                staged = service.stage_package("synthetic.vib", b"fixture")
                payload = ESXiHostPrepInstallRequest(host="node.example.test", user="root", password="synthetic", upload_token=staged["token"])
                def run(_client, command, _timeout):
                    if command.startswith("rm -f "):
                        if refuse_preflight:
                            return SSHCommandResult(COMMAND, False, STDOUT, STDERR, 127)
                        if client.sftp.uploads:
                            raise ValueError(EXCEPTION)
                    return ok

                with patch.object(service, "_run_remote_command", side_effect=run):
                    call = endpoint(admin_app, "install_esxi_host_prep_package")(payload)
                    if refuse_preflight:
                        with self.assertRaises(HTTPException) as caught:
                            await call
                        self.assertEqual(caught.exception.detail,
                                         "Unable to clear the previous ESXi temp file before upload: command_not_found; exit 127")
                        self.assertFalse(client.sftp.uploads)
                    else:
                        reply = await call
                        self.assert_safe(reply.body.decode())
                        body = json.loads(reply.body)
                        self.assertTrue(body["install_ok"])
                        self.assertEqual(body["cleanup_result"], {
                            "operation": "cleanup_package", "reason": "internal_error", "ok": False, "exit_code": None,
                        })

    async def test_esxi_install_verification_and_cleanup(self):
        service = ESXiHostPrepService(self.directory, probe_factory=FakeProbe)
        self.enterContext(patch("admin_service.routes.get_esxi_host_prep_service", return_value=service))
        for failed, reason, code in failures():
            with self.subTest(reason=reason):
                staged = service.stage_package("synthetic.vib", b"fixture")
                payload = ESXiHostPrepInstallRequest(host="node.example.test", user="root", password="synthetic", upload_token=staged["token"])
                success = SSHCommandResult(COMMAND, True, STDOUT, STDERR, 0)
                # Keep pre-upload cleanup successful. Drive every later response projection.
                def run(_client, command, _timeout):
                    if (command == COMMAND or command == "lspci"
                            or (command.startswith("rm -f ") and client.sftp.uploads)):
                        if isinstance(failed, Exception):
                            raise failed
                        return failed
                    return success

                client = FakeClient({})
                with (patch.object(FakeProbe, "next_client", client),
                      patch.object(service, "_build_install_command", return_value=COMMAND),
                      patch.object(service, "_run_remote_command", side_effect=run)):
                    call = endpoint(admin_app, "install_esxi_host_prep_package")(payload)
                    if isinstance(failed, Exception):
                        with self.assertRaises(HTTPException) as caught:
                            await call
                        self.assert_safe(caught.exception.detail)
                        self.assertIn(f"install_package: {reason}; exit unknown", caught.exception.detail)
                        continue
                    reply = await call
                self.assert_safe(reply.body.decode())
                body = json.loads(reply.body)
                self.assertFalse(body["install_ok"])
                self.assertNotIn("install_command", body)
                self.assertIn(f"{reason}; exit {code}", body["detail"])
                for key, op in (("install_result", "install_package"), ("cleanup_result", "cleanup_package")):
                    self.assertEqual(body[key], {"operation": op, "ok": False, "exit_code": code, "reason": reason})
                for name, result in body["verification"].items():
                    if name != "summary":
                        self.assertEqual(result, {"operation": name, "ok": name != "megaraid_pci",
                            "exit_code": code if name == "megaraid_pci" else 0,
                            "reason": reason if name == "megaraid_pci" else None})
