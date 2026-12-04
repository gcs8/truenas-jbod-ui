"""Fresh SMART and forced enumeration reads get their own deadline (#1168).

The fake ``urlopen`` below stands in for a main UI that answers after a set
number of (simulated) seconds: it raises ``TimeoutError`` when the caller's
socket timeout is shorter than that latency, as ``urllib`` does, and returns
the payload otherwise. No real sleeping and no network.
"""

from __future__ import annotations

import asyncio
import http.client
import http.server
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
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
from app.request_context import request_context
from app.services.truenas_ws import TrueNASAPIError, TrueNASRawData
from history_service.collector import HistoryCollector, ScopeSnapshot
from history_service.config import ENV_OVERRIDES, HistorySettings
from history_service.diagnostics import HistorySourceError
from history_service.http_pool import KeepAliveHttpJsonClient, _proxy_applies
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
        with patch("history_service.http_pool.KeepAliveHttpJsonClient._open_fallback", side_effect=ui):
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

        with patch("history_service.http_pool.KeepAliveHttpJsonClient._open_fallback", side_effect=ui):
            asyncio.run(collector._fetch_inventory(force=True))
            asyncio.run(collector._fetch_inventory(system_id="core-a", force=True))
            asyncio.run(collector._fetch_storage_views(system_id="core-a", force=True))

        self.assertEqual([timeout for _path, _query, timeout in ui.requests], [120, 120, 120])
        self.assertTrue(all(query.get("force") == ["true"] for _path, query, _timeout in ui.requests))

    def test_unforced_enumeration_keeps_the_generic_deadline(self) -> None:
        collector = _collector(request_timeout_seconds=20)
        ui = _SlowMainUI(1)

        with patch("history_service.http_pool.KeepAliveHttpJsonClient._open_fallback", side_effect=ui):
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
            patch("history_service.http_pool.KeepAliveHttpJsonClient._open_fallback", side_effect=ui),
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
            patch("history_service.http_pool.KeepAliveHttpJsonClient._open_fallback", side_effect=slow),
            patch("history_service.collector.time.monotonic", side_effect=lambda: clock[0]),
        ):
            with self.assertRaises(HistorySourceError):
                asyncio.run(collector._fetch_inventory(system_id="core-a", force=True))

        fast = _SlowMainUI(1)
        clock[0] += 30
        with (
            patch("history_service.http_pool.KeepAliveHttpJsonClient._open_fallback", side_effect=fast),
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
            patch("history_service.http_pool.KeepAliveHttpJsonClient._open_fallback", side_effect=ui),
            patch("history_service.collector.time.monotonic", side_effect=lambda: clock[0]),
        ):
            with self.assertRaises(HistorySourceError):
                asyncio.run(collector._fetch_smart_summaries(_scope(), [0], force_fresh=True))
        clock[0] += 121
        fast = _SlowMainUI(1)
        with (
            patch("history_service.http_pool.KeepAliveHttpJsonClient._open_fallback", side_effect=fast),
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
        self.request_bodies: list[bytes] = []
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

    def handle_error(self, request, client_address) -> None:  # type: ignore[override]
        return


class _LoopbackKeepAliveHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - BaseHTTPRequestHandler API
        return

    def _handle(self, method: str) -> None:
        server: _LoopbackKeepAliveServer = self.server  # type: ignore[assignment]
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        content_length = int(self.headers.get("Content-Length") or "0")
        raw_req_body = self.rfile.read(content_length) if content_length > 0 else b""
        with server._state_lock:
            if server.drop_next_reused_once and getattr(self, "_handled_on_conn", 0) > 0:
                server.drop_next_reused_once = False
                self.close_connection = True
                self.connection.close()
                return
            self._handled_on_conn = getattr(self, "_handled_on_conn", 0) + 1
            server.requests.append((method, parsed.path, query, {k.lower(): v for k, v in self.headers.items()}))
            server.request_bodies.append(raw_req_body)
            delay = server.delay_paths.get(parsed.path, 0.0)
        if delay > 0:
            time.sleep(delay)

        if parsed.path == "/redirect-303":
            self.send_response(303)
            self.send_header("Location", "/redirect-target")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if parsed.path == "/redirect-307":
            self.send_response(307)
            self.send_header("Location", "/redirect-target")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if parsed.path == "/redirect-308":
            self.send_response(308)
            self.send_header("Location", "/redirect-target")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if parsed.path == "/redirect-cross-origin":
            self.send_response(302)
            self.send_header("Location", "http://origin-b.invalid:8002/redirect-target")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if parsed.path == "/redirect-loop":
            hop = int((query.get("hop") or ["0"])[0])
            self.send_response(302)
            self.send_header("Location", f"/redirect-loop?hop={hop + 1}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if parsed.path == "/redirect-oversized-fixed":
            body = b"R" * 4096
            self.send_response(302)
            self.send_header("Location", "/redirect-target")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if parsed.path == "/redirect-oversized-chunked":
            self.send_response(302)
            self.send_header("Location", "/redirect-target")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            chunk = b"r" * 512
            try:
                for _ in range(10):
                    self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if parsed.path == "/truncated-fixed":
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "40")
            self.end_headers()
            try:
                self.wfile.write(b'{"ok":true}')
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        if parsed.path == "/redirect-target":
            payload = {"ok": True, "method": method, "echo": raw_req_body.decode("utf-8", errors="replace")}
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/oversized-fixed":
            body = b'{"ok":true,"pad":"' + (b"x" * 4096) + b'"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if parsed.path == "/oversized-chunked":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            chunk = b"x" * 512
            try:
                for _ in range(10):
                    self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if parsed.path == "/oversized-error-500":
            body = b"E" * 4096
            self.send_response(500)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if parsed.path == "/body-timeout-close":
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Connection", "close")
            self.send_header("Content-Length", "1000")
            self.end_headers()
            try:
                self.wfile.write(b'{"ok":')
                self.wfile.flush()
                time.sleep(0.35)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return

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

        # Exactly 1 full source-refresh force=true call (root); sibling shelves and storage views
        # pass force=true&reuse_sources=true for pass-coherent rebuilds without re-forcing sources.
        full_forced_calls = [
            (path, params)
            for path, params in calls
            if params.get("force") == "true" and params.get("reuse_sources") != "true"
        ]
        self.assertEqual(full_forced_calls, [("/api/inventory", {"force": "true"})])
        self.assertEqual(
            calls,
            [
                ("/api/inventory", {"force": "true"}),
                ("/api/inventory", {"system_id": "core-a", "enclosure_id": "enc-2", "force": "true", "reuse_sources": "true"}),
                ("/api/inventory", {"system_id": "core-a", "enclosure_id": "enc-3", "force": "true", "reuse_sources": "true"}),
                ("/api/inventory", {"system_id": "core-a", "enclosure_id": "enc-4", "force": "true", "reuse_sources": "true"}),
                ("/api/storage-views", {"system_id": "core-a", "force": "true", "reuse_sources": "true"}),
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
            reuse_sources: bool = False,
        ) -> dict[str, Any]:
            nonlocal active, peak
            calls.append((
                "/api/inventory",
                {
                    "system_id": system_id,
                    "enclosure_id": enclosure_id,
                    "force": force,
                    "reuse_sources": reuse_sources,
                },
            ))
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
            reuse_sources: bool = False,
        ) -> dict[str, Any]:
            calls.append((
                "/api/storage-views",
                {"system_id": system_id, "force": force, "reuse_sources": reuse_sources},
            ))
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
        # Exactly 1 full source-refresh force=True (without reuse_sources) per system (root for sys-1,
        # plus sys-2, sys-3, sys-4); siblings and storage views reuse sources.
        full_forced = [params for _path, params in calls if params.get("force") is True and not params.get("reuse_sources")]
        self.assertEqual(len(full_forced), 4)
        self.assertTrue(all(params.get("enclosure_id") is None for params in full_forced))
        storage_view_calls = [params for path, params in calls if path == "/api/storage-views"]
        self.assertTrue(all(params.get("force") is True and params.get("reuse_sources") is True for params in storage_view_calls))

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

            async def route_fetch_enumeration(
                path: str,
                params: dict[str, Any],
                *,
                force: bool,
                reuse_sources: bool = False,
            ) -> dict[str, Any]:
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
                    snapshot = await service.get_snapshot(**kwargs)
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

            async def fake_fetch_enum_result(
                path: str,
                params: dict[str, Any],
                *,
                force: bool,
                reuse_sources: bool = False,
            ):
                from history_service.collector import _EnumerationRead

                payload = await route_fetch_enumeration(
                    path, params, force=force, reuse_sources=reuse_sources,
                )
                return _EnumerationRead(payload=payload, forced_succeeded=bool(force))

            collector._fetch_enumeration_result = fake_fetch_enum_result  # type: ignore[method-assign]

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
            self.assertFalse(direct_shelf_b.sources["api"].ok)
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
        request = Mock()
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
        full_forced = [
            req
            for req in self.server.requests
            if req[2].get("force") == ["true"] and req[2].get("reuse_sources") != ["true"]
        ]
        reused_forced = [
            req
            for req in self.server.requests
            if req[2].get("force") == ["true"] and req[2].get("reuse_sources") == ["true"]
        ]
        self.assertEqual(len(full_forced), 1)
        self.assertEqual(len(reused_forced), 4)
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
        # 3 systems x (1 full forced + 3 reuse_sources sibling + 1 reuse_sources storage-view) = 15 requests,
        # only 3 full source-refresh force=true calls (down from 16).
        self.assertEqual(len(self.server.requests), 15)
        full_forced = [
            req
            for req in self.server.requests
            if req[2].get("force") == ["true"] and req[2].get("reuse_sources") != ["true"]
        ]
        self.assertEqual(len(full_forced), 3)
        self.assertLessEqual(self.server.accepted_connections, 3)

    def test_keep_alive_pool_enforces_inbound_byte_limit_on_pooled_and_urllib_paths(self) -> None:
        pool = KeepAliveHttpJsonClient(max_connections_per_origin=2, max_response_bytes=1024)
        try:
            for endpoint in ("/oversized-fixed", "/oversized-chunked", "/oversized-error-500"):
                with self.subTest(endpoint=endpoint):
                    with self.assertRaises(HistorySourceError) as caught:
                        pool.fetch_json(
                            url=f"{self.base_url}{endpoint}",
                            path=endpoint,
                            params={},
                            method="GET",
                            body=None,
                            headers={},
                            timeout_seconds=5,
                        )
                    self.assertEqual(caught.exception.kind, "source_bad_payload")
                    self.assertIn("1024", str(caught.exception))
                    # Oversized connection must be closed and discarded, never pooled.
                    self.assertEqual(pool._pools, {})

            # urllib fallback success response enforces max_response_bytes.
            oversized_body = b'{"ok":true,"pad":"' + (b"y" * 2048) + b'"}'
            with patch(
                "history_service.http_pool.KeepAliveHttpJsonClient._open_fallback",
                return_value=io.BytesIO(oversized_body),
            ):
                with self.assertRaises(HistorySourceError) as caught_urllib:
                    pool.fetch_json(
                        url=f"{self.base_url}/healthz",
                        path="/healthz",
                        params={},
                        method="GET",
                        body=None,
                        headers={},
                        timeout_seconds=5,
                    )
                self.assertEqual(caught_urllib.exception.kind, "source_bad_payload")

            # urllib fallback HTTPError body enforces max_response_bytes.
            http_err = urllib.error.HTTPError(
                url=f"{self.base_url}/error",
                code=500,
                msg="Internal Server Error",
                hdrs={},
                fp=io.BytesIO(b"Z" * 2048),
            )
            with patch("history_service.http_pool.KeepAliveHttpJsonClient._open_fallback", side_effect=http_err):
                with self.assertRaises(HistorySourceError) as caught_err:
                    pool.fetch_json(
                        url=f"{self.base_url}/error",
                        path="/error",
                        params={},
                        method="GET",
                        body=None,
                        headers={},
                        timeout_seconds=5,
                    )
                self.assertEqual(caught_err.exception.kind, "source_bad_payload")
        finally:
            pool.close_all()

    def test_keep_alive_pool_redirects_follow_location_without_replaying_original_post(self) -> None:
        pool = KeepAliveHttpJsonClient(max_connections_per_origin=2)
        try:
            # 303 switches POST -> GET without replaying POST /redirect-303.
            res_303 = pool.fetch_json(
                url=f"{self.base_url}/redirect-303",
                path="/redirect-303",
                params={},
                method="POST",
                body=b'{"slots":[0]}',
                headers={"Content-Type": "application/json"},
                timeout_seconds=5,
            )
            self.assertEqual(res_303, {"ok": True, "method": "GET", "echo": ""})
            self.assertEqual(
                [(m, p) for m, p, _q, _h in self.server.requests],
                [("POST", "/redirect-303"), ("GET", "/redirect-target")],
            )

            self.server.requests.clear()
            self.server.request_bodies.clear()
            # 307 preserves POST + body without replaying POST /redirect-307.
            res_307 = pool.fetch_json(
                url=f"{self.base_url}/redirect-307",
                path="/redirect-307",
                params={},
                method="POST",
                body=b'{"slots":[1]}',
                headers={"Content-Type": "application/json"},
                timeout_seconds=5,
            )
            self.assertEqual(res_307, {"ok": True, "method": "POST", "echo": '{"slots":[1]}'})
            self.assertEqual(
                [(m, p) for m, p, _q, _h in self.server.requests],
                [("POST", "/redirect-307"), ("POST", "/redirect-target")],
            )
        finally:
            pool.close_all()

    def test_keep_alive_pool_does_not_retry_non_idempotent_post_on_stale_socket(self) -> None:
        pool = KeepAliveHttpJsonClient(max_connections_per_origin=2)
        try:
            # Prime a keep-alive connection.
            first = pool.fetch_json(
                url=f"{self.base_url}/healthz",
                path="/healthz",
                params={},
                method="GET",
                body=None,
                headers={},
                timeout_seconds=5,
            )
            self.assertTrue(first["ok"])
            self.assertEqual(self.server.accepted_connections, 1)

            # Drop the reused socket during a POST: must NOT silently replay the POST.
            self.server.drop_next_reused_once = True
            with self.assertRaises(HistorySourceError) as caught:
                pool.fetch_json(
                    url=f"{self.base_url}/api/slots/smart-batch",
                    path="/api/slots/smart-batch",
                    params={},
                    method="POST",
                    body=b'{"slots":[0]}',
                    headers={"Content-Type": "application/json"},
                    timeout_seconds=5,
                )
            self.assertEqual(caught.exception.kind, "source_unreachable")
            # No second TCP connection was opened to replay the POST.
            self.assertEqual(self.server.accepted_connections, 1)
        finally:
            pool.close_all()

    def test_keep_alive_pool_closes_response_socket_on_body_timeout(self) -> None:
        pool = KeepAliveHttpJsonClient(max_connections_per_origin=2)
        observed_responses: list[http.client.HTTPResponse] = []
        observed_sockets: list[socket.socket] = []
        original_getresponse = http.client.HTTPConnection.getresponse

        def tracking_getresponse(conn_self: http.client.HTTPConnection) -> http.client.HTTPResponse:
            sock = conn_self.sock
            if sock is not None:
                observed_sockets.append(sock)
            resp = original_getresponse(conn_self)
            observed_responses.append(resp)
            return resp

        try:
            with patch.object(http.client.HTTPConnection, "getresponse", tracking_getresponse):
                with self.assertRaises(HistorySourceError) as caught:
                    pool.fetch_json(
                        url=f"{self.base_url}/body-timeout-close",
                        path="/body-timeout-close",
                        params={},
                        method="GET",
                        body=None,
                        headers={},
                        timeout_seconds=0.05,
                    )
            self.assertEqual(caught.exception.kind, "source_timeout")
            self.assertEqual(len(observed_responses), 1)
            self.assertTrue(observed_responses[0].isclosed())
            self.assertIsNone(observed_responses[0].fp)
            self.assertEqual(len(observed_sockets), 1)
            self.assertEqual(observed_sockets[0].fileno(), -1)
        finally:
            pool.close_all()

    def test_proxy_bypass_uses_full_authority_for_ports_and_ipv6_literals(self) -> None:
        with patch(
            "history_service.http_pool.urllib.request.getproxies",
            return_value={"http": "http://proxy.example.test:3128"},
        ):
            # Port-qualified no_proxy matches host:port authority identically to urllib.
            with patch.dict(os.environ, {"no_proxy": "example.test:8080"}, clear=False):
                self.assertFalse(_proxy_applies("http", "example.test:8080"))
                self.assertTrue(_proxy_applies("http", "example.test:9090"))

            # IPv6 bracketed authority with port matches urllib.request.proxy_bypass.
            seen_authorities: list[str] = []

            def spy_proxy_bypass(host: str) -> bool:
                seen_authorities.append(host)
                return host in {"[::1]:8000", "example.test:8080"}

            with patch("history_service.http_pool.urllib.request.proxy_bypass", side_effect=spy_proxy_bypass):
                pool = KeepAliveHttpJsonClient()
                try:
                    with patch.object(
                        KeepAliveHttpJsonClient,
                        "_fetch_via_urlopen",
                        return_value={"ok": True},
                    ) as mock_urlopen:
                        # Proxy applies for non-bypassed IPv6 port -> routed to urllib with full authority checked.
                        pool.fetch_json(
                            url="http://[::1]:9000/healthz",
                            path="/healthz",
                            params={},
                            method="GET",
                            body=None,
                            headers={},
                            timeout_seconds=1,
                        )
                        self.assertEqual(seen_authorities, ["[::1]:9000"])
                        mock_urlopen.assert_called_once()
                finally:
                    pool.close_all()

    def test_urllib_fallback_enforces_redirect_controls_for_auth_methods_hops_and_body_cap(self) -> None:
        proxy_env = {
            "http_proxy": self.base_url,
            "HTTP_PROXY": self.base_url,
            "no_proxy": "",
            "NO_PROXY": "",
        }
        with patch.dict(os.environ, proxy_env, clear=False):
            # 1. Cross-origin redirect strips Authorization and Cookie while preserving other headers.
            pool = KeepAliveHttpJsonClient(max_connections_per_origin=2, max_redirects=5)
            try:
                res = pool.fetch_json(
                    url="http://origin-a.invalid:8001/redirect-cross-origin",
                    path="/redirect-cross-origin",
                    params={},
                    method="GET",
                    body=None,
                    headers={
                        "Authorization": "Bearer synth-token",
                        "Cookie": "sid=synth-cookie",
                        "X-Trace": "keep-me",
                    },
                    timeout_seconds=5,
                )
                self.assertEqual(res, {"ok": True, "method": "GET", "echo": ""})
                self.assertEqual(len(self.server.requests), 2)
                hop0_headers = self.server.requests[0][3]
                hop1_headers = self.server.requests[1][3]
                self.assertEqual(hop0_headers.get("authorization"), "Bearer synth-token")
                self.assertEqual(hop0_headers.get("cookie"), "sid=synth-cookie")
                self.assertNotIn("authorization", hop1_headers)
                self.assertNotIn("cookie", hop1_headers)
                self.assertEqual(hop1_headers.get("x-trace"), "keep-me")

                # 2. 307 and 308 preserve POST method, body, and Content-Type on urllib fallback.
                for redirect_path in ("/redirect-307", "/redirect-308"):
                    with self.subTest(redirect_path=redirect_path):
                        self.server.requests.clear()
                        post_res = pool.fetch_json(
                            url=f"http://origin-a.invalid:8001{redirect_path}",
                            path=redirect_path,
                            params={},
                            method="POST",
                            body=b'{"slots":[2]}',
                            headers={"Content-Type": "application/json"},
                            timeout_seconds=5,
                        )
                        self.assertEqual(post_res, {"ok": True, "method": "POST", "echo": '{"slots":[2]}'})
                        self.assertEqual(
                            [(m, p) for m, p, _q, _h in self.server.requests],
                            [("POST", redirect_path), ("POST", "/redirect-target")],
                        )
                        self.assertEqual(self.server.requests[1][3].get("content-type"), "application/json")

                # 3. 303 converts POST -> GET and drops body/Content-Type on urllib fallback.
                self.server.requests.clear()
                res_303 = pool.fetch_json(
                    url="http://origin-a.invalid:8001/redirect-303",
                    path="/redirect-303",
                    params={},
                    method="POST",
                    body=b'{"slots":[3]}',
                    headers={"Content-Type": "application/json"},
                    timeout_seconds=5,
                )
                self.assertEqual(res_303, {"ok": True, "method": "GET", "echo": ""})
                self.assertEqual(
                    [(m, p) for m, p, _q, _h in self.server.requests],
                    [("POST", "/redirect-303"), ("GET", "/redirect-target")],
                )
                self.assertNotIn("content-type", self.server.requests[1][3])
            finally:
                pool.close_all()

            # 4. Hop limit enforced identically on urllib fallback.
            bounded_hops = KeepAliveHttpJsonClient(max_connections_per_origin=2, max_redirects=2)
            try:
                self.server.requests.clear()
                with self.assertRaises(HistorySourceError) as loop_err:
                    bounded_hops.fetch_json(
                        url="http://origin-a.invalid:8001/redirect-loop",
                        path="/redirect-loop",
                        params={},
                        method="GET",
                        body=None,
                        headers={},
                        timeout_seconds=5,
                    )
                self.assertEqual(loop_err.exception.kind, "source_unreachable")
                self.assertIn("maximum redirects (2)", str(loop_err.exception))
                self.assertEqual(len(self.server.requests), 3)
            finally:
                bounded_hops.close_all()

            # 5. Oversized intermediate 3xx body cap enforced before following Location.
            bounded_bytes = KeepAliveHttpJsonClient(max_connections_per_origin=2, max_response_bytes=512)
            try:
                for endpoint in ("/redirect-oversized-fixed", "/redirect-oversized-chunked"):
                    with self.subTest(endpoint=endpoint):
                        self.server.requests.clear()
                        with self.assertRaises(HistorySourceError) as cap_err:
                            bounded_bytes.fetch_json(
                                url=f"http://origin-a.invalid:8001{endpoint}",
                                path=endpoint,
                                params={},
                                method="GET",
                                body=None,
                                headers={},
                                timeout_seconds=5,
                            )
                        self.assertEqual(cap_err.exception.kind, "source_bad_payload")
                        self.assertIn("512", str(cap_err.exception))
                        # Must abort on the oversized redirect without following to /redirect-target.
                        self.assertEqual([(m, p) for m, p, _q, _h in self.server.requests], [("GET", endpoint)])
            finally:
                bounded_bytes.close_all()

    def test_truncated_fixed_length_response_raises_and_does_not_pool_connection(self) -> None:
        pool = KeepAliveHttpJsonClient(max_connections_per_origin=2)
        try:
            # Pooled real HTTPResponse declaring Content-Length: 40, delivering 11 bytes of valid JSON before EOF.
            with self.assertRaises(HistorySourceError) as caught:
                pool.fetch_json(
                    url=f"{self.base_url}/truncated-fixed",
                    path="/truncated-fixed",
                    params={},
                    method="GET",
                    body=None,
                    headers={},
                    timeout_seconds=5,
                )
            self.assertEqual(caught.exception.kind, "source_bad_payload")
            self.assertIn("truncated", str(caught.exception))
            self.assertEqual(pool._pools, {})

            # Same truncated fixed-length response through the urllib fallback path.
            proxy_env = {
                "http_proxy": self.base_url,
                "HTTP_PROXY": self.base_url,
                "no_proxy": "",
                "NO_PROXY": "",
            }
            with patch.dict(os.environ, proxy_env, clear=False):
                with self.assertRaises(HistorySourceError) as caught_urllib:
                    pool.fetch_json(
                        url="http://origin-a.invalid:8001/truncated-fixed",
                        path="/truncated-fixed",
                        params={},
                        method="GET",
                        body=None,
                        headers={},
                        timeout_seconds=5,
                    )
                self.assertEqual(caught_urllib.exception.kind, "source_bad_payload")
                self.assertIn("truncated", str(caught_urllib.exception))
        finally:
            pool.close_all()

    def test_wrapped_stdlib_urlopen_never_bypasses_no_redirect_opener(self) -> None:
        orig_urlopen = urllib.request.urlopen
        wrapped_calls: list[str] = []

        def delegating_wrapper(req, *args, **kwargs):
            wrapped_calls.append(getattr(req, "full_url", str(req)))
            return orig_urlopen(req, *args, **kwargs)

        pool = KeepAliveHttpJsonClient(max_connections_per_origin=2, max_redirects=2, max_response_bytes=512)
        proxy_env = {
            "http_proxy": self.base_url,
            "HTTP_PROXY": self.base_url,
            "no_proxy": "",
            "NO_PROXY": "",
        }
        try:
            with (
                patch("urllib.request.urlopen", side_effect=delegating_wrapper),
                patch.dict(os.environ, proxy_env, clear=False),
            ):
                # 307 POST preserves method/body and never calls the wrapped urllib.request.urlopen.
                res_307 = pool.fetch_json(
                    url="http://origin-a.invalid:8001/redirect-307",
                    path="/redirect-307",
                    params={},
                    method="POST",
                    body=b'{"slots":[2]}',
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": "Bearer secret-token",
                        "Cookie": "sid=secret",
                    },
                    timeout_seconds=5,
                )
                self.assertEqual(res_307, {"ok": True, "method": "POST", "echo": '{"slots":[2]}'})
                self.assertEqual(wrapped_calls, [])

                # Cross-origin redirect still strips Authorization/Cookie even with urlopen wrapped.
                self.server.requests.clear()
                res_x = pool.fetch_json(
                    url="http://origin-a.invalid:8001/redirect-cross-origin",
                    path="/redirect-cross-origin",
                    params={},
                    method="GET",
                    body=None,
                    headers={"Authorization": "Bearer secret-token", "Cookie": "sid=secret"},
                    timeout_seconds=5,
                )
                self.assertEqual(res_x["ok"], True)
                self.assertEqual(len(self.server.requests), 2)
                self.assertNotIn("authorization", self.server.requests[1][3])
                self.assertNotIn("cookie", self.server.requests[1][3])
                self.assertEqual(wrapped_calls, [])

                # Oversized intermediate 3xx body is still rejected without following Location.
                self.server.requests.clear()
                with self.assertRaises(HistorySourceError) as cap_err:
                    pool.fetch_json(
                        url="http://origin-a.invalid:8001/redirect-oversized-fixed",
                        path="/redirect-oversized-fixed",
                        params={},
                        method="GET",
                        body=None,
                        headers={},
                        timeout_seconds=5,
                    )
                self.assertEqual(cap_err.exception.kind, "source_bad_payload")
                self.assertEqual([(m, p) for m, p, _q, _h in self.server.requests], [("GET", "/redirect-oversized-fixed")])
                self.assertEqual(wrapped_calls, [])
        finally:
            pool.close_all()


if __name__ == "__main__":
    unittest.main()
