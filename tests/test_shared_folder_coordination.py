"""Copies that share a data folder: names, disk details and History (#1677)."""

from __future__ import annotations

import asyncio
import errno
import http.server
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.models.domain import SasFabricAlias
from app.services.file_lock import HeldFileLock
from app.services.sas_fabric_alias_store import SasFabricAliasStore, SasFabricAliasStoreBusy
from app.services.slot_detail_store import SlotDetailCacheEntry, SlotDetailStore
from history_service.collector import (
    COLLECTION_PAUSED_REASON,
    HISTORY_COLLECTOR_STANDBY_NOTICE,
    HISTORY_NOT_COLLECTED_REASON,
    HistoryCollectionPaused,
    HistoryCollector,
)
from history_service.config import HistorySettings
from history_service.store import HistoryStore

try:
    import fcntl
except ImportError:  # pragma: no cover - containers are Linux
    fcntl = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parents[1]
WAIT_SECONDS = 90.0

_NAME_WORKER = """
import sys, time
from pathlib import Path
from unittest.mock import patch
from app.models.domain import SasFabricAlias
from app.services.sas_fabric_alias_store import SasFabricAliasStore, SasFabricAliasStoreBusy

path, who, ready, go = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4])
store = SasFabricAliasStore(path)
ready.touch()
while not go.exists():
    time.sleep(0.005)
with patch("app.services.sas_fabric_alias_store.record_config_change"):
    for i in range(60):
        alias = SasFabricAlias(system_id=who, object_id=f"enc-{i}", object_kind="enclosure", label=f"Shelf {i}")
        while True:
            try:
                store.save_alias(alias)
                break
            except SasFabricAliasStoreBusy:
                pass  # what the page tells the user: try again
"""

# A save that waited too long is skipped with a warning and made again later,
# so the worker repeats it. Only a lost save can leave an entry out at the end.
_DETAIL_WORKER = """
import sys, time
from pathlib import Path
from app.services.slot_detail_store import SlotDetailCacheEntry, SlotDetailStore

path, who, ready, go = sys.argv[1], sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4])
store = SlotDetailStore(path)
ready.touch()
while not go.exists():
    time.sleep(0.005)
for i in range(40):
    entry = SlotDetailCacheEntry(system_id=who, enclosure_id="enc", slot=i, identifiers=[f"disk-{who}-{i}"])
    while f"{who}:enc:{i}" not in store.load_all():
        store.save_entries([entry])
"""

_HISTORY_WORKER = """
import asyncio, json, os, signal, sqlite3, sys, time
from pathlib import Path
os.environ["METRICS_ENABLED"] = "true"
from prometheus_client import REGISTRY
from history_service.collector import HistoryCollectionAlreadyRunning, HistoryCollector
from history_service.config import HistorySettings
from history_service.store import HistoryStore

db_path, port, who, folder = sys.argv[1], sys.argv[2], sys.argv[3], Path(sys.argv[4])
deadline = time.monotonic() + 60
while True:
    try:
        store = HistoryStore(db_path)
        break
    except sqlite3.OperationalError:  # another copy is starting on the same database
        if time.monotonic() > deadline:
            raise
        time.sleep(0.05)
collector = HistoryCollector(HistorySettings(
    sqlite_path=db_path, source_base_url=f"http://127.0.0.1:{port}",
    poll_interval_seconds=1, fast_interval_seconds=1, slow_interval_seconds=3600, startup_grace_seconds=0,
    failure_backoff_initial_seconds=1, failure_backoff_max_seconds=2,
    backup_dir=str(folder / f"backups-{who}"), long_term_backup_dir=None,
), store)
send = collector._opener.open
def tagged(request, *args, **kwargs):
    request.add_header("X-Worker", who)
    return send(request, *args, **kwargs)
collector._opener.open = tagged

def metric(name):
    return REGISTRY.get_sample_value(f"truenas_jbod_ui_history_{name}", {"service": "enclosure-history"})

async def main():
    stop = asyncio.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(number, stop.set)
    await collector.start()
    refresh = folder / f"{who}.refresh"
    while not stop.is_set():
        if refresh.exists():
            try:
                await collector.run_once(force_fast=True, include_due_intervals=False, cached_root_only=True)
                refresh.unlink()
            except (sqlite3.OperationalError, HistoryCollectionAlreadyRunning):
                pass  # the other copy is writing, or this one collects now: try again
        status = collector.status()
        target = folder / f"{who}.json"
        target.with_suffix(".tmp").write_text(json.dumps({
            "notice": status["collector_standby_notice"], "last_success_at": status["last_success_at"],
            "last_error": status["last_error"], "failures": status["background_consecutive_failures"],
            "degraded": collector.degraded_reason(), "standby_metric": metric("collector_standby"),
            "failures_metric": metric("collection_consecutive_failures"),
            "success_metric": metric("last_success_timestamp_seconds"),
            "backup_metric": metric("last_backup_timestamp_seconds"), "readings_metric": metric("metric_sample_count"),
        }))
        target.with_suffix(".tmp").replace(target)
        await asyncio.sleep(0.05)
    await collector.stop()

asyncio.run(main())
"""


def _name(index: int = 0) -> SasFabricAlias:
    return SasFabricAlias(system_id="sys", object_id=f"enc-{index}", object_kind="enclosure", label="Shelf")


def _detail(system_id: str = "sys", slot: int = 0) -> SlotDetailCacheEntry:
    return SlotDetailCacheEntry(system_id=system_id, enclosure_id="enc", slot=slot, identifiers=[f"disk-{slot}"])


class _MainUI:
    """Answers History, counts its inventory reads by worker and fails the workers in ``failing``."""

    def __init__(self) -> None:
        self.reads: Counter[str] = Counter()
        self.failing: set[str] = set()
        ui = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self, status: int, payload: dict) -> None:
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if not self.path.startswith("/api/inventory"):
                    return self.answer(200, {"views": []})
                who = self.headers.get("X-Worker", "")
                ui.reads[who] += 1
                if who in ui.failing:
                    time.sleep(0.3)  # long enough for the other copy to find the lock held
                    return self.answer(503, {"detail": "synthetic outage"})
                return self.answer(200, {
                    "selected_system_id": "synth", "selected_system_label": "Synth",
                    "selected_enclosure_id": "enc0", "selected_enclosure_label": "Enc0",
                    "systems": [{"id": "synth", "label": "Synth"}],
                    "enclosures": [{"id": "enc0", "label": "Enc0"}],
                    "sources": {"api": {"enabled": True, "ok": True}},
                    "slots": [{"slot": 0, "present": True, "serial": "S0", "model": "M0"}],
                })

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.answer(200, {"summaries": [{"slot": 0, "summary": {"available": True, "temperature_c": 34}}]})

            def log_message(self, *args) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@unittest.skipIf(fcntl is None, "cross-process locks require POSIX flock")
class SharedFolderCoordinationTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        journal = patch("app.services.sas_fabric_alias_store.record_config_change")
        journal.start()
        self.addCleanup(journal.stop)

    def start(self, script: str, *args: object) -> subprocess.Popen[str]:
        env = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"}}
        errors = tempfile.TemporaryFile("w+")
        self.addCleanup(errors.close)
        process = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.path.insert(0, '')\n" + script, *map(str, args)],
            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=errors, text=True,
        )
        process.errors = errors
        self.addCleanup(process.wait, 30)
        self.addCleanup(process.kill)
        return process

    def wait_for(self, what: str, condition, *processes: subprocess.Popen[str]) -> None:
        deadline = time.monotonic() + WAIT_SECONDS
        while not condition():
            for process in processes:
                if process.poll() is not None:
                    process.errors.seek(0)
                    self.fail(f"process ended while waiting for {what}: {process.errors.read()[-2000:]}")
            if time.monotonic() > deadline:
                self.fail(f"timed out waiting for {what}")
            time.sleep(0.02)

    def run_two_savers(self, script: str, path: Path) -> None:
        go = self.folder / "go"
        ready = [self.folder / f"ready-{who}" for who in "ab"]
        savers = [self.start(script, path, who, ready[index], go) for index, who in enumerate("ab")]
        self.wait_for("both savers", lambda: all(file.exists() for file in ready), *savers)
        go.touch()
        for saver in savers:
            code = saver.wait(WAIT_SECONDS)
            saver.errors.seek(0)
            self.assertEqual(code, 0, saver.errors.read()[-2000:])

    @contextmanager
    def held_by_another(self, path: Path):
        descriptor = os.open(f"{path}.lock", os.O_RDWR | os.O_CREAT, 0o660)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def test_two_processes_keep_every_name(self) -> None:
        path = self.folder / "names.json"
        self.run_two_savers(_NAME_WORKER, path)
        self.assertEqual(len(json.loads(path.read_text())["sas_fabric_aliases"]), 120)

    def test_two_processes_keep_every_disk_detail(self) -> None:
        path = self.folder / "details.json"
        SlotDetailStore(str(path)).save_entries([_detail("seed", slot) for slot in range(1000)])
        self.run_two_savers(_DETAIL_WORKER, path)
        self.assertEqual(len(json.loads(path.read_text())["slot_details"]), 1080)

    def test_threads_of_one_process_wait_for_each_other_without_a_limit(self) -> None:
        names, details = SasFabricAliasStore(self.folder / "names.json"), SlotDetailStore(str(self.folder / "d.json"))
        sync = os.fsync

        def slow_sync(descriptor: int) -> None:
            time.sleep(0.2)
            sync(descriptor)

        failures: list[BaseException] = []

        def save(index: int) -> None:
            try:
                names.save_alias(_name(index))
                details.save_entries([_detail(slot=index)])
            except BaseException as exc:
                failures.append(exc)

        # Together the saves of one store take longer than a save waits for another process.
        with (
            patch("app.services.sas_fabric_alias_store.SAVE_LOCK_SECONDS", 0.1),
            patch("app.services.slot_detail_store.SAVE_LOCK_SECONDS", 0.1),
            patch("os.fsync", slow_sync),
        ):
            threads = [threading.Thread(target=save, args=(index,)) for index in range(6)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(WAIT_SECONDS)
        self.assertEqual(failures, [])
        self.assertEqual((len(names.load_all()), len(details.load_all())), (6, 6))

    def test_a_lock_held_by_another_process_leaves_the_files_unchanged(self) -> None:
        names, details = SasFabricAliasStore(self.folder / "names.json"), SlotDetailStore(str(self.folder / "d.json"))
        names.save_alias(_name())
        details.save_entries([_detail()])
        with self.held_by_another(names.file_path), self.held_by_another(details.file_path):
            # Nothing to save: neither waits for the lock.
            with patch("app.services.file_lock.fcntl.flock", side_effect=AssertionError("took a lock")):
                details.save_entries([_detail()])
                self.assertEqual(details.prune_unknown_systems({"sys"}), 0)
                self.assertFalse(names.clear_alias("sys", None, "enc-9"))
            with self.assertRaises(SasFabricAliasStoreBusy) as raised:
                names.save_alias(_name(1))
            self.assertIn("Try again", raised.exception.public_detail)
            with self.assertLogs("app.services.slot_detail_store", "WARNING"):
                details.save_entries([_detail(slot=1)])
            self.assertEqual(details.prune_unknown_systems(set()), 0)
        self.assertEqual((len(names.load_all()), len(details.load_all())), (1, 1))

    def test_names_and_details_go_on_without_a_lock_that_cannot_be_had(self) -> None:
        def broken_open(number: int):
            real_open = os.open

            def fake(path, *args, **kwargs):
                if str(path).endswith(".lock"):
                    raise OSError(number, "synthetic")
                return real_open(path, *args, **kwargs)
            return patch("os.open", fake)

        cases = {
            **{f"flock {errno.errorcode[number]}": patch.object(fcntl, "flock", side_effect=OSError(number, "synthetic"))
               for number in (errno.EIO, errno.EINVAL, errno.EACCES, errno.ENOLCK)},
            **{f"open {errno.errorcode[number]}": broken_open(number)
               for number in (errno.ENOSPC, errno.EROFS, errno.EACCES)},
        }
        for index, (case, fault) in enumerate(cases.items()):
            with self.subTest(case):
                names = SasFabricAliasStore(self.folder / f"names-{index}.json")
                details = SlotDetailStore(str(self.folder / f"details-{index}.json"))
                with fault:
                    names.save_alias(_name())
                    details.save_entries([_detail()])
                self.assertEqual((len(names.load_all()), len(details.load_all())), (1, 1))

    @unittest.skipIf(getattr(os, "geteuid", lambda: 0)() == 0, "root can write to a read-only folder")
    def test_unchanged_details_need_no_writable_folder(self) -> None:
        folder = self.folder / "data"
        details = SlotDetailStore(str(folder / "details.json"))
        details.save_entries([_detail()])
        (folder / "details.json.lock").unlink()  # as after an update from a version without the lock
        folder.chmod(0o555)
        try:
            details.save_entries([_detail()])
            with self.assertRaises(PermissionError):
                details.save_entries([_detail(slot=1)])
        finally:
            folder.chmod(0o755)
        self.assertEqual(sorted(os.listdir(folder)), ["details.json"])

    def start_main_ui(self) -> _MainUI:
        ui = _MainUI()
        self.addCleanup(ui.server.server_close)
        self.addCleanup(ui.server.shutdown)
        return ui

    def start_history(self, ui: _MainUI, who: str, database: str = "history.db") -> subprocess.Popen[str]:
        return self.start(_HISTORY_WORKER, self.folder / database, ui.port, who, self.folder)

    def seen(self, who: str) -> dict:
        try:
            return defaultdict(lambda: None, json.loads((self.folder / f"{who}.json").read_text()))
        except FileNotFoundError:
            return defaultdict(lambda: None)

    def waiting_history(self) -> tuple[HistoryCollector, HeldFileLock]:
        """A History with default times, and the lock of the copy that collects."""
        path = str(self.folder / "history.db")
        history = HistoryCollector(HistorySettings(
            sqlite_path=path, backup_dir=str(self.folder / "backups"), long_term_backup_dir=None,
            startup_grace_seconds=0,
        ), HistoryStore(path))
        self.addCleanup(history._collector_lock.release)
        other = HeldFileLock(history._collector_lock.lock_path)
        self.addCleanup(other.release)
        return history, other

    def test_health_of_a_waiting_history_follows_elapsed_time_and_news(self) -> None:
        minute, limit = 60.0, 25 * 60.0
        # Each step: seconds that pass, extra seconds the clock on the wall jumps,
        # what the collecting copy does, and whether health then complains.
        rows = {
            "sleep or a clock jump forward": [(10, 30 * minute, "", False)],
            "a clock jump back": [(10, -30 * minute, "", False)],
            "a hang": [(limit, 0, "", False), (1, 0, "", True)],
            "a hang after a clock jump back": [(limit + 1, -120 * minute, "", True)],
            "a slow pass that finishes": [
                (limit + 1, 0, "", True), (minute, 0, "note", False), (limit, 0, "", False), (1, 0, "", True)],
            "a broken note is no news": [(limit + 1, 0, "broken", True)],
            "a pause for a damaged database": [
                (10, 0, "pause", False), (limit + 1, 0, "", False), (10, 0, "resume", False),
                (limit - 10, 0, "", False), (1, 0, "", True)],
            "the lock is free, then taken again": [(limit + 1, 0, "restart", False), (limit + 1, 0, "", True)],
        }
        for case, steps in rows.items():
            with self.subTest(case):
                history, other = self.waiting_history()
                elapsed, wall = 1000.0, datetime(2026, 1, 1, tzinfo=timezone.utc)
                with (
                    patch("time.monotonic", lambda: elapsed),
                    patch("history_service.collector.utcnow", lambda: wall),
                ):
                    def note() -> str:  # a pass is named after its start, here 40 minutes ago
                        return json.dumps({"last_success_at": (wall - timedelta(minutes=40)).isoformat()})

                    self.assertTrue(other.acquire())
                    other.write_note(note())
                    self.assertFalse(history._collector_lock.acquire())
                    history._follow_collecting_copy()
                    self.assertIsNone(history.degraded_reason())
                    for seconds, jump, action, complains in steps:
                        elapsed += seconds
                        wall += timedelta(seconds=seconds + jump)
                        if action == "restart":
                            other.release()
                            self.assertTrue(history._collector_lock.acquire())
                            self.assertIsNone(history.degraded_reason())
                            history._collector_lock.release()
                            other.acquire()
                        elif action == "pause":
                            history.store.record_collection_pause(wall)
                        elif action == "resume":
                            history.store.collection_pause_marker_path.unlink()
                        elif action:
                            other.write_note(note() if action == "note" else "{")
                        self.assertFalse(history._collector_lock.acquire())
                        history._follow_collecting_copy()
                        paused = COLLECTION_PAUSED_REASON if history.collection_pause()[0] else None
                        self.assertEqual(history.degraded_reason(), HISTORY_NOT_COLLECTED_REASON if complains else paused)
                other.release()

    def test_a_new_waiting_history_shows_the_last_collection_of_the_copy_that_collects(self) -> None:
        history, other = self.waiting_history()
        other.acquire()
        other.write_note(json.dumps({"last_success_at": "2026-01-01T00:00:00+00:00"}))
        other.release()
        other.acquire()  # a later run, which has not collected yet
        self.assertFalse(history._collector_lock.acquire())
        history._follow_collecting_copy()
        self.assertIsNone(history.last_success_at)

        fault = "History cleanup has failed twice in a row."
        for reason in (fault, None):  # a lasting fault of that copy, until it is over
            other.write_note(json.dumps({"last_success_at": "2026-01-02T00:00:00+00:00", "shared_degraded_reason": reason}))
            history._follow_collecting_copy()
            self.assertEqual((history.last_success_at, history.degraded_reason()), ("2026-01-02T00:00:00+00:00", reason))

    def test_a_waiting_history_does_not_collect_on_a_manual_refresh(self) -> None:
        from history_service import main

        history, other = self.waiting_history()
        other.acquire()
        with (
            patch.multiple(
                main, collector=history, authorize_refresh_request=lambda *_: None,
                read_refresh_document=AsyncMock(return_value="full"), overview=AsyncMock(return_value={}),
                refresh_admission=main.ManualRefreshAdmission(cooldown_seconds=900),
            ),
            patch.object(history, "run_once", AsyncMock()) as run_once,
        ):
            self.assertEqual(asyncio.run(main.refresh_history(None)).status_code, 409)
            run_once.assert_not_awaited()
            # Nothing ran, so no cooldown holds back the refresh once this copy may collect.
            other.release()
            self.assertTrue(asyncio.run(main.refresh_history(None))["ok"])
            run_once.assert_awaited_once()

    def test_a_takeover_needs_a_backup_of_its_own_before_it_cleans_up(self) -> None:
        history, other = self.waiting_history()
        other.acquire()
        shared = datetime.now(timezone.utc).isoformat()
        other.write_note(json.dumps({"last_success_at": shared, "last_backup_at": shared}))
        self.assertFalse(history._collector_lock.acquire())
        history._follow_collecting_copy()
        self.assertEqual(history.status()["last_backup_at"], shared)

        other.release()
        self.assertTrue(history._collector_lock.acquire())
        with (
            patch.object(history, "_enumerate_scopes", AsyncMock(return_value=[])),
            patch.object(history.store, "maintain_retention", wraps=history.store.maintain_retention) as cleanup,
        ):
            asyncio.run(history.run_once(force_fast=True, include_due_intervals=False))
            cleanup.assert_not_called()
            asyncio.run(history.run_once(force_slow=True))
            cleanup.assert_called_once()
        self.assertEqual(len(list((self.folder / "backups").glob("*.sqlite3"))), 1)

    def run_loop(self, history: HistoryCollector, on_wait) -> list[float]:
        """Run the collection loop without waiting; ``on_wait`` returns True to end it."""
        waits: list[float] = []

        async def wait(timeout: float) -> None:
            waits.append(timeout)
            if on_wait(len(waits)):
                history._stopping.set()

        with patch.object(history, "_wait_stopping", wait):
            asyncio.run(asyncio.wait_for(history._run_loop(), WAIT_SECONDS))
        return waits

    def test_the_standby_metric_ends_with_the_takeover(self) -> None:
        history, other = self.waiting_history()
        other.acquire()

        def on_wait(count: int) -> bool:
            other.release()
            return count == 2

        with (
            patch("history_service.collector.set_history_collection_status") as status,
            patch.object(history, "run_once", AsyncMock(side_effect=HistoryCollectionPaused)),
        ):
            self.run_loop(history, on_wait)
        notices = [call.args[1]["collector_standby_notice"] for call in status.call_args_list]
        self.assertEqual(notices, [HISTORY_COLLECTOR_STANDBY_NOTICE, None])

    def test_a_failed_history_sees_another_copys_success_after_one_wait(self) -> None:
        history, other = self.waiting_history()
        history.background_consecutive_failures = 5  # the next pause is the longest, 15 minutes

        def on_wait(count: int) -> bool:
            if count == 1:
                self.assertIsNotNone(history.degraded_reason())
                other.acquire()
                other.write_note(json.dumps({"last_success_at": "2026-01-02T00:00:00+00:00"}))
                return False
            self.assertIsNone(history.degraded_reason())
            return True

        with (
            self.assertLogs("history_service.collector", "ERROR"),
            patch.object(history, "run_once", AsyncMock(side_effect=RuntimeError("synthetic"))),
        ):
            self.assertEqual(self.run_loop(history, on_wait), [30.0, 1.0])

    def test_histories_with_their_own_databases_both_collect(self) -> None:
        ui = self.start_main_ui()
        copies = [self.start_history(ui, who, f"{who}.db") for who in "ab"]
        self.wait_for("both to collect", lambda: all(self.seen(who)["last_success_at"] for who in "ab"), *copies)
        self.assertEqual([self.seen(who)["notice"] for who in "ab"], [None, None])

    def wait_for_one_collector(self, ui: _MainUI, *copies: subprocess.Popen[str]) -> tuple[str, str]:
        """Who collected twice while the other did not, and who that other is.

        Opening the database can fail the pass of the copy that collects, and
        then the other one takes its place, so the test does not choose.
        """
        start = Counter(ui.reads)
        roles: list[tuple[str, str]] = []

        def twice_by_one_copy() -> bool:
            nonlocal start
            now = Counter(ui.reads)
            moved = [who for who in "ab" if now[who] > start[who]]
            if len(moved) > 1:
                start = now
            elif moved and now[moved[0]] >= start[moved[0]] + 2:
                roles.append((moved[0], "ab".replace(moved[0], "")))
            return bool(roles)

        self.wait_for("one copy to collect alone", twice_by_one_copy, *copies)
        return roles[0]

    def test_one_history_collects_and_another_takes_over(self) -> None:
        for ending in (signal.SIGTERM, signal.SIGKILL):
            with self.subTest(ending.name):
                for file in self.folder.iterdir():
                    if file.is_file():
                        file.unlink()
                ui = self.start_main_ui()
                copies = {who: self.start_history(ui, who) for who in "ab"}
                running = tuple(copies.values())
                collecting, waiting = self.wait_for_one_collector(ui, *running)
                # The waiting copy says so and repeats the time of the last collection.
                self.wait_for("the notice", lambda: (
                    self.seen(waiting)["notice"] == HISTORY_COLLECTOR_STANDBY_NOTICE
                    and self.seen(waiting)["standby_metric"] == 1.0 and self.seen(waiting)["success_metric"]
                ), *running)
                # The age of the last backup and the number of readings don't stand still while it waits.
                readings = self.seen(waiting)["readings_metric"] or 0
                self.wait_for("the backup and new readings", lambda: (
                    self.seen(waiting)["backup_metric"]
                    and self.seen(waiting)["backup_metric"] == self.seen(collecting)["backup_metric"]
                    and (self.seen(waiting)["readings_metric"] or 0) > readings
                ), *running)

                refresh, reads = self.folder / f"{waiting}.refresh", ui.reads[waiting]
                refresh.touch()
                self.wait_for("a manual refresh", lambda: not refresh.exists(), *running)
                self.assertGreater(ui.reads[waiting], reads)

                collecting, waiting = self.wait_for_one_collector(ui, *running)
                copies[collecting].send_signal(ending)
                copies[collecting].wait(WAIT_SECONDS)
                reads = ui.reads[waiting]
                self.wait_for("the takeover", lambda: (
                    ui.reads[waiting] > reads and not self.seen(waiting)["notice"]
                ), copies[waiting])
                copies[waiting].kill()
                copies[waiting].wait(WAIT_SECONDS)

    def test_a_failure_stays_until_some_copy_collects_again(self) -> None:
        ui = self.start_main_ui()
        copies = [self.start_history(ui, who) for who in "ab"]
        self.wait_for_one_collector(ui, *copies)

        ui.failing.update("ab")
        self.wait_for("both to fail", lambda: all(self.seen(who)["failures_metric"] for who in "ab"), *copies)
        # Nobody collects: every copy keeps saying so, however often they take turns.
        reads = Counter(ui.reads)

        def three_more_turns() -> bool:
            for who in "ab":
                self.assertIsNotNone(self.seen(who)["degraded"])
            return all(ui.reads[who] >= reads[who] + 3 for who in "ab")

        self.wait_for("three more turns each", three_more_turns, *copies)
        self.assertTrue(all(self.seen(who)["failures"] >= 3 for who in "ab"), [self.seen(who) for who in "ab"])

        # One copy collects again. The other never does, and still has nothing to report.
        ui.failing.remove("b")
        recovered = time.time()

        def clean() -> bool:
            seen = self.seen("a")
            return (
                seen["notice"] == HISTORY_COLLECTOR_STANDBY_NOTICE and seen["standby_metric"] == 1.0
                and (seen["degraded"], seen["last_error"], seen["failures"], seen["failures_metric"]) == (None, None, 0, 0)
                and (seen["success_metric"] or 0) > recovered
            )

        self.wait_for("the other copy to drop its failure", clean, *copies)
