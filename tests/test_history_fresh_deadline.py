"""Fresh SMART and forced enumeration reads get their own deadline (#1168).

The fake urllib opener below stands in for a main UI that answers after a set
number of (simulated) seconds: it raises ``TimeoutError`` when the caller's
socket timeout is shorter than that latency, as ``urllib`` does, and returns
the payload otherwise. No real sleeping and no network.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from pydantic import ValidationError

from app.config import (
    SSHConfig,
    Settings,
    StorageViewBindingConfig,
    StorageViewConfig,
    SystemConfig,
    TrueNASConfig,
)
from app.services.inventory_snapshot_reads import inventory_reply
from app.services.truenas_ws import TrueNASAPIError, TrueNASRawData
from history_service.collector import HistoryCollector, ScopeSnapshot
from history_service.config import ENV_OVERRIDES, HistorySettings
from history_service.diagnostics import HistorySourceError
from history_service.store import HistoryStore
from tests.inventory_fixtures import build_inventory_service

LARGE_CORE_FRESH_SMART_SECONDS = 78.5  # observed worst case on a 51-bay CORE system


class _SlowMainUI:
    """Answers each request after ``latency(path, query)`` simulated seconds."""

    def __init__(self, latency: float | dict[str, float]) -> None:
        self._latency = latency
        self.requests: list[tuple[str, dict[str, list[str]], float | None]] = []

    def __call__(self, request, timeout=None):  # noqa: ANN001 - urllib signature
        parsed = urllib.parse.urlsplit(request.full_url)
        query = urllib.parse.parse_qs(parsed.query)
        self.requests.append((parsed.path, query, timeout))
        if isinstance(self._latency, dict):
            latency = self._latency.get(parsed.path, 0.1)
        else:
            latency = self._latency
        if timeout is not None and latency > timeout:
            raise TimeoutError("timed out")
        if parsed.path.endswith("smart-batch"):
            slots = json.loads(request.data)["slots"]
            body = {"summaries": [{"slot": slot, "summary": {"available": True}} for slot in slots]}
        elif parsed.path == "/api/storage-views":
            body = {"views": []}
        else:
            body = {"systems": [], "slots": []}
        return urllib.response.addinfourl(io.BytesIO(json.dumps(body).encode("utf-8")), {}, request.full_url)


def _collector(**settings: Any) -> HistoryCollector:
    return HistoryCollector(HistorySettings(source_base_url="http://enclosure-ui:8000", **settings), Mock())


def _scope(enclosure_id: str = "enc-a") -> ScopeSnapshot:
    return ScopeSnapshot(
        system_id="core-a",
        system_label="Example CORE",
        enclosure_id=enclosure_id,
        enclosure_label="Front",
        snapshot={"slots": []},
    )


class FreshDeadlineSettingsTests(unittest.TestCase):
    def test_default_fresh_deadline_covers_the_observed_large_core_worst_case(self) -> None:
        settings = HistorySettings()
        self.assertEqual(settings.fresh_request_timeout_seconds, 120)
        self.assertGreater(settings.fresh_request_timeout_seconds, LARGE_CORE_FRESH_SMART_SECONDS)
        # The generic deadline is unchanged.
        self.assertEqual(settings.request_timeout_seconds, 45)

    def test_fresh_deadline_has_an_env_override(self) -> None:
        self.assertEqual(ENV_OVERRIDES.get("HISTORY_FRESH_REQUEST_TIMEOUT_SECONDS"), "fresh_request_timeout_seconds")

    def test_fresh_deadline_is_bounded_with_a_floor(self) -> None:
        self.assertEqual(HistorySettings(fresh_request_timeout_seconds=60).fresh_request_timeout_seconds, 60)
        self.assertEqual(HistorySettings(fresh_request_timeout_seconds=900).fresh_request_timeout_seconds, 900)
        for value in (20, 59, 901):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                HistorySettings(fresh_request_timeout_seconds=value)

    def test_env_example_and_compose_ship_the_fresh_deadline(self) -> None:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, ".env.example"), encoding="utf-8") as handle:
            self.assertIn("HISTORY_FRESH_REQUEST_TIMEOUT_SECONDS=120", handle.read())
        for name in ("docker-compose.yml", "docker-compose.dev.yml"):
            with self.subTest(file=name), open(os.path.join(root, name), encoding="utf-8") as handle:
                self.assertIn(
                    "HISTORY_FRESH_REQUEST_TIMEOUT_SECONDS: ${HISTORY_FRESH_REQUEST_TIMEOUT_SECONDS:-120}",
                    handle.read(),
                )


class FreshSmartDeadlineTests(unittest.TestCase):
    def _fetch(self, collector: HistoryCollector, ui: _SlowMainUI, *, force_fresh: bool, scope=None):
        with patch("urllib.request.OpenerDirector.open", side_effect=ui):
            return asyncio.run(collector._fetch_smart_summaries(scope or _scope(), [0, 1], force_fresh=force_fresh))

    def test_a_legacy_generic_timeout_does_not_cap_a_fresh_smart_batch(self) -> None:
        # Installs from before v0.17 still carry HISTORY_REQUEST_TIMEOUT_SECONDS=20.
        collector = _collector(request_timeout_seconds=20)
        ui = _SlowMainUI(LARGE_CORE_FRESH_SMART_SECONDS)

        summaries = self._fetch(collector, ui, force_fresh=True)

        self.assertEqual(sorted(summaries), [0, 1])
        self.assertEqual([timeout for _path, _query, timeout in ui.requests], [120])
        self.assertEqual(ui.requests[0][1].get("fresh"), ["true"])

    def test_a_fresh_smart_batch_past_the_deadline_gives_up_with_a_clear_error(self) -> None:
        collector = _collector(request_timeout_seconds=20)
        ui = _SlowMainUI(130)

        with self.assertRaises(HistorySourceError) as raised:
            self._fetch(collector, ui, force_fresh=True)

        self.assertEqual(raised.exception.kind, "source_timeout")
        self.assertIn("timed out after 120s", str(raised.exception))

    def test_a_larger_generic_timeout_still_raises_the_fresh_deadline(self) -> None:
        collector = _collector(request_timeout_seconds=300)
        ui = _SlowMainUI(200)

        self.assertEqual(sorted(self._fetch(collector, ui, force_fresh=True)), [0, 1])
        self.assertEqual(ui.requests[0][2], 300)

    def test_cached_smart_reads_keep_their_short_deadline(self) -> None:
        collector = _collector(request_timeout_seconds=20)
        ui = _SlowMainUI(1)

        self._fetch(collector, ui, force_fresh=False)

        self.assertEqual(ui.requests[0][2], 5)
        self.assertNotIn("fresh", ui.requests[0][1])


class FreshEnumerationDeadlineTests(unittest.TestCase):
    def test_forced_inventory_and_storage_view_reads_use_the_fresh_deadline(self) -> None:
        collector = _collector(request_timeout_seconds=20)
        ui = _SlowMainUI(60)

        with patch("urllib.request.OpenerDirector.open", side_effect=ui):
            asyncio.run(collector._fetch_inventory(force=True))
            asyncio.run(collector._fetch_inventory(system_id="core-a", force=True))
            asyncio.run(collector._fetch_storage_views(system_id="core-a", force=True))

        self.assertEqual([timeout for _path, _query, timeout in ui.requests], [120, 120, 120])
        self.assertTrue(all(query.get("force") == ["true"] for _path, query, _timeout in ui.requests))

    def test_unforced_enumeration_keeps_the_generic_deadline(self) -> None:
        collector = _collector(request_timeout_seconds=20)
        ui = _SlowMainUI(1)

        with patch("urllib.request.OpenerDirector.open", side_effect=ui):
            asyncio.run(collector._fetch_inventory(force=False))
            asyncio.run(collector._fetch_storage_views(system_id="core-a", force=False))

        self.assertEqual([timeout for _path, _query, timeout in ui.requests], [20, 20])


class AbandonedFreshReadTests(unittest.TestCase):
    """After a fresh read times out, the main UI is still working on it.

    The collector must not start a second fresh read for the same scope until
    that work can have finished (one more fresh deadline).
    """

    def test_no_second_fresh_smart_batch_for_a_scope_while_the_first_may_still_run(self) -> None:
        collector = _collector()
        ui = _SlowMainUI(500)
        clock = [1000.0]

        with (
            patch("urllib.request.OpenerDirector.open", side_effect=ui),
            patch("history_service.collector.time.monotonic", side_effect=lambda: clock[0]),
        ):
            with self.assertRaises(HistorySourceError):
                asyncio.run(collector._fetch_smart_summaries(_scope(), [0], force_fresh=True))
            self.assertEqual(len(ui.requests), 1)

            clock[0] += 60
            with self.assertRaises(HistorySourceError) as raised:
                asyncio.run(collector._fetch_smart_summaries(_scope(), [0], force_fresh=True))
            self.assertEqual(len(ui.requests), 1, "a duplicate fresh request was sent")
            self.assertIn("previous fresh read", str(raised.exception))
            self.assertIn("may still be running", str(raised.exception))

            # Another scope is not held back.
            with self.assertRaises(HistorySourceError):
                asyncio.run(collector._fetch_smart_summaries(_scope("enc-b"), [0], force_fresh=True))
            self.assertEqual(len(ui.requests), 2)

            # Cached reads for the held scope still go out.
            with self.assertRaises(HistorySourceError):
                asyncio.run(collector._fetch_smart_summaries(_scope(), [0], force_fresh=False))
            self.assertEqual(len(ui.requests), 3)

            # Once a whole fresh deadline has passed, the scope is read again.
            clock[0] += 61
            with self.assertRaises(HistorySourceError):
                asyncio.run(collector._fetch_smart_summaries(_scope(), [0], force_fresh=True))
            self.assertEqual(len(ui.requests), 4)

    def test_a_timed_out_forced_inventory_read_is_followed_by_a_cached_one(self) -> None:
        collector = _collector()
        clock = [1000.0]
        slow = _SlowMainUI(500)

        with (
            patch("urllib.request.OpenerDirector.open", side_effect=slow),
            patch("history_service.collector.time.monotonic", side_effect=lambda: clock[0]),
        ):
            with self.assertRaises(HistorySourceError):
                asyncio.run(collector._fetch_inventory(system_id="core-a", force=True))

        fast = _SlowMainUI(1)
        clock[0] += 30
        with (
            patch("urllib.request.OpenerDirector.open", side_effect=fast),
            patch("history_service.collector.time.monotonic", side_effect=lambda: clock[0]),
            self.assertLogs("history_service.collector", level="INFO") as logs,
        ):
            asyncio.run(collector._fetch_inventory(system_id="core-a", force=True))
            # A different system still gets its forced read.
            asyncio.run(collector._fetch_inventory(system_id="core-b", force=True))

        (path, query, timeout), (_path_b, query_b, timeout_b) = fast.requests
        self.assertEqual(path, "/api/inventory")
        self.assertNotIn("force", query)
        self.assertEqual(timeout, 45)
        self.assertEqual(query_b.get("force"), ["true"])
        self.assertEqual(timeout_b, 120)
        self.assertTrue(any("previous forced read" in line for line in logs.output))

    def test_a_successful_fresh_read_clears_the_hold(self) -> None:
        collector = _collector()
        clock = [1000.0]
        ui = _SlowMainUI({"/api/slots/smart-batch": 500})

        with (
            patch("urllib.request.OpenerDirector.open", side_effect=ui),
            patch("history_service.collector.time.monotonic", side_effect=lambda: clock[0]),
        ):
            with self.assertRaises(HistorySourceError):
                asyncio.run(collector._fetch_smart_summaries(_scope(), [0], force_fresh=True))
        clock[0] += 121
        fast = _SlowMainUI(1)
        with (
            patch("urllib.request.OpenerDirector.open", side_effect=fast),
            patch("history_service.collector.time.monotonic", side_effect=lambda: clock[0]),
        ):
            asyncio.run(collector._fetch_smart_summaries(_scope(), [0], force_fresh=True))
            asyncio.run(collector._fetch_smart_summaries(_scope(), [0], force_fresh=True))
        self.assertEqual(len(fast.requests), 2)


class ForcedRefreshAndParallelEnumerationTests(unittest.IsolatedAsyncioTestCase):
    async def test_multi_system_enumeration_bounds_concurrency_preserves_order_and_isolates_errors(self) -> None:
        collector = _collector()
        collector._max_concurrent_systems = 2
        system_ids = ("sys-1", "sys-2", "sys-3", "sys-4")
        at_capacity, release, last_system_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
        active = 0
        peak = 0
        calls: list[tuple[str, dict[str, Any]]] = []

        async def fetch(path, *, params, **kwargs):
            nonlocal active, peak
            calls.append((path, dict(params)))
            system_id = params.get("system_id")
            enclosure_id = params.get("enclosure_id")
            if path == "/api/storage-views":
                return {"views": []}
            if system_id is None:
                return {
                    "systems": [{"id": sid, "label": f"System {sid}"} for sid in system_ids],
                    "selected_system_id": "sys-1",
                    "selected_system_label": "System sys-1",
                    "selected_enclosure_id": "enc-1",
                    "selected_enclosure_label": "Shelf 1",
                    "enclosures": [{"id": "enc-1"}, {"id": "enc-2"}],
                    "slots": [{"slot": 0, "present": True, "serial": "SYNTH-sys-1-enc-1"}],
                }
            active += 1
            peak = max(peak, active)
            try:
                if active == 2:
                    at_capacity.set()
                await release.wait()
                # Force the first system to finish after a later one starts.
                if system_id == "sys-1":
                    await asyncio.wait_for(last_system_started.wait(), 2)
                elif system_id == "sys-4":
                    last_system_started.set()
                if system_id == "sys-3" and enclosure_id is None:
                    raise HistorySourceError.unreachable("Synthetic sys-3 unreachable")
                selected = enclosure_id or "enc-1"
                return {
                    "systems": [{"id": sid, "label": f"System {sid}"} for sid in system_ids],
                    "selected_system_id": system_id,
                    "selected_system_label": f"System {system_id}",
                    "selected_enclosure_id": selected,
                    "selected_enclosure_label": f"Shelf {selected}",
                    "enclosures": [{"id": "enc-1"}, {"id": "enc-2"}],
                    "slots": [{"slot": 0, "present": True, "serial": f"SYNTH-{system_id}-{selected}"}],
                }
            finally:
                active -= 1

        collector._fetch_json = fetch  # type: ignore[method-assign]

        enumeration = asyncio.create_task(collector._enumerate_scopes(force_inventory=True))
        try:
            await asyncio.wait_for(at_capacity.wait(), 2)
            self.assertEqual(active, 2)
        finally:
            release.set()
            scopes = await enumeration
        self.assertEqual(peak, 2)
        # Deterministic fleet ordering even with out-of-order completion and isolated sys-3 failure.
        self.assertEqual(
            [(scope.system_id, scope.enclosure_id) for scope in scopes],
            [
                ("sys-1", "enc-1"),
                ("sys-1", "enc-2"),
                ("sys-2", "enc-1"),
                ("sys-2", "enc-2"),
                ("sys-4", "enc-1"),
                ("sys-4", "enc-2"),
            ],
        )
        self.assertFalse(collector._scope_enumeration_complete)
        self.assertEqual([entry["system_id"] for entry in collector._unreadable_scopes], ["sys-3"])
        # Exactly 1 full source-refresh force=True (without reuse_sources) per system (root for sys-1,
        # plus sys-2, sys-3, sys-4); siblings and storage views reuse sources.
        full_forced = [params for _path, params in calls if params.get("force") == "true" and not params.get("reuse_sources")]
        self.assertEqual(len(full_forced), 4)
        self.assertTrue(all(params.get("enclosure_id") is None for params in full_forced))
        storage_view_calls = [params for path, params in calls if path == "/api/storage-views"]
        self.assertTrue(all(params.get("force") == "true" and params.get("reuse_sources") == "true" for params in storage_view_calls))

    async def test_root_timeout_hold_does_not_reuse_cached_root_as_fresh_forced_pass(self) -> None:
        collector = _collector()
        clock = [1000.0]
        calls: list[tuple[str, dict[str, Any]]] = []
        timed_out_once = [False]

        def fake_fetch(path, params, method, body, headers, timeout):  # noqa: ANN001
            calls.append((path, dict(params)))
            # Pass 1: root forced read times out.
            if not timed_out_once[0]:
                timed_out_once[0] = True
                raise HistorySourceError.timeout("GET /api/inventory?force=true timed out", timeout_seconds=120)
            if path == "/api/inventory":
                system_id = params.get("system_id") or "core-a"
                enclosure_id = params.get("enclosure_id") or "enc-1"
                fresh_tag = "FRESH" if params.get("force") == "true" else "CACHED"
                return {
                    "systems": [{"id": "core-a", "label": "Archive CORE"}],
                    "selected_system_id": system_id,
                    "selected_system_label": "Archive CORE",
                    "selected_system_platform": "core",
                    "selected_enclosure_id": enclosure_id,
                    "selected_enclosure_label": f"Shelf {enclosure_id}",
                    "enclosures": [{"id": "enc-1", "label": "Shelf 1"}, {"id": "enc-2", "label": "Shelf 2"}],
                    "sources": {"api": {"enabled": True, "ok": True}},
                    "slots": [{"slot": 0, "present": True, "serial": f"SYNTH-{fresh_tag}-{enclosure_id}"}],
                }
            if path == "/api/storage-views":
                return {"system_label": "Archive CORE", "views": []}
            raise AssertionError(f"Unexpected path: {path}")

        with (
            patch.object(collector, "_fetch_json_sync", side_effect=fake_fetch),
            patch("history_service.collector.time.monotonic", side_effect=lambda: clock[0]),
        ):
            with self.assertRaises(HistorySourceError):
                await collector._enumerate_scopes(force_inventory=True)

            # 30s later: root forced read is still in timeout hold, so root falls back to cached.
            clock[0] += 30
            calls.clear()
            scopes = await collector._enumerate_scopes(force_inventory=True)

        # Root read fell back to cached, so core-a MUST NOT reuse root_snapshot as a forced pass:
        # it issues an explicit system_id=core-a&force=true read and gets the fresh serial.
        self.assertEqual(calls[0], ("/api/inventory", {}))
        self.assertEqual(calls[1], ("/api/inventory", {"system_id": "core-a", "force": "true"}))
        self.assertEqual(
            calls[2],
            ("/api/inventory", {"system_id": "core-a", "enclosure_id": "enc-2", "force": "true", "reuse_sources": "true"}),
        )
        self.assertEqual(
            calls[3],
            ("/api/storage-views", {"system_id": "core-a", "force": "true", "reuse_sources": "true"}),
        )
        self.assertEqual(scopes[0].snapshot["slots"][0]["serial"], "SYNTH-FRESH-enc-1")
        self.assertEqual(scopes[1].snapshot["slots"][0]["serial"], "SYNTH-FRESH-enc-2")

    async def test_system_timeout_hold_keeps_siblings_and_storage_views_unforced(self) -> None:
        collector = _collector()
        clock = [2000.0]
        calls: list[tuple[str, dict[str, Any]]] = []

        def fake_fetch(path, params, method, body, headers, timeout):  # noqa: ANN001
            calls.append((path, dict(params)))
            if path == "/api/inventory":
                if params.get("force") == "true" and not params.get("enclosure_id"):
                    raise HistorySourceError.timeout("forced inventory timed out", timeout_seconds=120)
                system_id = params.get("system_id") or "core-a"
                enclosure_id = params.get("enclosure_id") or "enc-1"
                return {
                    "systems": [{"id": "core-a", "label": "Archive CORE"}],
                    "selected_system_id": system_id,
                    "selected_system_label": "Archive CORE",
                    "selected_system_platform": "core",
                    "selected_enclosure_id": enclosure_id,
                    "selected_enclosure_label": f"Shelf {enclosure_id}",
                    "enclosures": [{"id": "enc-1"}, {"id": "enc-2"}],
                    "sources": {"api": {"enabled": True, "ok": True}},
                    "slots": [{"slot": 0, "present": True, "serial": f"SYNTH-CACHED-{enclosure_id}"}],
                }
            return {"system_label": "Archive CORE", "views": []}

        with (
            patch.object(collector, "_fetch_json_sync", side_effect=fake_fetch),
            patch("history_service.collector.time.monotonic", side_effect=lambda: clock[0]),
        ):
            # Trigger timeout holds for both root and system core-a.
            with self.assertRaises(HistorySourceError):
                await collector._fetch_inventory(force=True)
            with self.assertRaises(HistorySourceError):
                await collector._fetch_inventory(system_id="core-a", force=True)

            clock[0] += 30
            calls.clear()
            scopes = await collector._enumerate_scopes(force_inventory=True)

        self.assertEqual([(s.system_id, s.enclosure_id) for s in scopes], [("core-a", "enc-1"), ("core-a", "enc-2")])
        self.assertEqual(
            calls,
            [
                ("/api/inventory", {}),
                ("/api/inventory", {"system_id": "core-a"}),
                ("/api/inventory", {"system_id": "core-a", "enclosure_id": "enc-2"}),
                ("/api/storage-views", {"system_id": "core-a"}),
            ],
        )

    async def test_two_shelf_core_forced_pass_rebuilds_sibling_and_storage_view_from_current_source_and_guards_failed_primary(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = Settings()
            settings.app.snapshot_cache_ttl_seconds = 60
            settings.app.source_bundle_cache_ttl_seconds = 60
            system = SystemConfig(
                id="core-a",
                label="Archive CORE",
                truenas=TrueNASConfig(platform="core"),
                ssh=SSHConfig(enabled=False),
                storage_views=[
                    StorageViewConfig(
                        id="boot-doms",
                        label="Boot SATADOMs",
                        kind="boot_devices",
                        template_id="satadom-pair-2",
                        binding=StorageViewBindingConfig(
                            mode="pool",
                            pool_names=["boot-pool"],
                        ),
                    )
                ],
            )
            current_serial_b = ["SYNTH-B-PASS1"]
            current_serial_boot = ["SYNTH-BOOT-PASS1"]
            fail_api = [False]

            async def fetch_all(*_args: Any, **_kwargs: Any) -> TrueNASRawData:
                if fail_api[0]:
                    raise TrueNASAPIError("Synthetic TrueNAS API outage")
                return TrueNASRawData(
                    enclosures=[
                        {
                            "id": "shelf-a",
                            "name": "Shelf A",
                            "elements": [{"slot": 1, "descriptor": "Slot 1", "dev": "da0", "status": "OK"}],
                        },
                        {
                            "id": "shelf-b",
                            "name": "Shelf B",
                            "elements": [{"slot": 1, "descriptor": "Slot 1", "dev": "da1", "status": "OK"}],
                        },
                    ],
                    disks=[
                        {
                            "name": "da0",
                            "serial": "SYNTH-A-PASS1",
                            "size": 1000,
                            "enclosure": {"id": "shelf-a", "slot": 0},
                        },
                        {
                            "name": "da1",
                            "serial": current_serial_b[0],
                            "size": 1000,
                            "enclosure": {"id": "shelf-b", "slot": 0},
                        },
                        {
                            "name": "ada0",
                            "serial": current_serial_boot[0],
                            "size": 64000,
                            "pool": "boot-pool",
                        },
                    ],
                    pools=[],
                    disk_temperatures={},
                    smart_test_results=[],
                )

            api_client = AsyncMock()
            api_client.fetch_all.side_effect = fetch_all
            service = build_inventory_service(
                settings,
                system,
                api_client,
                AsyncMock(),
                temp_dir,
            )
            store = HistoryStore(str(Path(temp_dir) / "history.db"))
            collector = HistoryCollector(
                HistorySettings(
                    sqlite_path=str(Path(temp_dir) / "history.db"),
                    backup_dir=str(Path(temp_dir) / "backups"),
                    startup_grace_seconds=0,
                ),
                store,
            )

            async def route_fetch(path, *, params, **_kwargs):
                force = params.get("force") == "true"
                reuse_sources = params.get("reuse_sources") == "true"
                enclosure_id = params.get("enclosure_id")
                if path == "/api/inventory":
                    kwargs: dict[str, Any] = {
                        "force_refresh": force,
                        "selected_enclosure_id": enclosure_id,
                        "allow_stale_cache": not force,
                        "require_discovery": True,
                    }
                    if force and reuse_sources:
                        kwargs["force_source_refresh"] = False
                    # As the route does: the reply says when the latest read failed.
                    snapshot = inventory_reply(service, await service.get_snapshot(**kwargs))
                    payload = snapshot.model_dump(mode="json")
                    payload["systems"] = [{"id": "core-a", "label": "Archive CORE"}]
                    return payload
                if path == "/api/storage-views":
                    kwargs = {
                        "force_refresh": force,
                        "selected_enclosure_id": enclosure_id,
                        "require_discovery": True,
                    }
                    if force and reuse_sources:
                        kwargs["force_source_refresh"] = False
                    runtime = await service.get_storage_view_runtime(**kwargs)
                    return runtime.model_dump(mode="json")
                raise AssertionError(f"Unexpected path: {path}")

            collector._fetch_json = route_fetch  # type: ignore[method-assign]

            # Pass 1: warm both shelves and storage view with Pass 1 serials.
            pass1_scopes = await collector._enumerate_scopes(force_inventory=True)
            self.assertEqual(api_client.fetch_all.await_count, 1)
            by_id_1 = {scope.enclosure_id: scope for scope in pass1_scopes}
            self.assertEqual(by_id_1["shelf-b"].snapshot["slots"][0]["serial"], "SYNTH-B-PASS1")
            self.assertEqual(
                by_id_1["storage-view:boot-doms"].snapshot["slots"][0]["serial"],
                "SYNTH-BOOT-PASS1",
            )

            # Expire per-shelf cache (simulating normal 60s poll interval > 30s TTL) and swap disks.
            expired = datetime.now(timezone.utc) - timedelta(seconds=5)
            service._cache_until["shelf-a"] = expired
            service._cache_until["shelf-b"] = expired
            current_serial_b[0] = "SYNTH-B-PASS2"
            current_serial_boot[0] = "SYNTH-BOOT-PASS2"

            # Pass 2: forced enumeration refreshes TrueNAS API ONCE and MUST see Pass 2 serials on shelf B & storage view.
            pass2_scopes = await collector._enumerate_scopes(force_inventory=True)
            self.assertEqual(api_client.fetch_all.await_count, 2)
            by_id_2 = {scope.enclosure_id: scope for scope in pass2_scopes}
            self.assertEqual(by_id_2["shelf-b"].snapshot["slots"][0]["serial"], "SYNTH-B-PASS2")
            self.assertEqual(
                by_id_2["storage-view:boot-doms"].snapshot["slots"][0]["serial"],
                "SYNTH-BOOT-PASS2",
            )

            # Also verify unexpired per-shelf cache is rebuilt when disks swap again on Pass 3.
            current_serial_b[0] = "SYNTH-B-PASS3"
            current_serial_boot[0] = "SYNTH-BOOT-PASS3"
            pass3_scopes = await collector._enumerate_scopes(force_inventory=True)
            self.assertEqual(api_client.fetch_all.await_count, 3)
            by_id_3 = {scope.enclosure_id: scope for scope in pass3_scopes}
            self.assertEqual(by_id_3["shelf-b"].snapshot["slots"][0]["serial"], "SYNTH-B-PASS3")
            self.assertEqual(
                by_id_3["storage-view:boot-doms"].snapshot["slots"][0]["serial"],
                "SYNTH-BOOT-PASS3",
            )

            # Pass 4: primary TrueNAS API refresh fails -> shelf A is api_untrusted, and cached shelf B
            # MUST NOT remain eligible for history either in collector or in InventoryService reuse_sources reads!
            fail_api[0] = True
            pass4_scopes = await collector._enumerate_scopes(force_inventory=True)
            self.assertEqual(api_client.fetch_all.await_count, 4)
            self.assertEqual([scope.enclosure_id for scope in pass4_scopes], ["shelf-a"])
            self.assertEqual(collector._scope_skip_reason(pass4_scopes[0].snapshot), "api_untrusted")
            self.assertFalse(collector._scope_enumeration_complete)
            self.assertTrue(
                any(
                    entry["enclosure_id"] == "shelf-b" and entry["reason"] == "api_untrusted"
                    for entry in collector._unreadable_scopes
                )
            )
            # Even a direct InventoryService reuse-sources read of shelf B reflects the failed Pass 4 source bundle.
            direct_shelf_b = await service.get_snapshot(
                force_refresh=True,
                selected_enclosure_id="shelf-b",
                allow_stale_cache=False,
                force_source_refresh=False,
            )
            self.assertFalse(inventory_reply(service, direct_shelf_b).sources["api"].ok)
            self.assertEqual(api_client.fetch_all.await_count, 4)

    async def test_inventory_and_storage_views_routes_forward_reuse_sources_to_service(self) -> None:
        from app import main as app_main
        from app import routes as app_routes
        from app.models.domain import InventorySnapshot, StorageViewRuntimePayload

        snapshot = InventorySnapshot(slots=[], refresh_interval_seconds=30)
        runtime = StorageViewRuntimePayload(system_id="core-a", views=[])
        service = Mock()
        service.get_snapshot = AsyncMock(return_value=snapshot)
        service.get_storage_view_runtime = AsyncMock(return_value=runtime)
        registry = Mock()
        registry.get_service.return_value = service
        app = app_main.create_app()
        inv_route = next(r for r in app.routes if getattr(r, "path", None) == "/api/inventory")
        sv_route = next(r for r in app.routes if getattr(r, "path", None) == "/api/storage-views")
        from starlette.requests import Request

        request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "app": app})
        with (
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "runtime_warnings_for", return_value=[]),
            patch.object(app_routes, "live_write_policy", return_value=None),
        ):
            await inv_route.endpoint(
                request=request,
                force=True,
                reuse_sources=True,
                system_id="core-a",
                enclosure_id="shelf-b",
            )
            await sv_route.endpoint(
                request=request,
                force=True,
                reuse_sources=True,
                system_id="core-a",
            )
        service.get_snapshot.assert_awaited_once_with(
            force_refresh=True,
            selected_enclosure_id="shelf-b",
            allow_stale_cache=False,
            require_discovery=True,
            force_source_refresh=False,
        )
        service.get_storage_view_runtime.assert_awaited_once_with(
            force_refresh=True,
            selected_enclosure_id=None,
            require_discovery=True,
            force_source_refresh=False,
        )

    async def test_forced_pass_marks_incomplete_and_skips_timeout_held_sibling_and_storage_view(self) -> None:
        # Case A: healthy forced primary (shelf-a) + timeout hold on shelf-b alone.
        collector = _collector()
        clock = [3000.0]

        def fake_fetch_sibling_held(path, params, method, body, headers, timeout):  # noqa: ANN001
            if path == "/api/inventory":
                enclosure_id = params.get("enclosure_id") or "shelf-a"
                is_forced = params.get("force") == "true"
                if enclosure_id == "shelf-b" and is_forced:
                    raise HistorySourceError.timeout("shelf-b timed out", timeout_seconds=120)
                tag = "FRESH" if is_forced else "CACHED"
                return {
                    "systems": [{"id": "core-a", "label": "Archive CORE"}],
                    "selected_system_id": "core-a",
                    "selected_system_label": "Archive CORE",
                    "selected_system_platform": "core",
                    "selected_enclosure_id": enclosure_id,
                    "selected_enclosure_label": f"Shelf {enclosure_id}",
                    "enclosures": [
                        {"id": "shelf-a", "label": "Shelf A"},
                        {"id": "shelf-b", "label": "Shelf B"},
                    ],
                    "sources": {"api": {"enabled": True, "ok": True}},
                    "slots": [{"slot": 0, "present": True, "serial": f"SYNTH-{tag}-{enclosure_id}"}],
                }
            return {"system_label": "Archive CORE", "views": []}

        with (
            patch.object(collector, "_fetch_json_sync", side_effect=fake_fetch_sibling_held),
            patch("history_service.collector.time.monotonic", side_effect=lambda: clock[0]),
        ):
            # Trigger timeout hold on shelf-b alone.
            with self.assertRaises(HistorySourceError):
                await collector._fetch_inventory(system_id="core-a", enclosure_id="shelf-b", force=True)

            clock[0] += 30
            scopes = await collector._enumerate_scopes(force_inventory=True)

        self.assertFalse(collector._scope_enumeration_complete)
        self.assertEqual([(s.system_id, s.enclosure_id) for s in scopes], [("core-a", "shelf-a")])
        self.assertEqual(scopes[0].snapshot["slots"][0]["serial"], "SYNTH-FRESH-shelf-a")
        self.assertTrue(
            any(
                entry["system_id"] == "core-a"
                and entry["enclosure_id"] == "shelf-b"
                and entry["reason"] == "inventory_unavailable"
                for entry in collector._unreadable_scopes
            )
        )

        # Case B: healthy forced primary + sibling, with timeout hold on /api/storage-views alone.
        collector_sv = _collector()
        clock_sv = [4000.0]

        def fake_fetch_sv_held(path, params, method, body, headers, timeout):  # noqa: ANN001
            is_forced = params.get("force") == "true"
            if path == "/api/storage-views":
                if is_forced:
                    raise HistorySourceError.timeout("storage-views timed out", timeout_seconds=120)
                return {
                    "system_label": "Archive CORE",
                    "views": [
                        {
                            "id": "boot-doms",
                            "label": "Boot SATADOMs",
                            "source": "inventory_binding",
                            "backing_enclosure_id": "shelf-a",
                            "slots": [
                                {
                                    "slot_index": 0,
                                    "slot_label": "BOOT-0",
                                    "occupied": True,
                                    "state": "matched",
                                    "serial": "SYNTH-CACHED-BOOT",
                                }
                            ],
                        }
                    ],
                }
            enclosure_id = params.get("enclosure_id") or "shelf-a"
            return {
                "systems": [{"id": "core-a", "label": "Archive CORE"}],
                "selected_system_id": "core-a",
                "selected_system_label": "Archive CORE",
                "selected_system_platform": "core",
                "selected_enclosure_id": enclosure_id,
                "selected_enclosure_label": f"Shelf {enclosure_id}",
                "enclosures": [
                    {"id": "shelf-a", "label": "Shelf A"},
                    {"id": "shelf-b", "label": "Shelf B"},
                ],
                "sources": {"api": {"enabled": True, "ok": True}},
                "slots": [{"slot": 0, "present": True, "serial": f"SYNTH-FRESH-{enclosure_id}"}],
            }

        with (
            patch.object(collector_sv, "_fetch_json_sync", side_effect=fake_fetch_sv_held),
            patch("history_service.collector.time.monotonic", side_effect=lambda: clock_sv[0]),
        ):
            with self.assertRaises(HistorySourceError):
                await collector_sv._fetch_storage_views(system_id="core-a", force=True)

            clock_sv[0] += 30
            sv_scopes = await collector_sv._enumerate_scopes(force_inventory=True)

        self.assertFalse(collector_sv._scope_enumeration_complete)
        self.assertEqual(
            [(s.system_id, s.enclosure_id) for s in sv_scopes],
            [("core-a", "shelf-a"), ("core-a", "shelf-b")],
        )
        self.assertTrue(
            any(
                entry["system_id"] == "core-a" and entry["reason"] == "storage_views_unavailable"
                for entry in collector_sv._unreadable_scopes
            )
        )

    async def test_reuse_sources_falls_back_to_source_refresh_when_bundle_ttl_expires(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = Settings()
            settings.app.snapshot_cache_ttl_seconds = 60
            settings.app.source_bundle_cache_ttl_seconds = 60
            system = SystemConfig(
                id="core-a",
                label="Archive CORE",
                truenas=TrueNASConfig(platform="core"),
                ssh=SSHConfig(enabled=False),
            )
            current_serial_b = ["SYNTH-B-BEFORE-EXPIRY"]

            async def fetch_all(*_args: Any, **_kwargs: Any) -> TrueNASRawData:
                return TrueNASRawData(
                    enclosures=[
                        {
                            "id": "shelf-a",
                            "name": "Shelf A",
                            "elements": [{"slot": 1, "descriptor": "Slot 1", "dev": "da0", "status": "OK"}],
                        },
                        {
                            "id": "shelf-b",
                            "name": "Shelf B",
                            "elements": [{"slot": 1, "descriptor": "Slot 1", "dev": "da1", "status": "OK"}],
                        },
                    ],
                    disks=[
                        {
                            "name": "da0",
                            "serial": "SYNTH-A-1",
                            "size": 1000,
                            "enclosure": {"id": "shelf-a", "slot": 0},
                        },
                        {
                            "name": "da1",
                            "serial": current_serial_b[0],
                            "size": 1000,
                            "enclosure": {"id": "shelf-b", "slot": 0},
                        },
                    ],
                    pools=[],
                    disk_temperatures={},
                    smart_test_results=[],
                )

            api_client = AsyncMock()
            api_client.fetch_all.side_effect = fetch_all
            service = build_inventory_service(settings, system, api_client, AsyncMock(), temp_dir)

            # Primary forced read collects sources once.
            shelf_a = await service.get_snapshot(
                force_refresh=True,
                selected_enclosure_id="shelf-a",
                allow_stale_cache=False,
                require_discovery=True,
            )
            self.assertEqual(shelf_a.slots[0].serial, "SYNTH-A-1")
            self.assertEqual(api_client.fetch_all.await_count, 1)

            # Expire the source bundle TTL immediately before shelf B's reuse_sources read:
            # reuse_sources=true is TTL-bounded and must fall back to refreshing sources.
            service._source_bundle_until = datetime.now(timezone.utc) - timedelta(seconds=1)
            current_serial_b[0] = "SYNTH-B-AFTER-EXPIRY"
            shelf_b = await service.get_snapshot(
                force_refresh=True,
                selected_enclosure_id="shelf-b",
                allow_stale_cache=False,
                require_discovery=True,
                force_source_refresh=False,
            )
            self.assertEqual(api_client.fetch_all.await_count, 2)
            self.assertEqual(shelf_b.slots[0].serial, "SYNTH-B-AFTER-EXPIRY")


if __name__ == "__main__":
    unittest.main()
