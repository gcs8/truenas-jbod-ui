"""One SSH connection per refresh: a probe keeps its last clean connection briefly.

A manual refresh runs several SSH calls against one host a few seconds apart.
Each used to open its own connection, so one refresh could trip sshd
MaxStartups or an IPS "SSH scan" rule (five connections in two minutes). A probe
built with ``idle_seconds`` now hands its last cleanly finished connection to
the next call. Every connection still comes from ``SSHProbe._client``, with the
same host-key policy.
"""

from __future__ import annotations

import asyncio
import errno
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import paramiko

from app.config import PathConfig, Settings, SSHConfig, SystemConfig, TrueNASConfig
from app.models.domain import InventorySnapshot, SlotView
from app.services import ssh_probe as ssh_probe_module
from app.services.inventory_registry import InventoryRegistry
from app.services.ssh_probe import SSH_CONNECTION_IDLE_SECONDS, SSHConnectionBudget, SSHProbe
from app.services.truenas_ws import TrueNASAPIError, TrueNASRawData
from tests.test_ssh_probe import _memory_streams
from tests.test_ssh_session_reuse import HOST, OTHER_HOST, _fake_ssh_client, _service


def _config(host: str = HOST) -> SSHConfig:
    return SSHConfig(enabled=True, host=host, user="jbodmap", key_path="/run/ssh/id_example")


def _clients(ssh_client_cls: MagicMock) -> list[MagicMock]:
    made: list[MagicMock] = []

    def make() -> MagicMock:
        client = _fake_ssh_client()
        made.append(client)
        return client

    ssh_client_cls.side_effect = make
    return made


@patch("app.services.ssh_probe.paramiko.SSHClient")
class KeptConnectionTests(unittest.TestCase):
    def test_every_entry_point_shares_one_kept_connection(self, ssh_client_cls: MagicMock) -> None:
        clients = _clients(ssh_client_cls)
        probe = SSHProbe(_config(), idle_seconds=60)
        self.addCleanup(probe.close_idle)

        probe._run_commands_sync(["a", "b"])
        probe._run_command_sync("c")
        probe._run_planned_commands_sync(lambda results: ["e"] if len(results) == 1 else [], ["d"])
        probe._run_planned_command_groups_sync([(lambda _r: [], ["f"]), (lambda _r: [], ["g"])])

        self.assertEqual(len(clients), 1)
        clients[0].connect.assert_called_once()
        self.assertEqual(clients[0].exec_command.call_count, 7)
        clients[0].close.assert_not_called()
        probe.close_idle()
        clients[0].close.assert_called_once()

    def test_without_idle_seconds_each_call_opens_and_closes_its_own(self, ssh_client_cls: MagicMock) -> None:
        clients = _clients(ssh_client_cls)
        probe = SSHProbe(_config())

        probe._run_commands_sync(["a"])
        probe._run_command_sync("b")
        probe._run_planned_commands_sync(lambda _r: [], ["c"])

        self.assertEqual(len(clients), 3)
        for client in clients:
            client.close.assert_called_once()

    def test_reuse_is_logged_as_no_new_connection(self, ssh_client_cls: MagicMock) -> None:
        _clients(ssh_client_cls)
        probe = SSHProbe(_config(), idle_seconds=60)
        self.addCleanup(probe.close_idle)
        with self.assertLogs("app.services.ssh_probe", level="INFO") as logs:
            probe._run_commands_sync(["a"])
            probe._run_planned_commands_sync(lambda _r: [], ["b"])
        self.assertIn("connections=1 commands=1", logs.output[0])
        self.assertIn("connections=0 plans=1", logs.output[1])

    def test_an_unused_connection_closes_after_the_idle_time(self, ssh_client_cls: MagicMock) -> None:
        clients = _clients(ssh_client_cls)
        probe = SSHProbe(_config(), idle_seconds=0.05)

        probe._run_commands_sync(["a"])
        deadline = time.monotonic() + 2
        while not clients[0].close.called and time.monotonic() < deadline:
            time.sleep(0.01)

        clients[0].close.assert_called_once()
        probe._run_commands_sync(["b"])
        self.assertEqual(len(clients), 2)
        probe.close_idle()

    def test_a_dropped_kept_connection_is_replaced_through_the_same_policy(self, ssh_client_cls: MagicMock) -> None:
        clients = _clients(ssh_client_cls)
        probe = SSHProbe(_config(), idle_seconds=60)
        self.addCleanup(probe.close_idle)

        probe._run_commands_sync(["a"])
        clients[0].get_transport.return_value.is_active.return_value = False
        probe._run_commands_sync(["b"])

        self.assertEqual(len(clients), 2)
        clients[0].close.assert_called_once()
        for client in clients:
            client.connect.assert_called_once()
            self.assertIsInstance(client.set_missing_host_key_policy.call_args.args[0], paramiko.RejectPolicy)

    def test_a_connection_whose_command_cleanup_escaped_is_not_kept(self, ssh_client_cls: MagicMock) -> None:
        clients = _clients(ssh_client_cls)
        probe = SSHProbe(_config(), idle_seconds=60)
        self.addCleanup(probe.close_idle)

        with patch.object(SSHProbe, "_run_single_command", side_effect=RuntimeError("cleanup not confirmed")):
            probe._run_planned_commands_sync(lambda _r: [], ["a"])
            probe._run_commands_sync(["b"])
        probe._run_commands_sync(["c"])

        self.assertEqual(len(clients), 3)
        clients[0].close.assert_called_once()
        clients[1].close.assert_called_once()

    def test_a_failed_connect_keeps_nothing(self, ssh_client_cls: MagicMock) -> None:
        clients = _clients(ssh_client_cls)
        probe = SSHProbe(_config(), idle_seconds=60)
        self.addCleanup(probe.close_idle)
        ssh_client_cls.side_effect = None
        refused = _fake_ssh_client()
        refused.connect.side_effect = paramiko.SSHException("Server not found in known_hosts")
        ssh_client_cls.return_value = refused

        result = probe._run_command_sync("a")

        self.assertFalse(result.ok)
        self.assertIsNone(probe._idle)
        self.assertEqual(clients, [])

    def test_an_old_connection_is_retired_instead_of_kept(self, ssh_client_cls: MagicMock) -> None:
        clients = _clients(ssh_client_cls)
        probe = SSHProbe(_config(), idle_seconds=60)
        self.addCleanup(probe.close_idle)

        with patch.object(ssh_probe_module, "SSH_CONNECTION_MAX_AGE_SECONDS", 0):
            probe._run_commands_sync(["a"])
        probe._run_commands_sync(["b"])

        self.assertEqual(len(clients), 2)
        clients[0].close.assert_called_once()

    def test_a_kept_connection_that_aged_out_while_idle_is_not_handed_out(self, ssh_client_cls: MagicMock) -> None:
        clients = _clients(ssh_client_cls)
        probe = SSHProbe(_config(), idle_seconds=60)
        self.addCleanup(probe.close_idle)

        probe._run_commands_sync(["a"])
        self.assertIsNotNone(probe._idle)
        # It was young when kept; the age limit passes before the next call.
        with patch.object(ssh_probe_module, "SSH_CONNECTION_MAX_AGE_SECONDS", 0):
            probe._run_planned_commands_sync(lambda _r: [], ["b"])

        self.assertEqual(len(clients), 2)
        clients[0].close.assert_called_once()
        self.assertEqual(clients[0].exec_command.call_count, 1)
        self.assertEqual(clients[1].exec_command.call_args.args[0], "b")

    def test_overlapping_calls_never_share_one_connection(self, ssh_client_cls: MagicMock) -> None:
        clients = _clients(ssh_client_cls)
        probe = SSHProbe(_config(), idle_seconds=60)
        self.addCleanup(probe.close_idle)
        probe._run_commands_sync(["warm"])
        entered, release = threading.Event(), threading.Event()
        run = clients[0].exec_command.side_effect

        def slow(command: str, timeout=None):
            entered.set()
            release.wait(5)
            return run(command, timeout)

        clients[0].exec_command.side_effect = slow
        busy = threading.Thread(target=probe._run_commands_sync, args=(["slow"],))
        busy.start()
        self.assertTrue(entered.wait(5))
        probe._run_commands_sync(["fast"])
        release.set()
        busy.join(5)

        # The busy connection was not handed out; the overlapping call opened
        # its own and kept it, so the busy one closed when it finished.
        self.assertEqual(len(clients), 2)
        self.assertEqual(clients[1].exec_command.call_args.args[0], "fast")
        clients[0].close.assert_called_once()
        clients[1].close.assert_not_called()

    def test_a_cancelled_call_does_not_keep_its_connection(self, ssh_client_cls: MagicMock) -> None:
        clients = _clients(ssh_client_cls)
        probe = SSHProbe(_config(), idle_seconds=60)
        self.addCleanup(probe.close_idle)
        cancellation = ssh_probe_module._WorkerCancellation()

        with probe._owned_client(cancellation) as (client, _reused):
            cancellation.cancelled.set()

        self.assertIsNone(probe._idle)
        clients[0].close.assert_called()


class RegistryReuseScopeTests(unittest.TestCase):
    """Only the app's long-lived registry keeps connections; per-request registries do not."""

    def _settings(self, root: str) -> Settings:
        return Settings(
            systems=[SystemConfig(id="a", truenas=TrueNASConfig(platform="linux"), ssh=_config())],
            default_system_id="a",
            paths=PathConfig(
                mapping_file=f"{root}/mappings.json",
                sas_fabric_alias_file=f"{root}/aliases.json",
                slot_detail_cache_file=f"{root}/slot_detail_cache.json",
                profile_file=f"{root}/profiles.yaml",
                log_file=f"{root}/app.log",
            ),
        )

    @patch("app.services.ssh_probe.socket")
    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_address_fallback_and_config_reload_share_the_configured_budget(self, factory, tcp):
        with tempfile.TemporaryDirectory() as root:
            settings = self._settings(root)
            registry = InventoryRegistry(settings, ssh_idle_seconds=90)
            client = factory.return_value = _fake_ssh_client()
            tcp.getaddrinfo.return_value = [(2, 1, 6, "", (ip, 22)) for ip in (HOST, OTHER_HOST)]
            tcp.socket.return_value.connect.side_effect = [ConnectionRefusedError(errno.ECONNREFUSED, ""), None]
            probe = registry.get_service("a").ssh_probe
            self.addCleanup(probe.close_idle)
            self.assertTrue(probe.run_command_sync("first").ok)
            self.assertTrue(probe.run_command_sync("reuse").ok)
            self.assertEqual(client.connect.call_args.kwargs["hostname"], HOST)
            self.assertIs(client.connect.call_args.kwargs["sock"], tcp.socket.return_value)
            settings.app.ssh_connect_limit_per_120s = 3
            settings.app.ssh_syn_retries = 1
            replacement = InventoryRegistry(settings, previous=registry, ssh_idle_seconds=90)
            replacement_probe = replacement.get_service("a").ssh_probe
            self.assertEqual(replacement_probe.syn_retries, 1)
            result = replacement_probe.run_command_sync("next")
            self.assertEqual(tcp.socket.return_value.connect.call_count, 2)
            assert result.local_failure is not None
            self.assertEqual(result.local_failure.reason, "connection_budget")

    def test_the_app_registry_keeps_connections(self) -> None:
        from app.route_support import _build_inventory_registry
        from app.settings_reload import SettingsGeneration

        with tempfile.TemporaryDirectory() as root:
            registry = _build_inventory_registry(SettingsGeneration(1, self._settings(root)))
            self.assertEqual(registry.get_service("a").ssh_probe.idle_seconds, SSH_CONNECTION_IDLE_SECONDS)

    def test_a_registry_built_per_request_closes_each_connection(self) -> None:
        # The admin storage-view routes build one of these per request.
        with tempfile.TemporaryDirectory() as root:
            registry = InventoryRegistry(self._settings(root))
            self.assertEqual(registry.get_service("a").ssh_probe.idle_seconds, 0)


class InventoryKeepsOneProbePerHostTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    @patch("app.services.ssh_probe.socket")
    async def test_twenty_smart_batches_and_inventory_share_one_login(self, tcp, factory):
        tcp.getaddrinfo.return_value = [(2, 1, 6, "", (HOST, 22))]
        probe = SSHProbe(_config(), idle_seconds=90, budget=SSHConnectionBudget())
        probe.config.commands = ["lsblk -J"]
        self.addCleanup(probe.close_idle)
        service = _service(self._temp.name, ssh_probe=probe, platform="linux")
        service.system.ssh.extra_hosts = []
        service.system.ssh.commands = probe.config.commands
        slots = [SlotView(slot=i, slot_label=str(i), row_index=0, column_index=i,
                          device_name=name, present=True) for i, name in enumerate(("sda", "sdb"))]
        service.get_snapshot = AsyncMock(return_value=InventorySnapshot(slots=slots, refresh_interval_seconds=30))
        started, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        client = factory.return_value = _fake_ssh_client()

        def execute(command, timeout=None):
            if command == "lsblk -J":
                loop.call_soon_threadsafe(started.set)
                if not release.wait(5):
                    raise AssertionError("refresh was not released")
            return _memory_streams(b'{"power_on_time":{"hours":321},"smart_status":{"passed":true}}')

        client.exec_command.side_effect = execute
        refresh = asyncio.create_task(service._collect_inventory_source_bundle())
        orders = [[0, 1], [1, 0]] * 10
        try:
            await asyncio.wait_for(started.wait(), 5)
            requests = [asyncio.create_task(service.get_slot_smart_summaries(order)) for order in orders]
            async with asyncio.timeout(5):
                while not (service._ssh_plan_drains or service._ssh_plan_queues):
                    await asyncio.sleep(0)
        finally:
            release.set()
            await refresh
        results = await asyncio.gather(*requests)
        self.assertEqual([[item.slot for item in row] for row in results], orders)
        self.assertTrue(all(item.summary.power_on_hours == 321 for row in results for item in row))
        self.assertEqual(sum(" -x -j " in c.args[0] for c in client.exec_command.call_args_list), 2)
        self.assertEqual(client.connect.call_count, 1)
        self.assertEqual(tcp.socket.return_value.connect.call_count, 1)

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    @patch("app.services.ssh_probe.socket")
    async def test_locate_borrows_and_returns_the_healthy_read_connection(self, tcp, factory):
        tcp.getaddrinfo.return_value = [(2, 1, 6, "", (HOST, 22))]
        clients = _clients(factory)
        probe = SSHProbe(_config(), idle_seconds=90, budget=SSHConnectionBudget())
        self.addCleanup(probe.close_idle)
        service = _service(self._temp.name, ssh_probe=probe)
        for _ in range(3):
            self.assertTrue((await service._run_ssh_commands(["smart"]))[0].ok)
            press = await service._run_led_ssh_sequence(None, ["check"], then=lambda _: ["locate", "read"])
            self.assertTrue(all(result.ok for result, _ in press))
        self.assertTrue((await service._run_ssh_commands(["ses"]))[0].ok)
        self.assertEqual(tcp.socket.return_value.connect.call_count, 1)
        self.assertEqual(clients[0].exec_command.call_count, 13)

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    async def test_connection_churn_reserves_refresh_and_locate_until_rolling_window_expires(self, factory):
        probe = SSHProbe(_config(), budget=SSHConnectionBudget())
        service = _service(self._temp.name, ssh_probe=probe, platform="linux")
        probe.config.commands = service.system.ssh.commands = ["lsblk -J"]
        client = factory.return_value = _fake_ssh_client()
        with (patch.object(ssh_probe_module, "time", wraps=time) as clock,
              patch.object(ssh_probe_module, "socket") as tcp):
            tcp.getaddrinfo.return_value = [(2, 1, 6, "", (HOST, 22))]
            clock.monotonic.return_value = 0
            self.assertTrue((await service._run_ssh_commands(["ses"]))[0].ok)
            clock.monotonic.return_value = 60
            for _ in range(20):
                results = await service._run_ssh_planned_commands(lambda _: [], initial_commands=["smart"])
            self.assertEqual(client.connect.call_count, 2)
            assert results[0].local_failure is not None
            self.assertEqual(results[0].local_failure.reason, "connection_budget")
            self.assertTrue((await service._collect_inventory_source_bundle()).sources["ssh"].ok)
            self.assertTrue((await service._run_led_ssh_sequence(None, ["locate"]))[0][0].ok)
            with self.assertRaises(TrueNASAPIError) as busy:
                await service._run_led_ssh_sequence(None, ["locate", "read"])
            self.assertTrue(busy.exception.not_dispatched)
            self.assertEqual(tcp.socket.return_value.connect.call_count, 4)
            self.assertTrue((await service._run_ssh_commands(["ses"], OTHER_HOST))[0].ok)
            clock.monotonic.return_value = 120
            self.assertTrue((await service._run_ssh_commands(["ses"]))[0].ok)
            self.assertFalse((await service._run_ssh_commands(["ses"]))[0].ok)
            self.assertEqual(client.connect.call_count, 6)

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    @patch("app.services.ssh_probe.socket")
    async def test_ports_have_independent_pauses_but_share_tcp_attempts(self, tcp, factory):
        tcp.gaierror = socket.gaierror
        tcp.getaddrinfo.side_effect = lambda host, port, **kw: [(2, 1, 6, "", (host, port))]
        client = factory.return_value = _fake_ssh_client()
        client.connect.side_effect = [TimeoutError("private detail"), None]
        budget = SSHConnectionBudget()
        services = []
        for port in (22, 2222):
            probe = SSHProbe(_config(), budget=budget)
            service = _service(self._temp.name, ssh_probe=probe)
            service.system.ssh.port = probe.config.port = port
            services.append(service)
        a, b = services
        with self.assertLogs("app.services.inventory", "WARNING") as logs:
            self.assertFalse((await a._run_ssh_commands(["smart"]))[0].ok)
        self.assertTrue((await b._run_ssh_commands(["smart"]))[0].ok)
        self.assertFalse((await a._run_ssh_commands(["smart"]))[0].ok)
        self.assertFalse((await b._run_ssh_commands(["smart"]))[0].ok)
        self.assertEqual(tcp.socket.return_value.connect.call_count, 2)
        self.assertIn("system=ssh-reuse", logs.output[0])
        self.assertNotIn("private detail", logs.output[0])
        self.assertIsNot(budget.read_lock(HOST, 22), budget.read_lock(HOST, 2222))

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    @patch("app.services.ssh_probe.socket")
    def test_linux_connect_bounds_retries_then_restores_handshake_timeout(self, tcp, factory):
        tcp.getaddrinfo.return_value = [(2, 1, 6, "", (HOST, 22))]
        factory.return_value = _fake_ssh_client()
        probe = SSHProbe(_config(), budget=SSHConnectionBudget())
        sock = tcp.socket.return_value
        with patch.object(ssh_probe_module.sys, "platform", "linux"):
            self.assertTrue(probe.run_command_sync("read").ok)
        sock.setsockopt.assert_called_once_with(tcp.IPPROTO_TCP, tcp.TCP_SYNCNT, 2)
        self.assertLess(sock.settimeout.call_args_list[0].args[0], 3)
        sock.settimeout.assert_called_with(probe.config.timeout_seconds + 1)
        sock.reset_mock()
        with patch.object(ssh_probe_module.sys, "platform", "darwin"):
            self.assertTrue(probe.run_command_sync("read").ok)
        sock.setsockopt.assert_not_called()
        self.assertEqual(sock.settimeout.call_args_list[0].args[0], probe.config.timeout_seconds + 1)

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    async def test_ssh_refresh_backoff_leaves_api_running_and_resets_on_success(self, factory):
        service = _service(self._temp.name, platform="core")
        service.system.ssh.commands = ["sesutil map"]
        api = AsyncMock(return_value=TrueNASRawData([], [], [], {}, []))
        client = factory.return_value = _fake_ssh_client()
        client.connect.side_effect = [TimeoutError(), ConnectionResetError(), TimeoutError(), None, TimeoutError(), None]
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with patch("app.services.inventory.utcnow") as clock, patch.object(service.truenas_client, "fetch_all", api):
            for index, (seconds, attempts) in enumerate([(0, 1), (59, 1), (60, 2), (179, 2), (180, 3),
                                                        (479, 3), (480, 4), (481, 5), (540, 5), (541, 6)]):
                clock.return_value = start + timedelta(seconds=seconds)
                bundle = await service._collect_inventory_source_bundle()
                self.assertTrue(bundle.sources["api"].ok)
                self.assertEqual(api.await_count, index + 1)
                self.assertEqual(client.connect.call_count, attempts, seconds)
                self.assertEqual(bundle.sources["ssh"].ok, seconds in (480, 541))

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    async def test_queued_optional_reads_pause_but_refresh_retries(self, factory):
        for failure in (TimeoutError(), ConnectionResetError()):
            with self.subTest(failure=type(failure)), patch("app.services.inventory.utcnow") as now:
                start = now.return_value = datetime(2026, 1, 1, tzinfo=timezone.utc)
                service = _service(self._temp.name, platform="linux")
                service.system.ssh.extra_hosts = []
                service.system.ssh.commands = ["lsblk -J"]
                client = factory.return_value = _fake_ssh_client()
                client.connect.side_effect = [failure, None, None]
                first, queued = await asyncio.gather(service._run_ssh_commands(["ses"]),
                    service._run_ssh_planned_commands(lambda _: [], initial_commands=["smart"]))
                self.assertFalse(first[0].ok)
                self.assertEqual(client.connect.call_count, 1)
                assert queued[0].local_failure is not None
                retry = queued[0].local_failure.retry_after
                assert retry is not None
                self.assertGreaterEqual((retry - start).total_seconds(), 300)
                self.assertLessEqual((retry - start).total_seconds(), 330)
                now.return_value = retry - timedelta(seconds=1)
                await service._collect_inventory_source_bundle()
                self.assertEqual(client.connect.call_count, 2)
                self.assertFalse((await service._run_ssh_commands(["ses"]))[0].ok)
                now.return_value = retry
                self.assertTrue((await service._run_ssh_commands(["ses"]))[0].ok)
                self.assertEqual(client.connect.call_count, 3)

    async def test_other_hosts_get_one_kept_probe_each(self) -> None:
        service = _service(self._temp.name, ssh_probe=SSHProbe(_config(), idle_seconds=SSH_CONNECTION_IDLE_SECONDS))

        other = service._ssh_probe_for_host(OTHER_HOST)

        self.assertIs(service._ssh_probe_for_host(HOST), service.ssh_probe)
        self.assertIs(service._ssh_probe_for_host(HOST.upper()), service.ssh_probe)
        self.assertIs(service._ssh_probe_for_host(f"ssh://{HOST}"), service.ssh_probe)
        self.assertIsNot(service._ssh_probe_for_host(f"{HOST}."), service.ssh_probe)
        self.assertIs(service._ssh_probe_for_host(None), service.ssh_probe)
        self.assertIs(service._ssh_probe_for_host(OTHER_HOST), other)
        self.assertIs(service._ssh_probe_for_host(OTHER_HOST.upper()), other)
        self.assertIs(service._ssh_probe_for_host("[2001:db8::1]"), service._ssh_probe_for_host("2001:DB8::1"))
        self.assertEqual(other.config.host, OTHER_HOST)
        self.assertEqual(other.idle_seconds, SSH_CONNECTION_IDLE_SECONDS)

    async def test_refreshes_share_one_connection_per_host(self) -> None:
        clients: list[MagicMock] = []
        with patch("app.services.ssh_probe.paramiko.SSHClient") as ssh_client_cls:
            ssh_client_cls.side_effect = lambda: clients.append(_fake_ssh_client()) or clients[-1]
            probe = SSHProbe(_config(), idle_seconds=SSH_CONNECTION_IDLE_SECONDS)
            service = _service(self._temp.name, ssh_probe=probe)
            self.addCleanup(lambda: [p.close_idle() for p in (probe, *service._ssh_host_probes.values())])
            service.system.ssh.commands = ["lsblk -J"]

            # A manual refresh in the order the browser sends it: the inventory
            # read, then SMART for the bays, then an SES read.
            for _refresh in range(2):
                await service._collect_inventory_source_bundle()
                await service._run_ssh_planned_commands(lambda _r: [], initial_commands=["smartctl -j -a /dev/sda"])
                await service._run_ssh_commands(["sg_ses --page=2 /dev/sg0"])

        by_host: dict[str, list[MagicMock]] = {}
        for client in clients:
            by_host.setdefault(client.connect.call_args.kwargs["hostname"], []).append(client)
        # Two refreshes, each with an inventory plan, a SMART round and an SES
        # read on the system host plus SES discovery on its extra host: one
        # login per host in all.
        self.assertEqual({host: len(made) for host, made in by_host.items()}, {HOST: 1, OTHER_HOST: 1})
        self.assertGreater(by_host[HOST][0].exec_command.call_count, 6)


if __name__ == "__main__":
    unittest.main()
