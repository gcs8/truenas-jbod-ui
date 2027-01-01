"""Synthetic cluster replay. No HTTP listener, resolver or appliance required."""

import asyncio
import hashlib
import http.client
import io
import json
import tempfile
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from app import config as app_config
from app.config import PathConfig, Settings, SystemConfig, TrueNASConfig
from app.models.domain import SystemSetupRequest
from app.services import proxmox_api as pve
from app.services.inventory import SnapshotStateBusyError
from app.services.inventory_registry import InventoryRegistry
from app.services.system_setup import SystemSetupService
from history_service.collector import HistoryCollector


LEAF = b"invented certificate bytes"
PIN = hashlib.sha256(LEAF).hexdigest()
ID = "viewer@pve!inventory"
CONFIG = dict(
    platform="proxmox",
    host="https://fixture.invalid:8006",
    verify_ssl=True,
    token_id=ID,
    tls_leaf_sha256=PIN,
    token_secret_file=app_config.proxmox_token_secret_path("https://fixture.invalid:8006", ID, PIN),
)
MEMBERS = ["paper-moon", "velvet-kite"]
DISK = "/dev/nvme7n4"


class ProxmoxSecretBindingTests(unittest.TestCase):
    @staticmethod
    def _config(host: str) -> TrueNASConfig:
        return TrueNASConfig.model_validate({
            **CONFIG,
            "host": host,
            "token_secret_file": app_config.proxmox_token_secret_path(host, ID, PIN),
        })

    def test_same_pin_and_token_on_distinct_endpoints_have_distinct_secret_paths(self):
        first = self._config("https://cluster-a.fixture.invalid:8006")
        second = self._config("https://cluster-b.fixture.invalid:8006")
        self.assertNotEqual(first.token_secret_file, second.token_secret_file)

    def test_settings_reject_two_systems_with_the_same_secret_binding(self):
        first = self._config("https://cluster.fixture.invalid")
        second = self._config("https://CLUSTER.fixture.invalid:8006/")
        self.assertEqual(first.token_secret_file, second.token_secret_file)
        with self.assertRaisesRegex(ValueError, "Proxmox token secret binding collision"):
            Settings(systems=[
                SystemConfig(id="cluster-a", truenas=first),
                SystemConfig(id="cluster-b", truenas=second),
            ])

    def test_admin_save_rejects_a_binding_collision_without_changing_config(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "config.yaml"
            service = SystemSetupService(str(path))
            shared = {
                "platform": "proxmox",
                "token_id": ID,
                "tls_leaf_sha256": PIN,
                "verify_ssl": True,
            }
            service.save_system(SystemSetupRequest(
                system_id="cluster-a",
                label="Cluster A",
                truenas_host="https://cluster.fixture.invalid",
                **shared,
            ))
            before = path.read_bytes()

            with self.assertRaises(ValueError) as caught:
                service.save_system(SystemSetupRequest(
                    system_id="cluster-b",
                    label="Cluster B",
                    truenas_host="https://CLUSTER.fixture.invalid:8006/",
                    clone_source_system_id="cluster-a",
                    **shared,
                ))

            self.assertEqual(
                str(caught.exception),
                "Configuration error: Proxmox token secret binding collision: "
                "each configured system must have a unique secret path.",
            )
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn(ID, str(caught.exception))
            self.assertNotIn(PIN, str(caught.exception))

    def test_admin_saved_token_follows_its_system_and_binding(self):
        """#1973: enter, keep, refuse for another binding, replace and delete the token that Admin saves."""
        from app.services.system_setup import PRESERVE_SECRET_SENTINEL

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "config.yaml"
            service = SystemSetupService(str(path))

            def save(**changes):
                return service.save_system(SystemSetupRequest(**{
                    "system_id": "cluster-a", "label": "Cluster A", "truenas_host": "https://cluster.fixture.invalid",
                    "platform": "proxmox", "token_id": ID, "tls_leaf_sha256": PIN, "verify_ssl": True,
                    "replace_existing": path.exists(), **changes,
                }))[0].truenas.token_secret_file

            def files():
                return {f"/run/ssh/{p.name}": p.read_text() for p in (Path(root) / "ssh").iterdir()}

            first = save(token_secret=" synthetic-one ")
            self.assertEqual(files(), {first: "synthetic-one"})
            self.assertEqual((Path(root) / "ssh" / Path(first).name).stat().st_mode & 0o777, 0o640)
            self.assertNotIn("synthetic-one", path.read_text())
            self.assertEqual(save(token_secret=PRESERVE_SECRET_SENTINEL, label="Renamed"), first)

            before = path.read_bytes()
            for refused in ({"token_secret": PRESERVE_SECRET_SENTINEL, "truenas_host": "https://other.fixture.invalid"},
                            {"token_secret": "synthetic-two", "system_id": "cluster-b", "replace_existing": False},
                            {"token_secret": "two words"}):
                with self.subTest(refused=refused), self.assertRaises(ValueError):
                    save(**refused)
                self.assertEqual((path.read_bytes(), files()), (before, {first: "synthetic-one"}))

            # A config that can't be written leaves the old config and the old token.
            for changed in ({}, {"truenas_host": "https://other.fixture.invalid"}):
                with self.subTest(changed=changed), patch.object(service, "_write_config", side_effect=OSError), \
                        self.assertRaises(OSError):
                    save(token_secret="synthetic-two", **changed)
                self.assertEqual((path.read_bytes(), files()), (before, {first: "synthetic-one"}))

            # A save asks for a token that the main UI can't use. A new one replaces it, unless the config write fails.
            token = Path(root) / "ssh" / Path(first).name
            for broken in ("empty", "unreadable", "missing"):
                with self.subTest(broken=broken):
                    token.write_text("" if broken == "empty" else "synthetic-one")
                    token.chmod(0 if broken == "unreadable" else 0o640)
                    if broken == "missing":
                        token.unlink()
                    with patch("app.services.system_setup.read_token_secret", side_effect=pve.ReadFailure) \
                            if broken == "unreadable" else nullcontext():
                        with self.assertRaisesRegex(ValueError, "Enter it again"):
                            save(token_secret=PRESERVE_SECRET_SENTINEL)
                        was = token.stat() if token.exists() else None
                        with patch.object(service, "_write_config", side_effect=OSError), self.assertRaises(OSError):
                            save(token_secret="synthetic-two")
                        now = token.stat() if token.exists() else None
                        self.assertEqual(now and (now.st_ino, now.st_mode), was and (was.st_ino, was.st_mode))
                        save(token_secret="synthetic-one")
                    self.assertEqual(files(), {first: "synthetic-one"})
            # In the non-root setup Admin is root and can read a file that the main UI can't.
            token.chmod(0o600)
            with patch("os.geteuid", return_value=0), patch("os.getegid", return_value=10001), \
                    patch.dict("os.environ", {"APP_UID": "10001", "APP_GID": "10001"}), \
                    self.assertRaisesRegex(ValueError, "Enter it again"):
                save(token_secret=PRESERVE_SECRET_SENTINEL)

            second = save(token_secret="synthetic-two", tls_leaf_sha256="b" * 64)
            self.assertEqual(files(), {second: "synthetic-two"})
            service.delete_system("cluster-a")
            self.assertEqual(files(), {})

    def test_backup_restore_validation_rejects_a_binding_collision_without_values(self):
        from history_service.system_backup import SystemBackupService

        host = "https://cluster.fixture.invalid"
        secret_path = app_config.proxmox_token_secret_path(host, ID, PIN)
        content = json.dumps({
            "systems": [
                {
                    "id": system_id,
                    "truenas": {
                        "host": endpoint,
                        "platform": "proxmox",
                        "token_id": ID,
                        "token_secret_file": secret_path,
                        "tls_leaf_sha256": PIN,
                        "verify_ssl": True,
                    },
                }
                for system_id, endpoint in (
                    ("cluster-a", host),
                    ("cluster-b", "https://CLUSTER.fixture.invalid:8006/"),
                )
            ]
        }).encode()

        with self.assertRaisesRegex(
            ValueError,
            "Proxmox token secret binding collision",
        ) as caught:
            SystemBackupService._validate_config_member(content)

        self.assertNotIn(ID, str(caught.exception))
        self.assertNotIn(PIN, str(caught.exception))

    def test_runtime_refuses_a_secret_path_from_another_endpoint_binding(self):
        first = self._config("https://cluster-a.fixture.invalid:8006")
        second = self._config("https://cluster-b.fixture.invalid:8006")
        wrong_binding = second.model_copy(update={"token_secret_file": first.token_secret_file})
        token_reader = Mock(return_value="wrong-cluster-secret")
        transport = Mock(side_effect=AssertionError("transport must not open"))
        with patch.object(pve, "read_token_secret", token_reader), patch.object(pve, "HTTPSConnection", transport):
            with self.assertRaisesRegex(pve.ReadFailure, "token binding"):
                pve.ProxmoxClient(wrong_binding).collect()
        token_reader.assert_not_called()
        transport.assert_not_called()


class MountedTokenTests(unittest.TestCase):
    def test_only_a_bounded_regular_single_line_is_accepted(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "token"
            path.write_bytes(b"synthetic-value\n")
            self.assertEqual(pve.read_token_secret(str(path)), "synthetic-value")
            link = path.with_name("link")
            link.symlink_to(path)
            for refused in (link, path.parent, path.with_name("missing")):
                with self.assertRaises(pve.ReadFailure):
                    pve.read_token_secret(str(refused))
            for body in (b"", b"one\ntwo", b"x" * 2048):
                path.write_bytes(body)
                with self.assertRaises(pve.ReadFailure):
                    pve.read_token_secret(str(path))


class ProxmoxInventoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        system = SystemConfig(id="paper-cluster", truenas=TrueNASConfig.model_validate(CONFIG))
        settings = Settings(
            default_system_id=system.id,
            systems=[system],
            paths=PathConfig(
                mapping_file=str(root / "map.json"),
                slot_detail_cache_file=str(root / "details.json"),
                sas_fabric_alias_file=str(root / "aliases.json"),
            ),
        )
        self.service = InventoryRegistry(settings).get_service(None)
        client = self.service.truenas_client
        assert isinstance(client, pve.ProxmoxClient)
        self.client = client
        self.responses: dict[str, Any] = {
            "/cluster/resources": [dict(type="node", node=n, status="online") for n in MEMBERS],
            "/storage": [dict(storage="paper-store", type="dir", private="never-project")],
        }
        for index, node in enumerate(MEMBERS):
            prefix = f"/nodes/{node}"
            self.responses[prefix + "/status"] = {"uptime": 720, "private": "never-project"}
            self.responses[prefix + "/disks/list?skipsmart=1"] = [
                dict(
                    devpath=DISK,
                    type="nvme",
                    transport="nvme",
                    serial=f"INVENTED-{index}",
                    model="Synthetic disk",
                    wwn=f"0xdead00000000000{index}",
                    size=4096,
                    health="IGNORED",
                ),
                dict(devpath="/dev/sdx", transport="fc", type="hdd"),
                dict(devpath="/dev/mapper/invented", type="multipath"),
            ]
            self.responses[prefix + "/disks/smart?disk=%2Fdev%2Fnvme7n4&healthonly=1"] = {"health": "PASSED"}
        self.sent = []
        self.cert = LEAF

        def connect(*args, **kwargs):
            conn = Mock()
            conn.sock.getpeercert.return_value = self.cert

            def request(method, target, *, headers):
                self.assertEqual(method, "GET")
                self.assertEqual(headers["Authorization"], f"PVEAPIToken={ID}=synthetic-value")
                self.assertTrue(target.startswith("/api2/json/"))
                route = target.removeprefix("/api2/json")
                self.sent.append(route)
                data = self.responses[route]
                response = Mock()
                response.status = data if type(data) is int else 200
                response.read.side_effect = io.BytesIO(json.dumps({"data": data}).encode()).read
                conn.getresponse.return_value = response

            conn.request.side_effect = request
            return conn

        self.enterContext(patch.object(pve, "HTTPSConnection", side_effect=connect))
        self.enterContext(patch.object(pve, "read_token_secret", return_value="synthetic-value"))
        self.root = root

    async def test_cluster_enrolled_once_member_views_and_health(self):
        first = await self.service.get_snapshot(require_discovery=True)
        views = {item.name: item.id for item in first.enclosures}
        self.assertEqual(set(views), set(MEMBERS))
        self.assertTrue(all(item.kind == "virtual" for item in first.enclosures))
        for index, member in enumerate(MEMBERS):
            snap = await self.service.get_snapshot(selected_enclosure_id=views[member])
            self.assertIsNone(snap.selected_profile)
            self.assertEqual((snap.summary.disk_count, snap.summary.enclosure_count), (1, 0))
            (slot,) = snap.slots
            self.assertEqual(
                (slot.serial, slot.logical_unit_id, slot.health),
                (f"INVENTED-{index}", f"0xdead00000000000{index}", "PASSED"),
            )
            self.assertFalse(slot.led_supported or slot.mapping_supported or slot.physical_location_known)
            self.assertEqual(snap.platform_context["san"], "not_read")
            self.assertNotIn("never-project", snap.model_dump_json())
            health = await self.service.get_slot_smart_summary(slot.slot, selected_enclosure_id=views[member])
            self.assertEqual(health.smart_health_status, "PASSED")
        runtime = await self.service.get_storage_view_runtime(snapshot=first, cache_only=True)
        self.assertCountEqual(runtime.view_order, ["enclosure:" + scope for scope in views.values()])
        self.assertFalse(runtime.views)
        fabric = await self.service.get_sas_fabric_snapshot()
        self.assertFalse(fabric.available or fabric.enclosures or fabric.paths)
        total = await self.service.get_system_disk_retention(snapshot=first)
        self.assertEqual((total.source_disk_count, total.rendered_unique_disk_count), (2, 2))
        self.assertCountEqual(self.sent, self.responses.keys())

    async def test_history_trust_follows_each_members_census(self):
        self.responses["/storage"] = 403
        self.responses["/nodes/paper-moon/disks/smart?disk=%2Fdev%2Fnvme7n4&healthonly=1"] = 503
        self.responses["/nodes/velvet-kite/disks/list?skipsmart=1"] = 403
        observed = await self.service.get_snapshot()
        denied = await self.service.get_snapshot(selected_enclosure_id="virtual-system:proxmox:velvet-kite")
        self.assertTrue(any("Storage definitions: denied" in w for w in observed.warnings))
        self.assertIsNone(observed.slots[0].health)
        self.assertIsNone(HistoryCollector._scope_skip_reason(observed.model_dump()))
        self.assertEqual(HistoryCollector._scope_skip_reason(denied.model_dump()), "api_untrusted")

    async def test_default_selection_uses_readable_member_even_when_sorted_second(self):
        self.responses["/nodes/paper-moon/disks/list?skipsmart=1"] = 503
        snap = await self.service.get_snapshot(require_discovery=True)
        first, second = [item.id for item in snap.enclosures]
        self.assertEqual(snap.selected_enclosure_id, second)
        explicit = await self.service.get_snapshot(selected_enclosure_id=first)
        for selection in (snap, explicit):
            runtime = await self.service.get_storage_view_runtime(snapshot=selection, cache_only=True)
            self.assertEqual(runtime.view_order, [f"enclosure:{first}", f"enclosure:{second}"])
            self.assertEqual(runtime.default_selection, f"enclosure:{second}")
        self.assertEqual(explicit.selected_enclosure_id, first)

    async def test_forced_member_refreshes_share_a_rate_limited_cluster_read(self):
        self.service.settings.app.source_bundle_cache_ttl_seconds = 0
        self.service.settings.app.snapshot_cache_ttl_seconds = 0
        scopes = [f"virtual-system:proxmox:{name}" for name in MEMBERS]
        with patch("app.services.inventory_sources.time", wraps=time) as clock:
            clock.monotonic.return_value = 100.0
            first = await self.service.get_snapshot(force_refresh=True, require_discovery=True)
            self.assertCountEqual(self.sent, self.responses)
            self.sent.clear()
            self.responses["/nodes/velvet-kite/disks/list?skipsmart=1"][0]["serial"] = "INVENTED-NEW"
            clock.monotonic.return_value = 129.9
            for scope in scopes:
                reused = await self.service.get_snapshot(force_refresh=True, selected_enclosure_id=scope)
                self.assertEqual(reused.selected_enclosure_id, scope)
                self.assertEqual(self.sent, [])
                self.assertEqual(reused.last_updated, first.last_updated)
            clock.monotonic.return_value = 130.0
            updated = await asyncio.gather(*(
                self.service.get_snapshot(force_refresh=True, selected_enclosure_id=scope) for scope in scopes
            ))
            self.assertCountEqual(self.sent, self.responses)
            self.assertEqual(updated[1].slots[0].serial, "INVENTED-NEW")

    async def test_cooldown_never_reuses_invalidated_inventory(self):
        await self.service.get_snapshot(force_refresh=True)
        self.service.invalidate_snapshot_cache(reason="test", invalidate_source_bundle=True)
        self.sent.clear()
        with self.assertRaises(SnapshotStateBusyError):
            await self.service.get_snapshot(force_refresh=True)
        self.assertEqual(self.sent, [])

    async def test_partial_member_retains_peer_and_denied_smart_is_not_healthy(self):
        self.responses["/nodes/velvet-kite/disks/list?skipsmart=1"] = 503
        self.responses["/nodes/paper-moon/disks/smart?disk=%2Fdev%2Fnvme7n4&healthonly=1"] = 403
        snap = await self.service.get_snapshot()
        self.assertEqual(len(snap.slots), 1)
        self.assertIsNone(snap.slots[0].health)
        self.assertIn("denied", " ".join(snap.warnings))
        peer = await self.service.get_snapshot(selected_enclosure_id="virtual-system:proxmox:velvet-kite")
        self.assertEqual(peer.platform_context["disk_census"], "unavailable")
        self.assertEqual(peer.capabilities["inventory"].status, "unavailable")
        self.assertEqual(snap.capabilities["inventory"].status, "available")
        self.assertNotIn("/nodes/velvet-kite/disks/smart?disk=%2Fdev%2Fnvme7n4&healthonly=1", self.sent)

    async def test_aborted_cluster_read_cannot_serve_an_older_publication_as_fresh(self):
        clock = self.enterContext(patch("app.services.inventory_sources.time", wraps=time))
        clock.monotonic.return_value = 100.0
        await self.service.get_snapshot(force_refresh=True)
        clock.monotonic.return_value = 130.0
        with patch.object(self.client, "collect", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await self.service.get_snapshot(force_refresh=True)
        self.sent.clear()
        with self.assertRaises(SnapshotStateBusyError):
            await self.service.get_snapshot(force_refresh=True)
        self.assertEqual(self.sent, [])
        clock.monotonic.return_value = 160.0
        await self.service.get_snapshot(force_refresh=True)
        self.assertCountEqual(self.sent, self.responses)

    async def test_unknown_locality_and_failed_health_are_not_guessed(self):
        self.responses["/nodes/paper-moon/disks/list?skipsmart=1"].extend(
            [
                dict(devpath="/dev/sdz", type="ssd"),
                dict(devpath="/dev/nvme9n2", transport="nvme-tcp", type="nvme"),
            ]
        )
        self.responses["/nodes/paper-moon/disks/smart?disk=%2Fdev%2Fnvme7n4&healthonly=1"] = {
            "health": "FAILED!"
        }
        snap = await self.service.get_snapshot(selected_enclosure_id="virtual-system:proxmox:paper-moon")
        self.assertEqual(snap.platform_context["disk_census"], "partial")
        self.assertEqual(snap.capabilities["inventory"].status, "partial")
        self.assertEqual(HistoryCollector._scope_skip_reason(snap.model_dump()), "api_untrusted")
        self.assertEqual([slot.state.value for slot in snap.slots], ["fault"])
        self.assertFalse(any("sdz&" in route or "nvme9n2&" in route for route in self.sent))

    async def test_observed_empty_member_inventory_is_available(self):
        self.responses["/nodes/paper-moon/disks/list?skipsmart=1"] = []
        snap = await self.service.get_snapshot(selected_enclosure_id="virtual-system:proxmox:paper-moon")
        self.assertEqual(snap.summary.disk_count, 0)
        self.assertIsNone(HistoryCollector._scope_skip_reason(snap.model_dump()))
        self.assertEqual(snap.capabilities["inventory"].status, "available")

    async def test_authentication_and_redirect_stop_before_any_followup(self):
        clock = self.enterContext(patch("app.services.inventory_sources.time", wraps=time))
        for started, (code, reason) in enumerate(((401, "authentication"), (302, "redirect"))):
            clock.monotonic.return_value = started * pve.MIN_CLUSTER_REFRESH_SECONDS
            with self.subTest(code=code):
                self.sent.clear()
                self.responses["/cluster/resources"] = code
                snap = await self.service.get_snapshot(force_refresh=True)
                self.assertFalse(snap.sources["api"].ok)
                self.assertEqual(snap.capabilities["inventory"].status, "unavailable")
                self.assertIn(reason, snap.sources["api"].message)
                self.assertEqual(self.sent, ["/cluster/resources"])

    async def test_mismatched_leaf_sends_no_header(self):
        self.cert = b"other synthetic certificate"
        snap = await self.service.get_snapshot()
        self.assertFalse(snap.sources["api"].ok)
        self.assertEqual(self.sent, [])

    def test_denied_routes_do_not_reach_transport(self):
        for route in (
            "/nodes/paper-moon/storage",
            "/nodes/paper-moon/storage/paper/status",
            "/nodes/paper-moon/storage/paper/content",
            "/nodes/paper-moon/san/luns",
            "/nodes/paper-moon/disks/list",
            "/nodes/paper-moon/disks/list?skipsmart=0",
            "/nodes/paper-moon/disks/smart?disk=%2Fdev%2Fsda1&healthonly=1",
            "/nodes/../status",
            "/storage?content=images",
        ):
            with self.subTest(route=route), self.assertRaises(ValueError):
                self.client.get(route, "synthetic-value", timeout=1)
        with self.assertRaisesRegex(ValueError, "activate storage"):
            self.client.get("/nodes/paper-moon/storage/paper/content", "synthetic-value", timeout=1)
        self.assertEqual(self.sent, [])

    def test_slow_socket_reads_share_the_collection_deadline(self):
        # Exercise HTTPResponse itself, including its internal reads for chunk framing.
        self.client.config.timeout_seconds = 600
        fixed_body = b'{"data": []}' + b" " * 64
        for framing, body in (
            (f"Content-Length: {len(fixed_body)}".encode(), fixed_body),
            (b"Transfer-Encoding: chunked", b"c;" + b"a" * 400 + b'\r\n{"data": []}\r\n0\r\n\r\n'),
        ):
            with self.subTest(framing=framing):
                clock = Mock()
                clock.monotonic.return_value = 0
                sock = Mock()
                sock.getpeercert.return_value = LEAF
                headers = b"HTTP/1.1 200 OK\r\nConnection: close\r\n" + framing + b"\r\n\r\n"
                pieces = iter([headers, *(bytes([byte]) for byte in body)])

                class Stream(io.RawIOBase):
                    def readable(self):
                        return True

                    def readinto(self, buf):
                        piece = next(pieces, b"")
                        if piece != headers:
                            timeout = sock.gettimeout()
                            clock.monotonic.return_value += min(7, timeout)
                            if timeout < 7:
                                raise TimeoutError
                        buf[:len(piece)] = piece
                        return len(piece)

                sock.makefile.return_value = io.BufferedReader(Stream())
                sock.gettimeout.return_value = 10
                sock.settimeout.side_effect = lambda value: setattr(sock.gettimeout, "return_value", value)
                conn = http.client.HTTPConnection("fixture.invalid")
                conn.connect = lambda: setattr(conn, "sock", sock)
                with patch.object(pve, "HTTPSConnection", return_value=conn), patch.object(pve, "time", clock):
                    with self.assertRaisesRegex(pve.ReadFailure, "timed out"):
                        self.client.collect()
                self.assertEqual(clock.monotonic(), 300)
                self.assertTrue(sock.makefile.return_value.closed)
                sock.sendall.assert_called_once()

    def test_a_slow_member_cannot_spend_the_others_time(self):
        # Real time: both members would share one simulated clock, and the pool waits on it.
        self.client.config.timeout_seconds = 2
        hung = "/nodes/paper-moon/status"
        real_get = self.client.get

        def get(route, secret, *, timeout, context=None, deadline=None):
            if route == hung:
                time.sleep(max(0, deadline - time.monotonic()))  # this member uses all the time it was given
                raise pve.ReadFailure("timed out")
            return real_get(route, secret, timeout=timeout, context=context, deadline=deadline)

        with patch.object(self.client, "get", side_effect=get):
            cluster = self.client.collect()

        self.assertNotIn("/nodes/paper-moon/disks/list?skipsmart=1", self.sent)
        self.assertIn("/nodes/velvet-kite/disks/list?skipsmart=1", self.sent)
        member = next(member for member in cluster.members if member.name == "velvet-kite")
        self.assertEqual(member.disk_census, "observed")
        self.assertEqual(len(member.disks), 1)

    def test_a_slow_disk_list_keeps_reading_while_the_next_member_starts(self):
        # First row of the maintainer's table: the first member needs more than its share.
        self.client.config.timeout_seconds = 2
        slow = "/nodes/paper-moon/disks/list?skipsmart=1"
        real_get = self.client.get

        def get(route, secret, *, timeout, context=None, deadline=None):
            if route == slow:
                if time.monotonic() + 1.2 > deadline:  # the read would overrun the time it was given
                    time.sleep(max(0, deadline - time.monotonic()))
                    raise pve.ReadFailure("timed out")
                time.sleep(1.2)
            return real_get(route, secret, timeout=timeout, context=context, deadline=deadline)

        with patch.object(self.client, "get", side_effect=get):
            cluster = self.client.collect()

        members = {member.name: member for member in cluster.members}
        self.assertEqual(members["paper-moon"].disk_census, "observed")
        self.assertEqual(len(members["paper-moon"].disks), 1)
        self.assertEqual(members["velvet-kite"].disk_census, "observed")

    def test_a_hung_smart_read_does_not_hide_a_later_failed_disk(self):
        # Last row of the maintainer's table: the disk after the hung one is still asked.
        self.client.config.timeout_seconds = 2
        prefix = "/nodes/paper-moon"
        self.responses[prefix + "/disks/list?skipsmart=1"] = [
            dict(devpath="/dev/nvme7n4", transport="nvme", type="nvme", serial="INVENTED-HUNG",
                 model="Synthetic disk", size=4096),
            dict(devpath="/dev/nvme8n1", transport="nvme", type="nvme", serial="INVENTED-FAILED",
                 model="Synthetic disk", size=4096),
        ]
        hung = prefix + "/disks/smart?disk=%2Fdev%2Fnvme7n4&healthonly=1"
        self.responses[hung] = {"health": "PASSED"}
        self.responses[prefix + "/disks/smart?disk=%2Fdev%2Fnvme8n1&healthonly=1"] = {"health": "FAILED!"}
        real_get = self.client.get

        def get(route, secret, *, timeout, context=None, deadline=None):
            if route == hung:
                time.sleep(min(1.2, max(0, deadline - time.monotonic())))
                raise pve.ReadFailure("timed out")
            return real_get(route, secret, timeout=timeout, context=context, deadline=deadline)

        with patch.object(self.client, "get", side_effect=get):
            cluster = self.client.collect()

        member = next(member for member in cluster.members if member.name == "paper-moon")
        failed = next(disk for disk in member.disks if disk.device_name == "nvme8n1")
        self.assertEqual(failed.health, "FAILED")
        self.assertEqual(failed.smart_state, "observed")

    def test_an_offline_member_is_kept_but_not_read(self):
        self.responses["/cluster/resources"] = [
            dict(type="node", node="paper-moon", status="offline"),
            dict(type="node", node="velvet-kite", status="online"),
        ]

        cluster = self.client.collect()

        self.assertNotIn("/nodes/paper-moon/status", self.sent)
        self.assertNotIn("/nodes/paper-moon/disks/list?skipsmart=1", self.sent)
        self.assertIn("/nodes/velvet-kite/status", self.sent)
        self.assertEqual([member.name for member in cluster.members], ["paper-moon", "velvet-kite"])
        self.assertEqual([member.cached_status for member in cluster.members], ["offline", "online"])

    def test_an_offline_member_says_that_its_disks_were_not_read(self):
        self.responses["/cluster/resources"][0]["status"] = "offline"

        cluster = self.client.collect()

        self.assertEqual([member.disk_census for member in cluster.members], ["offline", "observed"])
        self.assertEqual(cluster.warnings, ["paper-moon: offline, disks not read."])

    def test_a_member_that_refuses_its_status_is_not_asked_for_disks(self):
        self.responses["/nodes/paper-moon/status"] = 403

        cluster = self.client.collect()

        self.assertEqual([route for route in self.sent if "paper-moon" in route], ["/nodes/paper-moon/status"])
        self.assertEqual([member.disk_census for member in cluster.members], ["denied", "observed"])
        self.assertEqual(cluster.warnings, ["paper-moon: node status denied."])

    def test_a_healthy_member_with_many_disks_keeps_the_time_it_needs(self):
        self.client.config.timeout_seconds = 15
        counts = {"alpha": 36, "bravo": 4, "charlie": 4}
        self.responses["/cluster/resources"] = [
            dict(type="node", node=name, status="online") for name in counts]
        for name, count in counts.items():
            prefix = f"/nodes/{name}"
            self.responses[prefix + "/status"] = {"uptime": 60}
            self.responses[prefix + "/disks/list?skipsmart=1"] = [
                dict(devpath=f"/dev/nvme{index}n1", type="nvme", transport="nvme",
                     serial=f"INVENTED-{name}-{index}", model="Synthetic disk", size=4096)
                for index in range(count)]
            for index in range(count):
                failed = name == "alpha" and index == 30
                self.responses[prefix + f"/disks/smart?disk=%2Fdev%2Fnvme{index}n1&healthonly=1"] = {
                    "health": "FAILED!" if failed else "PASSED"}
        clock = Mock()
        clock.monotonic.return_value = 0
        real_get = self.client.get

        def get(route, secret, *, timeout, context=None, deadline=None):
            if "/disks/smart?" in route:
                clock.monotonic.return_value += 0.2
            return real_get(route, secret, timeout=timeout, context=context, deadline=deadline)

        with patch.object(pve, "time", clock), patch.object(self.client, "get", side_effect=get):
            cluster = self.client.collect()

        members = {member.name: member for member in cluster.members}
        self.assertEqual(len(members["alpha"].disks), 36)
        self.assertTrue(all(disk.smart_state == "observed" for disk in members["alpha"].disks))
        failed = next(disk for disk in members["alpha"].disks if disk.device_name == "nvme30n1")
        self.assertEqual(failed.health, "FAILED")
        for name in ("bravo", "charlie"):
            self.assertEqual(len(members[name].disks), 4)

    def test_response_body_size_boundary(self):
        route = "/storage"
        overhead = len(json.dumps({"data": ""}).encode())
        for extra in (0, 1):
            with self.subTest(extra=extra):
                value = "x" * (pve.MAX_BODY - overhead + extra)
                self.responses[route] = value
                if extra:
                    with self.assertRaisesRegex(pve.ReadFailure, "response too large"):
                        self.client.get(route, "synthetic-value", timeout=10)
                else:
                    self.assertEqual(self.client.get(route, "synthetic-value", timeout=10), value)

    def test_deferred_san_reader_501_is_not_an_empty_path_census(self):
        reader = Mock(side_effect=pve.ReadFailure.from_status(501))
        data = self.client.collect(san_reader=reader)
        self.assertEqual([m.san for m in data.members], ["unsupported", "unsupported"])
        self.assertTrue(all(len(m.disks) == 1 for m in data.members))
        self.assertFalse(any("/san/" in route for route in self.sent))

    def test_unexpected_san_reader_error_is_local_to_that_member(self):
        reader = Mock(side_effect=[RuntimeError("private hook detail"), "observed"])
        cluster = self.client.collect(san_reader=reader)
        self.assertEqual([m.san for m in cluster.members], ["unavailable", "observed"])
        self.assertTrue(all(m.disk_census == "observed" for m in cluster.members))
        self.assertNotIn("private hook detail", repr(cluster))
        self.assertCountEqual(self.sent, self.responses)

    def test_setup_round_trip_and_unsafe_configs(self):
        setup_values: dict[str, Any] = {k: v for k, v in CONFIG.items() if k != "host"}
        setup_values["token_secret_file"] = "/run/secrets/proxmox-v1-" + "0" * 64
        # As Show certificate and openssl print it.
        setup_values["tls_leaf_sha256"] = bytes.fromhex(PIN).hex(":").upper()
        payload = SystemSetupRequest(
            label="Paper cluster",
            truenas_host=CONFIG["host"],
            **setup_values,
        )
        path = self.root / "settings.yaml"
        system, _ = SystemSetupService(str(path)).save_system(payload)
        self.assertEqual(system.truenas.token_secret_file, CONFIG["token_secret_file"])
        self.assertEqual(system.truenas.tls_leaf_sha256, PIN)
        self.assertNotIn("synthetic-value", path.read_text())
        self.assertFalse(system.ssh.enabled or system.bmc.enabled)
        for field, value in [
            ("host", "http://fixture.invalid"),
            ("verify_ssl", False),
            ("token_secret_file", "/unrelated"),
            ("tls_leaf_sha256", "short"),
            ("token_id", "invalid"),
            ("api_key", "inline"),
        ]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                TrueNASConfig(**{**CONFIG, field: value})
        for override in (
            {"ssh": {"enabled": True}},
            {"bmc": {"enabled": True}},
            {"default_profile_id": "physical"},
        ):
            with self.subTest(override=override), self.assertRaises(ValueError):
                SystemConfig(truenas=TrueNASConfig.model_validate(CONFIG), **override)
        self.assertNotEqual(SystemConfig().truenas.platform, "proxmox")
