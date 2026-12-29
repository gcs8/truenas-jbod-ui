"""#910: a large upgraded history database answers before its new indexes exist.

The first v0.24.0-beta.1 start built five chronological indexes before the
service listened. On a 4 GB production database that took 58.7 seconds, so the
healthcheck failed and the image-only upgrade rolled back. Small databases
still build them inline; large ones defer them to the collector.
"""
from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from history_service import store as store_module
from history_service import collector as collector_module
from history_service.collector import HistoryCollector
from history_service.config import HistorySettings
from history_service.store import CHRONOLOGICAL_INDEXES, HistoryStore

CHRONOLOGICAL_NAMES = {name for name, _ in CHRONOLOGICAL_INDEXES}


def _indexes(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as connection:
        return {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE '%chronological'"
            )
        }


def _legacy_database(path: Path, samples: int) -> None:
    """A started database whose chronological indexes predate this release."""

    HistoryStore(str(path), recover_unreadable_database=False)
    with closing(sqlite3.connect(path)) as connection, connection:
        for name in CHRONOLOGICAL_NAMES:
            connection.execute(f"DROP INDEX IF EXISTS {name}")
        connection.executemany(
            """INSERT INTO metric_samples (
                observed_at, system_id, enclosure_key, slot, slot_label,
                metric_name, value_integer, disk_identity_key
            ) VALUES (?, 'system-1', 'enclosure-1', ?, 'slot', 'temperature_c', 30, 'disk')""",
            [("2026-01-01T00:00:00+00:00", index % 60) for index in range(samples)],
        )


class DeferredChronologicalIndexTests(unittest.TestCase):
    def test_event_home_index_is_optional_even_on_a_small_hot_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.db"
            store = HistoryStore(str(path))
            collector = HistoryCollector(HistorySettings(sqlite_path=str(path)), store)

            def built():
                with closing(sqlite3.connect(path)) as db:
                    return any(row[1] == "idx_slot_events_disk_home" for row in db.execute("PRAGMA index_list(slot_events)"))

            self.assertFalse(built())
            with patch.object(store, "build_chronological_index", side_effect=sqlite3.OperationalError("readonly")):
                collector._build_event_index()
            self.assertFalse(built())
            self.assertFalse(collector.collection_pause()[0])
            with patch.object(store, "build_chronological_index") as build:
                collector._build_event_index()  # Not again at once for the same file.
                build.assert_not_called()
                collector._event_index_retry = (0, 0), collector._event_index_retry[1]  # A restore brought another file.
                collector._pause_for_damage(sqlite3.DatabaseError("database disk image is malformed"))
                collector._build_event_index()  # Damaged: nothing is written, whoever found it.
                build.assert_not_called()
            store.clear_collection_pause()
            collector._paused_in_memory_at = None
            self.assertFalse(collector.collection_pause()[0])
            calls = []

            async def collect(**kwargs):
                calls.append(built())
                if len(calls) == 2:
                    collector._stopping.set()

            async def no_delay(_):
                pass

            with patch.object(collector, "run_once", collect), patch.object(collector, "_wait_stopping", no_delay):
                asyncio.run(asyncio.wait_for(collector._run_loop(), timeout=5))
            self.assertEqual(calls, [False, True])
            self.assertTrue(built())
            self.assertEqual(store.pending_chronological_indexes(), ())

    def test_large_upgraded_database_defers_its_index_build(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=40)
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                store = HistoryStore(str(path), recover_unreadable_database=False)

            self.assertEqual(_indexes(path), set())
            self.assertEqual(
                store.pending_chronological_indexes(),
                tuple(name for name, _ in CHRONOLOGICAL_INDEXES),
            )
            for name in store.pending_chronological_indexes():
                store.build_chronological_index(name)
            self.assertEqual(_indexes(path), CHRONOLOGICAL_NAMES)
            self.assertEqual(store.pending_chronological_indexes(), ())

    def test_small_database_still_builds_its_indexes_at_startup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=40)
            store = HistoryStore(str(path), recover_unreadable_database=False)

            self.assertEqual(_indexes(path), CHRONOLOGICAL_NAMES)
            self.assertEqual(store.pending_chronological_indexes(), ())

    def test_collector_builds_deferred_indexes_before_collecting(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=40)
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                store = HistoryStore(str(path), recover_unreadable_database=False)
            collector = HistoryCollector(HistorySettings(sqlite_path=str(path)), store)
            activities: list[str | None] = []
            original = store.build_chronological_index

            def build(name: str, **kwargs) -> None:
                status = collector.status()
                self.assertTrue(status["collection_running"])
                self.assertEqual(status["collection_kind"], "maintenance")
                activities.append(status["collection_activity"])
                original(name, **kwargs)

            with patch.object(store, "build_chronological_index", side_effect=build):
                asyncio.run(collector._build_pending_indexes())

            self.assertEqual(_indexes(path), CHRONOLOGICAL_NAMES)
            self.assertEqual(
                activities,
                [f"building history index {position} of 5" for position in range(1, 6)],
            )
            self.assertFalse(collector.collection_running)

    def test_a_failed_build_leaves_the_rest_for_the_next_start(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=40)
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                store = HistoryStore(str(path), recover_unreadable_database=False)
            collector = HistoryCollector(HistorySettings(sqlite_path=str(path)), store)

            with (
                patch.object(store, "build_chronological_index", side_effect=sqlite3.OperationalError("disk I/O")),
                self.assertLogs("history_service.collector", "WARNING"),
            ):
                asyncio.run(collector._build_pending_indexes())

            self.assertFalse(collector.collection_running)
            self.assertEqual(len(store.pending_chronological_indexes()), 5)
            # The collector retries before its next pass.
            self.assertTrue(asyncio.run(collector._build_pending_indexes()))
            self.assertEqual(_indexes(path), CHRONOLOGICAL_NAMES)
            self.assertIsNone(collector.degraded_reason())

    def test_collection_waits_until_a_failed_index_build_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=40)
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                store = HistoryStore(str(path), recover_unreadable_database=False)
            collector = HistoryCollector(
                HistorySettings(sqlite_path=str(path), startup_grace_seconds=0), store
            )
            events: list[str] = []
            degraded: list[str | None] = []
            original = store.build_chronological_index

            def build(name: str, **kwargs) -> None:
                if "failed" not in events:
                    events.append("failed")
                    raise sqlite3.OperationalError("database is locked")
                events.append("built")
                original(name, **kwargs)

            def collect(**_kwargs) -> None:
                events.append("collect")
                degraded.append(collector.degraded_reason())
                collector._stopping.set()

            with (
                patch.object(collector_module, "INDEX_BUILD_RETRY_SECONDS", 0.01),
                patch.object(store, "build_chronological_index", side_effect=build),
                patch.object(collector, "run_once", side_effect=collect),
                self.assertLogs("history_service.collector", "WARNING"),
            ):
                asyncio.run(asyncio.wait_for(collector._run_loop(), timeout=30))

            # No collection pass ran between the failure and the retry.
            self.assertEqual(events, ["failed", *["built"] * 5, "collect"])
            self.assertEqual(degraded, [None])
            self.assertEqual(_indexes(path), CHRONOLOGICAL_NAMES)

    def test_collection_stays_paused_until_a_persistently_failing_build_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=40)
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                store = HistoryStore(str(path), recover_unreadable_database=False)
            collector = HistoryCollector(
                HistorySettings(sqlite_path=str(path), startup_grace_seconds=0), store
            )
            quick = collector_module.INDEX_BUILD_QUICK_RETRIES
            failures_before_success = quick + 3
            events: list[str] = []
            reasons: list[str | None] = []
            waits: list[float] = []
            original = store.build_chronological_index
            original_wait_for = asyncio.wait_for

            def build(name: str, **kwargs) -> None:
                if events.count("failed") < failures_before_success:
                    events.append("failed")
                    reasons.append(None)
                    raise sqlite3.OperationalError("disk I/O")
                events.append("built")
                original(name, **kwargs)

            def collect(**_kwargs) -> None:
                events.append("collect")
                collector._stopping.set()

            async def short_wait(awaitable, timeout):
                if timeout in (
                    collector_module.INDEX_BUILD_RETRY_SECONDS,
                    collector_module.INDEX_BUILD_SLOW_RETRY_SECONDS,
                ):
                    waits.append(timeout)
                    reasons[-1] = collector.degraded_reason()
                    timeout = 0.001
                return await original_wait_for(awaitable, timeout)

            with (
                patch.object(collector_module.asyncio, "wait_for", side_effect=short_wait),
                patch.object(store, "build_chronological_index", side_effect=build),
                patch.object(collector, "run_once", side_effect=collect),
                self.assertLogs("history_service.collector", "WARNING"),
            ):
                asyncio.run(original_wait_for(collector._run_loop(), timeout=30))

            # No scheduled pass ran while the build kept failing.
            self.assertEqual(events, ["failed"] * failures_before_success + ["built"] * 5 + ["collect"])
            # Quick retries first, then slower ones while collection stays paused.
            self.assertEqual(
                waits,
                [collector_module.INDEX_BUILD_RETRY_SECONDS] * quick
                + [collector_module.INDEX_BUILD_SLOW_RETRY_SECONDS] * (failures_before_success - quick),
            )
            self.assertEqual(
                reasons,
                [collector_module.INDEX_BUILD_DEGRADED_REASON] * quick
                + [collector_module.INDEX_BUILD_PAUSED_REASON] * (failures_before_success - quick),
            )
            self.assertIsNone(collector.degraded_reason())
            self.assertEqual(_indexes(path), CHRONOLOGICAL_NAMES)

    def test_damage_found_while_listing_pending_indexes_pauses_collection(self) -> None:
        # The same damage handling as a failed build: the durable pause marker
        # and its recovery guidance, not a generic retry loop.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=40)
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                store = HistoryStore(str(path), recover_unreadable_database=False)
            collector = HistoryCollector(HistorySettings(sqlite_path=str(path)), store)
            with (
                patch.object(
                    store,
                    "pending_chronological_indexes",
                    side_effect=sqlite3.DatabaseError("database disk image is malformed"),
                ),
                patch.object(store, "record_collection_pause", wraps=store.record_collection_pause) as recorded,
                self.assertLogs("history_service.collector", "WARNING"),
            ):
                self.assertFalse(asyncio.run(collector._build_pending_indexes()))

            recorded.assert_called_once()
            self.assertTrue(collector.collection_pause()[0])
            self.assertEqual(collector.degraded_reason(), collector_module.COLLECTION_PAUSED_REASON)

    def test_a_failed_index_build_is_reported_as_degraded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=40)
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                store = HistoryStore(str(path), recover_unreadable_database=False)
            collector = HistoryCollector(HistorySettings(sqlite_path=str(path)), store)
            with (
                patch.object(store, "build_chronological_index", side_effect=sqlite3.OperationalError("disk I/O")),
                self.assertLogs("history_service.collector", "WARNING"),
            ):
                self.assertFalse(asyncio.run(collector._build_pending_indexes()))
            self.assertEqual(collector.degraded_reason(), collector_module.INDEX_BUILD_DEGRADED_REASON)

    def test_a_restored_database_is_checked_again(self) -> None:
        # An online restore replaces the hot file under a running collector.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            backup = Path(directory) / "backup.sqlite3"
            _legacy_database(path, samples=40)
            _legacy_database(backup, samples=40)
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                store = HistoryStore(str(path), recover_unreadable_database=False)
                collector = HistoryCollector(HistorySettings(sqlite_path=str(path)), store)
                self.assertTrue(asyncio.run(collector._build_pending_indexes()))
                self.assertEqual(_indexes(path), CHRONOLOGICAL_NAMES)
                store.restore_backup(backup)
                self.assertEqual(_indexes(path), set())

                self.assertTrue(asyncio.run(collector._build_pending_indexes()))

            self.assertEqual(_indexes(path), CHRONOLOGICAL_NAMES)

    def test_stop_interrupts_native_index_and_restart_keeps_completed_indexes(self) -> None:
        self._exercise_index_shutdown(cancel_task=False)

    def test_stop_drains_index_worker_after_outer_task_cancellation(self) -> None:
        self._exercise_index_shutdown(cancel_task=True)

    def _exercise_index_shutdown(self, *, cancel_task: bool) -> None:
        import threading

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=4_000)
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                store = HistoryStore(str(path), recover_unreadable_database=False)
            collector = HistoryCollector(
                HistorySettings(sqlite_path=str(path), startup_grace_seconds=0), store
            )
            entered = threading.Event()
            release = threading.Event()
            closed = threading.Event()
            target = CHRONOLOGICAL_INDEXES[1][0]
            native_connect = sqlite3.connect

            class GatedConnection(sqlite3.Connection):
                cancellation_check = None

                def set_progress_handler(self, progress_handler, n):
                    self.cancellation_check = progress_handler
                    return super().set_progress_handler(progress_handler, n)

                def execute(self, sql, *args, **kwargs):
                    if sql == dict(CHRONOLOGICAL_INDEXES)[target]:
                        self.target_build = True
                        def progress():
                            if not entered.is_set():
                                entered.set()
                                if not release.wait(5):
                                    raise AssertionError("test did not release native progress callback")
                            return self.cancellation_check() if self.cancellation_check else 0

                        super().set_progress_handler(progress, 1)
                    return super().execute(sql, *args, **kwargs)

                def close(self):
                    super().close()
                    if getattr(self, "target_build", False):
                        closed.set()

            def connect(*args, **kwargs):
                return native_connect(*args, **kwargs, factory=GatedConnection)

            async def exercise():
                await collector.start()
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                    self.assertTrue(collector.collection_running)
                    if cancel_task:
                        assert collector._task is not None
                        collector._task.cancel()
                        await asyncio.sleep(0)
                    stopping = asyncio.create_task(collector.stop())
                    await asyncio.sleep(0)
                    self.assertFalse(stopping.done())
                    release.set()
                    await asyncio.wait_for(stopping, 2)
                    # Assert owned-resource settlement before fixture cleanup.
                    self.assertTrue(closed.is_set())
                    self.assertFalse(collector.collection_running)
                    self.assertIsNone(collector._task)
                    self.assertIsNone(collector.current_collection_activity)
                finally:
                    release.set()
                    await collector.stop()

            with (
                patch.object(store_module.sqlite3, "connect", side_effect=connect),
                patch.object(collector, "run_once") as collect,
            ):
                asyncio.run(exercise())
                collect.assert_not_called()

            self.assertEqual(_indexes(path), {CHRONOLOGICAL_INDEXES[0][0]})
            self.assertEqual(collector._index_build_failures, 0)
            self.assertIsNone(collector._chronological_indexes_identity)
            self.assertIsNone(collector.degraded_reason())
            with closing(native_connect(path)) as connection:
                self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(connection.execute("SELECT count(*) FROM metric_samples").fetchone()[0], 4_000)
                connection.execute("BEGIN IMMEDIATE")
                connection.rollback()

            # A fresh store/collector sees the completed first index, then builds
            # only the missing ones before admitting its first collection.
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                reopened = HistoryStore(str(path), recover_unreadable_database=False)
            restarted = HistoryCollector(collector.settings, reopened)
            built = []
            original_build = reopened.build_chronological_index

            def build(name, **kwargs):
                built.append(name)
                original_build(name, **kwargs)

            async def collect_after_restart(**_kwargs):
                self.assertEqual(_indexes(path), CHRONOLOGICAL_NAMES)
                restarted._stopping.set()

            async def restart():
                await restarted.start()
                assert restarted._task is not None
                await asyncio.wait_for(restarted._task, 5)
                await restarted.stop()

            with (
                patch.object(reopened, "build_chronological_index", side_effect=build),
                patch.object(restarted, "run_once", side_effect=collect_after_restart) as collected,
            ):
                asyncio.run(restart())
                collected.assert_awaited_once()
            self.assertEqual(built, [name for name, _ in CHRONOLOGICAL_INDEXES[1:]])

    def test_store_cancellation_uses_native_progress_and_rolls_back_only_current_index(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=4_000)
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                store = HistoryStore(str(path), recover_unreadable_database=False)
            first, target = [name for name, _ in CHRONOLOGICAL_INDEXES[:2]]
            store.build_chronological_index(first)
            calls = 0

            def should_continue():
                nonlocal calls
                calls += 1
                return calls < 4

            with self.assertRaises(store_module.HistoryIndexBuildCancelled):
                store.build_chronological_index(target, should_continue=should_continue)
            self.assertGreaterEqual(calls, 4)
            self.assertEqual(_indexes(path), {first})
            store.build_chronological_index(target)
            self.assertEqual(_indexes(path), {first, target})

    def test_stop_before_connection_or_execution_admits_no_index(self) -> None:
        for cutoff in (1, 2):
            with self.subTest(cutoff=cutoff), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "history.sqlite3"
                _legacy_database(path, samples=40)
                with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                    store = HistoryStore(str(path), recover_unreadable_database=False)
                calls = 0

                def should_continue():
                    nonlocal calls
                    calls += 1
                    return calls < cutoff

                with (
                    patch.object(store, "_connect", wraps=store._connect) as connect,
                    self.assertRaises(store_module.HistoryIndexBuildCancelled),
                ):
                    store.build_chronological_index(
                        CHRONOLOGICAL_INDEXES[0][0], should_continue=should_continue
                    )
                self.assertEqual(connect.call_count, cutoff - 1)
                self.assertEqual(_indexes(path), set())

    def test_stop_after_final_index_does_not_collect_or_cache_completion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=40)
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                store = HistoryStore(str(path), recover_unreadable_database=False)
            collector = HistoryCollector(
                HistorySettings(sqlite_path=str(path), startup_grace_seconds=0), store
            )
            original = collector._build_index_blocking

            async def exercise():
                # Invoke stop at the return boundary of the final actual build,
                # before _build_pending_indexes publishes completion.
                def build(name, position, total):
                    original(name, position, total)
                    if position == total:
                        collector._stopping.set()

                with (
                    patch.object(collector, "_build_index_blocking", side_effect=build),
                    patch.object(collector, "run_once") as collect,
                ):
                    await collector.start()
                    assert collector._task is not None
                    await asyncio.wait_for(collector._task, 5)
                    await collector.stop()
                    collect.assert_not_called()

            asyncio.run(exercise())
            self.assertEqual(_indexes(path), CHRONOLOGICAL_NAMES)
            self.assertIsNone(collector._chronological_indexes_identity)

    def test_reads_answer_while_an_index_builds(self) -> None:
        import threading
        import time

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=400_000)
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                store = HistoryStore(str(path), recover_unreadable_database=False)
            name = store.pending_chronological_indexes()[2]
            build = threading.Thread(target=store.build_chronological_index, args=(name,))
            build.start()
            slowest = 0.0
            reads = 0
            while build.is_alive():
                started = time.monotonic()
                # What /healthz and the dashboard read.
                store.quarantine_recovery_status()
                store.database_size_bytes()
                slowest = max(slowest, time.monotonic() - started)
                reads += 1
            build.join()

            self.assertIn(name, _indexes(path))
            self.assertGreater(reads, 1)
            self.assertLess(slowest, 1.0)


# Builds the deferred indexes of an upgraded database in a fresh interpreter and
# reports how far the build raised the process's resident-memory high-water
# mark. SQLite allocates outside Python, so tracemalloc cannot see this.
# Linux's VmHWM is this process's own peak. ru_maxrss is not usable here: it
# carries the parent's peak across fork and exec, which hides the build's growth.
_PEAK_CHILD = r"""
import json, sys
from history_service import store as store_module

def peak_kib():
    with open("/proc/self/status", encoding="ascii") as status:
        for line in status:
            if line.startswith("VmHWM:"):
                return int(line.split()[1])
    raise SystemExit("VmHWM missing")

path, cache_kib = sys.argv[1], int(sys.argv[2])
store_module.SQLITE_CACHE_SIZE_KIB = cache_kib
if hasattr(store_module, "BULK_MAINTENANCE_CACHE_SIZE_KIB"):
    store_module.BULK_MAINTENANCE_CACHE_SIZE_KIB = cache_kib
store_module.CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS = 0
store = store_module.HistoryStore(path, recover_unreadable_database=False)
pending = store.pending_chronological_indexes()
before = peak_kib()
for name in pending:
    store.build_chronological_index(name)
after = peak_kib()
print(json.dumps({
    "pending": list(pending), "before_kib": before, "after_kib": after,
    "growth_kib": after - before,
}))
"""


def _large_legacy_database(path: Path, samples: int) -> None:
    """A 0.22.2-shaped database: history rows, no chronological indexes.

    Rows are generated inside SQLite and the existing indexes rebuilt after
    the insert, so a few hundred thousand rows take seconds. Identifier
    widths are realistic so the index keys, not the row count alone, carry
    the size.
    """

    HistoryStore(str(path), recover_unreadable_database=False)
    with closing(sqlite3.connect(path)) as connection:
        indexes = connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL "
            "AND tbl_name IN ('metric_samples', 'slot_events')"
        ).fetchall()
        for name, _ in indexes:
            connection.execute(f"DROP INDEX {name}")
        connection.execute(
            """
            WITH RECURSIVE n(i) AS (SELECT 0 UNION ALL SELECT i + 1 FROM n WHERE i + 1 < ?)
            INSERT INTO metric_samples (
                observed_at, system_id, enclosure_key, slot, slot_label,
                metric_name, value_integer, disk_identity_key
            )
            SELECT strftime('%Y-%m-%dT%H:%M:%S+00:00', 1700000000 + i, 'unixepoch'),
                   printf('system-%032d', i % 3), printf('enclosure-%040d', i % 5),
                   i % 90, 'slot', printf('metric-%020d', i % 11), i % 70,
                   printf('disk-%060d', i % 450)
            FROM n
            """,
            (samples,),
        )
        connection.execute(
            """
            WITH RECURSIVE n(i) AS (SELECT 0 UNION ALL SELECT i + 1 FROM n WHERE i + 1 < ?)
            INSERT INTO slot_events (
                observed_at, system_id, enclosure_key, slot, slot_label, event_type, details_json
            )
            SELECT strftime('%Y-%m-%dT%H:%M:%S+00:00', 1700000000 + i, 'unixepoch'),
                   printf('system-%032d', i % 3), printf('enclosure-%040d', i % 5),
                   i % 90, 'slot', 'seen', '{}'
            FROM n
            """,
            (samples // 4,),
        )
        connection.commit()
        for name, statement in indexes:
            if name not in CHRONOLOGICAL_NAMES:
                connection.execute(statement)
        connection.commit()


class _PragmaRecordingConnection(sqlite3.Connection):
    """Records temp_store and cache_size at the moment each CREATE INDEX runs."""

    seen: list[tuple[str, int, int]] = []

    def execute(self, sql, *args, **kwargs):
        if isinstance(sql, str) and sql.lstrip().upper().startswith("CREATE INDEX"):
            temp_store = int(super().execute("PRAGMA temp_store").fetchone()[0])
            cache_size = int(super().execute("PRAGMA cache_size").fetchone()[0])
            _PragmaRecordingConnection.seen.append((sql, temp_store, cache_size))
        return super().execute(sql, *args, **kwargs)


class IndexBuildMemoryTests(unittest.TestCase):
    """#1092: restoring a 0.22.2 history OOM-killed the history container.

    The deferred index builds ran with temp_store=MEMORY, so SQLite's sorter
    spilled every index key into heap: the build's memory grew with the table
    (about 1 GiB on a real restore) instead of staying near cache_size.
    """

    # SQLite temp_store values: 1 = FILE, 2 = MEMORY.
    TEMP_STORE_FILE = 1

    def _recording_connect(self):
        native_connect = sqlite3.connect
        _PragmaRecordingConnection.seen = []

        def connect(*args, **kwargs):
            kwargs.setdefault("factory", _PragmaRecordingConnection)
            return native_connect(*args, **kwargs)

        return patch.object(store_module.sqlite3, "connect", side_effect=connect)

    def test_index_build_peak_memory_is_bounded_by_cache_not_table_size(self) -> None:
        if not Path("/proc/self/status").is_file():
            self.skipTest("needs Linux /proc/self/status VmHWM")
        import json
        import os
        import subprocess
        import sys

        cache_kib = 2048
        # Before the fix this build grew the process by about 48 MiB at this
        # size, and the growth doubles with the rows. Bounded, it stays near the
        # page cache plus the sorter's one-cache in-memory run.
        budget_kib = 4 * cache_kib + 16 * 1024
        repository = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _large_legacy_database(path, samples=300_000)
            environment = {
                **os.environ,
                "PYTHONPATH": str(repository),
                # The shipped Compose file points TMPDIR at the history volume.
                "TMPDIR": directory,
                "SQLITE_TMPDIR": directory,
            }
            completed = subprocess.run(
                [sys.executable, "-c", _PEAK_CHILD, str(path), str(cache_kib)],
                capture_output=True,
                text=True,
                timeout=240,
                env=environment,
                cwd=directory,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr[-4000:])
            report = json.loads(completed.stdout.strip().splitlines()[-1])

            self.assertEqual(report["pending"], [name for name, _ in CHRONOLOGICAL_INDEXES])
            self.assertEqual(_indexes(path), CHRONOLOGICAL_NAMES)
            self.assertLess(
                report["growth_kib"],
                budget_kib,
                f"index build grew RSS by {report['growth_kib']} KiB; budget {budget_kib} KiB",
            )
            with closing(sqlite3.connect(path)) as connection:
                self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(
                    connection.execute("SELECT count(*) FROM metric_samples").fetchone()[0], 300_000
                )

    def test_deferred_build_connection_spills_to_disk_with_a_bounded_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=40)
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                store = HistoryStore(str(path), recover_unreadable_database=False)
            with self._recording_connect():
                for name in store.pending_chronological_indexes():
                    store.build_chronological_index(name)

            statements = dict(CHRONOLOGICAL_INDEXES)
            seen = {sql: (temp_store, cache) for sql, temp_store, cache in _PragmaRecordingConnection.seen}
            self.assertEqual(set(seen), set(statements.values()))
            for temp_store, cache_size in seen.values():
                self.assertEqual(temp_store, self.TEMP_STORE_FILE)
                self.assertEqual(cache_size, -store_module.BULK_MAINTENANCE_CACHE_SIZE_KIB)

    def test_startup_upgrade_builds_indexes_with_disk_temporary_storage(self) -> None:
        # Small databases still build the chronological indexes inline at
        # startup; that path has the same sorter, so the same profile.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=40)
            with self._recording_connect():
                HistoryStore(str(path), recover_unreadable_database=False)

            self.assertEqual(_indexes(path), CHRONOLOGICAL_NAMES)
            built = [entry for entry in _PragmaRecordingConnection.seen if "chronological" in entry[0]]
            self.assertTrue(built)
            for _sql, temp_store, cache_size in built:
                self.assertEqual(temp_store, self.TEMP_STORE_FILE)
                self.assertEqual(cache_size, -store_module.BULK_MAINTENANCE_CACHE_SIZE_KIB)

    def test_ordinary_connections_keep_their_existing_profile(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            store = HistoryStore(str(path), recover_unreadable_database=False)
            with closing(store._connect()) as connection:
                self.assertEqual(connection.execute("PRAGMA temp_store").fetchone()[0], 2)
                self.assertEqual(
                    connection.execute("PRAGMA cache_size").fetchone()[0],
                    -store_module.SQLITE_CACHE_SIZE_KIB,
                )

    def test_index_build_refuses_to_start_without_free_disk_space(self) -> None:
        import shutil

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=4_000)
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                store = HistoryStore(str(path), recover_unreadable_database=False)
            collector = HistoryCollector(HistorySettings(sqlite_path=str(path)), store)
            full = shutil._ntuple_diskusage(total=1 << 30, used=1 << 30, free=0)

            with (
                patch.object(store_module.shutil, "disk_usage", return_value=full),
                self.assertLogs("history_service.store", "WARNING") as store_logs,
                self.assertLogs("history_service.collector", "WARNING"),
            ):
                self.assertFalse(asyncio.run(collector._build_pending_indexes()))

            self.assertIn("free", "\n".join(store_logs.output))
            # The empty slot_events index needs no space; the first sample index is refused.
            self.assertEqual(_indexes(path), {CHRONOLOGICAL_INDEXES[0][0]})
            self.assertEqual(collector.degraded_reason(), collector_module.INDEX_BUILD_SPACE_DEGRADED_REASON)
            # Space freed: the retry builds everything.
            self.assertTrue(asyncio.run(collector._build_pending_indexes()))
            self.assertEqual(_indexes(path), CHRONOLOGICAL_NAMES)

    def test_index_size_lower_bound_tracks_the_key_columns(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=4_000)
            with (
                patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10),
                closing(sqlite3.connect(path)) as connection,
            ):
                HistoryStore(str(path), recover_unreadable_database=False)
                statements = dict(CHRONOLOGICAL_INDEXES)
                slot = HistoryStore._index_build_lower_bound_bytes(
                    connection, statements["idx_metric_samples_slot_chronological"]
                )
                scope = HistoryStore._index_build_lower_bound_bytes(
                    connection, statements["idx_metric_samples_scope_chronological"]
                )
                events = HistoryStore._index_build_lower_bound_bytes(
                    connection, statements["idx_slot_events_scope_chronological"]
                )
            # Every one of the 4,000 rows costs at least its record header.
            self.assertGreaterEqual(slot, 4_000 * 8)
            self.assertGreater(scope, slot)  # adds metric_name
            self.assertEqual(events, 0)  # no slot events in this fixture

    def test_index_size_estimate_counts_retained_rows_not_lifetime_ids(self) -> None:
        # Retention deletes old rows without renumbering AUTOINCREMENT ids, so
        # max(rowid) can be far above what the index will hold.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=40)
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("UPDATE sqlite_sequence SET seq = 100000000 WHERE name = 'metric_samples'")
                connection.execute(
                    """INSERT INTO metric_samples (
                        observed_at, system_id, enclosure_key, slot, slot_label,
                        metric_name, value_integer, disk_identity_key
                    ) VALUES ('2026-01-02T00:00:00+00:00', 'system-1', 'enclosure-1', 1, 'slot',
                              'temperature_c', 30, 'disk')"""
                )
                connection.execute("DELETE FROM metric_samples WHERE id < 100000000")
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 0):
                store = HistoryStore(str(path), recover_unreadable_database=False)
            with closing(sqlite3.connect(path)) as connection:
                self.assertGreater(
                    connection.execute("SELECT max(id) FROM metric_samples").fetchone()[0], 100_000_000
                )
                estimate = HistoryStore._index_build_lower_bound_bytes(
                    connection, dict(CHRONOLOGICAL_INDEXES)["idx_metric_samples_scope_chronological"]
                )
            self.assertLess(estimate, 1024)
            # A volume with only 1 MiB free still admits the build.
            import shutil

            roomy = shutil._ntuple_diskusage(total=1 << 30, used=0, free=1 << 20)
            with patch.object(store_module.shutil, "disk_usage", return_value=roomy):
                for name in store.pending_chronological_indexes():
                    store.build_chronological_index(name)
            self.assertEqual(_indexes(path), CHRONOLOGICAL_NAMES)


class ExactCountsDuringIndexBuildTests(unittest.TestCase):
    """#1092: the UI's exact_counts poll scanned the tables the build was reading."""

    def _store(self, directory: str) -> HistoryStore:
        path = Path(directory) / "history.sqlite3"
        _legacy_database(path, samples=40)
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(
                """INSERT INTO slot_state_current (
                    system_id, enclosure_key, slot, slot_label, present, identify_active, last_seen_at
                ) VALUES ('system-1', 'enclosure-1', 0, 'slot', 1, 0, '2026-01-01T00:00:00+00:00')"""
            )
        with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
            return HistoryStore(str(path), recover_unreadable_database=False)

    def _overview(self, store: HistoryStore) -> dict:
        from history_service import main as history_main

        with (
            patch.object(history_main, "store", store),
            patch.object(history_main.collector, "status", return_value={}),
        ):
            return asyncio.run(history_main.overview(exact_counts=True, degrade_missing_catalog=True))

    def test_exact_counts_are_deferred_while_an_index_build_is_active(self) -> None:
        from history_service import main as history_main

        with tempfile.TemporaryDirectory() as directory:
            store = self._store(directory)
            with (
                store.index_maintenance(),
                patch.object(store, "counts", side_effect=AssertionError("exact scan ran")),
            ):
                payload = self._overview(store)

            self.assertEqual(payload["counts_deferred_reason"], history_main.EXACT_COUNTS_DEFERRED_REASON)
            # Totals still come from the trigger-maintained counters.
            self.assertEqual(payload["counts"]["metric_sample_count"], 40)
            self.assertEqual(payload["counts"]["count_mode"], "tracked")
            self.assertTrue(payload["scopes"])
            for scope in payload["scopes"]:
                self.assertIsNone(scope["metric_sample_count"])
                self.assertEqual(scope["activity_counts_deferred"], 1)

            after = self._overview(store)
            self.assertIsNone(after["counts_deferred_reason"])
            self.assertTrue(after["counts_exact"])
            self.assertEqual(after["scopes"][0]["metric_sample_count"], 40)

    def test_collector_defers_exact_counts_for_its_whole_build_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = self._store(directory)
            collector = HistoryCollector(HistorySettings(sqlite_path=str(store.file_path)), store)
            admitted: list[bool] = []
            original = collector._build_index_blocking

            def build(name, position, total):
                with store.exact_count_scan() as allowed:
                    admitted.append(allowed)
                original(name, position, total)

            with patch.object(collector, "_build_index_blocking", side_effect=build):
                self.assertTrue(asyncio.run(collector._build_pending_indexes()))

            self.assertEqual(admitted, [False] * 5)
            self.assertFalse(store.index_maintenance_active())
            with store.exact_count_scan() as allowed:
                self.assertTrue(allowed)

    def test_index_build_waits_for_a_running_exact_count_scan(self) -> None:
        import threading

        with tempfile.TemporaryDirectory() as directory:
            store = self._store(directory)
            name = store.pending_chronological_indexes()[0]
            scanning = threading.Event()
            release = threading.Event()

            def scan() -> None:
                with store.exact_count_scan() as allowed:
                    self.assertTrue(allowed)
                    scanning.set()
                    release.wait(5)

            scanner = threading.Thread(target=scan)
            scanner.start()
            self.assertTrue(scanning.wait(5))
            builder = threading.Thread(target=store.build_chronological_index, args=(name,))
            builder.start()
            try:
                for _ in range(500):
                    if store.index_maintenance_active():
                        break
                    threading.Event().wait(0.01)
                self.assertTrue(store.index_maintenance_active())
                # A new exact scan is refused while the build waits.
                with store.exact_count_scan() as allowed:
                    self.assertFalse(allowed)
                builder.join(0.5)
                self.assertTrue(builder.is_alive())
                self.assertNotIn(name, _indexes(store.file_path))
            finally:
                release.set()
                scanner.join(5)
                builder.join(10)
            self.assertIn(name, _indexes(store.file_path))

    def test_a_stop_while_waiting_for_an_exact_scan_cancels_the_build(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = self._store(directory)
            name = store.pending_chronological_indexes()[0]
            calls = 0

            def should_continue() -> bool:
                nonlocal calls
                calls += 1
                return calls < 2

            with store.exact_count_scan() as allowed:
                self.assertTrue(allowed)
                with self.assertRaises(store_module.HistoryIndexBuildCancelled):
                    store.build_chronological_index(name, should_continue=should_continue)
            self.assertFalse(store.index_maintenance_active())
            self.assertEqual(_indexes(store.file_path), set())


_HISTORY_COUNT_TABLES = ("slot_events", "metric_samples", "metric_rollups")


@contextmanager
def _history_count_scans() -> Iterator[list[str]]:
    """Record every COUNT query on a history table, on any connection opened."""

    scans: list[str] = []
    native_connect = sqlite3.connect

    def connect(*args, **kwargs):
        connection = native_connect(*args, **kwargs)

        def trace(sql: str) -> None:
            if "COUNT(" in sql.upper() and any(table in sql for table in _HISTORY_COUNT_TABLES):
                scans.append(sql)

        connection.set_trace_callback(trace)
        return connection

    with patch.object(sqlite3, "connect", side_effect=connect):
        yield scans


class SegmentedCountsDuringIndexBuildTests(unittest.TestCase):
    """#1093 review: the segmented layout's tracked-count fallback still scanned."""

    def _segmented_store(self, directory: str) -> HistoryStore:
        from tests.test_segmented_history_reader import _populate_history_source, _write_covering_catalog

        root = Path(directory)
        hot, segment, catalog = root / "hot.sqlite3", root / "segment.sqlite3", root / "catalog.json"
        _legacy_database(hot, samples=40)
        _populate_history_source(
            segment, first_id=1, samples=(("2025-01-01T00:00:00+00:00", "temperature_c"),)
        )
        _write_covering_catalog(catalog, [segment])
        with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
            store = HistoryStore(str(hot), recover_unreadable_database=False, segment_catalog_path=catalog)
        # Authenticate the catalog before tracing, as a running service has.
        store._segmented_reader()
        return store

    def _summary(self, store: HistoryStore, exact_counts: bool):
        from history_service import main as history_main

        with patch.object(history_main, "store", store):
            return asyncio.run(
                history_main.read_history_summary(exact_counts, degrade_missing_catalog=True)
            )

    def test_refused_exact_counts_scan_no_history_table_in_any_source(self) -> None:
        from history_service import main as history_main

        with tempfile.TemporaryDirectory() as directory:
            store = self._segmented_store(directory)
            with store.index_maintenance(), _history_count_scans() as scans:
                summary = self._summary(store, exact_counts=True)

            self.assertEqual(scans, [])
            self.assertEqual(summary.counts_deferred_reason, history_main.EXACT_COUNTS_DEFERRED_REASON)
            # 40 hot samples from the tracked counter, 1 recorded for the segment.
            self.assertEqual(summary.counts["metric_sample_count"], 41)
            self.assertEqual(summary.counts["count_mode"], "segmented-tracked")

    def test_default_segmented_overview_counts_without_scanning(self) -> None:
        # The default overview and the collector's metrics poll run during a
        # build too; neither may scan the hot tables the build reads.
        with tempfile.TemporaryDirectory() as directory:
            store = self._segmented_store(directory)
            with _history_count_scans() as scans:
                summary = self._summary(store, exact_counts=False)
                estimated = store.estimated_counts()

            self.assertEqual(scans, [])
            self.assertEqual(summary.counts["metric_sample_count"], 41)
            self.assertEqual(estimated["metric_sample_count"], 41)
            self.assertEqual(estimated["event_count"], 0)

    def test_scan_free_counts_still_authenticate_each_segment(self) -> None:
        # Recorded segment counts are reused only after the guarded connection
        # re-checks the file, as list_history_system_summaries does.
        from history_service.segment_reader import HistoryStorageUnavailableError

        with tempfile.TemporaryDirectory() as directory:
            store = self._segmented_store(directory)
            self.assertEqual(store.estimated_counts()["metric_sample_count"], 41)
            with closing(sqlite3.connect(Path(directory) / "segment.sqlite3")) as connection, connection:
                connection.execute("DELETE FROM metric_samples")

            with self.assertRaises(HistoryStorageUnavailableError):
                store.estimated_counts()

    def test_admitted_exact_counts_still_scan_every_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = self._segmented_store(directory)
            with _history_count_scans() as scans:
                summary = self._summary(store, exact_counts=True)

            self.assertTrue(scans)
            self.assertTrue(summary.counts_exact)
            self.assertIsNone(summary.counts_deferred_reason)
            self.assertEqual(summary.counts["metric_sample_count"], 41)


def _table_counter(path: Path, table: str) -> int:
    with closing(sqlite3.connect(path)) as connection:
        return int(
            connection.execute(
                "SELECT row_count FROM history_table_counts WHERE table_name = ?", (table,)
            ).fetchone()[0]
        )


def _set_table_counter(path: Path, table: str, value: int) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE history_table_counts SET row_count = ? WHERE table_name = ?", (value, table)
        )


class UntrustedTableCounterTests(unittest.TestCase):
    """#1093 security review: a derived counter sized index builds unchecked."""

    def test_restore_recounts_an_inflated_counter(self) -> None:
        # Two retained rows far apart: the inflated counter still fits under
        # max(rowid) - min(rowid) + 1, so only a recount can expose it.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, target = root / "backup.sqlite3", root / "target.sqlite3"
            _legacy_database(source, samples=2)
            with closing(sqlite3.connect(source)) as connection, connection:
                connection.execute("UPDATE metric_samples SET id = 300001 WHERE id = 2")
            _set_table_counter(source, "metric_samples", 300_000)
            store = HistoryStore(str(target), recover_unreadable_database=False)

            store.restore_backup(source)

            self.assertEqual(_table_counter(target, "metric_samples"), 2)
            self.assertEqual(_table_counter(target, "slot_events"), 0)

    def test_startup_recounts_a_counter_above_its_rowid_span(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=40)
            _set_table_counter(path, "metric_samples", 9_000_000_000_000_000_000)
            _set_table_counter(path, "slot_events", 5)  # an empty table

            with self.assertLogs("history_service.store", "WARNING") as logs:
                HistoryStore(str(path), recover_unreadable_database=False)

            self.assertEqual(_table_counter(path, "metric_samples"), 40)
            self.assertEqual(_table_counter(path, "slot_events"), 0)
            self.assertIn("metric_samples", "\n".join(logs.output))

    def test_index_size_estimate_recounts_a_counter_above_its_rowid_span(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=40)
            HistoryStore(str(path), recover_unreadable_database=False)
            _set_table_counter(path, "metric_samples", 9_000_000_000_000_000_000)
            statement = dict(CHRONOLOGICAL_INDEXES)["idx_metric_samples_scope_chronological"]

            with (
                closing(sqlite3.connect(path)) as connection,
                self.assertLogs("history_service.store", "WARNING"),
            ):
                estimate = HistoryStore._index_build_lower_bound_bytes(connection, statement)

            self.assertLess(estimate, 40 * 200)
            self.assertEqual(_table_counter(path, "metric_samples"), 40)

    def test_index_size_estimate_counts_rows_behind_an_undersized_counter(self) -> None:
        # A too-low counter fits under every upper bound; sizing from it would
        # skip the space check entirely, so the build counts the rows it reads.
        import shutil

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=4_000)
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                store = HistoryStore(str(path), recover_unreadable_database=False)
            _set_table_counter(path, "metric_samples", 0)
            statement = dict(CHRONOLOGICAL_INDEXES)["idx_metric_samples_scope_chronological"]

            with (
                closing(sqlite3.connect(path)) as connection,
                self.assertLogs("history_service.store", "WARNING"),
            ):
                estimate = HistoryStore._index_build_lower_bound_bytes(connection, statement)
            self.assertGreaterEqual(estimate, 4_000 * 8)
            self.assertEqual(_table_counter(path, "metric_samples"), 4_000)

            _set_table_counter(path, "metric_samples", 0)
            full = shutil._ntuple_diskusage(total=1 << 30, used=1 << 30, free=0)
            with (
                patch.object(store_module.shutil, "disk_usage", return_value=full),
                self.assertLogs("history_service.store", "WARNING"),
                self.assertRaises(store_module.HistoryIndexBuildSpaceError),
            ):
                store.build_chronological_index("idx_metric_samples_scope_chronological")

    def test_index_size_estimate_never_exceeds_the_database_file(self) -> None:
        # Two rows can stretch the rowid span and the counter; the estimate
        # stays bounded by the rows counted and by the file's own pages.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=2)
            HistoryStore(str(path), recover_unreadable_database=False)
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("UPDATE metric_samples SET id = ? WHERE id = 2", (1 << 62,))
            _set_table_counter(path, "metric_samples", 1 << 62)
            statement = dict(CHRONOLOGICAL_INDEXES)["idx_metric_samples_scope_chronological"]

            with closing(sqlite3.connect(path)) as connection:
                estimate = HistoryStore._index_build_lower_bound_bytes(connection, statement)
                pages = int(connection.execute("PRAGMA page_count").fetchone()[0])
                page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])

            self.assertLessEqual(estimate, 2 * pages * page_size)

    def test_a_space_refusal_keeps_collecting_and_retries_the_build_later(self) -> None:
        import shutil

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=4_000)
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                store = HistoryStore(str(path), recover_unreadable_database=False)
            collector = HistoryCollector(
                HistorySettings(sqlite_path=str(path), startup_grace_seconds=0), store
            )
            full = shutil._ntuple_diskusage(total=1 << 30, used=1 << 30, free=0)
            roomy = shutil._ntuple_diskusage(total=1 << 40, used=0, free=1 << 40)
            disk = {"usage": full}
            events: list[str] = []
            reasons: list[str | None] = []
            original_build = store.build_chronological_index
            original_wait_for = asyncio.wait_for

            def build(name: str, **kwargs) -> None:
                events.append("build")
                original_build(name, **kwargs)

            def collect(**_kwargs) -> None:
                events.append("collect")
                reasons.append(collector.degraded_reason())
                collects = events.count("collect")
                if collects == 2:
                    # Space is freed and the slower retry comes due.
                    disk["usage"] = roomy
                    collector._index_build_space_retry_at = 0.0
                elif collects == 3:
                    collector._stopping.set()

            async def short_wait(awaitable, timeout):
                return await original_wait_for(awaitable, min(timeout, 0.001))

            with (
                patch.object(store_module.shutil, "disk_usage", side_effect=lambda _path: disk["usage"]),
                patch.object(collector_module.asyncio, "wait_for", side_effect=short_wait),
                patch.object(store, "build_chronological_index", side_effect=build),
                patch.object(collector, "run_once", side_effect=collect),
                self.assertLogs("history_service.collector", "WARNING"),
                self.assertLogs("history_service.store", "WARNING"),
            ):
                asyncio.run(original_wait_for(collector._run_loop(), timeout=30))

            # The empty slot_events index builds, the next is refused, and
            # collection continues; the build is not retried before it is due.
            self.assertEqual(
                events, ["build", "build", "collect", "collect", *["build"] * 4, "collect"]
            )
            self.assertEqual(
                reasons,
                [collector_module.INDEX_BUILD_SPACE_DEGRADED_REASON] * 2 + [None],
            )
            self.assertEqual(_indexes(path), CHRONOLOGICAL_NAMES)


def _crafted_backup(path: Path, *, wide_rows: int, tiny_rows: int) -> None:
    """A restored file whose newest rows are tiny and whose older rows are wide.

    Sizing an index from a sample of the newest rows sees only the tiny ones
    (#1093 security review), so the real build needs far more space.
    """

    HistoryStore(str(path), recover_unreadable_database=False)
    with closing(sqlite3.connect(path)) as connection, connection:
        for name in CHRONOLOGICAL_NAMES:
            connection.execute(f"DROP INDEX IF EXISTS {name}")
        insert = """INSERT INTO metric_samples (
            observed_at, system_id, enclosure_key, slot, slot_label,
            metric_name, value_integer, disk_identity_key
        ) VALUES ('2026-01-01T00:00:00+00:00', ?, ?, ?, 'slot', ?, 30, ?)"""
        connection.executemany(
            insert,
            [
                (f"s{index:0600d}", "e" * 300, index % 60, "m" * 200, "d" * 200)
                for index in range(wide_rows)
            ],
        )
        connection.executemany(
            insert, [("s", "e", index % 60, "m", "d") for index in range(tiny_rows)]
        )


@contextmanager
def _database_page_limit(extra_pages: int, *, enabled: dict[str, bool] | None = None):
    """Make bulk-maintenance connections hit SQLITE_FULL once they grow the file.

    `max_page_count` is SQLite's own size limit: past it, a write fails with
    "database or disk is full" exactly as a full volume does, mid-statement,
    and SQLite rolls the statement back itself.
    """

    original = HistoryStore._apply_bulk_maintenance_profile
    state = enabled if enabled is not None else {"on": True}

    def limited(connection: sqlite3.Connection) -> None:
        original(connection)
        if state["on"]:
            pages = int(connection.execute("PRAGMA page_count").fetchone()[0])
            connection.execute(f"PRAGMA max_page_count={pages + extra_pages}")

    with patch.object(HistoryStore, "_apply_bulk_maintenance_profile", staticmethod(limited)):
        yield state


def _all_indexes(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as connection:
        return {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }


def _integrity(path: Path) -> str:
    with closing(sqlite3.connect(path)) as connection:
        return str(connection.execute("PRAGMA integrity_check").fetchone()[0])


class _RaisingCreateIndexConnection(sqlite3.Connection):
    """Raises a chosen error from CREATE INDEX, as a full temporary directory does."""

    error: BaseException | None = None

    def execute(self, sql, *args, **kwargs):
        if (
            _RaisingCreateIndexConnection.error is not None
            and isinstance(sql, str)
            and sql.lstrip().upper().startswith("CREATE INDEX")
        ):
            raise _RaisingCreateIndexConnection.error
        return super().execute(sql, *args, **kwargs)


class DiskFullDuringIndexBuildTests(unittest.TestCase):
    """#1093: a full volume during an index build is handled, not predicted.

    No size estimate can be exact, so the guarantee is the reaction: a build
    that runs out of space rolls back, waits for free space while collection
    continues, and is retried. The free-space pre-flight only refuses builds
    that provably cannot fit.
    """

    def _deferred_store(self, path: Path) -> HistoryStore:
        with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
            return HistoryStore(str(path), recover_unreadable_database=False)

    def test_disk_full_mid_build_rolls_back_cleanly_and_reports_waiting_for_space(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _crafted_backup(path, wide_rows=600, tiny_rows=1_100)
            store = self._deferred_store(path)
            before = _all_indexes(path)

            with (
                _database_page_limit(2),
                self.assertLogs("history_service.store", "WARNING") as logs,
                self.assertRaises(store_module.HistoryIndexBuildSpaceError),
            ):
                store.build_chronological_index("idx_metric_samples_scope_chronological")

            self.assertIn("disk", "\n".join(logs.output))
            self.assertEqual(_all_indexes(path), before)  # no partial index
            self.assertEqual(_integrity(path), "ok")
            self.assertIn("idx_metric_samples_scope_chronological", store.pending_chronological_indexes())
            # The failed build's WAL frames are handed back to the volume.
            wal = Path(f"{path}-wal")
            self.assertEqual(wal.stat().st_size if wal.exists() else 0, 0)
            # Once the volume has room, the same build succeeds.
            store.build_chronological_index("idx_metric_samples_scope_chronological")
            self.assertIn("idx_metric_samples_scope_chronological", _all_indexes(path))
            self.assertEqual(_integrity(path), "ok")

    def test_full_temporary_directory_is_a_space_wait_not_a_failure(self) -> None:
        # ENOSPC on the sorter's temporary files reaches Python as this error;
        # an injected one has no sqlite_errorcode, so the message must match.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=400)
            store = self._deferred_store(path)
            native_connect = sqlite3.connect

            def connect(*args, **kwargs):
                kwargs.setdefault("factory", _RaisingCreateIndexConnection)
                return native_connect(*args, **kwargs)

            name = "idx_metric_samples_slot_chronological"
            with patch.object(store_module.sqlite3, "connect", side_effect=connect):
                _RaisingCreateIndexConnection.error = sqlite3.OperationalError("database or disk is full")
                try:
                    with (
                        self.assertLogs("history_service.store", "WARNING"),
                        self.assertRaises(store_module.HistoryIndexBuildSpaceError),
                    ):
                        store.build_chronological_index(name)
                    # Other I/O failures keep the generic path (#910 pause).
                    _RaisingCreateIndexConnection.error = sqlite3.OperationalError("disk I/O error")
                    with self.assertRaises(sqlite3.OperationalError) as raised:
                        store.build_chronological_index(name)
                    self.assertNotIsInstance(raised.exception, store_module.HistoryIndexBuildSpaceError)
                finally:
                    _RaisingCreateIndexConnection.error = None
            self.assertEqual(_integrity(path), "ok")
            self.assertNotIn(name, _indexes(path))

    def test_disk_full_mid_build_keeps_collecting_and_retries_the_build_later(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _crafted_backup(path, wide_rows=600, tiny_rows=1_100)
            store = self._deferred_store(path)
            collector = HistoryCollector(
                HistorySettings(sqlite_path=str(path), startup_grace_seconds=0), store
            )
            events: list[str] = []
            reasons: list[str | None] = []
            paused: list[bool] = []
            original_build = store.build_chronological_index
            original_wait_for = asyncio.wait_for
            limit = {"on": True}

            def build(name: str, **kwargs) -> None:
                events.append("build")
                original_build(name, **kwargs)

            def collect(**_kwargs) -> None:
                events.append("collect")
                reasons.append(collector.degraded_reason())
                paused.append(collector.collection_pause()[0])
                collects = events.count("collect")
                if collects == 2:
                    # Space is freed and the slower retry comes due.
                    limit["on"] = False
                    collector._index_build_space_retry_at = 0.0
                elif collects == 3:
                    collector._stopping.set()

            async def short_wait(awaitable, timeout):
                return await original_wait_for(awaitable, min(timeout, 0.001))

            with (
                _database_page_limit(2, enabled=limit),
                patch.object(collector_module.asyncio, "wait_for", side_effect=short_wait),
                patch.object(store, "build_chronological_index", side_effect=build),
                patch.object(collector, "run_once", side_effect=collect),
                self.assertLogs("history_service.collector", "WARNING"),
                self.assertLogs("history_service.store", "WARNING"),
            ):
                asyncio.run(original_wait_for(collector._run_loop(), timeout=30))

            # The empty slot_events index fits; the first sample index hits the
            # full volume, and collection continues while it waits.
            self.assertEqual(
                events, ["build", "build", "collect", "collect", *["build"] * 4, "collect"]
            )
            self.assertEqual(
                reasons,
                [collector_module.INDEX_BUILD_SPACE_DEGRADED_REASON] * 2 + [None],
            )
            self.assertEqual(paused, [False, False, False])
            self.assertEqual(_indexes(path), CHRONOLOGICAL_NAMES)
            self.assertEqual(_integrity(path), "ok")


class IndexBuildSpacePreflightTests(unittest.TestCase):
    """#1093: the pre-flight refuses only builds that provably cannot fit."""

    def _measured_index_bytes(self, path: Path, statement: str) -> int:
        with closing(sqlite3.connect(path)) as connection:
            page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])

            def used_pages() -> int:
                pages = int(connection.execute("PRAGMA page_count").fetchone()[0])
                free = int(connection.execute("PRAGMA freelist_count").fetchone()[0])
                return pages - free

            before = used_pages()
            connection.execute(statement)
            connection.commit()
            return (used_pages() - before) * page_size

    def test_lower_bound_never_exceeds_the_index_sqlite_builds(self) -> None:
        shapes = {
            "ordinary": lambda path: _legacy_database(path, samples=3_000),
            "crafted": lambda path: _crafted_backup(path, wide_rows=300, tiny_rows=1_100),
            "large-shaped": lambda path: _large_legacy_database(path, samples=5_000),
        }
        for shape, create in shapes.items():
            for name, statement in CHRONOLOGICAL_INDEXES:
                with self.subTest(shape=shape, index=name), tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "history.sqlite3"
                    create(path)
                    with closing(sqlite3.connect(path)) as connection:
                        for index_name in CHRONOLOGICAL_NAMES:
                            connection.execute(f"DROP INDEX IF EXISTS {index_name}")
                        connection.commit()
                        bound = HistoryStore._index_build_lower_bound_bytes(connection, statement)
                    actual = self._measured_index_bytes(path, statement)
                    self.assertLessEqual(bound, actual)

    def test_lower_bound_does_not_depend_on_which_rows_are_newest(self) -> None:
        # The same rows in opposite insertion orders: a sample of the newest
        # rows sees tiny keys in one file and wide keys in the other.
        statement = dict(CHRONOLOGICAL_INDEXES)["idx_metric_samples_scope_chronological"]
        bounds = []
        for wide_first in (True, False):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "history.sqlite3"
                HistoryStore(str(path), recover_unreadable_database=False)
                rows = [("s" * 500, index % 60) for index in range(1_100)]
                rows += [("s", index % 60) for index in range(1_100)]
                if not wide_first:
                    rows.reverse()
                with closing(sqlite3.connect(path)) as connection, connection:
                    connection.executemany(
                        """INSERT INTO metric_samples (
                            observed_at, system_id, enclosure_key, slot, slot_label,
                            metric_name, value_integer, disk_identity_key
                        ) VALUES ('2026-01-01T00:00:00+00:00', ?, 'e', ?, 'slot', 'm', 30, 'd')""",
                        rows,
                    )
                with closing(sqlite3.connect(path)) as connection:
                    bounds.append(HistoryStore._index_build_lower_bound_bytes(connection, statement))
        self.assertEqual(bounds[0], bounds[1])
        self.assertGreater(bounds[0], 0)

    def test_freelist_pages_reduce_database_growth_but_not_the_wal(self) -> None:
        mib = 1 << 20
        needs = HistoryStore._index_build_disk_needs
        # Free pages inside the file absorb the index's growth, but every new
        # index page is still written through the WAL first.
        self.assertEqual(
            needs(index_bytes=100 * mib, freelist_bytes=1024 * mib, wal_bytes=0, sorter_memory_bytes=16 * mib),
            (100 * mib, 100 * mib),
        )
        self.assertEqual(
            needs(index_bytes=100 * mib, freelist_bytes=0, wal_bytes=0, sorter_memory_bytes=16 * mib),
            (200 * mib, 100 * mib),
        )
        # An existing WAL file is reused before it grows.
        self.assertEqual(
            needs(index_bytes=100 * mib, freelist_bytes=0, wal_bytes=40 * mib, sorter_memory_bytes=16 * mib),
            (160 * mib, 100 * mib),
        )
        # Keys that fit in the sorter's memory never reach a temporary file.
        self.assertEqual(
            needs(index_bytes=8 * mib, freelist_bytes=0, wal_bytes=0, sorter_memory_bytes=16 * mib),
            (16 * mib, 0),
        )

    def test_preflight_admits_a_build_when_its_lower_bound_fits(self) -> None:
        import shutil

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            _legacy_database(path, samples=4_000)
            with patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 10):
                store = HistoryStore(str(path), recover_unreadable_database=False)
            name = "idx_metric_samples_scope_chronological"
            statement = dict(CHRONOLOGICAL_INDEXES)[name]
            with closing(sqlite3.connect(path)) as connection:
                bound = HistoryStore._index_build_lower_bound_bytes(connection, statement)
            # Database pages, WAL and (on one volume) temporary files together.
            just_enough = shutil._ntuple_diskusage(total=1 << 30, used=0, free=3 * bound)
            too_little = shutil._ntuple_diskusage(total=1 << 30, used=0, free=bound // 2)

            with (
                patch.object(store_module.shutil, "disk_usage", return_value=too_little),
                self.assertLogs("history_service.store", "WARNING"),
                self.assertRaises(store_module.HistoryIndexBuildSpaceError),
            ):
                store.build_chronological_index(name)
            with patch.object(store_module.shutil, "disk_usage", return_value=just_enough):
                store.build_chronological_index(name)
            self.assertIn(name, _indexes(path))


class StartupIndexBuildDiskFullTests(unittest.TestCase):
    """#1093: a startup index build that fills the volume fails with an operator line."""

    def _without_identity_index(self, path: Path) -> None:
        _crafted_backup(path, wide_rows=600, tiny_rows=10)
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("DROP INDEX idx_metric_samples_disk_identity")
            connection.commit()
            # No free pages left inside the file: the first index the
            # upgrade builds is the one that has to grow it.
            connection.execute("VACUUM")

    def test_startup_disk_full_names_the_volume_and_the_space_needed(self) -> None:
        from history_service.startup import HistoryStartupError

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            self._without_identity_index(path)

            with _database_page_limit(2), self.assertRaises(HistoryStartupError) as raised:
                HistoryStore(str(path), recover_unreadable_database=False)

            reason = raised.exception.reason
            self.assertIn(str(Path(directory).absolute()), reason)
            self.assertIn("MiB", reason)
            self.assertIn("free", reason)
            self.assertNotIn("Traceback", reason)
            self.assertIsInstance(raised.exception.__cause__, sqlite3.OperationalError)
            # SQLite rolled the index back; the file is intact and still usable.
            self.assertNotIn("idx_metric_samples_disk_identity", _all_indexes(path))
            self.assertEqual(_integrity(path), "ok")
            HistoryStore(str(path), recover_unreadable_database=False)
            self.assertIn("idx_metric_samples_disk_identity", _all_indexes(path))

    def test_startup_disk_full_is_reported_once_without_retrying(self) -> None:
        from history_service import startup

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            self._without_identity_index(path)
            sleeps: list[float] = []
            self.addCleanup(startup._record, None)

            with (
                _database_page_limit(2),
                self.assertLogs("history_service.startup", "ERROR") as logs,
                self.assertRaises(startup.HistoryStartupError) as raised,
            ):
                startup.open_history_store_with_retries(
                    lambda: HistoryStore(str(path), recover_unreadable_database=False),
                    directory=directory,
                    sleep=sleeps.append,
                )

            self.assertEqual(sleeps, [])
            self.assertEqual(startup.recorded_startup_failure(), raised.exception.reason)
            self.assertIn(raised.exception.reason, "\n".join(logs.output))
            self.assertEqual(_integrity(path), "ok")



# Production startup in a fresh process: importing history_service.main loads
# the settings and opens the store exactly as uvicorn does. The probe then makes
# SQLite open a temporary file that stays open (a TEMP table whose pages spill
# past a tiny cache) and reads where it lives from /proc/self/fd.
_TEMP_DIRECTORY_CHILD = r"""
import json
import os
import sqlite3
import sys
from contextlib import closing

import history_service.main as history_main

with closing(sqlite3.connect(sys.argv[1])) as connection:
    connection.execute("PRAGMA temp_store=FILE")
    connection.execute("PRAGMA temp.cache_size=8")
    connection.execute("CREATE TEMP TABLE spill(value BLOB)")
    connection.execute(
        "INSERT INTO spill SELECT randomblob(1024) FROM "
        "(WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 2000) SELECT x FROM n)"
    )
    directories = set()
    for name in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(os.path.join("/proc/self/fd", name))
        except OSError:
            continue
        target = target.removesuffix(" (deleted)")
        if os.path.basename(target).startswith("etilqs_"):
            directories.add(os.path.dirname(target))
reported = history_main.store.sqlite_temporary_directory() if history_main.store is not None else None
print(json.dumps({
    "temporary_file_directories": sorted(directories),
    "reported": None if reported is None else str(reported),
    "startup_failure": history_main.startup_failure_reason,
}))
"""


class HistorySqliteTemporaryDirectoryTests(unittest.TestCase):
    """#1094: history picks its SQLite temporary directory on the history volume."""

    def setUp(self) -> None:
        import os

        if os.name != "posix" or not Path("/proc/self/fd").is_dir():
            self.skipTest("needs Linux /proc/self/fd")

    def _start_history(self, root: Path, environment: dict[str, str]) -> dict[str, object]:
        import json
        import os
        import subprocess
        import sys

        repository = Path(__file__).resolve().parents[1]
        child_environment = {
            key: value
            for key, value in os.environ.items()
            if key not in {"TMPDIR", "SQLITE_TMPDIR", "HISTORY_SEGMENT_CATALOG_PATH"}
        }
        child_environment.update(
            {
                "PYTHONPATH": str(repository),
                "HISTORY_SQLITE_PATH": str(root / "history" / "history.db"),
                "RELEASE_CHECK_ENABLED": "false",
                "METRICS_ENABLED": "false",
            }
        )
        child_environment.update(environment)
        completed = subprocess.run(
            [sys.executable, "-c", _TEMP_DIRECTORY_CHILD, str(root / "probe.sqlite3")],
            capture_output=True,
            text=True,
            timeout=120,
            env=child_environment,
            cwd=root,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr[-4000:])
        report = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertIsNone(report["startup_failure"])
        self.assertTrue(report["temporary_file_directories"], "the probe opened no SQLite temporary file")
        return report

    def test_history_startup_uses_the_history_volume_whatever_tmpdir_says(self) -> None:
        import os

        for case in ("tmpdir-unset", "tmpdir-elsewhere"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                # Stands in for a tmpfs /tmp that an old or hardened Compose file leaves TMPDIR at.
                elsewhere = root / "memory-backed-tmp"
                elsewhere.mkdir()
                environment = {"TMPDIR": str(elsewhere)} if case == "tmpdir-elsewhere" else {}

                report = self._start_history(root, environment)

                expected = root / "history" / ".sqlite-tmp"
                self.assertEqual(report["temporary_file_directories"], [str(expected)])
                # The #1093 free-space pre-flight checks the same directory.
                self.assertEqual(report["reported"], str(expected))
                metadata = expected.stat(follow_symlinks=False)
                self.assertTrue(expected.is_dir() and not expected.is_symlink())
                self.assertEqual(metadata.st_mode & 0o7777, 0o700)
                self.assertEqual(metadata.st_uid, os.geteuid())
                self.assertEqual(list(elsewhere.iterdir()), [])

    def test_operator_sqlite_tmpdir_wins_and_no_directory_is_created(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            chosen = root / "operator-choice"
            chosen.mkdir()
            elsewhere = root / "memory-backed-tmp"
            elsewhere.mkdir()

            report = self._start_history(root, {"SQLITE_TMPDIR": str(chosen), "TMPDIR": str(elsewhere)})

            self.assertEqual(report["temporary_file_directories"], [str(chosen)])
            self.assertEqual(report["reported"], str(chosen))
            self.assertFalse((root / "history" / ".sqlite-tmp").exists())

    def test_startup_removes_stale_sqlite_files_and_restores_the_private_mode(self) -> None:
        from history_service import sqlite_temp

        with tempfile.TemporaryDirectory() as directory:
            history = Path(directory)
            target = history / ".sqlite-tmp"
            target.mkdir(mode=0o755)
            target.chmod(0o755)
            (target / "etilqs_stalesortrun").write_bytes(b"stale sort run")
            (target / "operator-notes.txt").write_text("not SQLite's")
            (target / "etilqs_subdirectory").mkdir()

            prepared = sqlite_temp.prepare_sqlite_temporary_directory(history)

            self.assertEqual(prepared, target.absolute())
            self.assertEqual(target.stat().st_mode & 0o7777, 0o700)
            self.assertEqual(
                sorted(path.name for path in target.iterdir()),
                ["etilqs_subdirectory", "operator-notes.txt"],
            )

    def test_a_symlinked_or_foreign_directory_is_refused_without_touching_its_target(self) -> None:
        import os

        from history_service import sqlite_temp

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            history = root / "history"
            history.mkdir()
            outside = root / "outside"
            outside.mkdir()
            (outside / "etilqs_keep").write_bytes(b"not ours")
            (history / ".sqlite-tmp").symlink_to(outside, target_is_directory=True)

            with self.assertRaises(ValueError):
                sqlite_temp.prepare_sqlite_temporary_directory(history)
            self.assertEqual([path.name for path in outside.iterdir()], ["etilqs_keep"])

            (history / ".sqlite-tmp").unlink()
            (history / ".sqlite-tmp").mkdir(mode=0o700)
            with (
                patch.object(sqlite_temp.os, "geteuid", return_value=os.geteuid() + 1),
                self.assertRaisesRegex(ValueError, "owned by uid"),
            ):
                sqlite_temp.prepare_sqlite_temporary_directory(history)

    def test_an_unwritable_history_volume_is_left_untouched_and_does_not_fail_startup(self) -> None:
        import errno
        import os

        from history_service import sqlite_temp

        with tempfile.TemporaryDirectory() as directory:
            history = Path(directory)
            before = sorted(os.listdir(history))
            with (
                patch.object(sqlite_temp.os, "mkdir", side_effect=OSError(errno.EROFS, "Read-only file system")),
                self.assertLogs("history_service.sqlite_temp", "WARNING") as logs,
            ):
                self.assertIsNone(sqlite_temp.configure_sqlite_temporary_directory(history))
            self.assertEqual(sorted(os.listdir(history)), before)
            self.assertIn("Read-only file system", "\n".join(logs.output))

    def test_operator_sqlite_tmpdir_skips_the_history_directory(self) -> None:
        import os

        from history_service import sqlite_temp

        with tempfile.TemporaryDirectory() as directory:
            history = Path(directory)
            with patch.dict(os.environ, {"SQLITE_TMPDIR": str(history)}):
                self.assertIsNone(sqlite_temp.configure_sqlite_temporary_directory(history))
            self.assertFalse((history / ".sqlite-tmp").exists())

    def test_a_refused_maintenance_run_removes_the_directory_it_created(self) -> None:
        from history_service import sqlite_temp

        with tempfile.TemporaryDirectory() as directory:
            history = Path(directory)
            target = history / ".sqlite-tmp"
            # Keep this test process's SQLite setting untouched.
            with patch.object(sqlite_temp, "_apply_process_temporary_directory", return_value=True):
                with self.assertRaises(ValueError), sqlite_temp.maintenance_sqlite_temporary_directory(history):
                    self.assertTrue(target.is_dir())
                    raise ValueError("refused before writing")
                self.assertFalse(target.exists())

                with sqlite_temp.maintenance_sqlite_temporary_directory(history) as chosen:
                    self.assertEqual(chosen, target.absolute())
                self.assertTrue(target.is_dir())
                # A directory that already existed is never removed.
                with self.assertRaises(ValueError), sqlite_temp.maintenance_sqlite_temporary_directory(history):
                    raise ValueError("refused before writing")
                self.assertTrue(target.is_dir())

    @staticmethod
    def _load_script(name: str):
        import importlib.util

        path = Path(__file__).resolve().parents[1] / "scripts" / f"{name}.py"
        spec = importlib.util.spec_from_file_location(f"_tnj_1094_{name}", path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_segment_scripts_choose_the_directory_before_their_vacuum_and_sort_work(self) -> None:
        import sys

        from history_service import sqlite_temp

        source = Path("/synthetic/history/history.db")
        expected = [("temporary-directory", source.parent), ("work", source)]

        def recorder(events: list[tuple[str, object]]):
            @contextmanager
            def configure(directory: object) -> Iterator[None]:
                events.append(("temporary-directory", Path(directory)))
                yield

            def work(*_args: object, **kwargs: object) -> dict[str, object]:
                events.append(("work", kwargs["source"]))
                return {}

            return configure, work

        seal = self._load_script("seal_history_segment")
        events: list[tuple[str, object]] = []
        configure, work = recorder(events)
        argv = ["seal", "--source", str(source), "--output-dir", "/synthetic/history/segments",
                "--segment-id", "segment-0001", "--cutoff", "2026-01-01T00:00:00+00:00", "--key-id", "k"]
        with (
            patch.object(sys, "argv", argv),
            patch.object(seal, "maintenance_sqlite_temporary_directory", side_effect=configure),
            patch.object(seal, "seal_history_segment", side_effect=work),
            patch("builtins.print"),
        ):
            self.assertEqual(seal.main(), 0)
        self.assertEqual(events, expected)

        common = ["--source", str(source), "--segments-dir", "/synthetic/history/segments"]
        for name, argv, loader in (
            ("migrate_segmented_history",
             ["migrate", *common, "--cutoff", "2026-01-01T00:00:00+00:00", "--key-id", "k"],
             "_load_migration_api"),
            ("rotate_segmented_history",
             ["rotate", *common, "--cutoff", "2026-01-01T00:00:00+00:00", "--key-id", "k",
              "--scheduled-backup-dir", "/synthetic/backups", "--scheduled-backup-status", "/synthetic/status.json"],
             "_load_rotation_api"),
        ):
            module = self._load_script(name)
            for apply in (True, False):
                with self.subTest(script=name, apply=apply):
                    events = []
                    configure, work = recorder(events)
                    api = (work, work, work) if loader == "_load_migration_api" else (work, work)
                    with (
                        patch.object(sys, "argv", argv + (["--apply"] if apply else [])),
                        patch.object(module, loader, return_value=api),
                        patch.object(sqlite_temp, "maintenance_sqlite_temporary_directory", side_effect=configure),
                        patch("builtins.print"),
                    ):
                        self.assertEqual(module.main(), 0)
                    # A dry run writes nothing to the history directory.
                    self.assertEqual(events, expected if apply else [("work", source)])


# The schema and index helpers live in history_service.store_schema; HistoryStore
# keeps every name below as a thin method that hands the store module (and, for
# instance helpers, the store) to the moved code, which looks every store-module
# name up at call time.
_MOVED_STATIC_HELPERS = (
    "_ensure_table_count_triggers",
    "_synchronize_table_counts",
    "_rowid_span",
    "_has_table",
    "_recount_implausible_table_counts",
    "_recount_table",
    "_recount_restored_table_counts",
    "_backfill_disk_identity_keys_once",
    "_ensure_slot_state_columns",
    "_ensure_slot_event_columns",
    "_ensure_metric_sample_columns",
    "_backfill_disk_identity_batch",
    "_ensure_identity_indexes",
    "_missing_chronological_indexes",
    "_ensure_chronological_indexes",
    "_apply_bulk_maintenance_profile",
    "_filesystem_key",
    "_index_key_columns",
    "_index_build_disk_needs",
    "_ensure_columns",
)
_MOVED_INSTANCE_HELPERS = (
    "_describe_free_space",
    "_require_index_build_space",
    "_describe_startup_space_failure",
)


def _store_schema():
    from history_service import store_schema

    return store_schema


class StoreSchemaModuleTests(unittest.TestCase):
    def test_store_schema_imports_without_the_store_module(self) -> None:
        import ast
        import json
        import os
        import subprocess
        import sys

        repository = Path(__file__).resolve().parents[1]
        child = (
            "import json, sys\n"
            "import history_service.store_schema\n"
            "print(json.dumps(sorted(name for name in sys.modules if name.startswith('history_service'))))\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            completed = subprocess.run(
                [sys.executable, "-c", child],
                capture_output=True,
                text=True,
                timeout=120,
                env={**os.environ, "PYTHONPATH": str(repository)},
                cwd=directory,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr[-4000:])
        loaded = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertIn("history_service.store_schema", loaded)
        self.assertNotIn("history_service.store", loaded)

        # No first-party import at all: the store module is passed in.
        tree = ast.parse((repository / "history_service" / "store_schema.py").read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
        self.assertFalse(
            {name for name in imported if name.split(".")[0] in {"app", "admin_service", "history_service"}}
        )

    def test_history_store_keeps_every_moved_name_with_its_signature(self) -> None:
        import inspect

        store_schema = _store_schema()
        for name in _MOVED_STATIC_HELPERS + _MOVED_INSTANCE_HELPERS:
            with self.subTest(name=name):
                static = name in _MOVED_STATIC_HELPERS
                kept = inspect.getattr_static(HistoryStore, name)
                self.assertIsInstance(kept, staticmethod if static else type(lambda: None))
                moved = getattr(store_schema, name)
                # The store module comes first, then the store for instance helpers.
                moved_parameters = list(inspect.signature(moved).parameters.values())
                self.assertEqual(moved_parameters[0].name, "store_module")
                kept_signature = inspect.signature(getattr(HistoryStore, name))
                kept_parameters = list(kept_signature.parameters.values())
                if not static:
                    self.assertEqual(kept_parameters[0].name, "self")
                    self.assertEqual(moved_parameters[1].name, "store")
                kept_parameters = kept_parameters[0 if static else 1 :]
                moved_parameters = moved_parameters[1 if static else 2 :]
                self.assertEqual(
                    [(p.name, p.kind, p.annotation) for p in kept_parameters],
                    [(p.name, p.kind, p.annotation) for p in moved_parameters],
                )
                for kept_parameter, moved_parameter in zip(kept_parameters, moved_parameters):
                    # A default bound to a store-module value stays on the kept
                    # method only, which always passes the argument on.
                    if moved_parameter.default is not inspect.Parameter.empty:
                        self.assertEqual(kept_parameter.default, moved_parameter.default)
                self.assertEqual(kept_signature.return_annotation, inspect.signature(moved).return_annotation)
        self.assertIs(
            inspect.signature(HistoryStore._recount_implausible_table_counts).parameters["table_names"].default,
            store_module.HISTORY_COUNTED_TABLES,
        )

    def test_moved_sql_text_is_byte_for_byte_the_released_text(self) -> None:
        # A fresh database stores the identity index SQL as released, with its
        # original whitespace.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            HistoryStore(str(path), recover_unreadable_database=False)
            with closing(sqlite3.connect(path)) as connection:
                stored = dict(
                    connection.execute(
                        "SELECT name, sql FROM sqlite_master WHERE name LIKE 'idx_%_disk_identity'"
                    ).fetchall()
                )
        self.assertEqual(
            stored,
            {
                "idx_slot_state_disk_identity": (
                    "CREATE INDEX idx_slot_state_disk_identity\n"
                    "                ON slot_state_current (disk_identity_key)\n            "
                ),
                "idx_metric_samples_disk_identity": (
                    "CREATE INDEX idx_metric_samples_disk_identity\n"
                    "                ON metric_samples (disk_identity_key, metric_name, observed_at DESC)\n"
                    "            "
                ),
            },
        )

    def test_store_schema_opens_ends_and_locks_nothing(self) -> None:
        import ast

        # HistoryStore keeps the connection, the migration lock and every
        # commit or rollback; the moved helpers only run statements on the
        # connection they are given.
        source = Path(_store_schema().__file__).read_text(encoding="utf-8")
        called = {
            node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call)
        }
        self.assertFalse(
            called
            & {"commit", "rollback", "close", "connect", "closing", "_connect", "_read_connection",
               "history_write_lock", "history_migration_lock"}
        )

    def test_a_replaced_store_method_reaches_the_moved_helper(self) -> None:
        from unittest.mock import Mock

        store_schema = _store_schema()
        replacement = Mock(return_value=None)
        with (
            closing(sqlite3.connect(":memory:")) as connection,
            patch.object(HistoryStore, "_ensure_columns", staticmethod(replacement)),
            patch.object(
                store_schema,
                "_ensure_metric_sample_columns",
                wraps=store_schema._ensure_metric_sample_columns,
            ) as moved,
        ):
            HistoryStore._ensure_metric_sample_columns(connection)
        moved.assert_called_once_with(store_module, connection)
        replacement.assert_called_once_with(
            connection, "metric_samples", store_module.METRIC_SAMPLE_OPTIONAL_COLUMNS
        )

    def test_a_replaced_store_module_name_reaches_the_moved_helper(self) -> None:
        from unittest.mock import Mock

        store_schema = _store_schema()
        logger = Mock()
        with closing(sqlite3.connect(":memory:")) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("CREATE TABLE slot_events (id INTEGER PRIMARY KEY)")
            connection.execute("CREATE TABLE metric_samples (id INTEGER PRIMARY KEY)")
            connection.execute("INSERT INTO slot_events (id) VALUES (5)")
            with (
                patch.object(store_module, "SLOT_EVENT_OPTIONAL_COLUMNS", {"synthetic_note": "TEXT"}),
                patch.object(store_module, "CHRONOLOGICAL_INDEX_INLINE_MAX_ROWS", 1),
                patch.object(store_module, "logger", logger),
                patch.object(
                    store_schema,
                    "_ensure_chronological_indexes",
                    wraps=store_schema._ensure_chronological_indexes,
                ) as moved,
            ):
                HistoryStore._ensure_slot_event_columns(connection)
                pending = HistoryStore._ensure_chronological_indexes(connection)
            columns = {str(row["name"]) for row in connection.execute("PRAGMA table_info(slot_events)")}
        self.assertIn("synthetic_note", columns)
        moved.assert_called_once_with(store_module, connection)
        self.assertEqual(pending, tuple(name for name, _ in CHRONOLOGICAL_INDEXES))
        logger.info.assert_called_once()

    def test_a_replaced_instance_method_reaches_the_moved_helper(self) -> None:
        from unittest.mock import Mock

        store_schema = _store_schema()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            store = HistoryStore(str(path), recover_unreadable_database=False)
            filesystem_key = Mock(return_value=("synthetic-volume",))
            with (
                patch.object(store, "sqlite_temporary_directory", return_value=Path(directory) / "tmp"),
                patch.object(store, "_filesystem_key", filesystem_key),
                patch.object(store_module, "host_repair_path", return_value="HOST-PATH"),
                patch.object(
                    store_schema, "_describe_free_space", wraps=store_schema._describe_free_space
                ) as moved,
            ):
                description = store._describe_free_space()
        moved.assert_called_once_with(store_module, store)
        # Both directories map to one replaced filesystem key, so one line.
        self.assertEqual(
            [call.args for call in filesystem_key.call_args_list],
            [(path.absolute().parent,), ((Path(directory) / "tmp").absolute(),)],
        )
        self.assertRegex(description, r"^Now \d+ MiB free under HOST-PATH\.$")


if __name__ == "__main__":
    unittest.main()
