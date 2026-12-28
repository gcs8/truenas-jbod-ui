from __future__ import annotations

import asyncio
import io
import json
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.response
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import Request
from fastapi.routing import APIRoute

# Must precede admin_service.main, which builds its app at import time.
import tests.admin_test_env  # noqa: F401  (must precede admin_service.main)
from admin_service import main as admin_main
from admin_service import routes as admin_routes
from app import main as app_main
from app import routes as app_routes
from app import route_support as app_route_support
from app.config import BMCConfig, PathConfig, Settings, SSHConfig, SystemConfig, TrueNASConfig
from app.models.domain import (
    InventorySnapshot,
    SourceStatus,
    StorageViewRuntimePayload,
    SystemLocatorRequest,
    SystemLocatorStatusView,
    SystemOption,
)
from app.services.inventory_registry import InventoryRegistry, SystemNotConfiguredError
from app.services.inventory_snapshot_reads import InventoryDiscoveryUnavailable
from app.services.inventory_sources import InventorySourceBundle
from app.services.parsers import ParsedSSHData
from app.services.quantastor_api import QuantastorRESTClient
from app.services.ssh_probe import SSHCommandResult
from app.services.truenas_ws import TrueNASAPIError, TrueNASRawData, TrueNASWebsocketClient
from history_service.collector import HistoryCollector
from history_service.config import HistorySettings
from history_service.store import HistoryStore
from tests import core_ses_fixtures as fx
from tests.test_background_refresh_busy_routes import call_app


UNKNOWN_SYSTEM_ID = "retired-nas"
UNKNOWN_SYSTEM_DETAIL = f'No system named "{UNKNOWN_SYSTEM_ID}" is configured.'


def _registry_with_default_service(default_service: Mock) -> InventoryRegistry:
    registry = object.__new__(InventoryRegistry)
    registry.settings = Settings(
        systems=[SystemConfig(id="system-a", label="System A")],
        default_system_id="system-a",
    )
    registry._services = {"system-a": default_service}
    return registry


def _default_service() -> Mock:
    service = Mock()
    service.system = SimpleNamespace(id="system-a", truenas=SimpleNamespace(platform="core"))
    service.get_snapshot = AsyncMock(
        return_value=InventorySnapshot(
            slots=[],
            systems=[SystemOption(id="system-a", label="System A", platform="core")],
            selected_system_id="system-a",
            selected_system_label="System A",
            selected_system_platform="core",
            layout_slot_count=60,
            refresh_interval_seconds=30,
        )
    )
    service.get_storage_view_runtime = AsyncMock(
        return_value=StorageViewRuntimePayload(system_id="system-a", views=[])
    )
    service.get_storage_view_candidates = AsyncMock(return_value=[])
    service.set_system_locator = AsyncMock(
        return_value=SystemLocatorStatusView(supported=True, active=True, backend="synthetic")
    )
    return service


def _route(application, path: str, method: str = "GET") -> APIRoute:
    return next(
        route
        for route in application.routes
        if isinstance(route, APIRoute)
        and getattr(route, "path", None) == path
        and method in (getattr(route, "methods", None) or set())
    )


def _request(path: str = "/") -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": [],
            "client": ("testclient", 123),
            "server": ("testserver", 80),
            "root_path": "",
            "app": app_main.app,
        }
    )


class CorruptCacheRouteTests(unittest.TestCase):
    def test_fresh_registry_serves_inventory_and_health_with_invalid_utf8_cache(self) -> None:
        for original in (b"\xff", b'{"slot_details": "\xe2\x82'):
            for path in ("/api/inventory", "/healthz"):
                with self.subTest(original=original, path=path), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    cache = root / "slot_detail_cache.json"
                    cache.write_bytes(original)
                    settings = Settings(
                        systems=[SystemConfig(id="system-a", truenas=TrueNASConfig(platform="core"))],
                        default_system_id="system-a",
                        paths=PathConfig(
                            mapping_file=str(root / "mappings.json"),
                            sas_fabric_alias_file=str(root / "aliases.json"),
                            slot_detail_cache_file=str(cache),
                            profile_file=str(root / "profiles.yaml"),
                            log_file=str(root / "app.log"),
                        ),
                    )
                    # No predecessor: construction must really prune the malformed cache.
                    registry = InventoryRegistry(settings)
                    self.assertEqual(cache.read_bytes(), original)
                    # Real service and snapshot builder, only invented transport answers.
                    # SSH/BMC stay disabled; health's unrelated probes never reach live state.
                    raw = TrueNASRawData(
                        enclosures=[], disks=[], pools=[], disk_temperatures={}, smart_test_results=[],
                    )
                    with (
                        patch.object(TrueNASWebsocketClient, "fetch_all", new_callable=AsyncMock, return_value=raw) as fetch,
                        patch.object(app_routes, "get_inventory_registry", return_value=registry),
                        patch.object(app_routes, "get_settings", return_value=settings),
                        patch.object(app_routes, "refresh_storage_problems", return_value=[]),
                        patch.object(app_routes, "history_service_problem", return_value=None),
                        patch.object(app_routes, "backup_archive_problems", return_value=[]),
                        patch.object(app_routes, "known_hosts_warnings_for", return_value=[]),
                        patch.object(app_routes, "config_reload_problems", return_value=[]),
                    ):
                        async def request_routes():
                            if path == "/api/inventory":
                                response = await _route(app_main.app, path).endpoint(
                                    request=_request(path), force=False, system_id=None, enclosure_id=None,
                                )
                                self.assertEqual(response.status_code, 200)
                                payload = json.loads(bytes(response.body))
                                self.assertEqual(payload["selected_system_id"], "system-a")
                                self.assertTrue(payload["sources"]["api"]["ok"])
                            return await _route(app_main.app, "/healthz").endpoint(request=_request("/healthz"))

                        health = asyncio.run(request_routes())
                    self.assertEqual(health.status_code, 200)
                    payload = json.loads(bytes(health.body))
                    self.assertEqual(payload["status"], "ok")
                    self.assertEqual(payload["problems"], [])
                    if path == "/api/inventory":
                        fetch.assert_awaited_once()
                        self.assertEqual(payload["dependency_status"], "ok")
                    else:
                        fetch.assert_not_awaited()
                        self.assertEqual(payload["cache_state"], "empty")
                    self.assertEqual(cache.read_bytes(), original)


class ColdDiscoveryRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(directory)
        system = SystemConfig(id="pair", truenas=TrueNASConfig(platform="quantastor"))
        self.settings = Settings(systems=[system], default_system_id=system.id, paths=PathConfig(
            mapping_file=str(root / "mappings.json"), sas_fabric_alias_file=str(root / "aliases.json"),
            slot_detail_cache_file=str(root / "details.json"), profile_file=str(root / "profiles.yaml"),
        ))
        registry = InventoryRegistry(self.settings)
        self.service = registry.get_service(None)
        self.fail_endpoint = "storageSystemEnum"
        self.reads = 0

        def rows(client, endpoint, params, *, deadline=None):
            if endpoint == "storageSystemEnum":
                self.reads += 1
                if endpoint != self.fail_endpoint:
                    return [{"id": key, "name": key} for key in ("left", "right")]
            if endpoint == "physicalDiskEnum":
                return [{"id": "disk", "storageSystemId": "left"}]
            if endpoint == "storagePoolDeviceEnum" and endpoint != self.fail_endpoint:
                return [{"id": "member", "storageSystemId": "left"}]
            return []

        self.enterContext(patch.object(QuantastorRESTClient, "_request_json", rows))
        self.enterContext(patch.object(app_routes, "get_inventory_registry", return_value=registry))
        self.enterContext(patch.object(app_routes, "get_settings", return_value=self.settings))
        self.enterContext(patch.object(app_routes, "runtime_warnings_for", return_value=[]))
        self.enterContext(patch.object(app_routes, "resolve_admin_launch_url", return_value=None))
        self.enterContext(patch.object(admin_routes, "reload_app_settings", return_value=self.settings))

    async def test_failed_discovery_returns_unavailable_instead_of_zero_enclosures(self):
        reason = "Quantastor API returned an unusable response."
        for app, path, query in (
            (app_main.app, "/api/inventory", ""),
            (app_main.app, "/api/inventory", "enclosure_id=left"),
            (app_main.app, "/api/inventory", "retention_scope=system"),
            (admin_main.app, "/api/admin/storage-views/live-enclosures", ""),
            (admin_main.app, "/api/admin/storage-views/candidates", "target_system_id=left"),
        ):
            with self.subTest(path=path, query=query):
                status, _, body = await call_app(app, "GET", path, query=query)
                self.assertEqual(status, 503)
                reply = json.loads(body)
                self.assertIn(reason, reply["detail"])
                self.assertNotIn("enclosures", reply)

    async def test_pages_show_the_failed_source_instead_of_an_empty_picker(self):
        self.settings.systems.append(SystemConfig(id="alternate", label="Alternate"))
        for path in ("/", "/sas-fabric"):
            with self.subTest(path=path):
                status, headers, body = await call_app(app_main.app, "GET", path)
                self.assertEqual(status, 503)
                self.assertIn("text/html", headers["content-type"])
                self.assertIn(b"Quantastor API returned an unusable response.", body)
                self.assertNotIn(b"No enclosures found", body)
                self.assertIn(b'href="">Retry inventory</a>', body)
                self.assertIn(b'href="?system_id=alternate">Open Alternate</a>', body)
                self.assertNotIn(b'href="?system_id=pair"', body)

    async def test_ordinary_read_recollects_immediately_after_failed_prewarm(self):
        self.settings.app.source_bundle_cache_ttl_seconds = 0
        await self.service.prewarm_cache()
        self.fail_endpoint = None
        status, _, body = await call_app(app_main.app, "GET", "/api/inventory")
        self.assertEqual(status, 200)
        self.assertEqual({e["id"] for e in json.loads(body)["enclosures"]}, {"left", "right"})
        self.assertEqual(self.reads, 2)

    async def test_root_failure_names_configured_systems_without_publishing_inventory(self):
        self.settings.systems.append(SystemConfig(id="alternate", label="Alternate"))
        status, _, body = await call_app(app_main.app, "GET", "/api/inventory")
        self.assertEqual(status, 503)
        payload = json.loads(body)
        self.assertEqual(payload["error"], "inventory_discovery_unavailable")
        self.assertEqual(payload["selected_system_id"], "pair")
        self.assertEqual([option["id"] for option in payload.get("systems", [])], ["pair", "alternate"])
        self.assertNotIn("enclosures", payload)
        self.assertNotIn("slots", payload)

    async def test_failed_reads_reuse_one_attempt_per_source_window(self):
        now = datetime.now(timezone.utc)
        ttl = 17
        self.settings.app.source_bundle_cache_ttl_seconds = ttl
        with patch("app.services.inventory.utcnow", side_effect=lambda: now):
            for elapsed, expected_reads, retry_after in ((0, 1, ttl), (4.5, 1, 13), (12, 1, 1), (0.5, 2, ttl)):
                now += timedelta(seconds=elapsed)
                for path in ("/api/inventory", "/", "/sas-fabric"):
                    with self.subTest(elapsed=elapsed, path=path):
                        status, headers, body = await call_app(app_main.app, "GET", path)
                        self.assertEqual(status, 503)
                        if path == "/api/inventory":
                            self.assertEqual(json.loads(body)["error"], "inventory_discovery_unavailable")
                        self.assertEqual(headers.get("retry-after"), str(retry_after))
                        self.assertEqual(self.reads, expected_reads)
                        self.assertIsNone(self.service.peek_cached_snapshot())
            self.fail_endpoint = None
            now += timedelta(seconds=ttl)
            status, _, body = await call_app(app_main.app, "GET", "/api/inventory")
            self.assertEqual(status, 200)
            self.assertEqual({e["id"] for e in json.loads(body)["enclosures"]}, {"left", "right"})
            self.assertEqual(self.reads, 3)

    async def test_concurrent_failed_discovery_shares_one_appliance_read(self):
        await self._assert_failed_readers_share_one_attempt(query="")

    async def test_concurrent_forced_readers_join_a_running_forced_attempt(self):
        await self._assert_failed_readers_share_one_attempt(query="force=true")

    async def _assert_failed_readers_share_one_attempt(self, query):
        arrived = asyncio.Event()
        readers = 0

        class DiscoveryLock(asyncio.Lock):
            async def acquire(lock):
                nonlocal readers
                readers += 1
                if readers == 5:
                    arrived.set()
                return await super().acquire()

        collect = self.service._collect_inventory_source_bundle
        collecting = asyncio.Event()

        async def collect_after_all_arrive():
            collecting.set()
            await asyncio.wait_for(arrived.wait(), timeout=5)
            return await collect()

        async def read_inventory(index):
            if index:
                await asyncio.wait_for(collecting.wait(), timeout=5)
            return await call_app(app_main.app, "GET", "/api/inventory", query=query)

        with (patch.object(self.service, "_snapshot_discovery_lock", DiscoveryLock()),
              patch.object(self.service, "_collect_inventory_source_bundle", collect_after_all_arrive)):
            replies = await asyncio.gather(*(read_inventory(index) for index in range(5)))
        for status, _, body in replies:
            self.assertEqual(status, 503)
            self.assertEqual(json.loads(body)["error"], "inventory_discovery_unavailable")
        self.assertEqual(self.reads, 1)
        self.fail_endpoint = None
        status, _, body = await call_app(app_main.app, "GET", "/api/inventory", query="force=true")
        self.assertEqual(status, 200)
        self.assertEqual({e["id"] for e in json.loads(body)["enclosures"]}, {"left", "right"})
        self.assertEqual(self.reads, 2)

    async def test_older_failed_discovery_leaves_newer_source_publication_usable(self):
        built, release = asyncio.Event(), asyncio.Event()
        build = self.service._build_snapshot

        async def hold_failed_candidate(*args, **kwargs):
            candidate = await build(*args, **kwargs)
            built.set()
            await release.wait()
            return candidate

        with patch.object(self.service, "_build_snapshot", hold_failed_candidate):
            failing = asyncio.create_task(call_app(app_main.app, "GET", "/api/inventory"))
            try:
                await asyncio.wait_for(built.wait(), timeout=5)
                self.fail_endpoint = None
                newer = await self.service._get_inventory_source_bundle(force_refresh=True)
            finally:
                release.set()
                status, headers, body = await failing
        self.assertEqual(status, 503)
        self.assertEqual(headers.get("retry-after"), "0")
        self.assertEqual(json.loads(body)["selected_system_id"], "pair")
        self.assertIs(self.service._source_bundle, newer)
        status, _, body = await call_app(app_main.app, "GET", "/api/inventory")
        self.assertEqual(status, 200)
        self.assertEqual({e["id"] for e in json.loads(body)["enclosures"]}, {"left", "right"})
        self.assertEqual(self.reads, 2)

    async def test_failed_first_read_is_not_the_cached_inventory(self):
        await call_app(app_main.app, "GET", "/api/inventory")
        self.assertIsNone(self.service._source_bundle)
        self.assertIsNone(self.service.peek_cached_snapshot())
        self.assertIsNone(self.service._canonical_enclosure_options)

    async def test_optional_missing_topology_keeps_discovered_enclosures(self):
        self.fail_endpoint = "storagePoolDeviceEnum"
        status, _, body = await call_app(app_main.app, "GET", "/api/inventory")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertTrue(payload["sources"]["api"]["ok"])
        self.assertFalse(payload["platform_context"]["topology_complete"])
        self.assertEqual({e["id"] for e in payload["enclosures"]}, {"left", "right"})


class NonApiDiscoveryRouteTests(unittest.IsolatedAsyncioTestCase):
    def configure(self, platform):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        system = SystemConfig(id="synthetic", truenas=TrueNASConfig(platform=platform),
                              ssh=SSHConfig(enabled=platform != "ipmi"),
                              bmc=BMCConfig(enabled=True, host="bmc.example.test"))
        settings = Settings(systems=[system], default_system_id=system.id, paths=PathConfig(
            mapping_file=str(root / "mapping.json"), sas_fabric_alias_file=str(root / "aliases.json"),
            slot_detail_cache_file=str(root / "details.json"), profile_file=str(root / "profiles.yaml"),
        ))
        registry = InventoryRegistry(settings)
        self.enterContext(patch.object(app_routes, "get_inventory_registry", return_value=registry))
        self.enterContext(patch.object(app_routes, "get_settings", return_value=settings))
        self.enterContext(patch.object(app_routes, "resolve_admin_launch_url", return_value=None))
        self.enterContext(patch.object(app_routes, "runtime_warnings_for", return_value=[]))
        self.enterContext(patch.object(admin_routes, "reload_app_settings", return_value=settings))
        self.enterContext(patch.object(admin_routes, "InventoryRegistry", return_value=registry))
        service = registry.get_service(None)
        ssh = self.enterContext(patch.object(service.ssh_probe, "run_planned_commands"))
        failure = TrueNASAPIError("private-transport-text", category="timeout")
        bmc = service.bmc_service
        self.enterContext(patch.object(bmc, "_open_web_session", side_effect=failure))
        redfish = self.enterContext(patch.object(bmc, "_redfish_get_json", side_effect=failure))
        ssh.side_effect = failure
        return service, ssh, redfish

    async def assert_unavailable(self, reason):
        for app, path, query in (
            (app_main.app, "/api/inventory", ""),
            (app_main.app, "/api/inventory", "retention_scope=system"),
            (app_main.app, "/api/storage-views", ""),
            (app_main.app, "/api/sas-fabric", ""),
            (app_main.app, "/", ""),
            (app_main.app, "/sas-fabric", ""),
            (admin_main.app, "/api/admin/storage-views/live-enclosures", ""),
            (admin_main.app, "/api/admin/storage-views/candidates", ""),
        ):
            with self.subTest(path=path, query=query):
                status, headers, body = await call_app(app, "GET", path, query=query)
                self.assertEqual(status, 503)
                self.assertNotIn(b"private-transport-text", body)
                if "text/html" in headers["content-type"]:
                    self.assertIn(reason.encode(), body)
                    self.assertIn(b"Retry inventory", body)
                else:
                    payload = json.loads(body)
                    self.assertIn(reason, payload["detail"])
                    for key in ("candidates", "enclosures", "slots", "views"):
                        self.assertNotIn(key, payload)

    async def assert_empty_recovery(self, source):
        status, _, body = await call_app(admin_main.app, "GET", "/api/admin/storage-views/candidates", query="force=true")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["candidates"], [])
        status, _, body = await call_app(app_main.app, "GET", "/api/inventory")
        self.assertEqual(status, 200)
        inventory = json.loads(body)
        self.assertEqual(inventory["summary"]["source_disk_count"], 0)
        self.assertFalse(inventory["sources"]["api"]["enabled"])
        return inventory["sources"][source]

    async def test_required_ssh_failure_and_empty_recovery_with_optional_bmc_down(self):
        for platform, command, output in (("linux", "lsblk -OJ", '{"blockdevices": []}'),
                                          ("esxi", "esxcli storage core device list", "")):
            with self.subTest(platform=platform):
                service, ssh, _ = self.configure(platform)
                await self.assert_unavailable("SSH diagnostics collection timed out.")
                self.assertIsNone(service.peek_cached_snapshot())
                # The saved chassis shape remains usable for an offline export.
                layout, _ = await service.get_current_or_cached_snapshot()
                self.assertTrue(layout.layout_rows)
                ssh.side_effect = None
                ssh.return_value = [SSHCommandResult(command, ok=True, stdout=output, exit_code=0)]
                self.assertTrue((await self.assert_empty_recovery("ssh"))["ok"])

    async def test_offline_export_and_preview_keep_only_the_requested_layout(self):
        service, _, _ = self.configure("linux")
        layout, _ = await service.get_current_or_cached_snapshot()
        self.assertTrue(layout.selected_enclosure_id)
        cached = await service.cached_export_snapshot(None)
        self.assertEqual(cached.selected_enclosure_id, layout.selected_enclosure_id)
        runtime = await service.get_storage_view_runtime(snapshot=layout, cache_only=True)
        self.assertEqual(runtime.system_id, layout.selected_system_id)
        for reader in (service.get_snapshot, service.get_current_or_cached_snapshot):
            with self.subTest(reader=reader.__name__), self.assertRaises(InventoryDiscoveryUnavailable):
                await reader(selected_enclosure_id="another-layout")

    async def test_optional_ssh_command_is_not_failed_discovery(self):
        _, ssh, _ = self.configure("linux")
        ssh.side_effect = None
        ssh.return_value = [SSHCommandResult("lsblk -OJ", ok=True, stdout='{"blockdevices": []}'),
                            SSHCommandResult("lsscsi -g -t", ok=False, exit_code=127)]
        status = await self.assert_empty_recovery("ssh")
        self.assertFalse(status["ok"])
        self.assertTrue(status["required_ok"])

    async def test_linux_disk_survives_failed_configured_ses_page(self):
        _, ssh, _ = self.configure("linux")
        ssh.side_effect = None
        ssh.return_value = [
            SSHCommandResult("/usr/bin/lsblk -OJ", ok=True, stdout=json.dumps({
                "blockdevices": [{"name": "sda", "type": "disk", "serial": "SYNTHETIC-DISK"}],
            })),
            SSHCommandResult("sg_ses -p ec /dev/sg0", ok=False, exit_code=1),
        ]
        status, _, body = await call_app(app_main.app, "GET", "/api/inventory")
        self.assertEqual(status, 200)
        inventory = json.loads(body)
        self.assertEqual(inventory["summary"]["source_disk_count"], 1)
        self.assertFalse(inventory["sources"]["ssh"]["ok"])
        self.assertFalse(inventory["sources"]["ssh"]["required_ok"])  # The bay map is still incomplete.
        self.assertTrue(any("SG SES enclosure status" in warning for warning in inventory["warnings"]))
        status, _, body = await call_app(admin_main.app, "GET", "/api/admin/storage-views/candidates")
        self.assertEqual(status, 200)
        self.assertEqual([disk["serial"] for disk in json.loads(body)["candidates"]], ["SYNTHETIC-DISK"])

    async def test_esxi_empty_device_list_survives_failed_unknown_command(self):
        _, ssh, _ = self.configure("esxi")
        ssh.side_effect = None
        ssh.return_value = [SSHCommandResult("esxcli storage core device list", ok=True, stdout=""),
                            SSHCommandResult("other-read", ok=False, exit_code=1)]
        self.assertFalse((await self.assert_empty_recovery("ssh"))["ok"])

    async def test_esxi_physical_drive_list_survives_failed_device_command(self):
        _, ssh, _ = self.configure("esxi")
        ssh.side_effect = None
        output = json.dumps({"Controllers": [{"Command Status": {"Status": "Success"}, "Response Data": {
            "PD LIST": [{"EID:Slt": "13:0", "DID": 0, "State": "Onln", "Model": "Synthetic"}],
        }}]})
        ssh.return_value = [SSHCommandResult("esxcli storage core device list", ok=False, exit_code=1),
                            SSHCommandResult("storcli /c0/eall/sall show all J", ok=True, stdout=output)]
        status, _, body = await call_app(app_main.app, "GET", "/api/inventory")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["summary"]["source_disk_count"], 1)

    async def test_unrelated_ssh_success_does_not_establish_an_empty_disk_list(self):
        for platform in ("linux", "esxi"):
            with self.subTest(platform=platform):
                _, ssh, _ = self.configure(platform)
                ssh.side_effect = None
                ssh.return_value = [SSHCommandResult("other-read", ok=True, stdout="ok")]
                status, _, body = await call_app(app_main.app, "GET", "/api/inventory")
                self.assertEqual(status, 503)
                self.assertEqual(json.loads(body)["error"], "inventory_discovery_unavailable")

    async def test_truenas_disk_list_survives_failed_enclosure_and_ssh_reads(self):
        for platform in ("core", "scale"):
            with self.subTest(platform=platform):
                service, _, _ = self.configure(platform)
                raw = TrueNASRawData(enclosures=[], disks=[{"name": "da0", "serial": "SYNTHETIC-DISK"}],
                                     pools=[], disk_temperatures={}, smart_test_results=[], enclosure_query_failed=True)
                with patch.object(service.truenas_client, "fetch_all", return_value=raw):
                    status, _, body = await call_app(app_main.app, "GET", "/api/inventory")
                self.assertEqual(status, 200)
                inventory = json.loads(body)
                self.assertEqual(inventory["summary"]["source_disk_count"], 1)
                self.assertFalse(inventory["sources"]["api"]["ok"])
                self.assertEqual([slot["serial"] for slot in inventory["slots"]], ["SYNTHETIC-DISK"])

    async def test_bmc_requires_a_drive_read_not_just_reachable_system_metadata(self):
        service, _, redfish = self.configure("ipmi")

        def replies(path):
            if "/SimpleStorage/" in path:
                raise TrueNASAPIError("private-transport-text", category="timeout")
            return {}

        redfish.side_effect = replies
        await self.assert_unavailable("BMC drive discovery")
        self.assertIsNone(service.peek_cached_snapshot())

        def empty_drive_list(path):
            if path.endswith("SimpleStorage/2"):
                raise TrueNASAPIError("No second resource", code=404, category="remote_error")
            return {"Devices": []} if "/SimpleStorage/" in path else {}

        redfish.side_effect = empty_drive_list
        self.assertTrue((await self.assert_empty_recovery("bmc"))["ok"])

    async def test_bmc_collector_exception_reports_its_public_reason(self):
        service, _, _ = self.configure("ipmi")
        with patch.object(service.bmc_service, "fetch_inventory",
                          side_effect=TrueNASAPIError("private-transport-text", category="authentication_failed")):
            await self.assert_unavailable("BMC / IPMI diagnostics authentication failed.")


class InventoryRegistrySelectionTests(unittest.TestCase):
    def test_omitted_system_id_resolves_the_configured_default(self) -> None:
        default_service = _default_service()
        registry = _registry_with_default_service(default_service)

        self.assertEqual(registry.get_system(None).id, "system-a")
        self.assertIs(registry.get_service(None), default_service)

    def test_explicit_unknown_system_id_does_not_resolve_the_default_system(self) -> None:
        registry = _registry_with_default_service(_default_service())

        with self.assertRaisesRegex(
            SystemNotConfiguredError,
            '^No system named "retired-nas" is configured\\.$',
        ):
            registry.get_system(UNKNOWN_SYSTEM_ID)

    def test_explicit_unknown_system_id_does_not_resolve_the_default_service(self) -> None:
        default_service = _default_service()
        registry = _registry_with_default_service(default_service)

        with self.assertRaisesRegex(
            SystemNotConfiguredError,
            '^No system named "retired-nas" is configured\\.$',
        ):
            registry.get_service(UNKNOWN_SYSTEM_ID)

        self.assertEqual(registry._services, {"system-a": default_service})


class UnknownSystemRouteTests(unittest.TestCase):
    def assert_unknown_system(self, callback) -> None:
        with self.assertRaisesRegex(
            SystemNotConfiguredError,
            '^No system named "retired-nas" is configured\\.$',
        ):
            asyncio.run(callback())

    def test_registered_handlers_map_unknown_system_errors_to_404(self) -> None:
        error = SystemNotConfiguredError(UNKNOWN_SYSTEM_ID)
        for application, handler in (
            (app_main.app, app_main.mapped_exception_handler),
            (admin_main.app, admin_main.system_not_configured_exception_handler),
        ):
            with self.subTest(application=application.title):
                self.assertIs(application.exception_handlers[SystemNotConfiguredError], handler)
                response = asyncio.run(handler(Mock(), error))
                self.assertEqual(response.status_code, 404)
                payload = json.loads(bytes(response.body))
                # The admin handler also publishes the request correlation id (#418).
                self.assertEqual(
                    {key: payload[key] for key in ("ok", "detail")},
                    {"ok": False, "detail": UNKNOWN_SYSTEM_DETAIL},
                )
                self.assertLessEqual(set(payload), {"ok", "detail", "request_id"})

    def test_explicit_unknown_inventory_read_returns_404_without_calling_default_service(self) -> None:
        default_service = _default_service()
        registry = _registry_with_default_service(default_service)
        route = _route(app_main.app, "/api/inventory")

        with patch.object(app_routes, "get_inventory_registry", return_value=registry):
            self.assert_unknown_system(
                lambda: route.endpoint(
                    request=_request("/api/inventory"),
                    force=False,
                    system_id=UNKNOWN_SYSTEM_ID,
                    enclosure_id=None,
                )
            )

        default_service.get_snapshot.assert_not_awaited()

    def test_inventory_read_carries_write_policy_and_app_version(self) -> None:
        default_service = _default_service()
        registry = _registry_with_default_service(default_service)
        route = _route(app_main.app, "/api/inventory")
        previous_origin = getattr(app_main.app.state, "read_ui_public_origin", None)
        app_main.app.state.read_ui_public_origin = "https://nas.example.test"
        try:
            with patch.object(app_routes, "get_inventory_registry", return_value=registry):
                response = asyncio.run(
                    route.endpoint(
                        request=_request("/api/inventory"),
                        force=False,
                        system_id="system-a",
                        enclosure_id=None,
                    )
                )
        finally:
            app_main.app.state.read_ui_public_origin = previous_origin

        payload = json.loads(bytes(response.body))
        self.assertEqual(payload["selected_system_id"], "system-a")
        self.assertEqual(payload["app_version"], app_main.__version__)
        self.assertEqual(payload["write_policy"]["public_origin"], "https://nas.example.test")
        self.assertIn("enabled", payload["write_policy"])
        self.assertIn("mode", payload["write_policy"])
        self.assertIn("reason", payload["write_policy"])

    def test_inventory_read_schema_describes_write_policy_and_app_version(self) -> None:
        route = _route(app_main.app, "/api/inventory")
        self.assertIs(route.response_model, app_routes.InventoryReadResponse)
        fields = app_routes.InventoryReadResponse.model_fields
        self.assertIn("write_policy", fields)
        self.assertIn("app_version", fields)
        self.assertFalse(fields["write_policy"].is_required())
        self.assertFalse(fields["app_version"].is_required())
        # Saved copies embed a plain snapshot; the live-only fields stay off it.
        self.assertNotIn("write_policy", app_route_support.InventorySnapshot.model_fields)
        properties = app_routes.InventoryReadResponse.model_json_schema()["properties"]
        self.assertIn("write_policy", properties)
        self.assertIn("app_version", properties)

    def test_index_write_policy_names_the_public_origin_only_when_configured(self) -> None:
        request = _request("/")
        previous_origin = getattr(app_main.app.state, "read_ui_public_origin", None)
        try:
            app_main.app.state.read_ui_public_origin = None
            self.assertIsNone(app_routes.live_write_policy(request)["public_origin"])
            app_main.app.state.read_ui_public_origin = "https://nas.example.test"
            self.assertEqual(
                app_routes.live_write_policy(request)["public_origin"],
                "https://nas.example.test",
            )
        finally:
            app_main.app.state.read_ui_public_origin = previous_origin

    def test_explicit_unknown_locator_mutation_returns_404_without_calling_default_service(self) -> None:
        default_service = _default_service()
        registry = _registry_with_default_service(default_service)
        route = _route(app_main.app, "/api/system-locator", "POST")

        with patch.object(app_routes, "get_inventory_registry", return_value=registry):
            self.assert_unknown_system(
                lambda: route.endpoint(
                    payload=SystemLocatorRequest(active=True),
                    system_id=UNKNOWN_SYSTEM_ID,
                )
            )

        default_service.set_system_locator.assert_not_awaited()

    def test_explicit_unknown_slot_history_returns_404_without_calling_default_or_history_backend(self) -> None:
        default_service = _default_service()
        registry = _registry_with_default_service(default_service)
        history_backend = Mock()
        history_backend.get_slot_history = AsyncMock(return_value={"available": True})
        route = _route(app_main.app, "/api/slots/{slot}/history")

        with (
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "get_history_backend", return_value=history_backend) as backend_getter,
        ):
            self.assert_unknown_system(
                lambda: route.endpoint(
                    slot=5,
                    system_id=UNKNOWN_SYSTEM_ID,
                    enclosure_id="enc-a",
                    window_hours=None,
                )
            )

        default_service.get_snapshot.assert_not_awaited()
        backend_getter.assert_not_called()
        history_backend.get_slot_history.assert_not_awaited()

    def test_explicit_unknown_history_scope_returns_404_without_calling_history_backend(self) -> None:
        default_service = _default_service()
        registry = _registry_with_default_service(default_service)
        history_backend = Mock()
        history_backend.get_scope_history = AsyncMock(return_value={})
        route = _route(app_main.app, "/api/history/scope")

        with (
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "get_history_backend", return_value=history_backend) as backend_getter,
        ):
            self.assert_unknown_system(
                lambda: route.endpoint(
                    system_id=UNKNOWN_SYSTEM_ID,
                    enclosure_id=None,
                    slots=None,
                    window_hours=None,
                    metrics=None,
                    event_limit=12,
                )
            )

        backend_getter.assert_not_called()
        history_backend.get_scope_history.assert_not_awaited()

    def test_admin_inventory_route_maps_explicit_unknown_system_to_404(self) -> None:
        default_service = _default_service()
        registry = _registry_with_default_service(default_service)
        route = _route(admin_main.app, "/api/admin/storage-views/candidates")

        with (
            patch.object(admin_routes, "reload_app_settings", return_value=registry.settings),
            patch.object(admin_routes, "InventoryRegistry", return_value=registry),
        ):
            self.assert_unknown_system(
                lambda: route.endpoint(
                    system_id=UNKNOWN_SYSTEM_ID,
                    target_system_id=None,
                    force=False,
                )
            )

        default_service.get_storage_view_candidates.assert_not_awaited()

    def test_index_with_unknown_system_explicitly_selects_and_renders_default(self) -> None:
        settings = Settings(
            systems=[SystemConfig(id="system-a", label="System A")],
            default_system_id="system-a",
        )
        service = _default_service()
        registry = Mock()
        registry.get_service.return_value = service
        release_service = Mock()
        release_service.snapshot.return_value = {}
        route = _route(app_main.app, "/")

        with (
            patch.object(app_routes, "get_settings", return_value=settings),
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "get_release_status_service", return_value=release_service),
            patch.object(app_routes, "resolve_admin_launch_url", return_value=None),
        ):
            response = asyncio.run(
                route.endpoint(
                    request=_request(),
                    system_id=UNKNOWN_SYSTEM_ID,
                    enclosure_id=None,
                )
            )

        self.assertEqual(response.status_code, 200)
        registry.get_service.assert_called_once_with("system-a")
        response_text = response.body.decode("utf-8")
        self.assertIn('value="system-a" selected', response_text)
        self.assertNotIn(f'value="{UNKNOWN_SYSTEM_ID}"', response_text)
        self.assertIn(
            f'<p class="status-text" id="system-notice" role="status" data-tone="info">'
            f'System &#34;{UNKNOWN_SYSTEM_ID}&#34; is not configured. Showing System A instead.</p>',
            response_text,
        )

    def test_index_with_configured_system_renders_no_system_notice(self) -> None:
        settings = Settings(
            systems=[SystemConfig(id="system-a", label="System A")],
            default_system_id="system-a",
        )
        service = _default_service()
        registry = Mock()
        registry.get_service.return_value = service
        release_service = Mock()
        release_service.snapshot.return_value = {}
        route = _route(app_main.app, "/")

        with (
            patch.object(app_routes, "get_settings", return_value=settings),
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "get_release_status_service", return_value=release_service),
            patch.object(app_routes, "resolve_admin_launch_url", return_value=None),
        ):
            for requested_system_id in ("system-a", None):
                with self.subTest(system_id=requested_system_id):
                    response = asyncio.run(
                        route.endpoint(
                            request=_request(),
                            system_id=requested_system_id,
                            enclosure_id=None,
                        )
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertNotIn('id="system-notice"', response.body.decode("utf-8"))


class ShelfRecoveryAfterOutageTests(unittest.IsolatedAsyncioTestCase):
    """Real routes and InventoryService against a made-up host that goes down and returns (#2098)."""

    SHELF_A = "500cccc00000110"
    SHELF_B = "500cccc00000220"

    def build_stack(self, *, systems: list[SystemConfig], ttl: int = 10):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = Settings(
            systems=systems,
            default_system_id=systems[0].id,
            paths=PathConfig(
                mapping_file=str(root / "mappings.json"),
                sas_fabric_alias_file=str(root / "aliases.json"),
                slot_detail_cache_file=str(root / "details.json"),
                profile_file=str(root / "profiles.yaml"),
                log_file=str(root / "app.log"),
            ),
        )
        settings.app.source_bundle_cache_ttl_seconds = ttl
        settings.app.snapshot_cache_ttl_seconds = ttl
        registry = InventoryRegistry(settings)
        for system in systems:
            self.enterContext(patch.object(registry.get_service(system.id), "get_slot_smart_summaries", AsyncMock(return_value=[])))
        app_route_support.SNAPSHOT_EXPORT_SOURCE_CACHE.clear()
        self.addCleanup(app_route_support.SNAPSHOT_EXPORT_SOURCE_CACHE.clear)
        for patcher in (
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "get_settings", return_value=settings),
            patch.object(app_routes, "runtime_warnings_for", return_value=[]),
            patch.object(app_routes, "resolve_admin_launch_url", return_value=None),
            patch.object(app_routes, "interrupted_restore_notice", return_value=None),
        ):
            self.enterContext(patcher)
        return root, settings, registry, app_main.create_app()

    @staticmethod
    def core_system(system_id: str, label: str = "Demo NAS") -> SystemConfig:
        return SystemConfig(
            id=system_id, label=label,
            truenas=TrueNASConfig(platform="core", host=f"{system_id}.example.test"),
            ssh=SSHConfig(enabled=True, host=f"{system_id}.example.test", commands=["sesutil map"]),
        )

    def _bundle(self, *, api_down: bool, ssh_down: bool, shelves: tuple[tuple[str, str], ...]) -> InventorySourceBundle:
        raw = TrueNASRawData(
            enclosures=[],
            disks=[] if api_down else [{"name": "da0", "serial": "SYNTH-001", "model": "DemoDrive"}],
            pools=[], disk_temperatures={}, smart_test_results=[], enclosure_query_failed=api_down,
        )
        sources = {
            "api": SourceStatus(enabled=True, ok=not api_down, message="API timed out." if api_down else "TrueNAS API reachable."),
            "ssh": SourceStatus(enabled=True, ok=not ssh_down, required_ok=not ssh_down,
                                message="SSH timed out." if ssh_down else "SSH probe completed."),
            "bmc": SourceStatus(enabled=False, ok=True),
        }
        ssh_outputs = {} if ssh_down else {
            "sesutil map": fx.sesutil_map(
                *((f"ses{i}", f"ExampleCo Shelf 0{i + 1}00", shelf_id, 12, {0: disk}) for i, (shelf_id, disk) in enumerate(shelves))
            )
        }
        return InventorySourceBundle(
            raw_data=raw, ssh_outputs=ssh_outputs, ssh_collected=not ssh_down,
            sources=sources, warnings=[], scale_ses_data=ParsedSSHData(), quantastor_ses_data=ParsedSSHData(),
        )

    async def test_ssh_outage_at_startup_returns_503_then_recovers_without_plain_url(self) -> None:
        _, _, registry, application = self.build_stack(systems=[self.core_system("demo-nas")], ttl=10)
        service = registry.get_service("demo-nas")
        now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
        state = {"ssh_down": True, "reads": 0}
        export_body = {"include_smart": False, "include_history": False, "include_storage_views": False}

        async def collect():
            state["reads"] += 1
            return self._bundle(api_down=False, ssh_down=state["ssh_down"],
                                shelves=((self.SHELF_A, "da0"), (self.SHELF_B, "da1")))

        with (patch.object(service, "_collect_inventory_source_bundle", side_effect=collect),
              patch("app.services.inventory.utcnow", side_effect=lambda: now)):
            # While SSH is down: shelf requests answer 503 with Retry-After (never 404),
            # bookmark pages render auto-retrying HTML, and plain "/" still serves the virtual view.
            for method, path, query, body in (
                ("GET", "/api/inventory", f"system_id=demo-nas&enclosure_id={self.SHELF_A}&force=false", None),
                ("GET", "/api/inventory", f"system_id=demo-nas&enclosure_id={self.SHELF_A}&force=true", None),
                ("GET", "/", f"system_id=demo-nas&enclosure_id={self.SHELF_A}", None),
                ("GET", "/sas-fabric", f"system_id=demo-nas&enclosure_id={self.SHELF_A}", None),
                ("GET", "/api/sas-fabric", f"system_id=demo-nas&enclosure_id={self.SHELF_A}&force=false", None),
                ("POST", "/api/export/enclosure-snapshot/estimate", f"system_id=demo-nas&enclosure_id={self.SHELF_A}", export_body),
                ("POST", "/api/export/enclosure-snapshot", f"system_id=demo-nas&enclosure_id={self.SHELF_A}", export_body),
            ):
                with self.subTest(phase="down", path=path, query=query):
                    status, headers, resp = await call_app(application, method, path, query=query, body=body)
                    self.assertEqual(status, 503)
                    self.assertEqual(headers.get("retry-after"), "10")
                    if "text/html" in headers.get("content-type", ""):
                        self.assertIn(b'http-equiv="refresh" content="11"', resp)
                        self.assertIn(b"SSH timed out.", resp)
            self.assertEqual(state["reads"], 1)
            # Existing partial-read contract: unscoped read still succeeds with the virtual disk list.
            status, _, body = await call_app(application, "GET", "/api/inventory", query="system_id=demo-nas&force=false")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["selected_enclosure_id"], "virtual-system:demo-nas")

            # SSH returns and the cooldown expires: shelf requests recover without visiting plain "/".
            state["ssh_down"] = False
            now += timedelta(seconds=11)
            for method, path, query, body in (
                ("GET", "/api/inventory", f"system_id=demo-nas&enclosure_id={self.SHELF_A}&force=false", None),
                ("GET", "/", f"system_id=demo-nas&enclosure_id={self.SHELF_A}", None),
                ("GET", "/sas-fabric", f"system_id=demo-nas&enclosure_id={self.SHELF_A}", None),
                ("GET", "/api/sas-fabric", f"system_id=demo-nas&enclosure_id={self.SHELF_A}&force=false", None),
                ("POST", "/api/export/enclosure-snapshot/estimate", f"system_id=demo-nas&enclosure_id={self.SHELF_A}", export_body),
                ("POST", "/api/export/enclosure-snapshot", f"system_id=demo-nas&enclosure_id={self.SHELF_A}", export_body),
            ):
                with self.subTest(phase="recovered", path=path):
                    status, _, resp = await call_app(application, method, path, query=query, body=body)
                    self.assertEqual(status, 200)
                    if path == "/api/inventory":
                        self.assertEqual(json.loads(resp)["selected_enclosure_id"], self.SHELF_A)
            self.assertEqual(state["reads"], 2)

    async def test_unknown_shelf_stays_404_and_anonymous_burst_is_bounded(self) -> None:
        _, _, registry, application = self.build_stack(systems=[self.core_system("demo-nas")], ttl=10)
        service = registry.get_service("demo-nas")
        now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
        state = {"shelves": ((self.SHELF_B, "da1"),), "reads": 0}
        arrived = asyncio.Event()
        waiters = 0

        class CountingLock(asyncio.Lock):
            async def acquire(lock):
                nonlocal waiters
                waiters += 1
                if waiters == 5:
                    arrived.set()
                return await super().acquire()

        hold = False

        async def collect():
            state["reads"] += 1
            if hold:
                await asyncio.wait_for(arrived.wait(), timeout=5)
            return self._bundle(api_down=False, ssh_down=False, shelves=state["shelves"])

        with (patch.object(service, "_collect_inventory_source_bundle", side_effect=collect),
              patch("app.services.inventory.utcnow", side_effect=lambda: now)):
            # Warm with SHELF_B only: SHELF_A is absent (404), and made-up names cause 0 extra reads.
            status, _, _ = await call_app(application, "GET", "/api/inventory",
                                          query=f"system_id=demo-nas&enclosure_id={self.SHELF_A}&force=false")
            self.assertEqual(status, 404)
            self.assertEqual(state["reads"], 1)
            for i in range(5):
                status, _, _ = await call_app(application, "GET", "/api/inventory",
                                              query=f"system_id=demo-nas&enclosure_id=fake-{i}&force=true")
                self.assertEqual(status, 404)
            self.assertEqual(state["reads"], 1)

            # Past cooldown, 5 concurrent anonymous bogus shelf names share exactly 1 appliance read.
            now += timedelta(seconds=11)
            hold = True
            with patch.object(service, "_snapshot_discovery_lock", CountingLock()):
                replies = await asyncio.gather(*(
                    call_app(application, "GET", "/api/inventory",
                             query=f"system_id=demo-nas&enclosure_id=bogus-{i}&force={'true' if i % 2 else 'false'}")
                    for i in range(5)
                ))
            hold = False
            self.assertEqual([status for status, _, _ in replies], [404] * 5)
            self.assertEqual(state["reads"], 2)
            self.assertTrue(all(f"bogus-{i}" not in service._snapshot_state_keys() for i in range(5)))

            # Once SHELF_A powers on and cooldown expires, the shelf bookmark recovers directly.
            state["shelves"] = ((self.SHELF_A, "da0"), (self.SHELF_B, "da1"))
            now += timedelta(seconds=11)
            status, _, body = await call_app(application, "GET", "/api/inventory",
                                             query=f"system_id=demo-nas&enclosure_id={self.SHELF_A}&force=false")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["selected_enclosure_id"], self.SHELF_A)
            self.assertEqual(state["reads"], 3)

    async def test_midflight_ssh_loss_preserves_cached_shelf_instead_of_404(self) -> None:
        _, _, registry, application = self.build_stack(systems=[self.core_system("demo-nas")], ttl=10)
        service = registry.get_service("demo-nas")
        state = {"ssh_down": False}

        async def collect():
            return self._bundle(api_down=False, ssh_down=state["ssh_down"], shelves=((self.SHELF_A, "da0"),))

        with patch.object(service, "_collect_inventory_source_bundle", side_effect=collect):
            status, _, _ = await call_app(application, "GET", "/api/inventory",
                                          query=f"system_id=demo-nas&enclosure_id={self.SHELF_A}&force=true")
            self.assertEqual(status, 200)
            state["ssh_down"] = True
            status, _, body = await call_app(application, "GET", "/api/inventory",
                                             query=f"system_id=demo-nas&enclosure_id={self.SHELF_A}&force=true")
            self.assertEqual(status, 200)
            payload = json.loads(body)
            self.assertEqual(payload["selected_enclosure_id"], self.SHELF_A)
            self.assertIn("SSH timed out.", payload["stale_notice"])
            self.assertIn(self.SHELF_A, service._canonical_enclosure_options or {})

    async def test_history_keeps_healthy_sibling_on_503_with_retry_after_and_recovers(self) -> None:
        root, _, registry, application = self.build_stack(
            systems=[self.core_system("down-nas", "Down NAS"), self.core_system("ok-nas", "OK NAS")], ttl=10,
        )
        now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
        down_state = {"down": True}

        async def collect_down():
            return self._bundle(api_down=down_state["down"], ssh_down=down_state["down"],
                                shelves=((self.SHELF_A, "da0"),))

        async def collect_ok():
            return self._bundle(api_down=False, ssh_down=False, shelves=((self.SHELF_B, "da1"),))

        store = HistoryStore(str(root / "history.db"))
        collector = HistoryCollector(
            HistorySettings(db_path=str(root / "history.db"), source_base_url="http://ui.example.test",
                            inventory_interval_seconds=60),
            store,
        )
        loop = asyncio.get_running_loop()

        def sync_urlopen(request, timeout):
            parsed = urllib.parse.urlsplit(request.full_url)
            body = json.loads(request.data.decode()) if request.data else None
            fut = asyncio.run_coroutine_threadsafe(
                call_app(application, request.get_method(), parsed.path, query=parsed.query, body=body), loop,
            )
            status, headers, resp_body = fut.result(timeout=10)
            msg = Message()
            for key, value in headers.items():
                msg[key] = value
            if status >= 400:
                raise urllib.error.HTTPError(request.full_url, status, "err", msg, io.BytesIO(resp_body))
            return urllib.response.addinfourl(io.BytesIO(resp_body), msg, request.full_url)

        with (
            patch.object(registry.get_service("down-nas"), "_collect_inventory_source_bundle", side_effect=collect_down),
            patch.object(registry.get_service("ok-nas"), "_collect_inventory_source_bundle", side_effect=collect_ok),
            patch("app.services.inventory.utcnow", side_effect=lambda: now),
            patch("urllib.request.OpenerDirector.open", side_effect=sync_urlopen),
        ):
            await collector.run_once(force_fast=False, force_slow=False, include_due_intervals=False)
            self.assertEqual([(row["system_id"], row["reason"]) for row in collector.status()["last_skipped_scopes"]],
                             [("down-nas", "inventory_unavailable")])
            self.assertEqual({(s["system_id"], s["enclosure_id"]) for s in store.list_scopes()},
                             {("ok-nas", self.SHELF_B)})

            down_state["down"] = False
            now += timedelta(seconds=11)
            await collector.run_once(force_fast=False, force_slow=False, include_due_intervals=False)
            self.assertEqual(collector.status()["last_skipped_scopes"], [])
            self.assertEqual({(s["system_id"], s["enclosure_id"]) for s in store.list_scopes()},
                             {("ok-nas", self.SHELF_B), ("down-nas", self.SHELF_A)})


if __name__ == "__main__":
    unittest.main()
