"""What several SSH users of one host share: the controller, kept connections, trust files (#1773, #1783, #1847, #1848)."""

from __future__ import annotations

import asyncio
import errno
import socket
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException

import app.routes as app_routes
from app.config import AppConfig, Settings, SSHConfig, SystemConfig, TrueNASConfig
from app.models.domain import DiskInventorySyncMode, QuantastorNodeDiscoveryRequest, SmartBatchRequest
from app.services import ssh_probe as ssh_probe_module
from app.services.ssh_probe import SSHConnectionBudget, SSHProbe, _WorkerCancellation, ssh_failure_reason
from app.services.tls_context import TlsTrustConfigurationError
from app.services.truenas_ws import TrueNASAPIError
from tests import test_ssh_probe as probe_tests
from tests.test_ssh_session_reuse import HOST, _fake_ssh_client, _service

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

SHOW = "sudo -n /usr/sbin/mprutil -u 0 show devices"
CLIENT = "app.services.ssh_probe.paramiko.SSHClient"


def _probe(host: str = "archive-core.example.test", port: int = 22, **options) -> SSHProbe:
    return SSHProbe(SSHConfig(enabled=True, host=host, port=port, user="jbodmap", known_hosts_path=None), **options)


class ControllerReadTests(unittest.TestCase):
    @patch(CLIENT)
    def test_every_way_to_run_a_command_takes_turns_on_one_controller(self, factory: MagicMock) -> None:
        for hosts in (("nas.example.test", "NAS.example.test.", "ssh://nas.example.test", "nas.example.test"),
                      ("2001:db8::1", "2001:0db8::1", "[2001:DB8:0::1]", "2001:db8::1")):
            with self.subTest(hosts=hosts):
                client, state = probe_tests.SSHProbeTests._single_passthru_controller_client()
                factory.side_effect = lambda: MagicMock(exec_command=client.exec_command)  # noqa: B023
                start = threading.Barrier(4, timeout=5)
                a, b, c, d = map(_probe, hosts)
                runs = (
                    lambda: a._run_planned_commands_sync(lambda _: [], [SHOW]),  # noqa: B023
                    lambda: [b.run_command_sync(SHOW)],  # noqa: B023
                    lambda: c._run_commands_sync([SHOW]),  # noqa: B023
                    lambda: [d.open_session().run_command(SHOW)],  # noqa: B023
                )
                with ThreadPoolExecutor(4) as pool:
                    results = [f.result()[0] for f in [pool.submit(lambda run=run: (start.wait(), run())[1]) for run in runs]]  # noqa: B023
                self.assertTrue(all(result.ok for result in results), results)
                self.assertEqual((state["controller_peak"], state["ebusy"]), (1, 0))

    @patch(CLIENT)
    def test_a_waiting_read_can_be_cancelled_and_keeps_its_own_time_limit(self, factory: MagicMock) -> None:
        factory.return_value = client = _fake_ssh_client()
        key = ssh_probe_module._controller_lock_key("nas.example.test", 22)
        held = ssh_probe_module._CONTROLLER_PASSTHRU_LOCKS.setdefault(key, threading.Lock())
        with held:
            started = time.monotonic()
            late = _probe("nas.example.test").run_command_sync(SHOW, timeout_seconds=0.1)
            self.assertLess(time.monotonic() - started, 2)
            self.assertEqual(ssh_failure_reason(late), "timeout")
            cancellation = _WorkerCancellation()
            with ThreadPoolExecutor(1) as pool:
                waiting = pool.submit(_probe("nas.example.test")._run_command_sync, SHOW, _cancel=cancellation)
                time.sleep(0.1)
                self.assertFalse(waiting.done())
                cancellation.cancelled.set()
                with self.assertRaises(asyncio.CancelledError):
                    waiting.result(5)
            client.exec_command.assert_not_called()
            # Another port can be another machine behind the same address.
            self.assertTrue(_probe("nas.example.test", 2222).run_command_sync(SHOW).ok)

    @patch.object(ssh_probe_module, "CONTROLLER_BUSY_RETRY_SECONDS", (0, 0))
    @patch(CLIENT)
    def test_a_read_that_another_process_keeps_busy_is_repeated_and_then_says_so(self, factory: MagicMock) -> None:
        for command, busy, calls, reason in (
            (SHOW, 1, 2, None), (SHOW, 9, 3, "device_busy"),
            # Only the plain read is known to change nothing.
            ("sudo -n /usr/sbin/mprutil flash update firmware x", 9, 1, "device_busy"),
            (SHOW + "; reboot", 9, 1, "device_busy"),
        ):
            with self.subTest(command=command, busy=busy):
                client = factory.return_value = _fake_ssh_client()
                answers = iter([probe_tests._memory_streams(b"", b"mprutil: Device busy\n", 1) for _ in range(busy)] + [probe_tests._memory_streams()])
                client.exec_command.side_effect = lambda *_a, **_k: next(answers)  # noqa: B023
                result = _probe()._run_planned_commands_sync(lambda _: [], [command])[0]
                self.assertEqual(client.exec_command.call_count, calls)
                self.assertEqual(None if result.ok else ssh_failure_reason(result), reason)

    @patch(CLIENT)
    def test_reads_that_wait_for_the_controller_do_not_hold_up_the_others(self, factory: MagicMock) -> None:
        client = factory.return_value = _fake_ssh_client(delay=0.03)
        commands = [f"mprutil -u {n} show devices" for n in range(4)] + ["zpool status"]
        results = _probe()._run_planned_commands_sync(lambda _: [], commands)
        self.assertEqual([result.command for result in results], commands)
        started = [call.args[0] for call in client.exec_command.call_args_list]
        self.assertIn("zpool status", started[:2])


@patch(CLIENT)
@patch("app.services.ssh_probe.socket")
class KeptConnectionTests(unittest.IsolatedAsyncioTestCase):
    def service(self, tcp, factory, *, die_on, limit=4):
        """A service with one kept connection that dies when it runs ``die_on``."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        tcp.gaierror = socket.gaierror
        tcp.getaddrinfo.return_value = [(2, 1, 6, "", (HOST, 22))]
        self.sent: list[tuple[int, str]] = []

        def make():
            client, number = _fake_ssh_client(), len(self.clients)
            answer = client.exec_command.side_effect

            def execute(command, timeout=None):
                self.sent.append((number, command))
                if number == 0 and command == die_on:
                    raise EOFError("synthetic dead connection")
                return answer(command, timeout)

            client.exec_command.side_effect = execute
            self.clients.append(client)
            return client

        self.clients: list[MagicMock] = []
        factory.side_effect = make
        probe = SSHProbe(SSHConfig(enabled=True, host=HOST, user="jbodmap"), idle_seconds=90,
                         budget=SSHConnectionBudget(), connect_limit=limit)
        self.addCleanup(probe.close_idle)
        return _service(temp.name, ssh_probe=probe, settings=Settings(app=AppConfig(disk_inventory_sync_timeout_seconds=60))), probe

    async def test_only_the_shelf_check_before_a_press_is_read_again(self, tcp, factory) -> None:
        service, _ = self.service(tcp, factory, die_on="check")
        await service._run_ssh_commands(["smart"])
        press = await service._run_led_ssh_sequence(None, ["check"], then=lambda _: ["light on", "read"], reads_first=True)
        self.assertTrue(all(result.ok for result, _ in press))
        self.assertEqual(self.sent, [(0, "smart"), (0, "check"), (1, "check"), (1, "light on"), (1, "read")])

        service, _ = self.service(tcp, factory, die_on="light on")
        await service._run_ssh_commands(["smart"])
        press = await service._run_led_ssh_sequence(None, ["check"], then=lambda _: ["light on"], reads_first=True)
        self.assertFalse(press[1][0].ok)
        self.assertEqual([command for _, command in self.sent].count("light on"), 1)

        # A step that only happens to come first is not known to be a read.
        service, _ = self.service(tcp, factory, die_on="light on")
        await service._run_ssh_commands(["smart"])
        await service._run_led_ssh_sequence(None, ["light on"], then=lambda _: [])
        self.assertEqual([command for _, command in self.sent].count("light on"), 1)

    async def test_a_failed_check_on_a_new_connection_is_not_repeated(self, tcp, factory) -> None:
        service, _ = self.service(tcp, factory, die_on="check")
        checks = []
        await service._run_led_ssh_sequence(None, ["check"], then=lambda results: checks.extend(results) or [], reads_first=True)
        self.assertEqual((self.sent, [result.ok for result in checks]), ([(0, "check")], [False]))

    async def test_a_disk_sync_runs_on_the_kept_connection_when_the_limit_is_used_up(self, tcp, factory) -> None:
        service, probe = self.service(tcp, factory, die_on=None, limit=3)
        await service._run_ssh_commands(["smart"])
        answers = iter([b"7\n", b'[{"id": 7, "state": "RUNNING"}]', b'[{"id": 7, "state": "SUCCESS"}]'])
        self.clients[0].exec_command.side_effect = lambda *_a, **_k: probe_tests._memory_streams(next(answers))
        service.system.truenas.platform = "scale"
        kept = []

        async def between_polls(_seconds):
            kept.append(probe._idle is not None)

        service._disk_inventory_sync_sleep = between_polls
        result = await service.sync_disk_inventory(DiskInventorySyncMode.full)
        self.assertEqual((result.state, tcp.socket.return_value.connect.call_count), ("SUCCESS", 1))
        self.assertEqual(kept, [True])  # Other reads can use it between the polls.
        self.clients[0].close.assert_not_called()

        # A command that is stopped gives the connection up as well.
        session = probe.open_session()
        self.clients[0].exec_command.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            session.run_command("sync")
        self.assertEqual((session._borrowed, session._client), (False, None))

    def test_the_connect_wait_follows_the_setting_and_never_limits_admin(self, tcp, factory) -> None:
        tcp.getaddrinfo.return_value = [(2, 1, 6, "", (HOST, 22))]
        for options, wait in (({}, 2.5), ({"syn_retries": 1}, 1.5), ({"connect_wait": 8}, 8), ({"connect_wait": 30}, 16),
                              ({"budget": None}, 16)):
            with self.subTest(options=options), patch.object(ssh_probe_module.sys, "platform", "linux"):
                tcp.socket.return_value.reset_mock()
                _probe(HOST, **{"budget": SSHConnectionBudget(), **options})._connect_socket(HOST, None)
                self.assertEqual(tcp.socket.return_value.settimeout.call_args_list[0].args[0], wait)


@unittest.skipIf(fcntl is None, "Admin needs fcntl")
class TrustFileChoiceTests(unittest.TestCase):
    """What the tests of the setup steps in test_bootstrap_write_capability don't cover (#1848)."""

    @staticmethod
    def settings(second_file: str) -> Settings:
        return Settings(ssh=SSHConfig(known_hosts_path="/srv/default"), systems=[
            SystemConfig(id=name, truenas=TrueNASConfig(), ssh=SSHConfig(host=host, known_hosts_path=path))
            for name, host, path in (("a", "nas.example.test", "/srv/a"), ("b", "ssh://NAS.example.test", second_file))
        ])

    def test_only_a_real_choice_between_files_is_refused(self) -> None:
        from admin_service.routes import setup_trust_file

        for host in ("nas.example.test", "NAS.example.test"):
            with self.subTest(host=host):
                self.assertEqual(setup_trust_file(self.settings("/srv/a"), host, None, False), "/srv/a")
                self.assertEqual(setup_trust_file(self.settings("/srv/b"), host, "b", False), "/srv/b")
                with self.assertRaises(HTTPException) as refused:
                    setup_trust_file(self.settings("/srv/b"), host, "not-saved", False)
                self.assertEqual(refused.exception.status_code, 409)

    def test_node_discovery_refuses_only_the_host_concerned(self) -> None:
        from admin_service.route_support import enrich_quantastor_nodes_from_ssh
        from admin_service.routes import setup_trust_file

        payload = QuantastorNodeDiscoveryRequest(
            truenas_host="https://api.example.test", api_user="u", api_password="p", ssh_enabled=True,
            ssh_host="nas.example.test", ssh_user="u", ssh_password="p",
            ha_nodes=[{"system_id": "n", "host": "new.example.test"}])

        def trust_file(host):
            return setup_trust_file(self.settings("/srv/b"), host, None, False)

        for host, dialled in (("192.0.2.9", []), (None, [("new.example.test", "/srv/default")])):
            with self.subTest(host=host), patch("admin_service.route_support.SSHProbe", side_effect=OSError) as probe:
                answer = asyncio.run(enrich_quantastor_nodes_from_ssh(
                    payload, SimpleNamespace(), [{"system_id": "n", "host": host}], trust_file=trust_file))
                self.assertEqual([(call.args[0].host, call.args[0].known_hosts_path) for call in probe.call_args_list], dialled)
                self.assertEqual(answer["ok"], not dialled)
                self.assertEqual("nas.example.test: Save this system first" in str(answer.get("failures")), bool(dialled))


@unittest.skipIf(fcntl is None, "Admin needs fcntl")
class SavedPasswordDiscoveryTests(unittest.TestCase):
    """Node discovery uses the saved SSH password only for the hosts of the saved system."""

    SAVED = ("node-a.example.test", "node_b.example.test:2222", "ssh://node-c.example.test:22", "2001:db8::5")

    def contacted(self, *nodes: str, ssh_host: str | None = SAVED[0], secret: str = "ssh_password",
                  saved: tuple[str, ...] = SAVED, **changes: object) -> list[tuple[str, str]] | str:
        """The hosts contacted with their password, or the refusal."""
        from admin_service import routes
        from admin_service.main import app as admin_app
        from admin_service.route_support import PRESERVE_SECRET_SENTINEL

        endpoint = next(r.endpoint for r in admin_app.routes if getattr(r, "name", "") == "discover_quantastor_nodes")
        settings = Settings(systems=[SystemConfig(
            id="qs", truenas=TrueNASConfig(host="https://api.example.test", platform="quantastor", api_user="u", api_password="API"),
            ssh=SSHConfig(enabled=True, host=saved[0], extra_hosts=list(saved[1:2]), user="svc", password="SAVED",
                          ha_nodes=[{"system_id": str(n), "host": host} for n, host in enumerate(saved[2:])]))])
        client = MagicMock(fetch_all=AsyncMock(return_value=SimpleNamespace()), fetch_network_ports=AsyncMock(return_value=[]))
        dialled: list[tuple[str, str]] = []

        def probe(config: SSHConfig) -> None:
            dialled.append((config.host, config.password))
            raise OSError

        request = {"system_id": "qs", "truenas_host": "https://api.example.test", "api_user": "u", "api_password": "typed",
                   "ssh_enabled": True, "ssh_host": ssh_host, "ssh_user": "svc", "ssh_password": "typed",
                   "ha_nodes": [{"system_id": str(n), "host": host} for n, host in enumerate(nodes)], **changes}
        request[secret] = PRESERVE_SECRET_SENTINEL
        with (patch.object(routes, "reload_app_settings", return_value=settings),
              patch.object(routes, "QuantastorRESTClient", return_value=client),
              patch.object(routes, "serialize_quantastor_nodes", return_value=[{"system_id": "n", "host": None}]),
              patch.object(routes, "setup_trust_file", return_value="/srv/known_hosts"),
              patch("admin_service.route_support.SSHProbe", side_effect=probe)):
            try:
                asyncio.run(endpoint(QuantastorNodeDiscoveryRequest(**request)))
            except HTTPException as refused:
                self.assertEqual((refused.status_code, dialled), (400, []))
                return str(refused.detail)
        return dialled

    def test_each_spelling_of_a_saved_host_is_used_and_of_another_host_refused(self) -> None:
        from admin_service.route_support import SECRET_REUSE_MISMATCH_DETAIL

        for spelling in ("{}", "{}:22", "ssh://{}:22", "http://user@{}", "{}/path"):
            for host in ("node-a.example.test", "node_b.example.test", "NODE-C.example.test"):
                with self.subTest(saved=spelling.format(host)):
                    self.assertEqual(self.contacted(spelling.format(host), ssh_host=None), [(host.lower(), "SAVED")])
            for host in ("other.example.test", "other_node.example.test", "198.51.100.9"):
                for secret in ("ssh_password", "api_password"):
                    with self.subTest(other=spelling.format(host), secret=secret):
                        self.assertEqual(self.contacted(spelling.format(host), secret=secret), SECRET_REUSE_MISMATCH_DETAIL)
                        self.assertEqual(self.contacted(ssh_host=spelling.format(host), secret=secret), SECRET_REUSE_MISMATCH_DETAIL)
        for unreadable in ("[2001:db8::9", ":22", "http://"):
            with self.subTest(unreadable=unreadable):
                self.assertEqual(self.contacted(unreadable), SECRET_REUSE_MISMATCH_DETAIL)

    def test_saved_systems_keep_working(self) -> None:
        hosts = ["node_b.example.test", "node-c.example.test", "2001:db8::5", "node-a.example.test"]
        self.assertEqual(self.contacted(*self.SAVED[1:]), [(host, "SAVED") for host in hosts])  # As the form sends them.
        self.assertEqual(self.contacted("", "2001:0db8:0::5"), [("2001:db8::5", "SAVED"), (hosts[-1], "SAVED")])
        self.assertEqual(self.contacted(ssh_host=None), [])  # Nothing to contact, so nothing is sent.
        self.assertEqual(self.contacted(ssh_host="https://api.example.test"), [])  # The shared API address isn't a node.
        for changed in ({"ssh_port": 2222}, {"ssh_user": "root"}, {"ssh_strict_host_key_checking": False}):
            with self.subTest(changed=changed):
                self.assertIsInstance(self.contacted(**changed), str)


class SmartReadFailureTests(unittest.IsolatedAsyncioTestCase):
    """#1954: the four SMART read routes give one answer for one fault."""

    async def test_all_routes_tell_the_same_faults_apart(self) -> None:
        router = app_routes.build_router()
        paths = ("/api/slots/{slot}/smart", "/api/storage-views/{view_id}/slots/{slot_index}/smart",
                 "/api/slots/smart-batch", "/api/storage-views/{view_id}/slots/smart-batch")
        for error, status, words in (
            (TlsTrustConfigurationError("/private/ca.pem", FileNotFoundError(errno.ENOENT, "x")), 500, "TLS CA bundle"),
            (ConnectionResetError(errno.ECONNRESET, "private"), 503, "temporarily unavailable"),
            (OSError(errno.ENOSPC, "private"), 500, "data directory"),
            (TrueNASAPIError("private"), 400, "SMART data could not be loaded"),
        ):
            for path in paths:
                with self.subTest(path=path, error=type(error).__name__):
                    service = MagicMock(system=SystemConfig(id="a", truenas=TrueNASConfig(platform="core")))
                    for name in ("get_slot_smart_summary", "get_storage_view_slot_smart_summary",
                                 "get_slot_smart_summaries", "get_storage_view_slot_smart_summaries"):
                        setattr(service, name, AsyncMock(side_effect=error))
                    arguments = {"system_id": None, "enclosure_id": None, "fresh": False}
                    if "view_id" in path:
                        arguments["view_id"] = "view"
                    if path.endswith("batch"):
                        arguments["payload"] = SmartBatchRequest(slots=[0])
                    else:
                        arguments["slot_index" if "view_id" in path else "slot"] = 0
                    endpoint = next(route.endpoint for route in router.routes if getattr(route, "path", None) == path)
                    with (
                        patch.object(app_routes, "get_inventory_registry") as registry,
                        patch.object(app_routes, "resolve_read_layout_slots", AsyncMock(return_value=(None, "verified"))),
                        patch.object(app_routes, "ensure_read_slot_bounds", AsyncMock(return_value="verified")),
                        patch.object(app_routes, "add_perf_metadata"),
                        self.assertLogs("app", "INFO"), self.assertRaises(HTTPException) as raised,
                    ):
                        registry.return_value.get_service.return_value = service
                        app_routes._routes_logger.info("one record, also where the route logs none")
                        await endpoint(**arguments)
                    self.assertEqual(raised.exception.status_code, status)
                    self.assertIn(words, raised.exception.detail)
                    self.assertNotIn("private", raised.exception.detail)
