"""Slow or failing History reads: one fixed window per request, and exports that survive (#1988)."""

from __future__ import annotations

import http.client
import io
import json
import sqlite3
import tempfile
import unittest
import urllib.error
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from app.config import HistoryConfig, Settings
from app.services.history_backend import HistoryBackendBusyError, HistoryBackendClient
from app.services.snapshot_export import (
    EXPORT_HISTORY_CACHE,
    EXPORT_RENDER_CACHE,
    EXPORT_ZIP_CACHE,
    HISTORY_UNAVAILABLE_COPY_NOTE,
    SnapshotExportService,
)
from app.routes import templates
from history_service import main as history_main
from history_service.store import HistoryStore
from tests import test_history_bulk_bounds as bulk_bounds
from tests.test_segmented_history_reader import _write_covering_catalog
from tests.test_snapshot_export import (
    build_rear_snapshot,
    build_request,
    build_snapshot,
    build_storage_view_runtime,
)

START = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
http_request = bulk_bounds.HistoryBulkRouteBoundsTests._http_request
BUNDLE = "/api/history/scopes/bundle"


class SteppedDateTime(datetime):
    current = START

    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return cls.current if tz is None else cls.current.astimezone(tz)


class FixedReadWindowTests(unittest.TestCase):
    def setUp(self) -> None:
        SteppedDateTime.current = START
        clock = patch("history_service.operation_bounds.datetime", SteppedDateTime)
        clock.start()
        self.addCleanup(clock.stop)

    @staticmethod
    def _document(hours: int) -> dict[str, Any]:
        return {
            "scopes": [
                {"system_id": "synthetic", "enclosure_id": name, "slots": [0]} for name in ("front", "middle", "rear")
            ],
            "metrics": ["temperature_c"], "since": (START - timedelta(hours=hours)).isoformat(),
            "event_limit": 1, "metric_limit": 1,
        }

    def test_slow_enclosures_do_not_age_the_window_of_the_next_one(self) -> None:
        for segmented in (False, True):
            for hours in (720, 8760):
                with self.subTest(segmented=segmented, hours=hours), tempfile.TemporaryDirectory() as directory:
                    SteppedDateTime.current = START
                    store = HistoryStore(str(Path(directory) / "hot.sqlite3"), recover_unreadable_database=False)
                    with closing(sqlite3.connect(store.file_path)) as connection, connection:
                        connection.executemany(
                            "INSERT INTO metric_samples (observed_at, system_id, enclosure_key, slot, slot_label,"
                            " metric_name, value_integer) VALUES (?, 'synthetic', ?, 0, '0', 'temperature_c', 30)",
                            [((START - timedelta(hours=1)).isoformat(), name) for name in ("front", "middle", "rear")],
                        )
                    if segmented:
                        store.segment_catalog_path = Path(directory) / "catalog.json"
                        _write_covering_catalog(store.segment_catalog_path, [])
                    read = store.list_scope_history

                    def slow_read(*args: Any, **kwargs: Any) -> Any:
                        result = read(*args, **kwargs)
                        SteppedDateTime.current += timedelta(minutes=5)
                        return result

                    with (
                        patch.object(history_main, "store", store),
                        patch.object(store, "list_scope_history", side_effect=slow_read),
                    ):
                        response = http_request("POST", BUNDLE, json=self._document(hours))
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(
                        [scope["histories"]["0"]["latest_values"] for scope in response.json()["scopes"]],
                        [{"temperature_c": 30}] * 3,
                    )

    def test_a_one_year_request_may_wait_before_history_accepts_it(self) -> None:
        for waited, status in ((30, 200), (61, 422)):
            with self.subTest(waited=waited), patch.object(
                history_main, "store", Mock(list_scope_history=Mock(return_value={})),
            ):
                SteppedDateTime.current = START + timedelta(seconds=waited)
                response = http_request("POST", BUNDLE, json=self._document(8760))
                self.assertEqual(response.status_code, status, response.text)

    def test_a_limit_reached_while_reading_is_refused_not_a_server_error(self) -> None:
        too_many = {0: {"events": [{}] * 50, "metrics": {}}}
        with patch.object(history_main, "store", Mock(list_scope_history=Mock(return_value=too_many))):
            response = http_request("POST", BUNDLE, json=self._document(24))
        self.assertEqual(response.status_code, 413, response.text)
        self.assertEqual(response.json()["detail"], "History request exceeds returned_rows limit.")


class ExportWithFailingHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._clear_caches()
        self.addCleanup(self._clear_caches)

    @staticmethod
    def _clear_caches() -> None:
        for cache in (EXPORT_HISTORY_CACHE, EXPORT_RENDER_CACHE, EXPORT_ZIP_CACHE):
            cache.clear()

    @staticmethod
    def _arguments(scope: str) -> dict[str, Any]:
        snapshot = build_snapshot()
        arguments: dict[str, Any] = dict(
            request=build_request(), snapshot=snapshot, selected_slot=0, history_window_hours=24,
            history_panel_open=True, io_chart_mode="total", packaging="html",
        )
        if scope == "several enclosures":
            arguments["live_enclosure_snapshots"] = {"front": snapshot, "rear": build_rear_snapshot()}
        if scope == "storage view":
            arguments["storage_view_runtime"] = build_storage_view_runtime()
        return arguments

    @staticmethod
    def _exporter(service_url: str = "http://synthetic-history.invalid") -> SnapshotExportService:
        client = HistoryBackendClient(HistoryConfig(service_url=service_url))
        return SnapshotExportService(Settings(), client, templates)

    async def test_every_export_says_history_was_unavailable_after_any_history_error(self) -> None:
        def answer(failure: int | str | Exception) -> Any:
            def urlopen(request: Any, timeout: float | None = None) -> Any:
                # The health check passes, so only the read itself fails.
                if request.full_url.endswith("/healthz"):
                    body = b'{"status": "ok"}'
                elif failure == "stopped":
                    raise urllib.error.URLError("synthetic refusal")
                elif isinstance(failure, http.client.IncompleteRead):
                    response = Mock(read=Mock(side_effect=failure), headers={})
                    return Mock(__enter__=Mock(return_value=response), __exit__=Mock(return_value=False))
                elif isinstance(failure, Exception):
                    raise failure
                elif isinstance(failure, int):
                    raise urllib.error.HTTPError(request.full_url, failure, "synthetic", {}, io.BytesIO())  # type: ignore[arg-type]
                else:
                    body = failure.encode()
                response = Mock(read=Mock(return_value=body), headers={})
                return Mock(__enter__=Mock(return_value=response), __exit__=Mock(return_value=False))
            return urlopen

        for scope in ("one enclosure", "several enclosures", "storage view"):
            for failure in (
                503, 500, 422, 413, 404, "stopped", "not json", '{"scopes": 1}',
                http.client.IncompleteRead(b'{"scopes":'), http.client.BadStatusLine("NOT-HTTP-BANNER"),
            ):
                with self.subTest(scope=scope, failure=failure):
                    self._clear_caches()
                    exporter = self._exporter()
                    arguments = self._arguments(scope)
                    with patch("urllib.request.OpenerDirector.open", side_effect=answer(failure)):
                        estimate = await exporter.estimate_enclosure_snapshot_export(**arguments)
                        self._clear_caches()
                        artifact = await exporter.build_enclosure_snapshot_export(**arguments)
                    rendered = next(iter(EXPORT_RENDER_CACHE.values())).value
                    self.assertTrue(estimate["history_omitted"])
                    self.assertIn(HISTORY_UNAVAILABLE_COPY_NOTE, artifact.content.decode())
                    self.assertTrue(rendered.history_cache)
                    self.assertEqual({item["available"] for item in rendered.history_cache.values()}, {False})
                    self.assertFalse(EXPORT_HISTORY_CACHE, "A failed read must not be reused.")

    async def test_no_export_shows_history_when_none_is_configured(self) -> None:
        for scope in ("one enclosure", "several enclosures", "storage view"):
            with self.subTest(scope=scope):
                self._clear_caches()
                artifact = await self._exporter("").build_enclosure_snapshot_export(**self._arguments(scope))
                rendered = next(iter(EXPORT_RENDER_CACHE.values())).value
                self.assertEqual(rendered.history_cache, {})
                self.assertNotIn(HISTORY_UNAVAILABLE_COPY_NOTE, artifact.content.decode())

    async def test_one_timeout_covers_the_whole_export(self) -> None:
        exporter = self._exporter()
        arguments = self._arguments("several enclosures")

        def separate(*, scopes, **kwargs):
            return [[scope] for scope in scopes]

        def hang(request, timeout):
            SteppedDateTime.current += timedelta(seconds=timeout)
            raise TimeoutError

        with (
            patch.object(exporter, "_history_scope_batches", separate),
            patch("app.services.snapshot_export.datetime", SteppedDateTime),
            patch("history_service.operation_bounds.datetime", SteppedDateTime),
            patch("urllib.request.OpenerDirector.open", side_effect=hang) as send,
        ):
            estimate = await exporter.estimate_enclosure_snapshot_export(**arguments)
            self.assertTrue(estimate["history_omitted"])
            self.assertEqual(send.call_count, 1)
            self._clear_caches()
            artifact = await exporter.build_enclosure_snapshot_export(**arguments)
            self.assertEqual(send.call_count, 2)
        self.assertIn(HISTORY_UNAVAILABLE_COPY_NOTE, artifact.content.decode())
        histories = next(iter(EXPORT_RENDER_CACHE.values())).value.history_cache
        self.assertEqual(len(histories), sum(len(s.slots) for s in arguments["live_enclosure_snapshots"].values()))
        self.assertEqual({item["available"] for item in histories.values()}, {False})

    async def test_one_refused_batch_keeps_the_history_of_the_others(self) -> None:
        exporter = self._exporter()
        scopes = [{"system_id": "synthetic", "enclosure_id": name, "slots": [0]} for name in ("front", "rear")]

        async def send(_path: str, document: dict[str, Any]) -> dict[str, Any]:
            if document["scopes"][0]["enclosure_id"] == "front":
                raise HistoryBackendBusyError()
            return {"scopes": [{**scope, "histories": {"0": {"metrics": {}}}} for scope in document["scopes"]]}

        with (
            patch.object(exporter, "_history_scope_batches", return_value=[[scope] for scope in scopes]),
            patch.object(exporter.history_backend, "_send_json", AsyncMock(side_effect=send)),
        ):
            payloads = await exporter._get_batched_scopes_history(
                scopes=scopes, window_hours=8760, metrics=["temperature_c"], event_limit=1, metric_limit=1,
            )
        self.assertEqual(
            [(item["enclosure_id"], item["histories"]["0"]["available"]) for item in payloads],
            [("front", False), ("rear", True)],
        )
        self.assertNotIn("503", json.dumps(payloads))


if __name__ == "__main__":
    unittest.main()
