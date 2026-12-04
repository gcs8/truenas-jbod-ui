"""Fresh SMART and forced enumeration reads get their own deadline (#1168).

The fake ``urlopen`` below stands in for a main UI that answers after a set
number of (simulated) seconds: it raises ``TimeoutError`` when the caller's
socket timeout is shorter than that latency, as ``urllib`` does, and returns
the payload otherwise. No real sleeping and no network.
"""

from __future__ import annotations

import asyncio
import http.server
import io
import json
import os
import socket
import threading
import time
import unittest
import urllib.parse
from typing import Any
from unittest.mock import Mock, patch

from pydantic import ValidationError

from app.request_context import request_context
from history_service.collector import HistoryCollector, ScopeSnapshot
from history_service.config import ENV_OVERRIDES, HistorySettings
from history_service.diagnostics import HistorySourceError
from history_service.http_pool import KeepAliveHttpJsonClient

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
        return io.BytesIO(json.dumps(body).encode("utf-8"))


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
        with patch("history_service.collector.urllib.request.urlopen", side_effect=ui):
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

        with patch("history_service.collector.urllib.request.urlopen", side_effect=ui):
            asyncio.run(collector._fetch_inventory(force=True))
            asyncio.run(collector._fetch_inventory(system_id="core-a", force=True))
            asyncio.run(collector._fetch_storage_views(system_id="core-a", force=True))

        self.assertEqual([timeout for _path, _query, timeout in ui.requests], [120, 120, 120])
        self.assertTrue(all(query.get("force") == ["true"] for _path, query, _timeout in ui.requests))

    def test_unforced_enumeration_keeps_the_generic_deadline(self) -> None:
        collector = _collector(request_timeout_seconds=20)
        ui = _SlowMainUI(1)

        with patch("history_service.collector.urllib.request.urlopen", side_effect=ui):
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
            patch("history_service.collector.urllib.request.urlopen", side_effect=ui),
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
            patch("history_service.collector.urllib.request.urlopen", side_effect=slow),
            patch("history_service.collector.time.monotonic", side_effect=lambda: clock[0]),
        ):
            with self.assertRaises(HistorySourceError):
                asyncio.run(collector._fetch_inventory(system_id="core-a", force=True))

        fast = _SlowMainUI(1)
        clock[0] += 30
        with (
            patch("history_service.collector.urllib.request.urlopen", side_effect=fast),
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
            patch("history_service.collector.urllib.request.urlopen", side_effect=ui),
            patch("history_service.collector.time.monotonic", side_effect=lambda: clock[0]),
        ):
            with self.assertRaises(HistorySourceError):
                asyncio.run(collector._fetch_smart_summaries(_scope(), [0], force_fresh=True))
        clock[0] += 121
        fast = _SlowMainUI(1)
        with (
            patch("history_service.collector.urllib.request.urlopen", side_effect=fast),
            patch("history_service.collector.time.monotonic", side_effect=lambda: clock[0]),
        ):
            asyncio.run(collector._fetch_smart_summaries(_scope(), [0], force_fresh=True))
            asyncio.run(collector._fetch_smart_summaries(_scope(), [0], force_fresh=True))
        self.assertEqual(len(fast.requests), 2)


class _LoopbackKeepAliveServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, handler_cls: type[http.server.BaseHTTPRequestHandler]) -> None:
        self.accepted_connections = 0
        self.requests: list[tuple[str, str, dict[str, list[str]], dict[str, str]]] = []
        self.drop_next_reused_once = False
        self.delay_paths: dict[str, float] = {}
        self.enclosure_ids = ("enc-1", "enc-2", "enc-3", "enc-4")
        self.system_ids = ("core-a",)
        self._state_lock = threading.Lock()
        super().__init__(("127.0.0.1", 0), handler_cls)

    def get_request(self):  # type: ignore[override]
        sock, addr = super().get_request()
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        with self._state_lock:
            self.accepted_connections += 1
        return sock, addr


class _LoopbackKeepAliveHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - BaseHTTPRequestHandler API
        return

    def _handle(self, method: str) -> None:
        server: _LoopbackKeepAliveServer = self.server  # type: ignore[assignment]
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        content_length = int(self.headers.get("Content-Length") or "0")
        if content_length > 0:
            self.rfile.read(content_length)
        with server._state_lock:
            if server.drop_next_reused_once and getattr(self, "_handled_on_conn", 0) > 0:
                server.drop_next_reused_once = False
                self.close_connection = True
                self.connection.close()
                return
            self._handled_on_conn = getattr(self, "_handled_on_conn", 0) + 1
            server.requests.append((method, parsed.path, query, {k.lower(): v for k, v in self.headers.items()}))
            delay = server.delay_paths.get(parsed.path, 0.0)
        if delay > 0:
            time.sleep(delay)

        if parsed.path == "/api/inventory":
            system_id = (query.get("system_id") or [server.system_ids[0]])[0]
            enclosure_id = (query.get("enclosure_id") or [server.enclosure_ids[0]])[0]
            payload: dict[str, Any] = {
                "systems": [{"id": sid, "label": f"System {sid}"} for sid in server.system_ids],
                "selected_system_id": system_id,
                "selected_system_label": f"System {system_id}",
                "selected_system_platform": "core",
                "selected_enclosure_id": enclosure_id,
                "selected_enclosure_label": f"Shelf {enclosure_id}",
                "enclosures": [{"id": eid, "label": f"Shelf {eid}"} for eid in server.enclosure_ids],
                "sources": {"api": {"enabled": True, "ok": True}},
                "slots": [
                    {
                        "slot": 0,
                        "present": True,
                        "state": "healthy",
                        "serial": f"SYNTH-{system_id}-{enclosure_id}-0",
                    }
                ],
            }
        elif parsed.path == "/api/storage-views":
            system_id = (query.get("system_id") or [server.system_ids[0]])[0]
            payload = {
                "system_label": f"System {system_id}",
                "views": [
                    {
                        "id": f"boot-{system_id}",
                        "label": "Boot Mirrors",
                        "source": "inventory_binding",
                        "backing_enclosure_id": server.enclosure_ids[0],
                        "slots": [
                            {
                                "slot_index": 0,
                                "slot_label": "BOOT-0",
                                "occupied": True,
                                "state": "matched",
                                "serial": f"SYNTH-{system_id}-boot-0",
                            }
                        ],
                    }
                ],
            }
        else:
            payload = {"ok": True, "path": parsed.path}

        if parsed.path == "/error-503":
            body = json.dumps({"ok": False, "detail": "busy"}).encode("utf-8")
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Retry-After", "3")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")


class ForcedRefreshAndParallelEnumerationTests(unittest.IsolatedAsyncioTestCase):
    async def test_multi_enclosure_forced_pass_issues_single_force_and_reuses_root_snapshot(self) -> None:
        collector = _collector()
        enclosures = [{"id": f"enc-{index}", "label": f"Shelf {index}"} for index in range(1, 5)]
        calls: list[tuple[str, dict[str, Any]]] = []

        def fake_fetch(path, params, method, body, headers, timeout):  # noqa: ANN001
            calls.append((path, dict(params)))
            if path == "/api/inventory":
                system_id = params.get("system_id") or "core-a"
                enclosure_id = params.get("enclosure_id") or "enc-1"
                return {
                    "systems": [{"id": "core-a", "label": "Archive CORE"}],
                    "selected_system_id": system_id,
                    "selected_system_label": "Archive CORE",
                    "selected_system_platform": "core",
                    "selected_enclosure_id": enclosure_id,
                    "selected_enclosure_label": f"Shelf {enclosure_id[-1]}",
                    "enclosures": enclosures,
                    "sources": {"api": {"enabled": True, "ok": True}},
                    "slots": [{"slot": 0, "present": True, "serial": f"SYNTH-{enclosure_id}-0"}],
                }
            if path == "/api/storage-views":
                return {
                    "system_label": "Archive CORE",
                    "views": [
                        {
                            "id": "boot-doms",
                            "label": "Boot SATADOMs",
                            "source": "inventory_binding",
                            "backing_enclosure_id": "enc-1",
                            "slots": [
                                {
                                    "slot_index": 0,
                                    "slot_label": "DOM-0",
                                    "occupied": True,
                                    "state": "matched",
                                    "serial": "SYNTH-BOOT-0",
                                }
                            ],
                        }
                    ],
                }
            raise AssertionError(f"Unexpected request path: {path}")

        with patch.object(collector, "_fetch_json_sync", side_effect=fake_fetch):
            scopes = await collector._enumerate_scopes(force_inventory=True)

        # Complete scope parity: all 4 shelves + inventory-bound storage view in order.
        self.assertEqual(
            [(scope.system_id, scope.enclosure_id) for scope in scopes],
            [
                ("core-a", "enc-1"),
                ("core-a", "enc-2"),
                ("core-a", "enc-3"),
                ("core-a", "enc-4"),
                ("core-a", "storage-view:boot-doms"),
            ],
        )
        self.assertEqual(scopes[0].snapshot["slots"][0]["serial"], "SYNTH-enc-1-0")
        self.assertEqual(scopes[3].snapshot["slots"][0]["serial"], "SYNTH-enc-4-0")
        self.assertEqual(scopes[4].snapshot["slots"][0]["serial"], "SYNTH-BOOT-0")

        # Exactly 1 force=true call (root) instead of E + 2 = 6; root_snapshot reused without re-fetching core-a.
        forced_calls = [(path, params) for path, params in calls if params.get("force") == "true"]
        self.assertEqual(forced_calls, [("/api/inventory", {"force": "true"})])
        self.assertEqual(
            calls,
            [
                ("/api/inventory", {"force": "true"}),
                ("/api/inventory", {"system_id": "core-a", "enclosure_id": "enc-2"}),
                ("/api/inventory", {"system_id": "core-a", "enclosure_id": "enc-3"}),
                ("/api/inventory", {"system_id": "core-a", "enclosure_id": "enc-4"}),
                ("/api/storage-views", {"system_id": "core-a"}),
            ],
        )

    async def test_multi_system_enumeration_bounds_concurrency_preserves_order_and_isolates_errors(self) -> None:
        collector = _collector()
        collector._max_concurrent_systems = 2
        system_ids = ("sys-1", "sys-2", "sys-3", "sys-4")
        active = 0
        peak = 0
        calls: list[tuple[str, dict[str, Any]]] = []

        async def fake_fetch_inventory(
            system_id: str | None = None,
            enclosure_id: str | None = None,
            *,
            force: bool = True,
        ) -> dict[str, Any]:
            nonlocal active, peak
            calls.append(("/api/inventory", {"system_id": system_id, "enclosure_id": enclosure_id, "force": force}))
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
                # Reverse latency so later systems complete faster if running concurrently.
                await asyncio.sleep(0.03 if system_id == "sys-2" else 0.01)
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

        async def fake_fetch_storage_views(
            system_id: str,
            enclosure_id: str | None = None,
            *,
            force: bool = False,
        ) -> dict[str, Any]:
            calls.append(("/api/storage-views", {"system_id": system_id, "force": force}))
            return {"system_label": f"System {system_id}", "views": []}

        collector._fetch_inventory = fake_fetch_inventory  # type: ignore[method-assign]
        collector._fetch_storage_views = fake_fetch_storage_views  # type: ignore[method-assign]

        scopes = await collector._enumerate_scopes(force_inventory=True)

        # Bounded concurrency: overlapped > 1, never exceeded bound of 2.
        self.assertGreater(peak, 1)
        self.assertLessEqual(peak, 2)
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
        # Exactly 1 force=True per system (root for sys-1, plus sys-2, sys-3, sys-4); never on siblings/views.
        forced = [params for _path, params in calls if params.get("force") is True]
        self.assertEqual(len(forced), 4)
        self.assertTrue(all(params.get("enclosure_id") is None for params in forced))
        self.assertFalse(any(params.get("force") for path, params in calls if path == "/api/storage-views"))


class KeepAliveHttpPoolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.server = _LoopbackKeepAliveServer(_LoopbackKeepAliveHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.base_url = f"http://{host}:{port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    async def test_collector_reuses_single_keep_alive_connection_across_forced_pass(self) -> None:
        collector = HistoryCollector(
            HistorySettings(source_base_url=self.base_url, request_timeout_seconds=10),
            Mock(),
        )
        try:
            with request_context("a" * 32):
                scopes = await collector._enumerate_scopes(force_inventory=True)
        finally:
            await collector.stop()

        self.assertEqual(
            [(scope.system_id, scope.enclosure_id) for scope in scopes],
            [
                ("core-a", "enc-1"),
                ("core-a", "enc-2"),
                ("core-a", "enc-3"),
                ("core-a", "enc-4"),
                ("core-a", "storage-view:boot-core-a"),
            ],
        )
        self.assertEqual(len(self.server.requests), 5)
        self.assertEqual(self.server.accepted_connections, 1)
        forced = [req for req in self.server.requests if req[2].get("force") == ["true"]]
        self.assertEqual(len(forced), 1)
        self.assertTrue(all(req[3].get("x-request-id") == "a" * 32 for req in self.server.requests))

    def test_keep_alive_pool_retries_stale_reused_connection_and_applies_per_request_timeout(self) -> None:
        pool = KeepAliveHttpJsonClient(max_connections_per_origin=2, idle_timeout_seconds=15.0)
        try:
            first = pool.fetch_json(
                url=f"{self.base_url}/healthz",
                path="/healthz",
                params={},
                method="GET",
                body=None,
                headers={},
                timeout_seconds=5,
            )
            self.assertEqual(first["ok"], True)
            self.assertEqual(self.server.accepted_connections, 1)

            # Server closes the idle reused socket before answering: pool reconnects transparently once.
            self.server.drop_next_reused_once = True
            second = pool.fetch_json(
                url=f"{self.base_url}/healthz",
                path="/healthz",
                params={},
                method="GET",
                body=None,
                headers={},
                timeout_seconds=5,
            )
            self.assertEqual(second["ok"], True)
            self.assertEqual(self.server.accepted_connections, 2)

            # Tighter timeout on the reused socket must take effect immediately.
            self.server.delay_paths["/slow"] = 0.25
            with self.assertRaises(HistorySourceError) as caught:
                pool.fetch_json(
                    url=f"{self.base_url}/slow",
                    path="/slow",
                    params={},
                    method="GET",
                    body=None,
                    headers={},
                    timeout_seconds=0.05,
                )
            self.assertEqual(caught.exception.kind, "source_timeout")

            # HTTP 503 classification matches urllib path.
            with self.assertRaises(HistorySourceError) as rejected:
                pool.fetch_json(
                    url=f"{self.base_url}/error-503",
                    path="/api/inventory",
                    params={},
                    method="GET",
                    body=None,
                    headers={},
                    timeout_seconds=5,
                )
            self.assertEqual(rejected.exception.kind, "source_busy")
            self.assertEqual(rejected.exception.status_code, 503)
            self.assertEqual(rejected.exception.retry_after_seconds, 3)
        finally:
            pool.close_all()

    async def test_multi_system_forced_pass_reuses_keep_alive_pool_and_limits_force_per_system(self) -> None:
        self.server.system_ids = ("core-a", "core-b", "core-c")
        collector = HistoryCollector(
            HistorySettings(source_base_url=self.base_url, request_timeout_seconds=10),
            Mock(),
        )
        try:
            scopes = await collector._enumerate_scopes(force_inventory=True)
        finally:
            await collector.stop()

        expected_scopes = [
            (system_id, scope_id)
            for system_id in ("core-a", "core-b", "core-c")
            for scope_id in ("enc-1", "enc-2", "enc-3", "enc-4", f"storage-view:boot-{system_id}")
        ]
        self.assertEqual([(scope.system_id, scope.enclosure_id) for scope in scopes], expected_scopes)
        # 3 systems x (1 forced + 3 sibling + 1 storage-view) = 15 requests, only 3 force=true (down from 16).
        self.assertEqual(len(self.server.requests), 15)
        forced = [req for req in self.server.requests if req[2].get("force") == ["true"]]
        self.assertEqual(len(forced), 3)
        self.assertLessEqual(self.server.accepted_connections, 3)


if __name__ == "__main__":
    unittest.main()
