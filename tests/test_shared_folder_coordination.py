"""Cross-process coordination for friendly names, slot details, and History (#1677)."""

from __future__ import annotations

import errno
import http.server
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.models.domain import SasFabricAlias
from app.services.sas_fabric_alias_store import (
    SasFabricAliasStore,
    SasFabricAliasWriterLockUnavailable,
)
from app.services.slot_detail_store import SlotDetailCacheEntry, SlotDetailStore
from history_service.collector import HISTORY_COLLECTOR_STANDBY_NOTICE, HistoryCollector
from history_service.config import HistorySettings
from history_service.store import HistoryStore

try:
    import fcntl
except ImportError:  # pragma: no cover - containers are Linux
    fcntl = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parents[1]

_ALIAS_WORKER = """
import sys, time
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
from app.models.domain import SasFabricAlias
from app.services.sas_fabric_alias_store import (
    SasFabricAliasStore,
    SasFabricAliasWriterLockUnavailable,
)

path, idx, ready, go = Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4]), Path(sys.argv[5])
store = SasFabricAliasStore(path)
ready.write_text("1")
while not go.exists():
    time.sleep(0.005)
with patch("app.services.sas_fabric_alias_store.record_config_change"):
    for i in range(60):
        alias = SasFabricAlias(
            system_id=f"sys-{idx}",
            object_id=f"enc-{idx}-{i}",
            object_kind="enclosure",
            label=f"Shelf {idx}-{i}",
        )
        for attempt in range(5):
            try:
                store.save_alias(alias)
                break
            except SasFabricAliasWriterLockUnavailable as exc:
                if exc.reason != "busy" or attempt == 4:
                    raise
                time.sleep(0.05)
"""

_DETAIL_WORKER = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from app.services.slot_detail_store import SlotDetailCacheEntry, SlotDetailStore

path, idx, ready, go = sys.argv[2], sys.argv[3], Path(sys.argv[4]), Path(sys.argv[5])
store = SlotDetailStore(path)
ready.write_text("1")
while not go.exists():
    time.sleep(0.005)
for i in range(40):
    saved = store.save_entries([SlotDetailCacheEntry(
        system_id=f"sys-{idx}",
        enclosure_id=f"enc-{idx}",
        slot=i,
        identifiers=[f"disk-{idx}-{i}"],
        slot_fields={"model": "SYNTH-MODEL"},
    )])
    if not saved:
        raise RuntimeError(f"save_entries dropped {idx}-{i}")
"""

_HISTORY_WORKER = """
import asyncio, json, signal, sqlite3, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from history_service.collector import HistoryCollector
from history_service.config import HistorySettings
from history_service.store import HistoryStore

db_path, port, who, status_path = sys.argv[2], int(sys.argv[3]), sys.argv[4], Path(sys.argv[5])
for _attempt in range(20):
    try:
        store = HistoryStore(db_path)
        break
    except sqlite3.OperationalError:
        if _attempt == 19:
            raise
        time.sleep(0.1)
settings = HistorySettings(
    sqlite_path=db_path,
    source_base_url=f"http://127.0.0.1:{port}",
    poll_interval_seconds=1,
    fast_interval_seconds=3600,
    slow_interval_seconds=3600,
    startup_grace_seconds=0,
    backup_dir=str(Path(db_path).parent / f"backups-{who}"),
    long_term_backup_dir=None,
)
collector = HistoryCollector(settings, store)
orig_open = collector._opener.open
def tagged_open(req, *args, **kwargs):
    req.add_header("X-Worker", who)
    return orig_open(req, *args, **kwargs)
collector._opener.open = tagged_open

stop = asyncio.Event()
async def main():
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await collector.start()
    try:
        while not stop.is_set():
            st = collector.status()
            tmp = status_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "notice": st.get("collector_standby_notice"),
                "last_success_at": st.get("last_success_at"),
                "last_error": st.get("last_error"),
            }))
            tmp.replace(status_path)
            try:
                await asyncio.wait_for(stop.wait(), timeout=0.1)
            except asyncio.TimeoutError:
                pass
    finally:
        await collector.stop()

asyncio.run(main())
"""


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _seed_slot_details(store: SlotDetailStore, count: int) -> None:
    store.save_entries([
        SlotDetailCacheEntry(
            system_id=f"seed-{i // 100}",
            enclosure_id=f"enc-{i // 24}",
            slot=i % 24,
            identifiers=[f"disk-seed-{i}"],
            slot_fields={"model": "SYNTH-MODEL", "serial": f"SN{i:06d}"},
            smart_fields={"temperature_c": 30 + (i % 10), "available": True},
        )
        for i in range(count)
    ])


def _make_mock_ui(hits: dict[str, int], hits_lock: threading.Lock, *, fail_worker: str | None = None):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            who = self.headers.get("X-Worker", "unknown")
            if self.path.startswith("/api/inventory"):
                with hits_lock:
                    hits[who] = hits.get(who, 0) + 1
                if fail_worker and who == fail_worker:
                    body = json.dumps({"detail": "synthetic unavailable"}).encode()
                    self.send_response(503)
                else:
                    body = json.dumps({
                        "selected_system_id": "synth",
                        "selected_system_label": "Synth",
                        "selected_enclosure_id": "enc0",
                        "selected_enclosure_label": "Enc0",
                        "systems": [{"id": "synth", "label": "Synth"}],
                        "enclosures": [{"id": "enc0", "label": "Enc0"}],
                        "sources": {"api": {"enabled": True, "ok": True}},
                        "slots": [{"slot": 0, "present": True, "serial": "S0", "model": "M0"}],
                    }).encode()
                    self.send_response(200)
            else:
                body = json.dumps({"views": []}).encode()
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            body = json.dumps({
                "summaries": [{"slot": 0, "summary": {"available": True, "temperature_c": 34}}],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv


@unittest.skipIf(fcntl is None, "cross-process locks require POSIX flock")
class SharedFolderCoordinationTests(unittest.TestCase):
    def _clean_env(self) -> dict[str, str]:
        return {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "PYTHONHOME"}}

    def _run_two_workers(self, script: str, path: Path, *, timeout: float = 120.0) -> None:
        root = path.parent
        go = root / "go"
        ready_a, ready_b = root / "ready-a", root / "ready-b"
        env = self._clean_env()
        p1 = subprocess.Popen(
            [sys.executable, "-c", script, str(ROOT), str(path), "a", str(ready_a), str(go)],
            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        p2 = subprocess.Popen(
            [sys.executable, "-c", script, str(ROOT), str(path), "b", str(ready_b), str(go)],
            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        deadline = time.monotonic() + 30
        while not (ready_a.exists() and ready_b.exists()) and time.monotonic() < deadline:
            time.sleep(0.01)
        go.write_text("go")
        _, err1 = p1.communicate(timeout=timeout)
        _, err2 = p2.communicate(timeout=timeout)
        self.assertEqual(p1.returncode, 0, err1[-1000:])
        self.assertEqual(p2.returncode, 0, err2[-1000:])

    def _cleanup_procs(self, procs: list[subprocess.Popen[str]], srv: http.server.ThreadingHTTPServer) -> None:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=10)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    stream.close()
        srv.shutdown()
        srv.server_close()

    def test_two_processes_saving_60_aliases_each_keep_all_120(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sas_fabric_aliases.json"
            self._run_two_workers(_ALIAS_WORKER, path)
            saved = json.loads(path.read_text(encoding="utf-8"))["sas_fabric_aliases"]
            self.assertEqual(len(saved), 120)

    def test_alias_store_busy_refuses_and_unlocked_cases_still_save(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "sas_fabric_aliases.json"
            store = SasFabricAliasStore(path)
            alias = SasFabricAlias(system_id="sys-a", object_id="enc-0", object_kind="enclosure", label="Shelf")
            holder = os.open(store.writer_lock_path, os.O_RDWR | os.O_CREAT, 0o660)
            try:
                fcntl.flock(holder, fcntl.LOCK_EX)
                with self.assertRaises(SasFabricAliasWriterLockUnavailable) as raised:
                    store.save_alias(alias)
                self.assertEqual(raised.exception.reason, "busy")
                self.assertIn("try again", raised.exception.public_detail.lower())
            finally:
                os.close(holder)

            with (
                patch("app.services.sas_fabric_alias_store.record_config_change"),
                patch.object(fcntl, "flock", side_effect=OSError(errno.ENOLCK, "No locks available")),
            ):
                store.save_alias(alias)
            self.assertEqual(len(json.loads(path.read_text(encoding="utf-8"))["sas_fabric_aliases"]), 1)

            for case in ("readonly", "symlink", "directory"):
                with self.subTest(lock_case=case), tempfile.TemporaryDirectory() as case_tmp:
                    case_path = Path(case_tmp) / "sas_fabric_aliases.json"
                    case_store = SasFabricAliasStore(case_path)
                    if case == "readonly":
                        case_store.writer_lock_path.write_text("", encoding="utf-8")
                        os.chmod(case_store.writer_lock_path, 0o400)
                    elif case == "symlink":
                        target = Path(case_tmp) / "real.lock"
                        target.write_text("", encoding="utf-8")
                        case_store.writer_lock_path.symlink_to(target)
                    else:
                        case_store.writer_lock_path.mkdir()
                    with patch("app.services.sas_fabric_alias_store.record_config_change"):
                        case_store.save_alias(alias)
                    saved = json.loads(case_path.read_text(encoding="utf-8"))["sas_fabric_aliases"]
                    self.assertEqual(len(saved), 1)

    def test_slot_detail_store_default_limits_slow_sync_large_file_and_unlocked_cases(self) -> None:
        orig_fsync = os.fsync
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "slot_detail_cache.json"
            store = SlotDetailStore(str(path))
            _seed_slot_details(store, 1000)

            barrier = threading.Barrier(6)
            results: list[bool] = []
            results_lock = threading.Lock()

            def slow_fsync(fd: int) -> None:
                time.sleep(0.1)
                orig_fsync(fd)

            def save_one(idx: int) -> None:
                entry = SlotDetailCacheEntry(
                    system_id=f"slow-{idx}",
                    enclosure_id="enc-0",
                    slot=idx,
                    identifiers=[f"disk-slow-{idx}"],
                    slot_fields={"model": "SYNTH-MODEL"},
                )
                barrier.wait()
                saved = store.save_entries([entry])
                with results_lock:
                    results.append(saved)

            with patch("os.fsync", side_effect=slow_fsync):
                threads = [threading.Thread(target=save_one, args=(i,)) for i in range(6)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=30)

            self.assertEqual(results, [True] * 6)
            saved = json.loads(path.read_text(encoding="utf-8"))["slot_details"]
            for i in range(6):
                self.assertIn(f"slow-{i}:enc-0:{i}", saved)

            self._run_two_workers(_DETAIL_WORKER, path)
            saved = json.loads(path.read_text(encoding="utf-8"))["slot_details"]
            kept = sum(1 for key in saved if key.startswith(("sys-a:", "sys-b:")))
            self.assertEqual(kept, 80)

            holder = os.open(store.writer_lock_path, os.O_RDWR | os.O_CREAT, 0o660)
            try:
                fcntl.flock(holder, fcntl.LOCK_EX)
                with self.assertLogs("app.services.file_lock", level="WARNING") as logs:
                    started = time.monotonic()
                    ok = store.save_entries([SlotDetailCacheEntry(system_id="busy-test", slot=99, identifiers=["disk-99"])])
                    elapsed = time.monotonic() - started
                self.assertFalse(ok)
                self.assertGreaterEqual(elapsed, 1.8)
                self.assertTrue(any("busy" in line for line in logs.output))
            finally:
                os.close(holder)
            self.assertNotIn("busy-test:default:99", json.loads(path.read_text(encoding="utf-8"))["slot_details"])

            for case in ("enolck", "readonly", "symlink", "directory"):
                with self.subTest(lock_case=case), tempfile.TemporaryDirectory() as case_tmp:
                    case_path = Path(case_tmp) / "slot_detail_cache.json"
                    case_store = SlotDetailStore(str(case_path))
                    entry = SlotDetailCacheEntry(system_id=f"{case}-test", slot=1, identifiers=["disk-1"])
                    if case == "enolck":
                        with patch.object(fcntl, "flock", side_effect=OSError(errno.ENOLCK, "No locks available")):
                            self.assertTrue(case_store.save_entries([entry]))
                    else:
                        if case == "readonly":
                            case_store.writer_lock_path.write_text("", encoding="utf-8")
                            os.chmod(case_store.writer_lock_path, 0o400)
                        elif case == "symlink":
                            target = Path(case_tmp) / "real.lock"
                            target.write_text("", encoding="utf-8")
                            case_store.writer_lock_path.symlink_to(target)
                        else:
                            case_store.writer_lock_path.mkdir()
                        self.assertTrue(case_store.save_entries([entry]))
                    self.assertIn(f"{case}-test:default:1", json.loads(case_path.read_text(encoding="utf-8"))["slot_details"])

    def test_two_histories_with_separate_databases_in_one_folder_both_collect(self) -> None:
        hits: dict[str, int] = {}
        hits_lock = threading.Lock()
        srv = _make_mock_ui(hits, hits_lock)
        port = srv.server_address[1]
        procs: list[subprocess.Popen[str]] = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            st1, st2 = root / "h1.json", root / "h2.json"
            env = self._clean_env()
            try:
                for who, db_name, st_path in (("h1", "prod.db", st1), ("h2", "lab.db", st2)):
                    procs.append(subprocess.Popen(
                        [sys.executable, "-c", _HISTORY_WORKER, str(ROOT), str(root / db_name), str(port), who, str(st_path)],
                        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    ))
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    if _read_json(st1).get("last_success_at") and _read_json(st2).get("last_success_at"):
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(_read_json(st1).get("last_success_at"))
                self.assertIsNotNone(_read_json(st2).get("last_success_at"))
                self.assertIsNone(_read_json(st1).get("notice"))
                self.assertIsNone(_read_json(st2).get("notice"))
                with hits_lock:
                    self.assertGreater(hits.get("h1", 0), 0)
                    self.assertGreater(hits.get("h2", 0), 0)
                for db_name in ("prod.db", "lab.db"):
                    conn = sqlite3.connect(root / db_name)
                    try:
                        rows = conn.execute("SELECT COUNT(*) FROM metric_samples").fetchone()[0]
                    finally:
                        conn.close()
                    self.assertGreater(rows, 0, db_name)
            finally:
                self._cleanup_procs(procs, srv)

    def test_history_single_collector_manual_refresh_and_takeover(self) -> None:
        hits: dict[str, int] = {}
        hits_lock = threading.Lock()

        for stop_sig in (signal.SIGTERM, signal.SIGKILL):
            with self.subTest(stop_signal=stop_sig.name), tempfile.TemporaryDirectory() as tmp:
                with hits_lock:
                    hits.clear()
                srv = _make_mock_ui(hits, hits_lock)
                port = srv.server_address[1]
                root = Path(tmp)
                db_path = root / "history.db"
                st1, st2 = root / "h1.json", root / "h2.json"
                env = self._clean_env()
                procs: list[subprocess.Popen[str]] = []
                try:
                    p1 = subprocess.Popen(
                        [sys.executable, "-c", _HISTORY_WORKER, str(ROOT), str(db_path), str(port), "h1", str(st1)],
                        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    )
                    procs.append(p1)
                    deadline = time.monotonic() + 30
                    while not _read_json(st1).get("last_success_at") and time.monotonic() < deadline:
                        if p1.poll() is not None:
                            break
                        time.sleep(0.05)
                    self.assertIsNotNone(_read_json(st1).get("last_success_at"))

                    p2 = subprocess.Popen(
                        [sys.executable, "-c", _HISTORY_WORKER, str(ROOT), str(db_path), str(port), "h2", str(st2)],
                        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    )
                    procs.append(p2)
                    deadline = time.monotonic() + 30
                    while _read_json(st2).get("notice") != HISTORY_COLLECTOR_STANDBY_NOTICE and time.monotonic() < deadline:
                        if p2.poll() is not None:
                            break
                        time.sleep(0.05)
                    time.sleep(1.2)
                    self.assertEqual(_read_json(st2).get("notice"), HISTORY_COLLECTOR_STANDBY_NOTICE)
                    with hits_lock:
                        self.assertEqual(hits.get("h2", 0), 0, f"second collector polled UI: {hits}")

                    # Manual refresh runs even while another copy holds the collector lock.
                    settings = HistorySettings(
                        sqlite_path=str(db_path),
                        source_base_url=f"http://127.0.0.1:{port}",
                        poll_interval_seconds=60,
                        fast_interval_seconds=3600,
                        slow_interval_seconds=3600,
                        startup_grace_seconds=0,
                        backup_dir=str(root / "backups-manual"),
                        long_term_backup_dir=None,
                    )
                    manual_collector = HistoryCollector(settings, HistoryStore(str(db_path)))
                    import asyncio
                    asyncio.run(manual_collector.run_once(force_fast=True, cached_root_only=True, collection_kind="manual"))
                    self.assertIsNotNone(manual_collector.last_success_at)

                    p1.send_signal(stop_sig)
                    p1.communicate(timeout=15)
                    deadline = time.monotonic() + 30
                    while not _read_json(st2).get("last_success_at") and time.monotonic() < deadline:
                        if p2.poll() is not None:
                            break
                        time.sleep(0.05)
                    self.assertIsNotNone(_read_json(st2).get("last_success_at"))
                    self.assertIsNone(_read_json(st2).get("notice"))
                finally:
                    self._cleanup_procs(procs, srv)

    def test_failed_history_collector_releases_lock_so_second_copy_collects(self) -> None:
        hits: dict[str, int] = {}
        hits_lock = threading.Lock()
        srv = _make_mock_ui(hits, hits_lock, fail_worker="h1")
        port = srv.server_address[1]
        procs: list[subprocess.Popen[str]] = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "history.db"
            st1, st2 = root / "h1.json", root / "h2.json"
            env = self._clean_env()
            try:
                p1 = subprocess.Popen(
                    [sys.executable, "-c", _HISTORY_WORKER, str(ROOT), str(db_path), str(port), "h1", str(st1)],
                    cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                procs.append(p1)
                deadline = time.monotonic() + 30
                while not _read_json(st1).get("last_error") and time.monotonic() < deadline:
                    if p1.poll() is not None:
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(_read_json(st1).get("last_error"))

                p2 = subprocess.Popen(
                    [sys.executable, "-c", _HISTORY_WORKER, str(ROOT), str(db_path), str(port), "h2", str(st2)],
                    cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                procs.append(p2)
                deadline = time.monotonic() + 30
                while not _read_json(st2).get("last_success_at") and time.monotonic() < deadline:
                    if p2.poll() is not None:
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(_read_json(st2).get("last_success_at"), f"h2={_read_json(st2)}")
                self.assertIsNone(_read_json(st2).get("notice"))
                with hits_lock:
                    self.assertGreater(hits.get("h2", 0), 0)
            finally:
                self._cleanup_procs(procs, srv)
