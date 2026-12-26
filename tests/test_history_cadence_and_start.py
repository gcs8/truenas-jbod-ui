"""History keeps its rhythm, starts beside another copy, and names the real fault.

A scheduled pass never skips its readings because it started a little faster
than the last one (#2044). The first pass after a restart waits for SMART
readings that nothing has saved yet. A second copy of History waits for the
write lock at the start (#2099). An old SQLite is not reported as damaged
History (#2102). The wait of segmented cleanup survives a restart (#1914).
"""

from __future__ import annotations

import asyncio
import errno
import http.server
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from history_service import collector as collector_module
from history_service import main as history_main
from history_service import startup, store_backup
from history_service.collector import HistoryCollectionStopping, HistoryCollector
from history_service.config import HistorySettings, get_history_settings
from history_service.diagnostics import collection_failure_log_fields
from history_service.migration_lock import HistoryWriteLockBusy, history_write_lock
from history_service.scope_enumeration import ScopeSnapshot
from history_service.scheduled_backup import read_scheduled_backup_status
from history_service.store import HistoryStore, validated_import_counts
from history_service.system_backup import SystemBackupService

NOW = datetime(2030, 1, 2, 12, 0, tzinfo=timezone.utc)


def backup_status(success_at: datetime) -> dict:
    return {
        "schema_version": 1,
        "enabled": True,
        "included_groups": ["config_file", "history_db"],
        "success_count": 1,
        "failure_count": 0,
        "last_attempt_at": success_at.isoformat(),
        "last_success_at": success_at.isoformat(),
        "last_failure_at": None,
        "last_size_bytes": 123,
        "last_sha256": "a" * 64,
        "last_artifact_name": "jbod-scheduled-backup-20300102T030405Z-00000001.7z",
        "last_absent_groups": [],
        "last_retention_removed": 0,
        "last_error_code": None,
    }


class _TempFolder(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def settings(self, **values: object) -> HistorySettings:
        return HistorySettings(
            sqlite_path=str(self.folder / "history.db"),
            backup_dir=str(self.folder / "backups"),
            startup_grace_seconds=0,
            **values,
        )


class CadenceTests(_TempFolder):
    def run_passes(self, delays: list[float], work: float = 10.0, **settings: object) -> dict[str, list[float]]:
        """Run the real loop on a made-up clock; pass n starts ``delays[n]`` late and takes ``work``."""

        settings = self.settings(backup_interval_seconds=0, **settings)
        collector = HistoryCollector(settings, HistoryStore(settings.sqlite_path))
        clock = [0.0]
        starts = iter(delays)
        seen: dict[str, str] = {}
        # When each pass started, and the numbers of the passes that did each job.
        read: dict[str, list[float]] = {"passes": [], "fast": [], "slow": [], "retention": []}

        def pause() -> tuple[bool, None]:  # The pass asks this between its tick and its own start.
            clock[0] += next(starts)
            return False, None

        async def enumerate_scopes(**_: object) -> list:
            read["passes"].append(clock[0])
            clock[0] += work
            return []

        async def wait(seconds: float) -> None:
            clock[0] += seconds
            for name in ("fast", "slow"):
                stamp = getattr(collector, f"last_{name}_metrics_at")
                if stamp != seen.get(name):
                    seen[name] = stamp
                    read[name].append(len(read["passes"]) - 1)
            if len(read["passes"]) == len(delays):
                collector._stopping.set()

        def retention(now: datetime, **_: object) -> None:
            if collector._retention_due(now):
                collector.last_retention_attempt_at = now.isoformat()
                read["retention"].append(len(read["passes"]) - 1)

        with (
            patch.object(collector, "collection_pause", pause),
            patch.object(collector, "status", return_value={}),
            patch.object(collector, "_enumerate_scopes", enumerate_scopes),
            patch.object(collector, "_wait_stopping", wait),
            patch.object(collector, "_run_retention_if_due", retention),
            patch.object(collector_module.time, "perf_counter", lambda: clock[0]),
            patch.object(collector_module, "utcnow", lambda: NOW + timedelta(seconds=clock[0])),
        ):
            asyncio.run(asyncio.wait_for(collector._run_loop(), 60))
        return read

    def test_every_pass_reads_whatever_its_start_delay(self) -> None:
        for name, delays in {
            "slower, then faster": [0.0, 2.5, 0.0, 0.4, 0.1, 3.0, 0.0] * 4,
            "a rounded microsecond": [0.0, 0.0000006, 0.0000001, 0.0000009, 0.0] * 5,
            "always the same": [0.2] * 26,
        }.items():
            with self.subTest(name):
                read = self.run_passes(delays)
                self.assertEqual(read["fast"], list(range(len(delays))))
                gaps = [b - a for a, b in zip(read["passes"], read["passes"][1:])]
                self.assertGreaterEqual(min(gaps), 299.0)
                self.assertLess(max(gaps), 304.0)
                # The first pass reads only temperatures. Then: at once, and every 12th pass.
                self.assertEqual(read["slow"], list(range(1, len(delays), 12)))
                self.assertEqual(read["retention"], list(range(0, len(delays), 12)))

    def test_an_overrun_skips_the_ticks_it_covered(self) -> None:
        read = self.run_passes([0.0, 1.0, 0.0, 1.0, 0.0], work=310.0)
        gaps = [b - a for a, b in zip(read["passes"], read["passes"][1:])]
        self.assertEqual([round(gap) for gap in gaps], [601, 600, 601, 600])
        self.assertEqual(len(read["fast"]), 5)

    def test_a_pass_soon_after_a_manual_refresh_reads_nothing_new(self) -> None:
        for age, due in ((60, False), (240, False), (298, False), (299, True), (300, True)):
            with self.subTest(age=age):
                stamp = (NOW - timedelta(seconds=age)).isoformat()
                self.assertIs(HistoryCollector._interval_due(stamp, 300, NOW), due)
        self.assertFalse(HistoryCollector._interval_due(NOW.isoformat(), 1, NOW))


class FirstPassTests(_TempFolder):
    def test_the_first_pass_waits_for_smart_readings_that_nothing_has_saved(self) -> None:
        """The main UI restarted too, so a cached read has to ask the disks first."""

        class MainUI(http.server.BaseHTTPRequestHandler):
            def answer(self, payload: dict) -> None:
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

            def do_GET(self) -> None:
                self.answer({
                    "selected_system_id": "core", "selected_enclosure_id": "shelf",
                    "slots": [{"slot": 0, "present": True, "serial": "SANITIZED-1", "device_name": "da0"}],
                })

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers["Content-Length"]))
                time.sleep(0.6)
                self.answer({"summaries": [{"slot": 0, "summary": {"available": True, "temperature_c": 31}}]})

            def log_message(self, *_: object) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MainUI)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        settings = self.settings(source_base_url=f"http://127.0.0.1:{server.server_port}")
        store = HistoryStore(settings.sqlite_path)
        collector = HistoryCollector(settings, store)

        def first_pass(kind: str):
            return collector.run_once(
                force_fast=True, include_due_intervals=False, cached_root_only=True, collection_kind=kind,
            )

        with patch.object(collector_module, "CACHED_SMART_REQUEST_TIMEOUT_SECONDS", 0.1):
            with self.assertRaisesRegex(Exception, "every SMART request failed"):
                asyncio.run(first_pass("manual"))  # A person waits for this one, so it stays short.
            asyncio.run(first_pass("background"))
            self.assertIsNotNone(collector.last_success_at)
            self.assertEqual(store.counts()["metric_sample_count"], 1)
            # Later passes keep the short limit: by then the readings are saved.
            with self.assertRaisesRegex(Exception, "every SMART request failed"):
                asyncio.run(first_pass("background"))


class SecondCopyStartTests(_TempFolder):
    def load(self, **kwargs: object):
        environment = {"HISTORY_SQLITE_PATH": str(self.folder / "history.db"), "HISTORY_BACKUP_DIR": str(self.folder / "b")}
        get_history_settings.cache_clear()
        self.addCleanup(get_history_settings.cache_clear)
        with patch.dict(os.environ, environment), patch.object(history_main, "configure_sqlite_temporary_directory"):
            return history_main.load_history_runtime(**kwargs)

    def test_it_waits_until_the_first_copy_has_written(self) -> None:
        database = self.folder / "history.db"
        HistoryStore(str(database))
        held, release = threading.Event(), threading.Event()

        def first_copy() -> None:
            with history_write_lock(database, blocking=False):
                held.set()
                release.wait(30)

        writer = threading.Thread(target=first_copy)
        writer.start()
        self.addCleanup(writer.join)
        self.addCleanup(release.set)
        self.assertTrue(held.wait(30))
        waits: list[float] = []

        def sleep(seconds: float) -> None:
            waits.append(seconds)
            if len(waits) == 3:
                release.set()
                writer.join(30)

        _settings, store, reason = self.load(sleep=sleep)
        self.assertIsNotNone(store)
        self.assertIsNone(reason)
        self.assertEqual(len(waits), 3)

    def test_a_folder_that_stays_locked_ends_the_start_with_one_sentence(self) -> None:
        database = self.folder / "history.db"
        HistoryStore(str(database))
        before = database.read_bytes()
        waits: list[float] = []
        with (
            history_write_lock(database, blocking=False),
            self.assertLogs("history_service.startup", level="ERROR") as logs,
            self.assertRaises(SystemExit) as stopped,  # not a process that stays up and never tries again
        ):
            self.load(sleep=waits.append)
        self.assertEqual(stopped.exception.code, 1)
        self.assertEqual(sum(waits), startup.WRITE_LOCK_WAIT_SECONDS)
        self.assertEqual([record.getMessage() for record in logs.records], [startup.WRITE_LOCK_BUSY_REASON])
        self.assertIsNone(logs.records[0].exc_info)
        self.assertEqual(database.read_bytes(), before)


class OldSqliteTests(_TempFolder):
    def test_the_count_check_needs_no_function_that_debian_12_lacks(self) -> None:
        store = HistoryStore(str(self.folder / "history.db"))

        def deny(action: int, _first: object, second: object, *_: object) -> int:
            return sqlite3.SQLITE_DENY if (action, second) == (sqlite3.SQLITE_FUNCTION, "octet_length") else sqlite3.SQLITE_OK

        with closing(sqlite3.connect(store.file_path)) as connection:
            limit = connection.getlimit(sqlite3.SQLITE_LIMIT_LENGTH)
            connection.set_authorizer(deny)
            self.assertEqual(validated_import_counts(connection), ())
            self.assertEqual(connection.getlimit(sqlite3.SQLITE_LIMIT_LENGTH), limit)

    def test_only_damage_is_called_damage(self) -> None:
        settings = self.settings()
        store = HistoryStore(settings.sqlite_path)
        service = SystemBackupService(settings, store)
        passphrase = "synthetic-passphrase"
        artifact = service.export_bundle_to_file(
            encrypt=True, passphrase=passphrase, included_paths=["history_db"], packaging="tar.zst",
        )
        self.addCleanup(artifact.cleanup)

        def check() -> None:
            service.preflight_scheduled_bundle_file(
                artifact.path, passphrase=passphrase, expected_groups=["history_db"],
            )

        check()
        for error, kind, text in (
            (sqlite3.OperationalError("no such function: synthetic"), store_backup.HistoryCheckError, "could not be checked"),
            (sqlite3.OperationalError("database or disk is full"), store_backup.HistoryCheckError, "could not be checked"),
            (sqlite3.DatabaseError("database disk image is malformed"), store_backup.HistoryBackupError, "damaged. Restore"),
            (ValueError("synthetic"), store_backup.HistoryBackupError, "damaged. Restore"),
        ):
            with (
                self.subTest(error=error),
                patch("history_service.system_backup.validated_import_counts", side_effect=error),
                self.assertRaises(ValueError) as refused,
            ):
                check()
            self.assertIs(type(refused.exception), kind)
            self.assertIn(text, str(refused.exception))
            self.assertNotIn("synthetic", str(refused.exception))


class SegmentedCleanupWaitTests(_TempFolder):
    def setUp(self) -> None:
        super().setUp()
        self.status_file = self.folder / "scheduled-backup.json"

    def restart(self) -> HistoryCollector:
        settings = self.settings(
            segment_catalog_path=str(self.folder / "segments" / "catalog.json"),
            scheduled_backup_status_file=str(self.status_file),
            retention_interval_seconds=3600,
        )
        store = HistoryStore(settings.sqlite_path, segment_catalog_path=settings.segment_catalog_path)
        collector = HistoryCollector(settings, store)
        collector._enumerate_scopes = AsyncMock(return_value=[])  # type: ignore[method-assign]
        return collector

    def slow_pass(self, collector: HistoryCollector, now: datetime) -> str | None:
        result = {"total_rows_removed": 0, "batches_completed": 1, "has_more": False}
        with (
            patch.object(collector_module, "utcnow", return_value=now),
            patch.object(collector.store, "maintain_retention", return_value=result) as self.prune,
        ):
            asyncio.run(collector.run_once(force_slow=True))
            return collector.degraded_reason()

    def write_status(self, success_at: datetime) -> None:
        self.status_file.write_text(json.dumps(backup_status(success_at)), encoding="utf-8")
        self.status_file.chmod(0o640)

    def test_restarts_do_not_begin_the_wait_again(self) -> None:
        self.assertIsNone(self.slow_pass(self.restart(), NOW))
        self.assertIsNone(self.slow_pass(self.restart(), NOW + timedelta(minutes=90)))
        late = self.restart()
        self.assertIn("FULL backup", self.slow_pass(late, NOW + timedelta(minutes=121)) or "")
        self.assertEqual(late.last_retention_skip_until, (NOW + timedelta(hours=2)).isoformat())
        self.prune.assert_not_called()
        # Unsegmented History may prune when its own wait ends. This is not that wait.
        self.assertIsNone(late.store.read_retention_wait_anchor())

        # A FULL backup ends it, and the next missing one starts a new wait.
        self.write_status(NOW + timedelta(minutes=130))
        self.assertIsNone(self.slow_pass(self.restart(), NOW + timedelta(minutes=140)))
        self.prune.assert_called_once()
        self.status_file.unlink()
        after = self.restart()
        self.assertIsNone(self.slow_pass(after, NOW + timedelta(days=3)))
        self.assertEqual(after.last_retention_skip_until, (NOW + timedelta(days=3, hours=2)).isoformat())

    def test_a_wait_that_cannot_be_stored_still_ends(self) -> None:
        collector = self.restart()
        with patch.object(collector.store, "start_retention_wait", side_effect=sqlite3.OperationalError("locked")):
            self.assertIsNone(self.slow_pass(collector, NOW))
            self.assertIn("FULL backup", self.slow_pass(collector, NOW + timedelta(hours=2)) or "")
        # Once it can be stored, it counts from its real start.
        self.slow_pass(collector, NOW + timedelta(hours=3))
        self.assertIn("FULL backup", self.slow_pass(self.restart(), NOW + timedelta(hours=4)) or "")

    def test_a_backup_that_was_already_used_is_not_a_missing_backup(self) -> None:
        self.write_status(NOW - timedelta(hours=1))
        self.assertIsNone(self.slow_pass(self.restart(), NOW))
        self.prune.assert_called_once()
        for hours in (1, 3, 6):
            collector = self.restart()
            self.assertIsNone(self.slow_pass(collector, NOW + timedelta(hours=hours)))
            self.prune.assert_not_called()  # one backup permits one clean-up
            self.assertIsNone(collector.last_retention_skip_reason)
            self.assertIsNone(collector.last_retention_skip_until)

    def test_a_status_file_that_stops_answering_counts_as_no_status(self) -> None:
        self.write_status(NOW)
        self.assertIsNotNone(read_scheduled_backup_status(self.status_file))
        with patch("history_service.scheduled_backup.os.fstat", side_effect=OSError(errno.EIO, "synthetic")):
            self.assertIsNone(read_scheduled_backup_status(self.status_file))


class CollectorWriteLockWaitTests(_TempFolder):
    def _scope(self, system_id: str = "sys-a", enclosure_id: str = "enc-1") -> ScopeSnapshot:
        slot = {
            "slot": 1, "label": "Bay 1", "present": True, "slot_occupancy": "present", "state": "ok",
            "device": "da1", "serial": f"SER-{system_id}", "model": "SYN-DISK", "health": "HEALTHY",
            "identify_active": False,
        }
        return ScopeSnapshot(
            system_id=system_id, system_label=system_id, enclosure_id=enclosure_id, enclosure_label=enclosure_id,
            snapshot={"system_id": system_id, "system_label": system_id, "enclosure_id": enclosure_id,
                      "enclosure_label": enclosure_id, "slots": [slot]},
        )

    def _collector(self) -> tuple[HistoryStore, HistoryCollector]:
        settings = self.settings(backup_interval_seconds=0)
        store = HistoryStore(settings.sqlite_path)
        return store, HistoryCollector(settings, store)

    def _patches(self, collector: HistoryCollector, scopes: list[ScopeSnapshot]):
        summary = {1: {"available": True, "temperature_c": 34, "smart_health_status": "PASSED"}}
        return (
            patch.object(collector, "_enumerate_scopes", AsyncMock(return_value=scopes)),
            patch.object(collector, "_fetch_smart_summaries", AsyncMock(return_value=summary)),
            patch.object(collector, "_run_retention_if_due"),
        )

    def test_collector_waits_out_brief_health_probe_lock_off_event_loop(self) -> None:
        store, collector = self._collector()
        probe_entered, release_probe, probe_done = threading.Event(), threading.Event(), threading.Event()
        write_waiting = threading.Event()
        original_readonly = store._readonly_connection

        def slow_readonly(*args: object, **kwargs: object):
            probe_entered.set()
            release_probe.wait(5)
            return original_readonly(*args, **kwargs)

        probe_thread = threading.Thread(
            target=lambda: (store.quarantine_recovery_status(probe=True), probe_done.set())
        )

        async def fetch_smart_then_probe(*_args: object, **_kwargs: object):
            probe_thread.start()
            self.assertTrue(probe_entered.wait(5))
            return {1: {"available": True, "temperature_c": 34, "smart_health_status": "PASSED"}}

        original_wait = collector._index_build_stopping.wait

        def notify_wait(timeout: float | None = None) -> bool:
            write_waiting.set()
            return original_wait(timeout)

        async def drive() -> bool:
            loop = asyncio.get_running_loop()
            p1, _, p3 = self._patches(collector, [self._scope()])
            with (
                patch.object(store, "_readonly_connection", side_effect=slow_readonly),
                patch.object(collector._index_build_stopping, "wait", side_effect=notify_wait),
                p1, patch.object(collector, "_fetch_smart_summaries", side_effect=fetch_smart_then_probe), p3,
            ):
                pass_task = asyncio.create_task(
                    collector.run_once(force_fast=True, include_due_intervals=False, collection_kind="background")
                )
                self.assertTrue(await asyncio.to_thread(write_waiting.wait, 5))
                heartbeat = loop.create_future()
                loop.call_soon(heartbeat.set_result, True)
                ran_on_loop = await asyncio.wait_for(heartbeat, 1)
                release_probe.set()
                await asyncio.wait_for(pass_task, 10)
                probe_thread.join(5)
            return ran_on_loop

        self.assertTrue(asyncio.run(drive()))
        self.assertTrue(probe_done.is_set())
        self.assertEqual(store.counts()["tracked_slots"], 1)
        self.assertEqual(store.counts()["metric_sample_count"], 1)

    def test_collector_fails_fast_on_migration_restore_and_rotation_and_names_holder(self) -> None:
        for kind in ("migration", "restore", "rotation"):
            with self.subTest(holder=kind):
                store, collector = self._collector()
                p1, p2, p3 = self._patches(collector, [self._scope()])
                started = time.monotonic()
                with history_write_lock(store.file_path, blocking=False, holder=kind), p1, p2, p3:
                    with self.assertRaises(HistoryWriteLockBusy) as caught:
                        asyncio.run(collector.run_once(force_fast=True, include_due_intervals=False, collection_kind="background"))
                self.assertLess(time.monotonic() - started, 0.5)
                self.assertEqual(caught.exception.holder, kind)
                self.assertIn(kind, str(caught.exception))
                self.assertEqual(
                    collection_failure_log_fields(caught.exception, stage="slot_state_write", scope_id="sys-a")["lock_holder"],
                    kind,
                )
                self.assertEqual(store.counts()["tracked_slots"], 0)

    def test_collector_wait_cancels_promptly_at_shutdown_without_deadlock(self) -> None:
        store, collector = self._collector()
        p1, p2, p3 = self._patches(collector, [self._scope()])
        write_waiting = threading.Event()
        original_wait = collector._index_build_stopping.wait

        def notify_wait(timeout: float | None = None) -> bool:
            write_waiting.set()
            return original_wait(timeout)

        async def drive() -> float:
            with (
                history_write_lock(store.file_path, blocking=False, holder="health_probe"),
                patch.object(collector._index_build_stopping, "wait", side_effect=notify_wait),
                p1, p2, p3,
            ):
                task = asyncio.create_task(
                    collector.run_once(force_fast=True, include_due_intervals=False, collection_kind="background")
                )
                self.assertTrue(await asyncio.to_thread(write_waiting.wait, 5))
                stop_started = time.monotonic()
                stop_task = asyncio.create_task(collector.stop())
                with self.assertRaises(HistoryCollectionStopping):
                    await asyncio.wait_for(task, 2)
                await asyncio.wait_for(stop_task, 2)
                return time.monotonic() - stop_started

        self.assertLess(asyncio.run(drive()), 0.5)
        self.assertEqual(store.counts()["tracked_slots"], 0)

    def test_collector_respects_pass_lock_wait_budget_and_never_writes_while_locked(self) -> None:
        store, collector = self._collector()
        p1, p2, p3 = self._patches(collector, [self._scope("sys-a"), self._scope("sys-b")])
        with (
            patch.object(collector_module, "COLLECTOR_WRITE_LOCK_WAIT_SECONDS", 0.25),
            patch.object(collector_module, "COLLECTOR_PASS_WRITE_LOCK_BUDGET_SECONDS", 0.15),
            history_write_lock(store.file_path, blocking=False, holder="backup"),
            p1, p2, p3,
        ):
            started = time.monotonic()
            with self.assertRaises(HistoryWriteLockBusy) as caught:
                asyncio.run(collector.run_once(force_fast=True, include_due_intervals=False, collection_kind="background"))
            elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 0.12)
        self.assertLess(elapsed, 0.23)
        self.assertEqual(caught.exception.holder, "backup")
        self.assertEqual(store.counts()["tracked_slots"], 0)


if __name__ == "__main__":
    unittest.main()
