from __future__ import annotations

import asyncio
import importlib
import json
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

from app import main as app_main
from app import perf
from app import route_support
from app import routes as app_routes
from app.config import Settings
from app.models.domain import InventorySnapshot
from app.services import history_backend as history_backend_module
from app.services import history_status
from app.services.history_backend import HISTORY_BACKEND_DEGRADED_DETAIL
from app.services.history_backend import HistoryBackendBusyError
from history_service import operation_bounds, refresh_auth


class SlotHistoryRouteTests(unittest.TestCase):
    def test_lookup_permit_precedes_every_source_and_outlives_cleanup(self) -> None:
        import sqlite3
        import threading
        from contextlib import closing, contextmanager

        from history_service import disk_history

        current = dict(present=True, serial="SANITIZED-LIMIT", logical_unit_id="5" + "b" * 15,
                       disk_identity_key="sanitized-limit|gptid|a")
        gate = threading.BoundedSemaphore(1)
        entered = []

        @contextmanager
        def source(fail):
            entered.append(True)
            if fail:
                raise OSError("optional source disappeared")
            with closing(sqlite3.connect(":memory:")) as db:
                try:
                    yield db
                finally:
                    self.assertFalse(gate.acquire(blocking=False))

        def lookup(*sources):
            baseline = {"events": [1]}
            disk_history.add_previous(baseline, current, {"temperature_c": 1}, None, sources)
            self.assertEqual(baseline, {"events": [1]})

        with patch.object(disk_history, "_LOOKUPS", gate):
            with gate:
                lookup(source(True))
                self.assertFalse(entered)
            lookup(source(False), source(True))
            with patch.object(disk_history, "_previous", return_value=[]):
                lookup(source(False))
            lookup(source(False))  # SQLite error in an admitted lookup.
            self.assertEqual(len(entered), 4)
            self.assertTrue(gate.acquire(blocking=False))
            gate.release()

    def test_live_bundle_adds_prior_readings_or_preserves_the_original(self) -> None:
        import tempfile

        from history_service import main as history
        from history_service.domain import MetricSample, SlotStateRecord
        from history_service.store import HistoryStore

        with tempfile.TemporaryDirectory() as directory:
            store = HistoryStore(str(Path(directory) / "history.db"))
            serial, lun = "SANITIZED-MOVE", "5" + "c" * 15
            current = SlotStateRecord.from_snapshot_slot({"selected_system_id": "new"}, {
                "slot": 0, "present": True, "serial": serial, "logical_unit_id": lun,
                "gptid": "part", "persistent_id_label": "PARTUUID",
            })
            store.upsert_slot_state(current, "2026-01-03T00:00:00+00:00")
            store.insert_metric_samples([
                MetricSample(f"2026-01-0{day}T00:00:00+00:00", system, None, "", None, None, 0, "0",
                             "temperature_c", day, None, None, serial, None, None,
                             gptid=value, persistent_id_label=label, logical_unit_id=lun)
                for day, system, label, value in ((1, "old", "GPTID", "gptid/part"), (2, "new", "PARTUUID", "part"))
            ])

            def bundle():
                with patch.object(history, "store", store):
                    return asyncio.run(history.slot_history_bundle(0, "new", None, None, 12))

            moved = bundle()
            self.assertEqual([p["value"] for p in moved["metrics"]["temperature_c"]], [2, 1])
            self.assertTrue(moved["disk_history"]["followed"])
            with patch("history_service.disk_history.DRIVE_SECONDS", 0):
                fallback = bundle()
            self.assertNotIn("unverified", fallback["disk_history"])
            self.assertEqual([p["value"] for p in fallback["metrics"]["temperature_c"]], [2])
            from dataclasses import replace
            store.upsert_slot_state(replace(current, logical_unit_id=None), "2026-01-04T00:00:00+00:00")
            self.assertEqual(json.dumps(bundle()), json.dumps(fallback))

    def test_history_follows_one_disk_and_never_joins_two(self) -> None:
        import sqlite3
        import tempfile
        from contextlib import closing

        from app.services.inventory_records import resolve_persistent_id
        from history_service.domain import MetricSample, SlotStateRecord
        from history_service.segment_reader import SegmentedHistoryReader
        from history_service.store import HistoryStore

        serial, lun, other, eui = "SANITIZED-ONE", "5" + "c" * 15, "5" + "d" * 15, "00aabb" + "c" * 10
        gptid, partuuid = ("gptid/part-a", lun), ("/dev/disk/by-partuuid/part-b", lun)
        dumb, zeros = "{serial}" + serial, "0" * 14
        cases = {  # The disk's ID and LUN before and after, and whether it is the same disk.
            "other pool": (gptid, ("gptid/part-b", lun), True),
            "no pool": (gptid, ("{serial_lunid}" + serial + "_" + lun, lun), True),
            "CORE to SCALE": (gptid, partuuid, True),
            "same partition imported": (gptid, ("/dev/disk/by-partuuid/part-a", lun), True),
            "WWN link": (gptid, ("/dev/disk/by-id/wwn-0x" + lun, None), True),
            "lsblk WWN": (("0x" + lun, None), partuuid, True),
            "NVMe": (("gptid/part-a", eui), ("eui." + eui, None), True),
            "StorCLI": ((serial, "naa." + lun), (serial, "naa." + lun), True),
            "other LUN": (gptid, ("gptid/part-b", other), False),
            "StorCLI, other LUN": ((serial, "naa." + lun), (serial, "naa." + other), False),
            "LUN missing": (("gptid/part-a", None), partuuid, False),
            "only a serial number": ((dumb, None), (dumb, None), False),
            "link with only a serial number": (*[("/dev/disk/by-id/usb-Disk_" + serial, None)] * 2, False),
            "ESXi name with only a serial number": (*[("t10.ATA_____Disk_____" + serial, None)] * 2, False),
            "blank LUN": (("gptid/part-a", "50" + zeros), ("gptid/part-b", "50" + zeros), False),
            "blank EUI": (*[("eui.01" + zeros, None)] * 2, False),
            "blank lsblk WWN": (*[("0x50" + zeros, None)] * 2, False),
            "WWN made up by the host": (*[("/dev/disk/by-id/wwn-0x3" + "c" * 15, None)] * 2, False),
            "device name": (("/dev/sdb", "3" + lun), ("/dev/sdb", "3" + lun), True),
            "device name, other LUN": (("/dev/sdb", "3" + lun), ("/dev/sdb", "3" + other), False),
        }
        runs = [(name, *case, "empty") for name, case in cases.items()]
        # An unread bay keeps its last disk. Two bays read in one pass are two disks, also after one of them was pulled.
        runs += [("old bay unread", gptid, partuuid, True, "unread"), ("twins", gptid, partuuid, False, "present"),
                 ("twins with one ID", *[("0x" + lun, None)] * 2, False, "present"),
                 ("twin pulled", gptid, partuuid, False, "pulled"),
                 ("StorCLI, only summaries left", *[(serial, "naa." + lun)] * 2, True, "summaries")]
        for name, before, after, same, old_bay in runs:
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                store = HistoryStore(str(Path(directory) / "history.db"))
                for slot, (identifier, lunid) in enumerate((before, after)):
                    value, label = resolve_persistent_id(identifier)
                    if slot or old_bay in ("present", "unread"):
                        store.upsert_slot_state(SlotStateRecord.from_snapshot_slot({"selected_system_id": "s"}, {
                            "slot": slot, "present": True, "serial": serial, "logical_unit_id": lunid, "gptid": value,
                            "persistent_id_label": label, "state": "unknown" if old_bay == "unread" and not slot else "healthy",
                        }), "2026-01-04T00:00:00+00:00")
                    if old_bay == "summaries" and not slot:
                        with closing(sqlite3.connect(store.file_path)) as db, db:
                            db.executemany("""INSERT INTO metric_rollups(bucket_start,bucket_seconds,system_id,enclosure_key,slot,
                                slot_label,metric_name,sample_count,value_sum,value_min,value_max,last_value,last_observed_at,
                                serial,disk_identity_key,logical_unit_id)
                                SELECT ?,86400,'s','',0,'0','temperature_c',1,?,?,?,?,?,?,?,?""", [
                                (stamp := f"2026-01-0{day}T00:00:00+00:00", day, day, day, day, stamp, serial,
                                 f"{serial}|unknown|{value}".lower(), lunid) for day in (1, 2)])
                        continue
                    days = (3, 4) if slot else (1, 2, 3) if old_bay in ("present", "pulled") else (1, 2)
                    store.insert_metric_samples([
                        MetricSample(f"2026-01-0{day}T00:00:00+00:00", "s", None, "", None, None, slot, str(slot),
                                     "temperature_c", day, None, None, serial, None, None, gptid=value,
                                     persistent_id_label=label, logical_unit_id=lunid) for day in days
                    ])
                for reader in (store, SegmentedHistoryReader(hot_path=store.file_path, segment_paths=[])):
                    found = reader.get_slot_history_bundle("s", None, 1, metric_limits={"temperature_c": 9})
                    self.assertEqual([p["value"] for p in found["metrics"]["temperature_c"]], [4, 3, 2, 1] if same else [4, 3])
                    self.assertEqual(found["disk_history"]["followed"], same)

    def _route(self, path: str):
        return next(route for route in app_main.app.routes if getattr(route, "path", None) == path)

    def test_history_status_route_reprojects_backend_result(self) -> None:
        route = self._route("/api/history/status")
        backend_payload = {
            "configured": True,
            "available": True,
            "detail": None,
            "counts": {"tracked_slots": 12},
            "scopes": [{"system_id": "synthetic-system"}],
            "collector": {
                "collector_running": True,
                "last_success_at": "2026-09-06T10:00:00+00:00",
                "last_completed_at": "2026-09-06T09:59:00+00:00",
                "last_error": "status-leak-ZXQ9 raw backend failure",
                "source_base_url": "https://collector.status-leak-ZXQ9.example.test",
                "sqlite_path": "/synthetic/private/status-leak-ZXQ9/history.db",
                "collection_stage_timings": [{"error": "status-leak-ZXQ9"}],
                "future_internal_metadata": "status-leak-ZXQ9",
            },
        }
        history_backend = Mock()
        history_backend.get_status = AsyncMock(return_value=backend_payload)

        with patch.object(app_routes, "get_history_backend", return_value=history_backend):
            response = asyncio.run(route.endpoint())

        payload = json.loads(response.body)
        self.assertEqual(
            payload,
            {
                "configured": True,
                "available": True,
                "detail": None,
                "counts": {"tracked_slots": 12},
                "scopes": [{"system_id": "synthetic-system"}],
                "collector": {
                    "collector_running": True,
                    "last_success_at": "2026-09-06T10:00:00+00:00",
                    "last_completed_at": "2026-09-06T09:59:00+00:00",
                    "last_error": HISTORY_BACKEND_DEGRADED_DETAIL,
                },
            },
        )
        self.assertNotIn("status-leak-ZXQ9", response.body.decode())

    def test_slot_history_resolves_the_default_system_when_system_id_is_omitted(self) -> None:
        route = self._route("/api/slots/{slot}/history")
        service = Mock()
        service.system = SimpleNamespace(id="system-a", truenas=SimpleNamespace(platform="core"))
        service.get_snapshot = AsyncMock(
            return_value=InventorySnapshot(
                slots=[],
                layout_slot_count=60,
                selected_enclosure_id="enc-a",
                refresh_interval_seconds=30,
            )
        )
        registry = Mock()
        registry.get_service.return_value = service
        backend_payload = {"configured": True, "available": True, "slot": 5, "metrics": {}}
        history_backend = Mock()
        history_backend.get_slot_history = AsyncMock(return_value=backend_payload)

        with (
            patch.object(app_routes, "get_settings", return_value=Settings()),
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "get_history_backend", return_value=history_backend),
        ):
            response = asyncio.run(
                route.endpoint(slot=5, system_id=None, enclosure_id="enc-a", window_hours=24)
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            json.loads(response.body),
            {**backend_payload, "layout_bounds": "verified"},
        )
        registry.get_service.assert_called_once_with(None)
        history_backend.get_slot_history.assert_awaited_once_with(
            5,
            "system-a",
            "enc-a",
            window_hours=24,
        )


HISTORY_ENDPOINTS = (
    ("/api/storage-views/{view_id}/slots/{slot_index}/history", "GET", "get_storage_view_slot_history"),
    ("/api/history/status", "GET", "get_history_status"),
    ("/api/history/refresh", "POST", "refresh_history_proxy"),
    ("/api/history/scopes/bundle", "POST", "get_history_scopes_bundle"),
    ("/api/slots/{slot}/history", "GET", "get_slot_history"),
    ("/api/history/scope", "GET", "get_history_scope"),
    ("/api/storage-views/{view_id}/history", "GET", "get_storage_view_history"),
)


class HistoryRoutesModuleTests(unittest.TestCase):
    """The history endpoints live in app.history_routes behind app.routes."""

    def _history_route(self, path: str):
        route = next(route for route in app_main.app.routes if getattr(route, "path", None) == path)
        self.assertEqual(route.endpoint.__module__, "app.history_routes")
        return route

    def test_history_routes_module_imports_without_the_routes_module(self) -> None:
        code = (
            "import json, sys\n"
            "import app.history_routes as module\n"
            "print(json.dumps([\n"
            "    'app.routes' in sys.modules,\n"
            "    'app.main' in sys.modules,\n"
            "    callable(getattr(module, 'add_storage_view_slot_history_route', None)),\n"
            "    callable(getattr(module, 'add_history_routes', None)),\n"
            "]))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [False, False, True, True])

    def test_routes_module_keeps_the_names_the_history_endpoints_read(self) -> None:
        history_routes = importlib.import_module("app.history_routes")
        self.assertIs(app_routes.add_history_routes, history_routes.add_history_routes)
        self.assertIs(
            app_routes.add_storage_view_slot_history_route,
            history_routes.add_storage_view_slot_history_route,
        )
        reexports = {
            "get_history_backend": (route_support, "get_history_backend"),
            "get_inventory_registry": (route_support, "get_inventory_registry"),
            "ensure_read_slot_bounds": (route_support, "ensure_read_slot_bounds"),
            "resolve_read_layout_slots": (route_support, "resolve_read_layout_slots"),
            "check_slot_bounds": (route_support, "check_slot_bounds"),
            "require_read_ui_mutation_authorization": (route_support, "require_read_ui_mutation_authorization"),
            "HistoryRefreshProxyRequest": (route_support, "HistoryRefreshProxyRequest"),
            "HistoryScopeProxyRequest": (route_support, "HistoryScopeProxyRequest"),
            "HistoryScopesProxyRequest": (route_support, "HistoryScopesProxyRequest"),
            "add_perf_metadata": (perf, "add_perf_metadata"),
            "project_public_collector_status": (history_status, "project_public_collector_status"),
            "HISTORY_BACKEND_DEGRADED_DETAIL": (history_backend_module, "HISTORY_BACKEND_DEGRADED_DETAIL"),
            "build_history_read_plan": (operation_bounds, "build_history_read_plan"),
            "ALLOWED_HISTORY_METRICS": (operation_bounds, "ALLOWED_HISTORY_METRICS"),
            "MAX_TARGETS": (operation_bounds, "MAX_TARGETS"),
            "read_limited_request_body": (refresh_auth, "read_limited_request_body"),
        }
        for name, (module, source_name) in reexports.items():
            with self.subTest(name=name):
                self.assertIs(getattr(app_routes, name), getattr(module, source_name))
        for name in (
            "_history_read_busy_response",
            "_is_json_media_type",
            "_read_failure_http_exception",
        ):
            with self.subTest(name=name):
                self.assertEqual(getattr(app_routes, name).__module__, "app.routes")
        self.assertEqual(app_routes.MAX_HISTORY_SCOPES_REQUEST_BYTES, 64 * 1024)
        self.assertEqual(
            app_routes.STORAGE_VIEW_HISTORY_FAILURE_DETAIL,
            "Storage view data could not be loaded.",
        )

    def test_build_router_registers_the_history_endpoints_from_their_module(self) -> None:
        router = app_routes.build_router()
        moved = [
            (route.path, method, route.name)
            for route in router.routes
            if route.endpoint.__module__ == "app.history_routes"
            for method in sorted(route.methods)
        ]
        self.assertEqual(moved, list(HISTORY_ENDPOINTS))

    def test_a_replaced_routes_helper_reaches_the_moved_endpoint(self) -> None:
        # Call-time lookup through app.routes: a private helper replaced there
        # is the one the moved endpoint answers with.
        route = self._history_route("/api/history/scope")
        service = Mock()
        service.system = SimpleNamespace(id="synthetic", truenas=SimpleNamespace(platform="core"))
        registry = Mock()
        registry.get_service.return_value = service
        backend = Mock()
        backend.get_scope_history = AsyncMock(side_effect=HistoryBackendBusyError())
        sentinel = object()
        with (
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "resolve_read_layout_slots", AsyncMock(return_value=(None, "unavailable"))),
            patch.object(app_routes, "get_history_backend", return_value=backend),
            patch.object(app_routes, "_history_read_busy_response", return_value=sentinel) as busy,
        ):
            response = asyncio.run(
                route.endpoint(
                    system_id=None,
                    enclosure_id="front",
                    slots=[0],
                    window_hours=24,
                    metrics=["temperature_c"],
                    event_limit=0,
                    metric_limit=24,
                )
            )
        self.assertIs(response, sentinel)
        busy.assert_called_once_with()

    def test_a_replaced_routes_constant_reaches_the_moved_endpoint(self) -> None:
        # Call-time lookup through app.routes also covers module constants.
        route = self._history_route("/api/history/scope")
        registry = Mock()
        with (
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "MAX_TARGETS", 1),
            self.assertRaises(HTTPException) as raised,
        ):
            asyncio.run(
                route.endpoint(
                    system_id=None,
                    enclosure_id="front",
                    slots=[0, 1],
                    window_hours=24,
                    metrics=["temperature_c"],
                    event_limit=0,
                    metric_limit=24,
                )
            )
        self.assertEqual(raised.exception.status_code, 413)
        self.assertEqual(
            raised.exception.detail,
            "History can be requested for at most 1 slots at a time; 2 requested.",
        )
        registry.get_service.assert_not_called()

    def test_a_replaced_routes_dependency_reaches_the_moved_route_at_build_time(self) -> None:
        # Registration-time lookup through app.routes: the mutation guard is
        # read from app.routes when build_router runs, as it was before.
        def replacement_guard() -> None:
            return None

        with patch.object(app_routes, "require_read_ui_mutation_authorization", replacement_guard):
            router = app_routes.build_router()
        route = next(route for route in router.routes if route.path == "/api/history/refresh")
        self.assertEqual(route.endpoint.__module__, "app.history_routes")
        self.assertEqual(
            [dependency.dependency for dependency in route.dependencies],
            [replacement_guard],
        )


if __name__ == "__main__":
    unittest.main()
