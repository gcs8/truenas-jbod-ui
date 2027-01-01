"""QuantaStor: a failed request, an unread node and the node a view reads from (#1962, #1985, #1986).

Every case runs the real REST client, SES reader, page build and light action
against the made-up pair in ``tests/quantastor_pair.py``.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from app import routes as app_routes
from app.config import HANodeConfig, StorageViewConfig
from app.models.domain import InventorySnapshot, LedAction, MappingRequest, slot_occupancy
from app.services import inventory
from app.services.inventory_snapshot_reads import inventory_reply
from app.services.ssh_probe import SSHCommandResult
from history_service.collector import HistoryCollector
from history_service.config import HistorySettings
from history_service.scope_enumeration import ScopeSnapshot, scope_skip_reason
from history_service.store import HistoryStore
from tests.quantastor_pair import HOSTS, Pair, serial

CHASSIS = StorageViewConfig(
    id="primary-chassis", label="Chassis", kind="ses_enclosure", template_id="ses-auto", binding={"mode": "auto"},
)

ADDRESSES = {"node-a": "192.0.2.10", "node-b": "192.0.2.20"}
ROW = {"id": "node-a-hw-0", "serialNumber": serial(0), "storageSystemId": "node-a", "slot": 0}


class PairCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = patch("app.services.quantastor_api.logger")
        patcher.start()
        self.addCleanup(patcher.stop)

    def pair(self, **options) -> Pair:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Pair(directory.name, **options)

    @staticmethod
    async def read(pair: Pair, enclosure_id: str | None = None) -> InventorySnapshot:
        return await pair.service.get_snapshot(force_refresh=True, selected_enclosure_id=enclosure_id)

    @staticmethod
    def bays(snapshot: InventorySnapshot) -> list[str]:
        return [slot_occupancy(slot) for slot in snapshot.slots]

    @staticmethod
    def skipped(snapshot: InventorySnapshot) -> str | None:
        return scope_skip_reason(snapshot.model_dump(mode="json"))


class FailedRequestTests(PairCase):
    async def test_a_failed_request_never_empties_a_bay(self) -> None:
        full = ["present", "present", "present", "empty"]
        cases = {
            "hwDiskEnum": (["unknown", "unknown", "present", "unknown"], "topology_incomplete"),
            "storagePoolDeviceEnum": (["present", "present", "unknown", "unknown"], "topology_incomplete"),
            # These place no disks in a pair with one shelf: the bays are complete and History goes on.
            "hwEnclosureEnum": (full, None),
            "haGroupEnum": (full, None),
        }
        for request, (bays, skipped) in cases.items():
            with self.subTest(request):
                pair = self.pair(ssh=False)
                pair.fail(request)
                snapshot = await self.read(pair)
                self.assertEqual(self.bays(snapshot), bays)
                api = snapshot.sources["api"]
                self.assertEqual((api.ok, api.required_ok), (False, True))
                self.assertIn(request, api.message)
                self.assertEqual(sum(request in warning for warning in snapshot.warnings), 1, snapshot.warnings)
                self.assertEqual(self.skipped(snapshot), skipped)

    async def test_a_complete_read_is_unchanged(self) -> None:
        for nodes in (("node-a", "node-b"), ("node-a",)):
            with self.subTest(nodes=nodes):
                snapshot = await self.read(self.pair(ssh=False, nodes=nodes))
                self.assertEqual(self.bays(snapshot), ["present", "present", "present", "empty"])
                self.assertEqual((snapshot.sources["api"].ok, snapshot.sources["api"].required_ok), (True, None))
                self.assertNotIn("bays_unread", snapshot.platform_context)
                self.assertFalse([warning for warning in snapshot.warnings if "did not answer" in warning])
                self.assertIsNone(self.skipped(snapshot))

    async def test_only_an_empty_list_is_an_empty_answer(self) -> None:
        for answer, failed in (
            ([], False), ({"list": []}, False),
            ({"result": None}, True), ({}, True), ("", True), ({"RestError": "denied"}, True),
            ({"message": "not authorized"}, True), ({"foo": []}, True), ({"id": "request-1", "message": "denied"}, True),
            ([ROW, "corrupt"], True), ({"list": [ROW, None]}, True), ({"list": [ROW], "data": []}, True),
        ):
            with self.subTest(answer=answer):
                pair = self.pair(ssh=False)
                pair.failing["hwDiskEnum"] = answer
                raw = await pair.service.truenas_client.fetch_all()
                self.assertEqual((raw.hw_disks, raw.failed_requests), ([], ("hwDiskEnum",) if failed else ()))

    async def test_every_form_accepted_since_0_5_is_still_an_answer(self) -> None:
        for answer in ([ROW], {"list": [ROW]}, {"result": [ROW]}, ROW, {"result": ROW}, {"hw-0": ROW}):
            with self.subTest(answer=answer):
                pair = self.pair(ssh=False)
                pair.failing["hwDiskEnum"] = answer
                raw = await pair.service.truenas_client.fetch_all()
                self.assertEqual((raw.hw_disks, raw.failed_requests), ([ROW], ()))

    async def test_a_partly_broken_list_over_ssh_does_not_replace_the_rest_list(self) -> None:
        for reply in (
            [ROW, "corrupt"], {"RestError": "denied", "list": [ROW]}, {"error": "partial", "result": [ROW]},
            {"status": "error", "data": [ROW]},
        ):
            with self.subTest(reply=reply):
                pair = self.pair()
                del pair.service._fetch_quantastor_cli_overlay  # The real reader.

                async def answer(commands: list[str], _host: str | None = None, **_kwargs: object) -> list[SSHCommandResult]:
                    return [SSHCommandResult(command=command, ok=True, stdout=json.dumps(reply), exit_code=0)
                            for command in commands]

                pair.service._run_ssh_commands = answer  # type: ignore[method-assign]
                overlay, failures = await pair.service._fetch_quantastor_cli_overlay()
                self.assertFalse(any(overlay.values()))
                self.assertTrue(failures)

    async def test_history_goes_on_when_the_page_is_complete_without_the_request(self) -> None:
        for nodes in (("node-a",), ("node-a", "node-b")):
            for failed in (("hwDiskEnum",), ("hwDiskEnum", "hwEnclosureEnum")):
                with self.subTest(nodes=nodes, failed=failed):
                    pair = self.pair(nodes=nodes)
                    pair.name_disks_by_sas()
                    pair.add_boot_disk()  # Never in a bay, so it leaves nothing open here.
                    await self.read(pair)
                    pair.fail(*failed)
                    # A disk is pulled while the request fails: the page and History must see it.
                    pair.rows["physicalDiskEnum"] = [
                        row for row in pair.rows["physicalDiskEnum"] if row["serialNumber"] != serial(1)
                    ]
                    pair.occupied = (0, 2)
                    snapshot = inventory_reply(pair.service, await self.read(pair))
                    self.assertEqual(self.bays(snapshot), ["present", "empty", "present", "empty"])
                    self.assertEqual([slot.serial for slot in snapshot.slots], [serial(0), None, serial(2), None])
                    self.assertIsNone(snapshot.stale_notice)
                    self.assertEqual((snapshot.sources["api"].ok, self.skipped(snapshot)), (False, None))
                    self.assertEqual(sum("hwDiskEnum" in warning for warning in snapshot.warnings), 1)
                    self.assertFalse([warning for warning in snapshot.warnings if "History waits" in warning])

    async def test_history_waits_for_anything_the_request_left_open(self) -> None:
        def unnamed(pair: Pair) -> None:
            """The enclosure says that bays 0 and 1 are full, and nothing says with which disks."""

        def nowhere(pair: Pair) -> None:
            pair.name_disks_by_sas()
            pair.rows["physicalDiskEnum"].append({
                "id": "node-a-disk-9", "storageSystemId": "node-a", "devicePath": "/dev/sdn",
                "serialNumber": "SANITIZED-QS-9", "slot": 40,
            })

        for case in (unnamed, nowhere):
            with self.subTest(case.__name__):
                pair = self.pair()
                case(pair)
                pair.fail("hwDiskEnum")
                snapshot = await self.read(pair)
                self.assertEqual(self.bays(snapshot), ["present", "present", "present", "empty"])
                self.assertEqual(self.skipped(snapshot), "topology_incomplete")
                self.assertTrue([warning for warning in snapshot.warnings if "History waits" in warning])

    async def test_bays_are_empty_when_every_disk_has_its_bay(self) -> None:
        pair = self.pair(ssh=False)
        for row in pair.rows["physicalDiskEnum"]:
            row["slot"] = int(row["id"][-1])
        pair.fail("hwDiskEnum")
        snapshot = await self.read(pair)
        self.assertEqual(self.bays(snapshot), ["present", "present", "present", "empty"])
        self.assertIsNone(self.skipped(snapshot))

    async def test_the_same_list_over_ssh_counts_as_read(self) -> None:
        pair = self.pair()
        pair.cli = {"cli_hw_disks": pair.rows["hwDiskEnum"]}
        pair.node_state = dict.fromkeys(pair.node_state, "no-ses")
        pair.fail("hwDiskEnum")
        snapshot = await self.read(pair)
        self.assertEqual(self.bays(snapshot), ["present", "present", "present", "empty"])
        self.assertFalse(snapshot.sources["api"].ok)
        self.assertIsNone(self.skipped(snapshot))

    async def test_a_bay_the_enclosure_reports_empty_stays_empty(self) -> None:
        pair = self.pair()
        pair.fail("hwDiskEnum")
        self.assertEqual(self.bays(await self.read(pair)), ["present", "present", "present", "empty"])

    async def test_without_the_shelf_list_the_last_page_stays(self) -> None:
        pair = self.pair(ssh=False, nodes=("node-a",))
        pair.rows["hwEnclosureEnum"] = [{"id": f"shelf-{n}", "storageSystemId": "node-a"} for n in (1, 2)]
        for number, row in enumerate(pair.rows["hwDiskEnum"], start=1):
            row.update(enclosureId=f"shelf-{number}", slot=0)
        await self.read(pair, "shelf-2")
        pair.fail("hwEnclosureEnum")
        page = inventory_reply(pair.service, await self.read(pair, "shelf-2"))
        self.assertEqual(page.selected_enclosure_id, "shelf-2")
        self.assertEqual(page.slots[0].serial, serial(1))
        self.assertTrue(page.stale_notice)
        self.assertEqual((page.sources["api"].ok, page.sources["api"].required_ok), (False, True))
        self.assertTrue(any("hwEnclosureEnum" in warning for warning in page.warnings))

    async def test_a_disk_without_a_shelf_leaves_the_bays_of_each_shelf_open(self) -> None:
        pair = self.pair(ssh=False, nodes=("node-a",))
        pair.rows["hwEnclosureEnum"] = [{"id": f"shelf-{n}", "storageSystemId": "node-a"} for n in (1, 2)]
        for row in pair.rows["physicalDiskEnum"]:
            row["slot"] = int(row["id"][-1])
        pair.fail("hwDiskEnum")
        for shelf in ("shelf-1", "shelf-2"):
            snapshot = await self.read(pair, shelf)
            self.assertEqual(self.bays(snapshot), ["unknown"] * 4)
            self.assertEqual(self.skipped(snapshot), "topology_incomplete")

    async def test_history_records_no_removal(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store = HistoryStore(str(root / "history.db"))
        store.create_backup = MagicMock(return_value=None)  # type: ignore[method-assign]
        collector = HistoryCollector(HistorySettings(
            sqlite_path=str(root / "history.db"), backup_dir=str(root / "backups"), startup_grace_seconds=0,
        ), store)
        collector._fetch_smart_summaries = AsyncMock(return_value={})  # type: ignore[method-assign]
        start = datetime(2026, 9, 5, 12, 0, tzinfo=UTC)
        pair = self.pair(ssh=False)

        async def collect(minutes: int) -> None:
            snapshot = (await self.read(pair)).model_dump(mode="json")
            collector._enumerate_scopes = AsyncMock(return_value=[  # type: ignore[method-assign]
                ScopeSnapshot("synthetic-qs", "QS", "node-a", "node-a", snapshot),
            ])
            with patch("history_service.collector.utcnow", return_value=start + timedelta(minutes=minutes)):
                try:
                    await collector.run_once(force_fast=True, include_due_intervals=False)
                except Exception as exc:  # noqa: BLE001 - a pass with no trusted scope says so.
                    self.assertIn("No trusted history inventory scopes", str(exc))

        await collect(0)
        pair.fail("hwDiskEnum")
        await collect(5)
        rows = store.get_slot_states("synthetic-qs", "node-a")
        self.assertEqual([rows[bay].serial for bay in range(3)], [serial(bay) for bay in range(3)])
        self.assertTrue(all(rows[bay].present for bay in range(3)))
        pair.failing.clear()
        await collect(10)
        for bay in range(3):
            events = store.list_slot_events("synthetic-qs", "node-a", bay)
            self.assertFalse([event for event in events if '"present"' in (event.get("details_json") or "")], events)


class UnreadNodeTests(PairCase):
    async def light(self, pair: Pair, action: LedAction) -> dict:
        return await pair.service.set_slot_led(0, action, invalidate_snapshot=False)

    async def test_each_unread_node_is_named_and_off_is_not_confirmed(self) -> None:
        for node, state in (
            ("node-b", "down"), ("node-a", "down"), ("node-b", "page-fails"), ("node-a", "page-fails"),
        ):
            with self.subTest(node=node, state=state):
                pair = self.pair()
                pair.node_state[HOSTS[node]] = state
                snapshot = await self.read(pair)
                self.assertEqual(self.bays(snapshot), ["present", "present", "present", "empty"])
                ssh = snapshot.sources["ssh"]
                self.assertEqual((ssh.ok, ssh.required_ok), (False, True))
                named = [warning for warning in snapshot.warnings if HOSTS[node] in warning]
                self.assertEqual(len(named), 1, snapshot.warnings)
                self.assertIn("can't be confirmed off", named[0])

                on = await self.light(pair, LedAction.identify)
                self.assertEqual((on["identify_active"], on["confirmed"], on.get("warning")), (True, True, None))
                off = await self.light(pair, LedAction.clear)
                self.assertEqual((off["identify_active"], off["confirmed"]), (None, False))
                self.assertIn("may still be on", off["warning"])

    async def test_a_node_that_fails_after_a_good_read_is_named_once(self) -> None:
        for state in ("down", "page-fails", "gone"):
            with self.subTest(state=state):
                pair = self.pair()
                await self.read(pair)  # Both enclosure devices are remembered now.
                pair.node_state[HOSTS["node-b"]] = state
                raw = await pair.service.truenas_client.fetch_all()
                overlay, failures = await pair.service._fetch_quantastor_ses_overlay(raw)
                self.assertEqual(overlay.ses_unread_nodes, [HOSTS["node-b"]])
                self.assertEqual(len(failures), 1, failures)

    async def test_a_pair_that_answers_is_quiet_and_confirms_off(self) -> None:
        for state in ("ok", "no-ses"):
            with self.subTest(node_b=state):
                pair = self.pair()
                pair.node_state[HOSTS["node-b"]] = state
                snapshot = await self.read(pair)
                self.assertTrue(snapshot.sources["ssh"].ok)
                self.assertFalse([warning for warning in snapshot.warnings if "example.test" in warning])
                # A node without enclosure devices is a note on the SSH chip, not an error.
                self.assertEqual(HOSTS["node-b"] in snapshot.sources["ssh"].message, state == "no-ses")
                await self.light(pair, LedAction.identify)
                off = await self.light(pair, LedAction.clear)
                self.assertEqual((off["identify_active"], off["confirmed"], off.get("warning")), (False, True, None))

    async def test_a_single_node_is_unchanged(self) -> None:
        pair = self.pair(nodes=("node-a",))
        snapshot = await self.read(pair)
        self.assertEqual(snapshot.warnings, [])
        self.assertTrue((await self.light(pair, LedAction.clear))["confirmed"])

    async def test_an_address_only_the_appliance_reported_is_not_a_failed_node(self) -> None:
        pair = self.pair()
        learned = "192.0.2.77"
        pair.service._auto_quantastor_ssh_hosts = lambda _raw=None: [learned]  # type: ignore[method-assign]
        snapshot = await self.read(pair)
        self.assertIn(learned, pair.service._build_configured_quantastor_hosts())
        self.assertTrue(snapshot.sources["ssh"].ok, snapshot.warnings)
        self.assertTrue((await self.light(pair, LedAction.clear))["confirmed"])


    async def test_a_node_that_answers_under_another_address_was_read(self) -> None:
        pair = self.pair(extra_hosts=(ADDRESSES["node-b"],))
        for row in pair.rows["storageSystemEnum"]:
            row["ipAddress"] = ADDRESSES[row["id"]]
        pair.node_state[HOSTS["node-b"]] = "down"
        start = inventory.utcnow()
        for refresh in range(3):  # From the second one on, the enclosure devices are remembered.
            now = start + timedelta(minutes=2 * refresh)
            with self.subTest(refresh=refresh), patch.object(inventory, "utcnow", return_value=now):
                snapshot = await pair.service.get_snapshot(selected_enclosure_id="node-a")
                self.assertTrue(snapshot.sources["ssh"].ok, snapshot.warnings)
                self.assertIn(HOSTS["node-b"], snapshot.sources["ssh"].message)
                off = await pair.service.set_slot_led(
                    0, LedAction.clear, selected_enclosure_id="node-a", invalidate_snapshot=False,
                )
                self.assertTrue(off["confirmed"])

    async def test_a_floating_address_does_not_vouch_for_a_node(self) -> None:
        floating = "192.0.2.30"
        pair = self.pair(extra_hosts=(floating,))
        for row in pair.rows["storageSystemEnum"]:
            row["ipAddresses"] = [ADDRESSES[row["id"]], floating]
        pair.node_state[HOSTS["node-b"]] = "down"
        snapshot = await self.read(pair)
        self.assertIn(floating, [host for host, _command in pair.ssh_log])
        self.assertFalse(snapshot.sources["ssh"].ok)
        self.assertFalse((await self.light(pair, LedAction.clear))["confirmed"])

    async def test_saving_an_assignment_says_when_the_light_may_still_be_on(self) -> None:
        async def save(result: dict | None = None, *, down: bool = False) -> str | None:
            pair = self.pair()
            if down:
                pair.node_state[HOSTS["node-b"]] = "down"
            snapshot = await self.read(pair)
            if result is not None:
                pair.service.set_slot_led = AsyncMock(return_value=result)  # type: ignore[method-assign]
            registry = MagicMock()
            registry.get_service.return_value = pair.service
            endpoint = next(
                route.endpoint for route in app_routes.build_router().routes
                if route.path == "/api/slots/{slot}/mapping" and "POST" in route.methods
            )
            with patch.object(app_routes, "get_inventory_registry", return_value=registry):
                reply = await endpoint(
                    slot=0, system_id=None, enclosure_id="node-a",
                    payload=MappingRequest(expected_revision=snapshot.slots[0].mapping_revision, serial=serial(0)),
                )
            body = json.loads(reply.body)
            self.assertTrue(body["ok"])
            return body["warning"]

        self.assertIsNone(await save())
        self.assertIn("one node couldn't be read, so this light may still be on", await save(down=True) or "")
        for result, warned in (
            ({"identify_active": True, "confirmed": False, "readback_supported": True}, True),
            ({"identify_active": None, "confirmed": False, "readback_supported": True}, True),
            # An API or BMC light that nothing can read back: the save claims nothing about it.
            ({"identify_active": None, "confirmed": None, "readback_supported": False}, False),
        ):
            with self.subTest(result=result):
                self.assertEqual("may still be on" in (await save(result) or ""), warned)


class OneNodeRuleTests(PairCase):
    async def test_a_node_is_known_by_all_its_names_and_addresses(self) -> None:
        for name in (ADDRESSES["node-b"], "NODE-B", "node-b.storage.example.test"):
            for page in ("node-a", "node-b"):
                with self.subTest(name=name, page=page):
                    pair = self.pair(extra_hosts=(name,), views=(CHASSIS,))
                    for row in pair.rows["storageSystemEnum"]:
                        row.update(ipAddress=ADDRESSES[row["id"]], hostname=f"{row['id']}.storage.example.test")
                    for request in ("physicalDiskEnum", "hwDiskEnum"):
                        pair.rows[request] = [
                            row for row in pair.rows[request]
                            if (row["storageSystemId"], row["serialNumber"]) != ("node-b", serial(1))
                        ]
                    pair.node_state[HOSTS["node-a"]] = "down"
                    await self.read(pair, page)
                    pair.ssh_log.clear()
                    await pair.service.get_storage_view_slot_smart_summary(CHASSIS.id, 1, selected_enclosure_id=page)
                    self.assertEqual(pair.smart_hosts(), [HOSTS["node-a"]])

    async def test_who_is_asked_for_a_disk_that_only_node_a_reported(self) -> None:
        full = {node: f"{node}.storage.example.test" for node in HOSTS}
        named = {node: {"name": f"QS {node}", "hostname": host} for node, host in full.items()}
        v6 = {"node-a": "2001:db8::1", "node-b": "2001:db8::2"}
        floating = {node: {"ipAddresses": [address, "192.0.2.30"]} for node, address in ADDRESSES.items()}
        strange = {"left": HOSTS["node-a"], "right": HOSTS["node-b"]}
        only = "qs1.example.test"
        # Settings (node list, further address), what the appliance reports, and who is asked.
        for case, nodes, extra, reported, asked in (
            ("floating address of both nodes", HOSTS, "192.0.2.30", floating, [HOSTS["node-a"], "192.0.2.30"]),
            ("IPv6 in another spelling", v6, "2001:0db8::2", {}, [v6["node-a"]]),
            ("short name of node B", full, "node-b", named, [full["node-a"]]),
            ("short name of node A", full, "node-a", named, [full["node-a"], "node-a"]),
            ("address of no known node", HOSTS, "198.51.100.7", {}, [HOSTS["node-a"], "198.51.100.7"]),
            ("no node list", {}, only, {}, [only]),
            ("node IDs that the appliance does not have", strange, None, {}, [HOSTS["node-a"]]),
        ):
            with self.subTest(case):
                pair = self.pair(extra_hosts=(extra,) if extra else ())
                ssh = pair.service.system.ssh
                ssh.host, ssh.ha_enabled = "" if nodes else only, bool(nodes)
                ssh.ha_nodes = [HANodeConfig(system_id=node, host=host) for node, host in nodes.items()]
                pair.node_state |= dict.fromkeys(nodes.values(), "ok")
                for row in pair.rows["storageSystemEnum"]:
                    row.update(reported.get(row["id"], {}))
                for request in ("physicalDiskEnum", "hwDiskEnum"):
                    pair.rows[request] = [
                        row for row in pair.rows[request]
                        if (row["storageSystemId"], row["serialNumber"]) != ("node-b", serial(1))
                    ]
                slot = (await self.read(pair, "node-a")).slots[1]
                self.assertEqual(slot.serial, serial(1))
                self.assertEqual(pair.service._build_quantastor_preferred_hosts(slot), asked)

    async def test_a_shared_address_is_asked_last_and_has_to_name_the_disk(self) -> None:
        shared = "192.0.2.30"
        other = {"serial_number": "SANITIZED-OTHER"}
        for case, own_address, identity, hours, message in (
            # Without an identity here, the reply has the serial number of the disk.
            ("only way in, the disk", False, None, 101, ""),
            ("only way in, no name", False, {}, None, "SMART data not used"),
            ("only way in, another disk", False, other, None, "SMART data not used"),
            ("own address down, it reaches the node", True, None, 101, ""),
            ("own address down, it reaches the partner with another disk of that name", True, other, None, "SMART data not used"),
        ):
            with self.subTest(case):
                pair = self.pair(extra_hosts=(shared,))
                ssh = pair.service.system.ssh
                if own_address:
                    pair.node_state[HOSTS["node-a"]] = "down"
                else:
                    ssh.host, ssh.extra_hosts, ssh.ha_enabled, ssh.ha_nodes = shared, [], False, []
                pair.reaches[shared], pair.smart_identity = "node-a", identity
                for row in pair.rows["storageSystemEnum"]:
                    row["ipAddresses"] = [shared]
                for request in ("physicalDiskEnum", "hwDiskEnum"):
                    pair.rows[request] = [
                        row for row in pair.rows[request]
                        if (row["storageSystemId"], row["serialNumber"]) != ("node-b", serial(1))
                    ]
                await self.read(pair, "node-a")
                pair.ssh_log.clear()
                summary = await pair.service.get_slot_smart_summary(1, selected_enclosure_id="node-a")
                self.assertEqual(pair.smart_hosts(), [HOSTS["node-a"], shared] if own_address else [shared])
                self.assertEqual(summary.power_on_hours, hours)
                self.assertIn(message, summary.message or "")

    async def test_a_device_path_is_trusted_only_on_the_node_that_reported_it(self) -> None:
        """On the partner, or behind an address that moves, the same path can be another disk."""
        shared = "192.0.2.40"
        for case, hours in (
            ("API address is node A's own", 101), ("pool active on node B", 101), ("node A down", None),
            ("API address moved", None), ("virtual interface moved", None),
        ):
            with self.subTest(case):
                moved = case.endswith("moved")
                pair = self.pair(extra_hosts=(shared,) if moved else ())
                system = pair.service.system
                for row in pair.rows["physicalDiskEnum"]:
                    if row["id"] == "node-b-disk-0":
                        row["devicePath"] = "/dev/sdb"  # Node A has disk 1 there.
                pair.smart_identity = {}
                if case.startswith("API address"):
                    system.truenas.host = f"https://{shared if moved else HOSTS['node-a']}"
                if case == "API address moved":
                    system.ssh.host, system.ssh.extra_hosts, system.ssh.ha_enabled, system.ssh.ha_nodes = shared, [], False, []
                elif case == "virtual interface moved":
                    pair.cli = {"cli_network_ports": [
                        {"storageSystemId": "node-a", "ipAddress": shared, "isVirtualInterface": True},
                    ]}
                if case in ("node A down", "virtual interface moved"):
                    pair.node_state[HOSTS["node-a"]] = "down"
                if case == "pool active on node B":
                    pair.rows["storagePoolEnum"][0]["activeStorageSystemId"] = "node-b"
                if moved:
                    pair.rows["storageSystemEnum"][0]["ipAddresses"] = [shared]
                    for request in ("physicalDiskEnum", "hwDiskEnum"):  # Only node A has disk 1.
                        pair.rows[request] = [
                            row for row in pair.rows[request]
                            if (row["storageSystemId"], row["serialNumber"]) != ("node-b", serial(1))
                        ]
                answer = pair._ssh

                async def ssh(command: str, host: str | None = None, **kwargs):
                    asked = command if host == HOSTS["node-a"] else command.replace("/dev/sdb", "/dev/sdx")
                    return replace(await answer(asked, host, **kwargs), command=command)

                pair.reaches[shared] = "node-b"
                pair.service._run_ssh_command = ssh  # type: ignore[method-assign]
                await self.read(pair, "node-a")
                summary = await pair.service.get_slot_smart_summary(1, selected_enclosure_id="node-a")
                self.assertEqual(summary.power_on_hours, hours)
                self.assertEqual("SMART data not used" in (summary.message or ""), hours is None)

    async def test_nobody_is_asked_when_only_other_nodes_have_an_address(self) -> None:
        pair = self.pair()
        await self.read(pair)
        slot = (await pair.service.get_snapshot()).slots[1]
        slot.raw_status["quantastor_reported_by_system_ids"] = ["node-c"]
        self.assertIsNone(pair.service._build_quantastor_preferred_hosts(slot))
        pair.ssh_log.clear()
        await pair.service.get_slot_smart_summary(1)
        self.assertEqual(pair.smart_hosts(), [])

    async def test_disputed_assignment_in_a_saved_chassis_uses_its_own_disk_and_node(self):
        from app.models.domain import ManualMapping

        pair = self.pair(views=(CHASSIS,))
        service = pair.service
        service.mapping_store.save_mapping(ManualMapping(
            system_id=service.system.id, enclosure_id="node-a", slot=0, serial=serial(1)))
        for row in pair.rows["physicalDiskEnum"]:
            own = row["storageSystemId"] == "node-a" and row["serialNumber"] == serial(0)
            row.update(smartHealthTest="PASSED", ssdLifeLeft=91 if own else 12)
        snapshot = await self.read(pair, "node-a")
        self.assertEqual(snapshot.slots[0].raw_status["saved_assignment"]["serial"], serial(1))
        await self.read(pair, "node-b")
        runtime = await service.get_storage_view_runtime(selected_enclosure_id="node-b")
        view = next(item for item in runtime.views if item.id == CHASSIS.id)
        self.assertEqual(view.slots[0].serial, serial(0))
        smart = await service.get_storage_view_slot_smart_summary(view.id, 0, selected_enclosure_id="node-b")
        self.assertEqual(smart.endurance_remaining_percent, 91)
        self.assertEqual(await service.resolve_storage_view_slot_history_target(
            view.id, 0, selected_enclosure_id="node-b"), (0, "node-a"))

    async def test_smart_export_and_history_use_the_node_of_the_view(self) -> None:
        for page in ("node-a", "node-b"):
            for ssh in (False, True):
                with self.subTest(page=page, ssh=ssh):
                    pair = self.pair(ssh=ssh, views=(CHASSIS,))
                    for row in pair.rows["physicalDiskEnum"]:
                        row.update(smartHealthTest="PASSED", ssdLifeLeft=91 if row["storageSystemId"] == "node-a" else 12)
                    service = pair.service
                    await self.read(pair, page)
                    runtime = await service.get_storage_view_runtime(selected_enclosure_id=page)
                    view = next(view for view in runtime.views if view.id == CHASSIS.id)
                    self.assertEqual(view.backing_enclosure_id, "node-a")
                    pair.ssh_log.clear()

                    one = await service.get_storage_view_slot_smart_summary(view.id, 0, selected_enclosure_id=page)
                    batch = await service.get_storage_view_slot_smart_summaries(
                        view.id, [0, 1, 2], selected_enclosure_id=page,
                    )
                    self.assertEqual(
                        [item.endurance_remaining_percent for item in (one, *(entry.summary for entry in batch))], [91] * 4,
                    )
                    self.assertEqual(pair.smart_hosts(), [HOSTS["node-a"]] if ssh else [])
                    snapshot = await service.get_snapshot(selected_enclosure_id=page)
                    occupied = [slot for slot in view.slots if slot.occupied]
                    preview = await service.cached_storage_view_export_smart(view, occupied, snapshot)
                    self.assertEqual(
                        {bay: item["endurance_remaining_percent"] for bay, item in preview.items()},
                        {"0": 91, "1": 91, "2": 91},
                    )
                    self.assertEqual(
                        await service.resolve_storage_view_slot_history_target(view.id, 0, selected_enclosure_id=page),
                        (0, "node-a"),
                    )

    async def test_no_node_is_asked_for_a_disk_it_did_not_report(self) -> None:
        for page in ("node-a", "node-b"):
            for down in (None, "node-a", "node-b"):
                with self.subTest(page=page, down=down):
                    pair = self.pair(views=(CHASSIS,))
                    # Disk 1 is in node A's list only.
                    for request in ("physicalDiskEnum", "hwDiskEnum"):
                        pair.rows[request] = [
                            row for row in pair.rows[request]
                            if (row["storageSystemId"], row["serialNumber"]) != ("node-b", serial(1))
                        ]
                    if down:
                        pair.node_state[HOSTS[down]] = "down"
                    await self.read(pair, page)
                    pair.ssh_log.clear()
                    summary = await pair.service.get_storage_view_slot_smart_summary(
                        CHASSIS.id, 1, selected_enclosure_id=page,
                    )
                    self.assertEqual(pair.smart_hosts(), [HOSTS["node-a"]])
                    self.assertEqual(summary.power_on_hours, None if down == "node-a" else 101)


if __name__ == "__main__":
    unittest.main()
