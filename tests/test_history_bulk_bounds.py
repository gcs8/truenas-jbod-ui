from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
import unittest
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException
from starlette.requests import Request

from history_service import main as history_main
from history_service import scope_history_queries
from history_service.operation_bounds import MAX_TARGETS
from history_service.segment_catalog import MIGRATION_PENDING_MARKER, activation_pending_path
from history_service.store import (
    ROLLUP_COUNTER_METRICS,
    ROLLUP_TO_SAMPLE_PROJECTION,
    HistoryStore,
)


SINCE = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()


class HistoryBulkRouteBoundsTests(unittest.TestCase):
    @staticmethod
    def _http_request(method, path, *, params=None, **kwargs):
        async def invoke():
            messages = []
            sent = False

            async def receive():
                nonlocal sent
                if sent:
                    await asyncio.Event().wait()
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}

            async def send(message):
                messages.append(message)

            scope = {
                "type": "http", "http_version": "1.1", "method": method,
                "scheme": "http", "path": path, "raw_path": path.encode(),
                "query_string": urlencode(params or {}, doseq=True).encode(),
                "headers": [(b"content-type", b"application/json")],
                "client": ("127.0.0.1", 12345), "server": ("testserver", 80),
            }
            try:
                await history_main.app(scope, receive, send)
            except Exception:
                if not any(message["type"] == "http.response.start" for message in messages):
                    raise
            return messages

        document = kwargs.get("json")
        body = json.dumps(document).encode() if document is not None else b""
        messages = asyncio.run(invoke())
        status = next(message["status"] for message in messages if message["type"] == "http.response.start")
        text = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body").decode()
        return SimpleNamespace(status_code=status, text=text, json=lambda: json.loads(text))

    def test_valid_get_and_post_report_storage_failures_not_input_errors(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hot = root / "hot.sqlite3"
            segment = root / "segment-0001.sqlite3"
            catalog = root / "catalog.json"
            hot_store = HistoryStore(str(hot), recover_unreadable_database=False)
            HistoryStore(str(segment), recover_unreadable_database=False)
            observed = datetime.now(timezone.utc).isoformat()
            with closing(sqlite3.connect(segment)) as connection, connection:
                connection.execute("""INSERT INTO metric_samples (
                    observed_at, system_id, enclosure_key, slot, slot_label,
                    metric_name, value_integer
                ) VALUES (?, 'synthetic', 'front', 0, '0', 'temperature_c', 30)""", (observed,))
            digest = hashlib.sha256(segment.read_bytes()).hexdigest()
            document = {
                "scopes": [{"system_id": "synthetic", "enclosure_id": "front", "slots": [0]}],
                "metrics": ["temperature_c"], "since": SINCE,
                "event_limit": 0, "metric_limit": 1,
            }
            catalog_document = {
                "catalog_version": 1, "generation_id": "generation-0001", "complete": True,
                "segments": [{"segment_id": "segment-0001", "file_name": segment.name,
                              "size_bytes": segment.stat().st_size, "sha256": digest,
                              "coverage_start": observed, "coverage_end": observed}],
            }
            hot_store.segment_catalog_path = catalog
            # Drive ASGI directly, without the operator-configured lifespan.
            client = SimpleNamespace(request=self._http_request)
            try:
                with patch.object(history_main, "store", hot_store):
                    for state in ("good", "corrupt", "activation", "migration", "good-again"):
                        activation_pending_path(hot).unlink(missing_ok=True)
                        (root / MIGRATION_PENDING_MARKER).unlink(missing_ok=True)
                        catalog_document["segments"][0]["sha256"] = "0" * 64 if state == "corrupt" else digest
                        catalog.write_text(json.dumps(catalog_document), encoding="utf-8")
                        hot_store._segment_reader_cache = None
                        if state == "activation":
                            activation_pending_path(hot).write_text("synthetic", encoding="utf-8")
                        if state == "migration":
                            (root / MIGRATION_PENDING_MARKER).write_text("synthetic", encoding="utf-8")
                        expected = 200 if state.startswith("good") else 503
                        requests = [
                            ("GET", "/api/history/scopes/slots", {
                                "params": {"system_id": "synthetic", "enclosure_id": "front", "slots": [0],
                                           "metrics": ["temperature_c"], "since": SINCE,
                                           "event_limit": 0, "metric_limit": 1}}),
                            ("POST", "/api/history/scopes/bundle", {"json": document}),
                            ("GET", "/api/history/slots/0/events", {"params": {"system_id": "synthetic"}}),
                            ("GET", "/api/history/slots/0/metrics", {
                                "params": {"system_id": "synthetic", "enclosure_id": "front"}}),
                            ("GET", "/api/history/slots/0/bundle", {
                                "params": {"system_id": "synthetic", "enclosure_id": "front"}}),
                        ]
                        for method, url, kwargs in requests:
                            with self.subTest(state=state, method=method, url=url):
                                response = client.request(method, url, **kwargs)
                                self.assertEqual(response.status_code, expected, response.text)
                                if expected == 503:
                                    self.assertEqual({**response.json(), "request_id": None}, {"ok": False, "detail": history_main.HISTORY_UNAVAILABLE_DETAIL, "request_id": None})
                                    self.assertNotIn(str(root), response.text)
                        with self.subTest(state=state, invalid=True):
                            invalid = client.request("POST", "/api/history/scopes/bundle", json={**document, "metrics": ["unknown"]})
                            self.assertEqual(invalid.status_code, 422)
            finally:
                activation_pending_path(hot).unlink(missing_ok=True)
                (root / MIGRATION_PENDING_MARKER).unlink(missing_ok=True)

    def test_public_reads_report_selected_catalog_segment_cap_as_storage_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hot = root / "hot.sqlite3"
            catalog = root / "catalog.json"
            hot_store = HistoryStore(str(hot), recover_unreadable_database=False)
            now = datetime.now(timezone.utc)
            segments = []
            for index, age in enumerate((12, 1), start=1):
                segment = root / f"segment-{index:04d}.sqlite3"
                HistoryStore(str(segment), recover_unreadable_database=False)
                observed = (now - timedelta(hours=age)).isoformat()
                with closing(sqlite3.connect(segment)) as connection, connection:
                    connection.execute("""INSERT INTO metric_samples (
                        observed_at, system_id, enclosure_key, slot, slot_label,
                        metric_name, value_integer
                    ) VALUES (?, 'synthetic', 'front', 0, '0', 'temperature_c', 30)""", (observed,))
                segments.append({
                    "segment_id": segment.stem, "file_name": segment.name,
                    "size_bytes": segment.stat().st_size,
                    "sha256": hashlib.sha256(segment.read_bytes()).hexdigest(),
                    "coverage_start": observed, "coverage_end": observed,
                })
            catalog.write_text(json.dumps({
                "catalog_version": 1, "generation_id": "generation-0001", "complete": True,
                "segments": segments,
            }), encoding="utf-8")
            hot_store.segment_catalog_path = catalog
            reader = hot_store._segmented_reader()
            self.assertIsNotNone(reader)
            assert reader is not None
            reader.max_segments_per_query = 1
            document = {
                "scopes": [{"system_id": "synthetic", "enclosure_id": "front", "slots": [0]}],
                "metrics": ["temperature_c"], "event_limit": 0, "metric_limit": 1,
            }
            params = {
                "system_id": "synthetic", "enclosure_id": "front", "slots": [0],
                "metrics": ["temperature_c"], "event_limit": 0, "metric_limit": 1,
            }
            # Use the real cached reader and public ASGI routes, not a forced exception.
            with patch.object(history_main, "store", hot_store):
                for cap, window, since in (
                    (1, "omitted", None),
                    (1, "broad", (now - timedelta(hours=24)).isoformat()),
                    (1, "narrow", (now - timedelta(hours=2)).isoformat()),
                    (2, "restored", (now - timedelta(hours=24)).isoformat()),
                ):
                    reader.max_segments_per_query = cap
                    since_params = {} if since is None else {"since": since}
                    slot_params = {"system_id": "synthetic", "enclosure_id": "front"}
                    requests = [
                        ("GET", "/api/history/slots/0/metrics", {
                            "params": {**slot_params, **since_params, "metric_name": "temperature_c", "limit": 1}}),
                    ]
                    # Events, including the slot bundle's events, always select all segments.
                    if window != "narrow":
                        requests.extend([
                            ("GET", "/api/history/slots/0/events", {"params": slot_params}),
                            ("GET", "/api/history/slots/0/bundle", {
                                "params": {**slot_params, **since_params, "event_limit": 1}}),
                        ])
                    if since is not None:
                        requests.extend([
                            ("GET", "/api/history/scopes/slots", {"params": {**params, **since_params}}),
                            ("POST", "/api/history/scopes/bundle", {"json": {**document, **since_params}}),
                        ])
                    expected = 503 if window in ("omitted", "broad") else 200
                    for method, url, kwargs in requests:
                        with self.subTest(cap=cap, window=window, method=method, url=url):
                            response = self._http_request(method, url, **kwargs)
                            self.assertEqual(response.status_code, expected, response.text)
                            if expected == 503:
                                self.assertEqual({**response.json(), "request_id": None}, {"ok": False, "detail": history_main.HISTORY_UNAVAILABLE_DETAIL, "request_id": None})
                                self.assertNotIn(str(root), response.text)
                                self.assertNotIn("segment limit", response.text)
                    if cap == 1:
                        invalid = self._http_request("POST", "/api/history/scopes/bundle", json={
                            **document, "since": SINCE, "metrics": ["unknown"],
                        })
                        self.assertEqual(invalid.status_code, 422)
                        oversized = self._http_request("POST", "/api/history/scopes/bundle", json={
                            **document, "since": SINCE, "padding": "x" * 65536,
                        })
                        self.assertEqual(oversized.status_code, 413)

    @staticmethod
    def _request(body: bytes, *, content_type: bytes = b"application/json") -> Request:
        sent = False

        async def receive():
            nonlocal sent
            if sent:
                return {"type": "http.request", "body": b"", "more_body": False}
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        return Request(
            {
                "type": "http",
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/api/history/scopes/bundle",
                "raw_path": b"/api/history/scopes/bundle",
                "query_string": b"",
                "headers": [(b"content-type", content_type)],
                "client": ("127.0.0.1", 12345),
                "server": ("testserver", 80),
            },
            receive,
        )

    def test_single_scope_get_rejects_unbounded_or_unknown_requests_before_store(self) -> None:
        store = Mock()
        cases = (
            {"slots": [], "metrics": ["temperature_c"], "since": SINCE, "event_limit": 0, "metric_limit": 24},
            {"slots": [0], "metrics": ["temperature_c"], "since": None, "event_limit": 0, "metric_limit": 24},
            {"slots": [0], "metrics": ["unknown"], "since": SINCE, "event_limit": 0, "metric_limit": 24},
            {"slots": list(range(MAX_TARGETS + 1)), "metrics": ["temperature_c"], "since": SINCE, "event_limit": 0, "metric_limit": 24},
        )
        with patch.object(history_main, "store", store):
            for arguments in cases:
                with self.subTest(arguments=arguments), self.assertRaises(HTTPException):
                    asyncio.run(
                        history_main.scope_slot_history(
                            system_id="synthetic",
                            enclosure_id="front",
                            **arguments,
                        )
                    )
        store.list_scope_history.assert_not_called()

    def test_single_scope_get_returns_budget_metadata_and_allowlisted_metrics_only(self) -> None:
        store = Mock(
            list_scope_history=Mock(
                return_value={
                    999999: {
                        "events": [],
                        "metrics": {"temperature_c": [{"observed_at": SINCE, "value": 30}]},
                        "sample_counts": {"temperature_c": 1},
                        "latest_values": {"temperature_c": 30},
                    }
                }
            )
        )
        with patch.object(history_main, "store", store):
            response = asyncio.run(
                history_main.scope_slot_history(
                    system_id="synthetic",
                    enclosure_id="front",
                    slots=[999999],
                    metrics=["temperature_c"],
                    since=SINCE,
                    event_limit=0,
                    metric_limit=24,
                )
            )
        payload = json.loads(response.body)
        self.assertEqual(payload["budget"]["target_count"], 1)
        self.assertEqual(payload["budget"]["returned_row_count"], 1)
        self.assertGreater(payload["budget"]["response_bytes"], 0)
        store.list_scope_history.assert_called_once()
        self.assertEqual(store.list_scope_history.call_args.kwargs["metric_limits"], {"temperature_c": 24})

    def test_multi_scope_body_is_strict_bounded_and_combines_all_scope_work(self) -> None:
        route = next(route for route in history_main.app.routes if route.path == "/api/history/scopes/bundle")
        valid = {
            "scopes": [
                {"system_id": "synthetic", "enclosure_id": "front", "slots": [0]},
                {"system_id": "synthetic", "enclosure_id": "rear", "slots": [5]},
            ],
            "metrics": ["bytes_written"],
            "since": SINCE,
            "event_limit": 0,
            "metric_limit": 24,
        }
        store = Mock(list_scope_history=Mock(return_value={}))
        with patch.object(history_main, "store", store):
            response = asyncio.run(route.endpoint(request=self._request(json.dumps(valid).encode())))
        payload = json.loads(response.body)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload["budget"]["scope_count"], 2)
        self.assertEqual(payload["budget"]["target_count"], 2)
        self.assertEqual(store.list_scope_history.call_count, 2)

        invalid_bodies = (
            b'{"scopes":[],"metrics":["temperature_c"],"since":"x","event_limit":0,"metric_limit":24}',
            b'{"scopes":[],"scopes":[],"metrics":[],"since":"x","event_limit":0,"metric_limit":24}',
            b'{"scopes":[],"metrics":[],"since":"x","event_limit":0,"metric_limit":24,"extra":true}',
            b"{" + b" " * 65536 + b"}",
        )
        for body in invalid_bodies:
            with self.subTest(body=body[:50]):
                response = asyncio.run(route.endpoint(request=self._request(body)))
                self.assertIn(response.status_code, {413, 422})
        self.assertEqual(store.list_scope_history.call_count, 2)

    def test_exact_serialized_response_overflow_returns_small_413(self) -> None:
        payload: dict[str, object] = {"histories": {"0": {"events": [], "metrics": {"temperature_c": ["x" * 1000]}}}}
        response = history_main.bounded_history_json_response(payload, max_bytes=100)
        self.assertEqual(response.status_code, 413)
        self.assertLess(len(response.body), 500)
        self.assertNotIn(b"xxxxxxxx", response.body)
        self.assertEqual(json.loads(bytes(response.body))["limit"], 100)

    def test_response_budget_is_exact_across_digit_boundaries(self) -> None:
        cases = ((57, 99), (58, 101), (956, 999), (957, 1001))

        for value_length, expected_bytes in cases:
            with self.subTest(expected_bytes=expected_bytes):
                payload = {
                    "data": "x" * value_length,
                    "budget": {"response_bytes": 0},
                }
                response = history_main.bounded_history_json_response(payload, max_bytes=expected_bytes)
                document = json.loads(bytes(response.body))
                self.assertEqual(len(response.body), expected_bytes)
                self.assertEqual(document["budget"]["response_bytes"], expected_bytes)

    def test_response_budget_counts_real_history_keys_and_escaped_text_exactly(self) -> None:
        payload = {
            "scopes": [{"histories": {5: {"label": "temp\néra"}}}],
            "budget": {"response_bytes": 0},
        }

        with patch.object(json, "dumps", wraps=json.dumps) as dumps:
            response = history_main.bounded_history_json_response(payload)

        # Count encodings that include the large scopes field, not the small budget.
        bulk_encodes = sum(
            call.args[0] is payload or call.args[0] is payload["scopes"] for call in dumps.call_args_list
        )
        self.assertEqual(bulk_encodes, 1)
        document = json.loads(bytes(response.body))
        self.assertEqual(document["budget"]["response_bytes"], len(response.body))
        self.assertEqual(document["scopes"][0]["histories"]["5"]["label"], "temp\néra")

    def test_store_rejects_unbounded_scope_work_before_opening_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = HistoryStore(str(Path(temp_dir) / "history.db"))
            with patch.object(store, "_connect", side_effect=AssertionError("SQLite opened")) as connect:
                for arguments in (
                    {"slots": [], "since": SINCE, "event_limit": 0, "metric_limits": {"temperature_c": 24}},
                    {"slots": [0], "since": None, "event_limit": 0, "metric_limits": {"temperature_c": 24}},
                    {"slots": list(range(347)), "since": SINCE, "event_limit": 0, "metric_limits": {"temperature_c": 96, "bytes_read": 96}},
                ):
                    with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                        store.list_scope_history("synthetic", "front", **arguments)
            connect.assert_not_called()

    def test_hot_scope_history_excludes_events_before_since(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "history.db"
            store = HistoryStore(str(database_path))
            now = datetime.now(timezone.utc)
            since = (now - timedelta(hours=24)).isoformat()
            with sqlite3.connect(database_path) as connection:
                connection.executemany(
                    """
                    INSERT INTO slot_events (
                        observed_at, system_id, enclosure_key, slot, slot_label,
                        event_type, details_json
                    ) VALUES (?, 'synthetic', 'front', 0, '0', 'state', '{}')
                    """,
                    [
                        ((now - timedelta(hours=25)).isoformat(),),
                        ((now - timedelta(hours=1)).isoformat(),),
                    ],
                )

            histories = store.list_scope_history(
                "synthetic",
                "front",
                slots=[0],
                event_limit=2,
                metric_limits={"temperature_c": 1},
                since=since,
            )

            self.assertEqual(
                [event["observed_at"] for event in histories[0]["events"]],
                [(now - timedelta(hours=1)).isoformat()],
            )


class HistoryReadAdmissionTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _render(_scope_payloads, _returned_rows) -> history_main.Response:
        return history_main.Response()

    def _plan_arguments(self) -> dict[str, Any]:
        return {
            "system_id": "synthetic",
            "enclosure_id": "front",
            "slots": [0],
            "metrics": ["temperature_c"],
            "since": SINCE,
            "event_limit": 0,
            "metric_limit": 1,
        }

    async def test_get_and_post_share_one_at_limit_admission_boundary(self) -> None:
        admission = history_main.BulkHistoryReadAdmission(max_concurrency=2)
        entered_count = 0
        both_entered = asyncio.Event()
        release = asyncio.Event()

        async def blocked_execute(plan):
            nonlocal entered_count
            entered_count += 1
            if entered_count == 2:
                both_entered.set()
            await release.wait()
            return [
                {
                    "system_id": scope.system_id,
                    "enclosure_id": scope.enclosure_id,
                    "histories": {},
                }
                for scope in plan.scopes
            ], 0

        post_route = next(
            route for route in history_main.app.routes
            if route.path == "/api/history/scopes/bundle"
        )
        post_document = {
            "scopes": [{"system_id": "synthetic", "enclosure_id": "front", "slots": [0]}],
            "metrics": ["temperature_c"],
            "since": SINCE,
            "event_limit": 0,
            "metric_limit": 1,
        }
        with (
            patch.object(history_main, "bulk_history_read_admission", admission),
            patch.object(history_main, "_execute_history_plan", AsyncMock(side_effect=blocked_execute)) as execute,
        ):
            get_task = asyncio.create_task(history_main.scope_slot_history(**self._plan_arguments()))
            post_task = asyncio.create_task(
                post_route.endpoint(
                    request=HistoryBulkRouteBoundsTests._request(json.dumps(post_document).encode())
                )
            )
            await both_entered.wait()

            rejected = await history_main.scope_slot_history(**self._plan_arguments())

            self.assertEqual(rejected.status_code, 503)
            self.assertEqual(rejected.headers["retry-after"], "1")
            self.assertEqual(
                {**json.loads(rejected.body), "request_id": None},
                {"ok": False, "detail": "History read capacity is temporarily busy; retry later.", "request_id": None},
            )
            self.assertEqual(execute.await_count, 2)
            release.set()
            await asyncio.gather(get_task, post_task)

    async def test_admission_releases_after_success(self) -> None:
        admission = history_main.BulkHistoryReadAdmission(max_concurrency=1)
        available_during_render = []
        encode = history_main.bounded_history_json_response

        def check_admission(payload):
            acquired = admission.try_acquire()
            available_during_render.append(acquired)
            if acquired:
                admission.release()
            return encode(payload)

        args = self._plan_arguments()
        scope = {key: args.pop(key) for key in ("system_id", "enclosure_id", "slots")}
        request = HistoryBulkRouteBoundsTests._request(json.dumps({"scopes": [scope], **args}).encode())
        with (
            patch.object(history_main, "bulk_history_read_admission", admission),
            patch.object(history_main, "store", Mock(list_scope_history=Mock(return_value={}))),
            patch.object(history_main, "bounded_history_json_response", check_admission),
        ):
            get = await history_main.scope_slot_history(**scope, **args)
            post = await history_main.scopes_history_bundle(request)
        self.assertEqual((get.status_code, post.status_code), (200, 200))
        self.assertEqual(available_during_render, [False, False])
        self.assertTrue(admission.try_acquire())
        admission.release()

    async def test_admission_releases_after_exception(self) -> None:
        admission = history_main.BulkHistoryReadAdmission(max_concurrency=1)
        plan = history_main.build_history_read_plan(
            scopes=[{"system_id": "synthetic", "enclosure_id": "front", "slots": [0]}],
            metrics=["temperature_c"],
            since=SINCE,
            event_limit=0,
            metric_limit=1,
        )
        execute = AsyncMock(side_effect=[RuntimeError("synthetic failure"), ([], 0)])
        with (
            patch.object(history_main, "bulk_history_read_admission", admission),
            patch.object(history_main, "_execute_history_plan", execute),
        ):
            with self.assertRaisesRegex(RuntimeError, "synthetic failure"):
                await history_main._execute_admitted_history_plan(plan, self._render)
            await history_main._execute_admitted_history_plan(plan, self._render)
        self.assertEqual(execute.await_count, 2)

    async def test_admission_releases_after_cancellation(self) -> None:
        admission = history_main.BulkHistoryReadAdmission(max_concurrency=1)
        plan = history_main.build_history_read_plan(
            scopes=[{"system_id": "synthetic", "enclosure_id": "front", "slots": [0]}],
            metrics=["temperature_c"],
            since=SINCE,
            event_limit=0,
            metric_limit=1,
        )
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def blocked_store(*_args, **_kwargs):
            entered.set()
            release.wait()
            finished.set()
            return {}

        with (
            patch.object(history_main, "bulk_history_read_admission", admission),
            patch.object(history_main, "store", Mock(list_scope_history=blocked_store)),
        ):
            task = asyncio.create_task(history_main._execute_admitted_history_plan(plan, self._render))
            await asyncio.to_thread(entered.wait)
            operation, = history_main.bulk_history_read_operations
            task.cancel()
            event_loop_turn = asyncio.Event()
            asyncio.get_running_loop().call_soon(event_loop_turn.set)
            await event_loop_turn.wait()
            acquired_while_thread_running = admission.try_acquire()
            if acquired_while_thread_running:
                admission.release()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.to_thread(finished.wait)
            self.assertFalse(acquired_while_thread_running)

            # The store's threading.Event precedes the coroutine's finally and
            # done callbacks. Join that exact operation, not a yield budget.
            await asyncio.wait((operation,))
            self.assertNotIn(operation, history_main.bulk_history_read_operations)
            acquired_after_finish = admission.try_acquire()
            if acquired_after_finish:
                admission.release()
            self.assertTrue(acquired_after_finish)

        with (
            patch.object(history_main, "bulk_history_read_admission", admission),
            patch.object(history_main, "_execute_history_plan", AsyncMock(return_value=([], 0))),
        ):
            response = await history_main._execute_admitted_history_plan(plan, self._render)
            self.assertEqual(response.status_code, 200)

    async def test_repeated_cancellation_retains_admission_until_worker_finishes(self) -> None:
        admission = history_main.BulkHistoryReadAdmission(max_concurrency=1)
        plan = history_main.build_history_read_plan(
            scopes=[{"system_id": "synthetic", "enclosure_id": "front", "slots": [0]}],
            metrics=["temperature_c"],
            since=SINCE,
            event_limit=0,
            metric_limit=1,
        )
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def blocked_store(*_args, **_kwargs):
            entered.set()
            release.wait()
            finished.set()
            return {}

        with (
            patch.object(history_main, "bulk_history_read_admission", admission),
            patch.object(history_main, "store", Mock(list_scope_history=blocked_store)),
        ):
            task = asyncio.create_task(history_main._execute_admitted_history_plan(plan, self._render))
            await asyncio.to_thread(entered.wait)
            operation, = history_main.bulk_history_read_operations
            try:
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

                acquired_while_thread_running = admission.try_acquire()
                if acquired_while_thread_running:
                    admission.release()
                self.assertFalse(acquired_while_thread_running)
            finally:
                release.set()
                await asyncio.to_thread(finished.wait)

            # The store's threading.Event precedes the coroutine's finally and
            # done callbacks. Join that exact operation, not a yield budget.
            await asyncio.wait((operation,))
            self.assertNotIn(operation, history_main.bulk_history_read_operations)
            acquired_after_finish = admission.try_acquire()
            if acquired_after_finish:
                admission.release()
            self.assertTrue(acquired_after_finish)


    async def test_canceled_caller_consumes_late_worker_exception(self) -> None:
        admission = history_main.BulkHistoryReadAdmission(max_concurrency=1)
        plan = history_main.build_history_read_plan(
            scopes=[{"system_id": "synthetic", "enclosure_id": "front", "slots": [0]}],
            metrics=["temperature_c"],
            since=SINCE,
            event_limit=0,
            metric_limit=1,
        )
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        loop_errors: list[dict[str, object]] = []

        def failing_store(*_args, **_kwargs):
            entered.set()
            release.wait()
            finished.set()
            raise RuntimeError("synthetic late worker failure")

        loop = asyncio.get_running_loop()
        previous_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))

        def python314_shield(
            operation: asyncio.Future[history_main.Response],
        ) -> asyncio.Future[history_main.Response]:
            outer: asyncio.Future[history_main.Response] = loop.create_future()

            def finish(inner: asyncio.Future[history_main.Response]) -> None:
                if outer.cancelled():
                    if not inner.cancelled() and inner.exception() is not None:
                        loop.call_exception_handler(
                            {
                                "message": "Future exception was never retrieved",
                                "exception": inner.exception(),
                                "future": inner,
                            }
                        )
                    return
                if inner.cancelled():
                    outer.cancel()
                    return
                exception = inner.exception()
                if exception is None:
                    outer.set_result(inner.result())
                else:
                    outer.set_exception(exception)

            operation.add_done_callback(finish)
            return outer

        try:
            with (
                patch.object(history_main, "bulk_history_read_admission", admission),
                patch.object(history_main, "store", Mock(list_scope_history=failing_store)),
                patch.object(history_main.asyncio, "shield", side_effect=python314_shield),
            ):
                task = asyncio.create_task(history_main._execute_admitted_history_plan(plan, self._render))
                await asyncio.to_thread(entered.wait)
                operation, = history_main.bulk_history_read_operations
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                release.set()
                await asyncio.to_thread(finished.wait)
                # Await the real task and its already-registered cleanup callback.
                # The worker's event alone does not mean the operation is done.
                await asyncio.wait((operation,))
                self.assertTrue(operation.done())
                self.assertNotIn(operation, history_main.bulk_history_read_operations)
        finally:
            release.set()
            loop.set_exception_handler(previous_handler)

        self.assertEqual(loop_errors, [])


class ScopeHistoryUnionAllTests(unittest.TestCase):
    def test_union_all_matches_window_fallback_across_ties_bounds_metrics_and_rollups(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "history.db"
            store = HistoryStore(str(database_path))
            now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
            since = (now - timedelta(hours=72)).isoformat()
            tied_ts = (now - timedelta(minutes=10)).isoformat()
            older_ts = (now - timedelta(hours=1)).isoformat()
            before_since = (now - timedelta(hours=96)).isoformat()
            hourly_ts = (now - timedelta(hours=4)).isoformat()
            hourly_last_ts = (now - timedelta(hours=3, minutes=5)).isoformat()
            daily_ts = (now - timedelta(hours=48)).isoformat()
            daily_last_ts = (now - timedelta(hours=40)).isoformat()

            with sqlite3.connect(database_path) as connection:
                # Slot 0: empty; Slot 1: exact cap; Slot 2: tied timestamps + overflow + old row;
                # Slot 3: partial raw + hourly/daily rollups (gauge + counter).
                connection.executemany(
                    """
                    INSERT INTO slot_events (
                        observed_at, system_id, enclosure_key, enclosure_id, slot, slot_label,
                        event_type, current_value, details_json
                    ) VALUES (?, ?, ?, ?, ?, ?, 'state', ?, '{}')
                    """,
                    [
                        (older_ts, "sys-a", "enc-a", "enc-a", 1, "01", "s1-old"),
                        (tied_ts, "sys-a", "enc-a", "enc-a", 1, "01", "s1-new"),
                        (before_since, "sys-a", "enc-a", "enc-a", 1, "01", "s1-before-since"),
                        (tied_ts, "sys-a", "enc-a", "enc-a", 2, "02", "s2-tie-1"),
                        (tied_ts, "sys-a", "enc-a", "enc-a", 2, "02", "s2-tie-2"),
                        (tied_ts, "sys-a", "enc-a", "enc-a", 2, "02", "s2-tie-3"),
                        (tied_ts, "sys-a", "enc-other", "enc-other", 2, "02", "other-scope"),
                    ],
                )
                connection.executemany(
                    """
                    INSERT INTO metric_samples (
                        observed_at, system_id, enclosure_key, enclosure_id, slot, slot_label,
                        metric_name, value_integer, value_real
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (older_ts, "sys-a", "enc-a", "enc-a", 1, "01", "temperature_c", None, 31.5),
                        (tied_ts, "sys-a", "enc-a", "enc-a", 1, "01", "temperature_c", None, 32.5),
                        (before_since, "sys-a", "enc-a", "enc-a", 1, "01", "temperature_c", None, 99.0),
                        (tied_ts, "sys-a", "enc-a", "enc-a", 2, "02", "temperature_c", 40, None),
                        (tied_ts, "sys-a", "enc-a", "enc-a", 2, "02", "temperature_c", 41, None),
                        (tied_ts, "sys-a", "enc-a", "enc-a", 2, "02", "temperature_c", 42, None),
                        (tied_ts, "sys-a", "enc-a", "enc-a", 2, "02", "temperature_c", 43, None),
                        (tied_ts, "sys-a", "enc-a", "enc-a", 3, "03", "temperature_c", 35, None),
                        (tied_ts, "sys-a", "enc-a", "enc-a", 3, "03", "bytes_read", 1000, None),
                        (tied_ts, "sys-a", "enc-other", "enc-other", 2, "02", "temperature_c", 88, None),
                    ],
                )
                connection.executemany(
                    """
                    INSERT INTO metric_rollups (
                        bucket_start, bucket_seconds, system_id, enclosure_key, enclosure_id,
                        slot, slot_label, metric_name, sample_count, value_sum, value_min,
                        value_max, last_value, last_observed_at, disk_identity_key
                    ) VALUES (?, ?, 'sys-a', 'enc-a', 'enc-a', 3, '03', ?, 2, ?, 30.0, 34.0, ?, ?, ?)
                    """,
                    [
                        (hourly_ts, 3600, "temperature_c", 66.0, 33.0, hourly_last_ts, ""),
                        (daily_ts, 86400, "temperature_c", 62.0, 31.0, daily_last_ts, ""),
                        (hourly_ts, 3600, "bytes_read", 1800.0, 900.0, hourly_last_ts, "disk-b"),
                        (
                            hourly_ts,
                            3600,
                            "bytes_read",
                            1850.0,
                            925.0,
                            (now - timedelta(hours=3, minutes=1)).isoformat(),
                            "disk-a",
                        ),
                        (daily_ts, 86400, "bytes_read", 1600.0, 800.0, daily_last_ts, ""),
                    ],
                )
                connection.commit()

            arguments: dict[str, Any] = {
                "slots": [3, 0, 2, 1, 2],
                "event_limit": 2,
                "metric_limits": {"temperature_c": 3, "bytes_read": 4},
                "since": since,
            }
            union_selects: list[str] = []
            fallback_selects: list[str] = []
            original_connect = store._connect

            def make_traced_connect(bucket: list[str]):
                def traced_connect():
                    connection = original_connect()
                    connection.set_trace_callback(
                        lambda statement: bucket.append(statement)
                        if statement.lstrip().upper().startswith(("SELECT", "WITH"))
                        else None
                    )
                    return connection

                return traced_connect

            class FrozenDateTime(datetime):
                @classmethod
                def now(cls, tz=None):
                    return now if tz is None else now.astimezone(tz)

            with (
                patch("history_service.operation_bounds.datetime", FrozenDateTime),
                patch.object(scope_history_queries, "should_use_union_all", return_value=True),
                patch.object(store, "_connect", side_effect=make_traced_connect(union_selects)),
            ):
                union_payload = store.list_scope_history("sys-a", "enc-a", **arguments)
            with (
                patch("history_service.operation_bounds.datetime", FrozenDateTime),
                patch.object(scope_history_queries, "SCOPE_HISTORY_UNION_MAX_SLOTS", 0),
                patch.object(store, "_connect", side_effect=make_traced_connect(fallback_selects)),
            ):
                fallback_payload = store.list_scope_history("sys-a", "enc-a", **arguments)

            self.assertTrue(any("FROM slot_events" in s and "UNION ALL" in s for s in union_selects))
            self.assertTrue(any("FROM metric_samples" in s and "UNION ALL" in s for s in union_selects))
            self.assertTrue(
                any(
                    "FROM metric_rollups" in s and "GROUP BY slot, metric_name" not in s and "UNION ALL" not in s
                    # Single-slot rollup arm uses direct index SELECT without ROW_NUMBER().
                    and "ROW_NUMBER()" not in s
                    for s in union_selects
                )
            )
            self.assertTrue(any("FROM slot_events" in s and "ROW_NUMBER()" in s for s in fallback_selects))
            self.assertTrue(any("FROM metric_samples" in s and "ROW_NUMBER()" in s for s in fallback_selects))
            self.assertTrue(
                any(
                    "metric_rollups" in s and "GROUP BY slot, metric_name" not in s and "ROW_NUMBER()" in s
                    for s in fallback_selects
                )
            )

            self.assertEqual(union_payload, fallback_payload)
            self.assertEqual(list(union_payload), [0, 1, 2, 3])
            self.assertEqual([e["current_value"] for e in union_payload[2]["events"]], ["s2-tie-3", "s2-tie-2"])
            self.assertEqual(union_payload[2]["coverage"]["events"], "truncated")
            self.assertEqual(union_payload[1]["coverage"]["events"], "complete")
            self.assertEqual(
                [s["value"] for s in union_payload[2]["metrics"]["temperature_c"]],
                [43, 42, 41],
            )
            self.assertEqual(union_payload[2]["coverage"]["metrics"]["temperature_c"], "truncated")
            self.assertEqual(
                [s["value"] for s in union_payload[3]["metrics"]["temperature_c"]],
                [35, 33.0, 31.0],
            )
            self.assertEqual(
                [s["value"] for s in union_payload[3]["metrics"]["bytes_read"]],
                [1000, 925.0, 900.0, 800.0],
            )
            for slot_payload in union_payload.values():
                for row in (
                    *slot_payload["events"],
                    *slot_payload["metrics"]["temperature_c"],
                    *slot_payload["metrics"]["bytes_read"],
                ):
                    self.assertTrue({"bounded_count", "row_number", "remaining"}.isdisjoint(row))

    def test_union_all_uses_scope_indexes_avoids_outer_temp_btrees_and_gates_on_density(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "history.db"
            store = HistoryStore(str(database_path))
            now = datetime.now(timezone.utc).replace(microsecond=0)
            since = (now - timedelta(hours=24)).isoformat()

            with closing(store._connect()) as connection:
                events_sql, events_params = scope_history_queries.build_scope_events_query(
                    "sys-a",
                    "enc-a",
                    slot_numbers=[0, 1, 2],
                    event_limit=5,
                    since=since,
                )
                self.assertNotIn("COUNT(*) OVER", events_sql)
                events_plan = [
                    str(row[3])
                    for row in connection.execute(f"EXPLAIN QUERY PLAN {events_sql}", events_params).fetchall()
                ]
                self.assertEqual(
                    sum("USING INDEX idx_slot_events_scope " in line for line in events_plan),
                    3,
                    events_plan,
                )
                # Removing COUNT(*) OVER eliminates the outer temp B-tree; only the
                # bounded LAST TERM tie-break for id DESC on observed_at DESC remains.
                self.assertFalse(
                    any(line == "USE TEMP B-TREE FOR ORDER BY" for line in events_plan),
                    events_plan,
                )
                tie_sort_plans = {
                    "USE TEMP B-TREE FOR LAST TERM OF ORDER BY",
                    "USE TEMP B-TREE FOR RIGHT PART OF ORDER BY",
                }
                self.assertEqual(
                    sum(line in tie_sort_plans for line in events_plan),
                    3,
                    events_plan,
                )

                metrics_sql, metrics_params = scope_history_queries.build_scope_metric_samples_query(
                    "sys-a",
                    "enc-a",
                    slot_numbers=[0, 1, 2],
                    metric_name="temperature_c",
                    limit=5,
                    since=since,
                )
                self.assertNotIn("COUNT(*) OVER", metrics_sql)
                metrics_plan = [
                    str(row[3])
                    for row in connection.execute(f"EXPLAIN QUERY PLAN {metrics_sql}", metrics_params).fetchall()
                ]
                self.assertEqual(
                    sum("USING INDEX idx_metric_samples_scope " in line for line in metrics_plan),
                    3,
                    metrics_plan,
                )
                self.assertFalse(
                    any(line == "USE TEMP B-TREE FOR ORDER BY" for line in metrics_plan),
                    metrics_plan,
                )
                self.assertEqual(
                    sum(line in tie_sort_plans for line in metrics_plan),
                    3,
                    metrics_plan,
                )

                rollups_sql, rollups_params = scope_history_queries.build_scope_metric_rollups_query(
                    "sys-a",
                    "enc-a",
                    quotas=[(0, 4, None), (1, 2, now.isoformat())],
                    metric_name="temperature_c",
                    bucket_seconds=3600,
                    since=since,
                    projection_sql=ROLLUP_TO_SAMPLE_PROJECTION,
                    counter_metrics=ROLLUP_COUNTER_METRICS,
                )
                rollups_plan = [
                    str(row[3])
                    for row in connection.execute(f"EXPLAIN QUERY PLAN {rollups_sql}", rollups_params).fetchall()
                ]
                self.assertEqual(
                    sum("USING INDEX idx_metric_rollups_scope " in line for line in rollups_plan),
                    2,
                    rollups_plan,
                )
                self.assertFalse(
                    any("TEMP B-TREE" in line for line in rollups_plan),
                    rollups_plan,
                )

            # Sparse / empty DB must stay on ROW_NUMBER() and skip empty rollups entirely.
            sparse_selects: list[str] = []
            connection_count = 0
            original_connect = store._connect

            def make_traced_connect(bucket: list[str]):
                def traced_connect():
                    nonlocal connection_count
                    connection_count += 1
                    connection = original_connect()
                    connection.set_trace_callback(
                        lambda statement: bucket.append(statement)
                        if statement.lstrip().upper().startswith("SELECT")
                        else None
                    )
                    return connection

                return traced_connect

            with patch.object(store, "_connect", side_effect=make_traced_connect(sparse_selects)):
                store.list_scope_history(
                    "sys-a",
                    "enc-a",
                    slots=[0, 1, 2, 3, 4],
                    event_limit=5,
                    metric_limits={"temperature_c": 5, "bytes_read": 5},
                    since=since,
                )

            self.assertEqual(connection_count, 1)
            sparse_data_selects = [s for s in sparse_selects if "GROUP BY slot, metric_name" not in s]
            self.assertEqual(len([s for s in sparse_data_selects if "FROM slot_events" in s]), 1)
            self.assertEqual(len([s for s in sparse_data_selects if "FROM metric_samples" in s]), 2)
            sparse_rollup_selects = [sql for sql in sparse_data_selects if "metric_rollups" in sql]
            self.assertEqual(sparse_rollup_selects, [])
            for sql in sparse_data_selects:
                if "FROM slot_events" in sql or "FROM metric_samples" in sql:
                    self.assertIn("ROW_NUMBER()", sql)
                    self.assertIn("json_each(", sql)

            # Populate rollups for slots 0 and 1 and lower the scope-local density
            # threshold to exercise the dense UNION ALL path on this small fixture:
            # dense reads must use UNION ALL (without COUNT(*) OVER) and query rollups
            # only for metrics that actually have rollup rows.
            with sqlite3.connect(database_path) as connection:
                connection.executemany(
                    """
                    INSERT INTO slot_events (
                        observed_at, system_id, enclosure_key, enclosure_id, slot, slot_label,
                        event_type, current_value, details_json
                    ) VALUES (?, 'sys-a', 'enc-a', 'enc-a', ?, ?, 'state', 'healthy', '{}')
                    """,
                    [
                        ((now - timedelta(minutes=2)).isoformat(), 0, "00"),
                        ((now - timedelta(minutes=1)).isoformat(), 1, "01"),
                    ],
                )
                connection.executemany(
                    """
                    INSERT INTO metric_samples (
                        observed_at, system_id, enclosure_key, enclosure_id, slot, slot_label,
                        metric_name, value_integer
                    ) VALUES (?, 'sys-a', 'enc-a', 'enc-a', ?, ?, 'temperature_c', 32)
                    """,
                    [
                        ((now - timedelta(minutes=2)).isoformat(), 0, "00"),
                        ((now - timedelta(minutes=1)).isoformat(), 1, "01"),
                    ],
                )
                connection.executemany(
                    """
                    INSERT INTO metric_rollups (
                        bucket_start, bucket_seconds, system_id, enclosure_key, enclosure_id,
                        slot, slot_label, metric_name, sample_count, value_sum, value_min,
                        value_max, last_value, last_observed_at, disk_identity_key
                    ) VALUES (?, 3600, 'sys-a', 'enc-a', 'enc-a', ?, ?, 'temperature_c', 2, 64.0, 31.0, 33.0, 32.0, ?, '')
                    """,
                    [
                        ((now - timedelta(hours=2)).isoformat(), 0, "00", (now - timedelta(hours=1)).isoformat()),
                        ((now - timedelta(hours=2)).isoformat(), 1, "01", (now - timedelta(hours=1)).isoformat()),
                    ],
                )
                connection.commit()

            dense_selects: list[str] = []
            connection_count = 0
            with (
                patch.object(scope_history_queries, "min_rows_for_union_all", return_value=2),
                patch("history_service.store.min_rows_for_union_all", return_value=2),
                patch.object(store, "_connect", side_effect=make_traced_connect(dense_selects)),
            ):
                store.list_scope_history(
                    "sys-a",
                    "enc-a",
                    slots=[0, 1, 2, 3, 4],
                    event_limit=5,
                    metric_limits={"temperature_c": 5, "bytes_read": 5},
                    since=since,
                )

            self.assertEqual(connection_count, 1)
            dense_data_selects = [sql for sql in dense_selects if "GROUP BY slot, metric_name" not in sql]
            event_selects = [sql for sql in dense_data_selects if "FROM slot_events" in sql]
            metric_selects = [sql for sql in dense_data_selects if "FROM metric_samples" in sql]
            rollup_selects = [sql for sql in dense_data_selects if "metric_rollups" in sql]
            self.assertEqual(len(event_selects), 1)
            self.assertEqual(len(metric_selects), 2)
            # Only temperature_c has rollup rows (2 passes: 3600s and 86400s); bytes_read has 0.
            self.assertEqual(len(rollup_selects), 2)
            # temperature_c is dense -> UNION ALL; absent bytes_read stays on ROW_NUMBER().
            temp_selects = [sql for sql in metric_selects if "'temperature_c'" in sql]
            bytes_selects = [sql for sql in metric_selects if "'bytes_read'" in sql]
            self.assertEqual(len(temp_selects), 1)
            self.assertEqual(len(bytes_selects), 1)
            self.assertIn("ROW_NUMBER()", bytes_selects[0])
            for sql in (*event_selects, *temp_selects, *rollup_selects):
                self.assertIn("UNION ALL", sql)
                self.assertNotIn("ROW_NUMBER()", sql)
                self.assertNotIn("COUNT(*) OVER", sql)

    def test_sparse_347_slot_stays_on_window_path_and_skips_empty_rollups(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "sparse347.db"
            store = HistoryStore(str(database_path))
            now = datetime.now(timezone.utc).replace(microsecond=0)
            since = (now - timedelta(hours=24)).isoformat()
            slots = list(range(347))
            with sqlite3.connect(database_path) as connection:
                connection.executemany(
                    """
                    INSERT INTO metric_samples (
                        observed_at, system_id, enclosure_key, enclosure_id, slot, slot_label,
                        metric_name, value_integer
                    ) VALUES (?, 'sys-a', 'enc-a', 'enc-a', ?, ?, 'temperature_c', ?)
                    """,
                    [(now.isoformat(), slot, f"{slot:03d}", 30 + (slot % 10)) for slot in slots],
                )
                connection.commit()

            select_statements: list[str] = []
            original_connect = store._connect

            def traced_connect():
                connection = original_connect()
                connection.set_trace_callback(
                    lambda statement: select_statements.append(statement)
                    if statement.lstrip().upper().startswith("SELECT")
                    else None
                )
                return connection

            with patch.object(store, "_connect", side_effect=traced_connect):
                payload = store.list_scope_history(
                    "sys-a",
                    "enc-a",
                    slots=slots,
                    event_limit=1,
                    metric_limits={"temperature_c": 2, "bytes_read": 2},
                    since=since,
                )

            self.assertEqual(len(payload), 347)
            self.assertEqual(payload[346]["metrics"]["temperature_c"][0]["value"], 36)
            self.assertEqual(payload[346]["metrics"]["bytes_read"], [])
            # 1 coverage/counts query + 1 event query + 2 metric sample queries; 0 rollup queries.
            self.assertEqual(len(select_statements), 4)
            for sql in select_statements[1:]:
                self.assertIn("ROW_NUMBER()", sql)
                self.assertIn("json_each(", sql)

    def test_union_all_vm_work_stops_early_for_distinct_timestamps_and_preserves_tie_order(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "vm_work.db"
            store = HistoryStore(str(database_path))
            now = datetime.now(timezone.utc).replace(microsecond=0)
            since = (now - timedelta(days=7)).isoformat()
            slots = list(range(20))
            with sqlite3.connect(database_path) as connection:
                batch = [
                    (
                        (now - timedelta(seconds=row_index * 30)).isoformat(),
                        slot,
                        f"{slot:02d}",
                        30 + (row_index % 10),
                    )
                    for slot in slots
                    for row_index in range(250)
                ]
                connection.executemany(
                    """
                    INSERT INTO metric_samples (
                        observed_at, system_id, enclosure_key, enclosure_id, slot, slot_label,
                        metric_name, value_integer
                    ) VALUES (?, 'sys-a', 'enc-a', 'enc-a', ?, ?, 'temperature_c', ?)
                    """,
                    batch,
                )
                connection.commit()

            def measure_vm_steps(sql: str, params: Any) -> tuple[int, list[sqlite3.Row]]:
                steps = 0

                def tick() -> int:
                    nonlocal steps
                    steps += 1
                    return 0

                with closing(store._connect()) as connection:
                    connection.set_progress_handler(tick, 10)
                    rows = connection.execute(sql, params).fetchall()
                    connection.set_progress_handler(None, 0)
                return steps, rows

            union_sql, union_params = scope_history_queries.build_scope_metric_samples_query(
                "sys-a",
                "enc-a",
                slot_numbers=slots,
                metric_name="temperature_c",
                limit=5,
                since=since,
                table_row_count=5000,
            )
            fallback_sql, fallback_params = scope_history_queries.build_scope_metric_samples_query(
                "sys-a",
                "enc-a",
                slot_numbers=slots,
                metric_name="temperature_c",
                limit=5,
                since=since,
                max_union_slots=0,
            )
            self.assertIn("UNION ALL", union_sql)
            self.assertIn("ROW_NUMBER()", fallback_sql)
            union_steps, _ = measure_vm_steps(union_sql, union_params)
            fallback_steps, _ = measure_vm_steps(fallback_sql, fallback_params)
            self.assertLess(union_steps * 5, fallback_steps, (union_steps, fallback_steps))

            # Identical-timestamp tie group: idx_metric_samples_scope orders equal
            # timestamps by rowid ASC, so SQLite's bounded LAST TERM tie-break must
            # inspect the tie group to return the exact highest IDs in id DESC order.
            tied_ts = (now + timedelta(minutes=1)).isoformat()
            with sqlite3.connect(database_path) as connection:
                connection.executemany(
                    """
                    INSERT INTO metric_samples (
                        observed_at, system_id, enclosure_key, enclosure_id, slot, slot_label,
                        metric_name, value_integer
                    ) VALUES (?, 'sys-a', 'enc-a', 'enc-a', 0, '00', 'temperature_c', ?)
                    """,
                    [(tied_ts, 1000 + value) for value in range(200)],
                )
                connection.commit()

            union_payload = store.list_scope_history(
                "sys-a",
                "enc-a",
                slots=slots,
                event_limit=0,
                metric_limits={"temperature_c": 5},
                since=since,
            )
            with patch.object(scope_history_queries, "SCOPE_HISTORY_UNION_MAX_SLOTS", 0):
                fallback_payload = store.list_scope_history(
                    "sys-a",
                    "enc-a",
                    slots=slots,
                    event_limit=0,
                    metric_limits={"temperature_c": 5},
                    since=since,
                )
            self.assertEqual(union_payload, fallback_payload)
            self.assertEqual(
                [sample["value"] for sample in union_payload[0]["metrics"]["temperature_c"]],
                [1199, 1198, 1197, 1196, 1195],
            )
            self.assertEqual(union_payload[0]["coverage"]["metrics"]["temperature_c"], "truncated")

    def test_large_scope_and_rollup_queries_stay_below_sqlite_variable_limit(self) -> None:
        # 347-slot rollup UNION ALL deduplicates limits and stays well below 999 SQL variables.
        quotas_347 = [(slot, 2, f"2026-01-01T00:{slot // 60:02d}:{slot % 60:02d}+00:00") for slot in range(347)]
        ru_347_sql, ru_347_params = scope_history_queries.build_scope_metric_rollups_query(
            "sys-a",
            "enc-a",
            quotas=quotas_347,
            metric_name="temperature_c",
            bucket_seconds=3600,
            since=SINCE,
            projection_sql=ROLLUP_TO_SAMPLE_PROJECTION,
            counter_metrics=ROLLUP_COUNTER_METRICS,
        )
        self.assertIn("UNION ALL", ru_347_sql)
        self.assertLessEqual(len(ru_347_params), scope_history_queries.SCOPE_HISTORY_MAX_SQL_VARIABLES)
        self.assertLess(len(ru_347_params), 999)

        # If distinct limits + boundaries would push UNION ALL over the variable cap,
        # build_scope_metric_rollups_query falls back cleanly to json_each() ROW_NUMBER().
        quotas_over_vars = [
            (slot, (slot % 100) + 1, f"2026-01-01T00:{slot // 60:02d}:{slot % 60:02d}+00:00")
            for slot in range(400)
        ]
        # 400 slots + 400 boundaries + 100 limits + 5 shared = 905 > 900.
        ru_over_sql, ru_over_params = scope_history_queries.build_scope_metric_rollups_query(
            "sys-a",
            "enc-a",
            quotas=quotas_over_vars,
            metric_name="temperature_c",
            bucket_seconds=3600,
            since=SINCE,
            projection_sql=ROLLUP_TO_SAMPLE_PROJECTION,
            counter_metrics=ROLLUP_COUNTER_METRICS,
        )
        self.assertIn("ROW_NUMBER()", ru_over_sql)
        self.assertIn("json_each(?)", ru_over_sql)
        self.assertLess(len(ru_over_params), 20)

        # End-to-end 16,384-slot (MAX_TARGETS) request with events, samples, and 1,100 rollup slots
        # succeeds on SQLite while keeping every single query well below 999 bound variables.
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "max_targets.db"
            store = HistoryStore(str(database_path))
            now = datetime.now(timezone.utc).replace(microsecond=0)
            since = (now - timedelta(hours=24)).isoformat()
            rollup_ts = (now - timedelta(hours=2)).isoformat()
            rollup_last = (now - timedelta(hours=1)).isoformat()
            with sqlite3.connect(database_path) as connection:
                connection.execute(
                    """
                    INSERT INTO metric_samples (
                        observed_at, system_id, enclosure_key, enclosure_id, slot, slot_label,
                        metric_name, value_integer
                    ) VALUES (?, 'sys-a', 'enc-a', 'enc-a', 16383, '16383', 'temperature_c', 42)
                    """,
                    (now.isoformat(),),
                )
                connection.executemany(
                    """
                    INSERT INTO metric_rollups (
                        bucket_start, bucket_seconds, system_id, enclosure_key, enclosure_id,
                        slot, slot_label, metric_name, sample_count, value_sum, value_min,
                        value_max, last_value, last_observed_at, disk_identity_key
                    ) VALUES (?, 3600, 'sys-a', 'enc-a', 'enc-a', ?, ?, 'temperature_c', 2, 70.0, 34.0, 36.0, 35.0, ?, '')
                    """,
                    [(rollup_ts, slot, f"{slot:05d}", rollup_last) for slot in range(1100)],
                )
                connection.commit()

            max_bound_vars = 0
            original_connect = store._connect

            class VariableCountingConnection:
                def __init__(self, inner: sqlite3.Connection) -> None:
                    self._inner = inner

                def execute(self, sql: str, parameters: Any = ()):
                    nonlocal max_bound_vars
                    if isinstance(parameters, (list, tuple, dict)):
                        max_bound_vars = max(max_bound_vars, len(parameters))
                    return self._inner.execute(sql, parameters)

                def close(self) -> None:
                    self._inner.close()

                def __getattr__(self, name: str):
                    return getattr(self._inner, name)

            with patch.object(store, "_connect", side_effect=lambda: VariableCountingConnection(original_connect())):
                payload = store.list_scope_history(
                    "sys-a",
                    "enc-a",
                    slots=list(range(16384)),
                    event_limit=0,
                    metric_limits={"temperature_c": 2},
                    since=since,
                )

            self.assertEqual(len(payload), 16384)
            self.assertEqual(payload[16383]["metrics"]["temperature_c"][0]["value"], 42)
            self.assertEqual(payload[0]["metrics"]["temperature_c"][0]["value"], 35.0)
            self.assertEqual(payload[1099]["metrics"]["temperature_c"][0]["value"], 35.0)
            self.assertEqual(payload[1100]["metrics"]["temperature_c"], [])
            self.assertLess(max_bound_vars, 20)

    def test_scope_history_falls_back_cleanly_above_compound_select_limit(self) -> None:
        self.assertLess(scope_history_queries.SCOPE_HISTORY_UNION_MAX_SLOTS, 500)
        at_cap_sql, _ = scope_history_queries.build_scope_metric_samples_query(
            "sys-a",
            "enc-a",
            slot_numbers=list(range(scope_history_queries.SCOPE_HISTORY_UNION_MAX_SLOTS)),
            metric_name="temperature_c",
            limit=2,
            since=SINCE,
        )
        over_cap_sql, _ = scope_history_queries.build_scope_metric_samples_query(
            "sys-a",
            "enc-a",
            slot_numbers=list(range(scope_history_queries.SCOPE_HISTORY_UNION_MAX_SLOTS + 1)),
            metric_name="temperature_c",
            limit=2,
            since=SINCE,
        )
        self.assertIn("UNION ALL", at_cap_sql)
        self.assertNotIn("ROW_NUMBER()", at_cap_sql)
        self.assertIn("ROW_NUMBER()", over_cap_sql)
        self.assertNotIn("UNION ALL", over_cap_sql)

        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "history.db"
            store = HistoryStore(str(database_path))
            now = datetime.now(timezone.utc).replace(microsecond=0)
            since = (now - timedelta(hours=24)).isoformat()
            slot_count = 520  # Exceeds SQLite's default SQLITE_MAX_COMPOUND_SELECT (500).
            with sqlite3.connect(database_path) as connection:
                connection.executemany(
                    """
                    INSERT INTO slot_events (
                        observed_at, system_id, enclosure_key, enclosure_id, slot, slot_label,
                        event_type, current_value, details_json
                    ) VALUES (?, 'sys-a', 'enc-a', 'enc-a', ?, ?, 'state', ?, '{}')
                    """,
                    [
                        ((now - timedelta(minutes=3)).isoformat(), 0, "000", "slot0-a"),
                        ((now - timedelta(minutes=2)).isoformat(), 519, "519", "slot519-a"),
                        ((now - timedelta(minutes=1)).isoformat(), 519, "519", "slot519-b"),
                        (now.isoformat(), 519, "519", "slot519-c"),
                    ],
                )
                connection.executemany(
                    """
                    INSERT INTO metric_samples (
                        observed_at, system_id, enclosure_key, enclosure_id, slot, slot_label,
                        metric_name, value_integer
                    ) VALUES (?, 'sys-a', 'enc-a', 'enc-a', ?, ?, 'temperature_c', ?)
                    """,
                    [
                        ((now - timedelta(minutes=3)).isoformat(), 0, "000", 30),
                        ((now - timedelta(minutes=2)).isoformat(), 519, "519", 40),
                        ((now - timedelta(minutes=1)).isoformat(), 519, "519", 41),
                        (now.isoformat(), 519, "519", 42),
                    ],
                )
                connection.commit()

            select_statements: list[str] = []
            original_connect = store._connect

            def traced_connect():
                connection = original_connect()
                connection.set_trace_callback(
                    lambda statement: select_statements.append(statement)
                    if statement.lstrip().upper().startswith("SELECT")
                    else None
                )
                return connection

            with patch.object(store, "_connect", side_effect=traced_connect):
                payload = store.list_scope_history(
                    "sys-a",
                    "enc-a",
                    slots=list(range(slot_count)),
                    event_limit=2,
                    metric_limits={"temperature_c": 2},
                    since=since,
                )

            self.assertEqual(len(payload), slot_count)
            self.assertEqual([e["current_value"] for e in payload[0]["events"]], ["slot0-a"])
            self.assertEqual(payload[0]["coverage"]["events"], "complete")
            self.assertEqual(
                [e["current_value"] for e in payload[519]["events"]],
                ["slot519-c", "slot519-b"],
            )
            self.assertEqual(payload[519]["coverage"]["events"], "truncated")
            self.assertEqual(
                [s["value"] for s in payload[519]["metrics"]["temperature_c"]],
                [42, 41],
            )
            self.assertEqual(payload[519]["coverage"]["metrics"]["temperature_c"], "truncated")
            event_selects = [sql for sql in select_statements if "FROM slot_events" in sql]
            metric_selects = [sql for sql in select_statements if "FROM metric_samples" in sql]
            self.assertEqual(len(event_selects), 1)
            self.assertEqual(len(metric_selects), 1)
            self.assertIn("ROW_NUMBER()", event_selects[0])
            self.assertIn("ROW_NUMBER()", metric_selects[0])

    def test_scope_density_probe_ignores_unrelated_enclosure_and_large_rollup_drives_from_quotas(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "history.db"
            store = HistoryStore(str(database_path))
            now = datetime.now(timezone.utc).replace(microsecond=0)
            since = (now - timedelta(hours=24)).isoformat()
            sparse_slots = list(range(347))
            with sqlite3.connect(database_path) as connection:
                # Populate an unrelated enclosure with 24,000 samples while keeping enc-sparse at 1 sample/slot.
                unrelated_rows = [
                    (
                        (now - timedelta(seconds=offset)).isoformat(),
                        "sys-a",
                        "enc-dense-other",
                        "enc-dense-other",
                        offset % 12,
                        f"{offset % 12:03d}",
                        "temperature_c",
                        35 + (offset % 5),
                    )
                    for offset in range(24000)
                ]
                sparse_rows = [
                    (
                        now.isoformat(),
                        "sys-a",
                        "enc-sparse",
                        "enc-sparse",
                        slot,
                        f"{slot:03d}",
                        "temperature_c",
                        30 + (slot % 10),
                    )
                    for slot in sparse_slots
                ]
                connection.executemany(
                    """
                    INSERT INTO metric_samples (
                        observed_at, system_id, enclosure_key, enclosure_id, slot, slot_label,
                        metric_name, value_integer
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    unrelated_rows + sparse_rows,
                )
                # Populate 1,000 hourly rollups on enc-rollup to verify the ROW_NUMBER rollup join drives from quotas.
                rollup_bucket = (now - timedelta(hours=2)).replace(minute=0, second=0).isoformat()
                connection.executemany(
                    """
                    INSERT INTO metric_rollups (
                        bucket_start, bucket_seconds, system_id, enclosure_key, enclosure_id,
                        slot, slot_label, metric_name, sample_count, value_sum, value_min,
                        value_max, last_value, last_observed_at, disk_identity_key
                    ) VALUES (?, 3600, 'sys-a', 'enc-rollup', 'enc-rollup', ?, ?, 'temperature_c', 1, 31.0, 31.0, 31.0, 31.0, ?, '')
                    """,
                    [(rollup_bucket, slot, f"{slot:04d}", rollup_bucket) for slot in range(1000)],
                )
                connection.commit()

            # 1. Unrelated dense enclosure must NOT switch enc-sparse onto UNION ALL.
            sparse_selects: list[str] = []
            original_connect = store._connect

            def traced_connect():
                connection = original_connect()
                connection.set_trace_callback(
                    lambda statement: sparse_selects.append(statement)
                    if statement.lstrip().upper().startswith("SELECT")
                    else None
                )
                return connection

            with patch.object(store, "_connect", side_effect=traced_connect):
                sparse_payload = store.list_scope_history(
                    "sys-a",
                    "enc-sparse",
                    slots=sparse_slots,
                    event_limit=1,
                    metric_limits={"temperature_c": 2},
                    since=since,
                )
            self.assertEqual(len(sparse_payload), 347)
            self.assertEqual(sparse_payload[0]["metrics"]["temperature_c"][0]["value"], 30)
            metric_selects = [
                sql
                for sql in sparse_selects
                if "FROM metric_samples" in sql and "GROUP BY slot, metric_name" not in sql
            ]
            self.assertEqual(len(metric_selects), 1)
            self.assertIn("ROW_NUMBER()", metric_selects[0])

            # 2. Large rollup fallback must drive the join from quotas and seek idx_metric_rollups_scope.
            rollup_sql, rollup_params = scope_history_queries.build_scope_metric_rollups_query(
                "sys-a",
                "enc-rollup",
                quotas=[(slot, 2, None) for slot in range(1000)],
                metric_name="temperature_c",
                bucket_seconds=3600,
                since=since,
                projection_sql=ROLLUP_TO_SAMPLE_PROJECTION,
                counter_metrics=ROLLUP_COUNTER_METRICS,
            )
            with closing(store._connect()) as connection:
                plan = [
                    str(row[3])
                    for row in connection.execute(f"EXPLAIN QUERY PLAN {rollup_sql}", rollup_params).fetchall()
                ]
            self.assertTrue(
                any("SEARCH metric_rollups USING INDEX idx_metric_rollups_scope" in line for line in plan),
                plan,
            )
            self.assertFalse(
                any("SCAN metric_rollups" in line for line in plan),
                plan,
            )
            # Ensure quotas (json_each) drives the join once BEFORE the rollup index seek.
            quota_scan_indices = [i for i, line in enumerate(plan) if "json_each" in line]
            rollup_seek_indices = [
                i for i, line in enumerate(plan) if "SEARCH metric_rollups USING INDEX idx_metric_rollups_scope" in line
            ]
            self.assertEqual(len(quota_scan_indices), 1, plan)
            self.assertTrue(rollup_seek_indices and quota_scan_indices[0] < rollup_seek_indices[0], plan)

            # 3. Substantial history older than `since` + an absent metric must stay on ROW_NUMBER().
            with sqlite3.connect(database_path) as connection:
                old_base = now - timedelta(days=30)
                old_rows = [
                    (
                        (old_base - timedelta(seconds=offset)).isoformat(),
                        "sys-a",
                        "enc-sparse",
                        "enc-sparse",
                        offset % 347,
                        f"{offset % 347:03d}",
                        "temperature_c",
                        28 + (offset % 4),
                    )
                    for offset in range(24000)
                ]
                connection.executemany(
                    """
                    INSERT INTO metric_samples (
                        observed_at, system_id, enclosure_key, enclosure_id, slot, slot_label,
                        metric_name, value_integer
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    old_rows,
                )
                connection.commit()

            aged_selects: list[str] = []

            def traced_aged_connect():
                connection = original_connect()
                connection.set_trace_callback(
                    lambda statement: aged_selects.append(statement)
                    if statement.lstrip().upper().startswith("SELECT")
                    else None
                )
                return connection

            with patch.object(store, "_connect", side_effect=traced_aged_connect):
                aged_payload = store.list_scope_history(
                    "sys-a",
                    "enc-sparse",
                    slots=sparse_slots,
                    event_limit=1,
                    metric_limits={"temperature_c": 2, "bytes_read": 2},
                    since=since,
                )
            self.assertEqual(len(aged_payload), 347)
            self.assertEqual(aged_payload[0]["metrics"]["temperature_c"][0]["value"], 30)
            self.assertEqual(aged_payload[0]["metrics"]["bytes_read"], [])
            aged_metric_selects = [
                sql
                for sql in aged_selects
                if "FROM metric_samples" in sql and "GROUP BY slot, metric_name" not in sql
            ]
            self.assertEqual(len(aged_metric_selects), 2)
            for sql in aged_metric_selects:
                self.assertIn("ROW_NUMBER()", sql)
                self.assertNotIn("UNION ALL", sql)
            rollup_payload = store.list_scope_history(
                "sys-a",
                "enc-rollup",
                slots=list(range(1000)),
                event_limit=0,
                metric_limits={"temperature_c": 2},
                since=since,
            )
            self.assertEqual(len(rollup_payload), 1000)
            self.assertEqual(rollup_payload[999]["metrics"]["temperature_c"][0]["value"], 31)
            self.assertEqual(rollup_payload[999]["metrics"]["temperature_c"][0]["rollup_seconds"], 3600)


if __name__ == "__main__":
    unittest.main()
