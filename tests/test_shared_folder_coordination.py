"""Cross-process coordination for friendly names, slot details, and History (#1677)."""

from __future__ import annotations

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
from pathlib import Path
from unittest.mock import patch

from app.models.domain import SasFabricAlias
from app.services.sas_fabric_alias_store import (
    SasFabricAliasStore,
    SasFabricAliasWriterLockUnavailable,
)
from app.services.slot_detail_store import SlotDetailCacheEntry, SlotDetailStore
from history_service.collector import HISTORY_SHARED_FOLDER_NOTICE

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
store.writer_lock_timeout_seconds = 10.0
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
store.writer_lock_timeout_seconds = 10.0
ready.write_text("1")
while not go.exists():
    time.sleep(0.005)
for i in range(40):
    store.save_entries([SlotDetailCacheEntry(
        system_id=f"sys-{idx}",
        enclosure_id=f"enc-{idx}",
        slot=i,
        identifiers=[f"disk-{idx}-{i}"],
        slot_fields={"model": "SYNTH-MODEL"},
    )])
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
    backup_dir=str(Path(db_path).parent / "backups"),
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
                "notice": st.get("shared_folder_notice"),
                "last_success_at": st.get("last_success_at"),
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


@unittest.skipIf(fcntl is None, "cross-process locks require POSIX flock")
class SharedFolderCoordinationTests(unittest.TestCase):
    def _clean_env(self) -> dict[str, str]:
        return {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "PYTHONHOME"}}

    def test_two_processes_saving_60_aliases_each_keep_all_120(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "sas_fabric_aliases.json"
            go = root / "go"
            ready_a, ready_b = root / "ready-a", root / "ready-b"
            env = self._clean_env()
            p1 = subprocess.Popen(
                [sys.executable, "-c", _ALIAS_WORKER, str(ROOT), str(path), "a", str(ready_a), str(go)],
                cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            p2 = subprocess.Popen(
                [sys.executable, "-c", _ALIAS_WORKER, str(ROOT), str(path), "b", str(ready_b), str(go)],
                cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            deadline = time.monotonic() + 30
            while not (ready_a.exists() and ready_b.exists()) and time.monotonic() < deadline:
                time.sleep(0.01)
            go.write_text("go")
            _, err1 = p1.communicate(timeout=60)
            _, err2 = p2.communicate(timeout=60)
            self.assertEqual(p1.returncode, 0, err1[-1000:])
            self.assertEqual(p2.returncode, 0, err2[-1000:])
            saved = json.loads(path.read_text(encoding="utf-8"))["sas_fabric_aliases"]
            self.assertEqual(len(saved), 120)

    def test_alias_store_busy_refuses_and_enolck_still_saves(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sas_fabric_aliases.json"
            store = SasFabricAliasStore(path)
            store.writer_lock_timeout_seconds = 0.1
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

    def test_two_processes_writing_slot_details_keep_all_and_skip_when_busy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "slot_detail_cache.json"
            go = root / "go"
            ready_a, ready_b = root / "ready-a", root / "ready-b"
            env = self._clean_env()
            p1 = subprocess.Popen(
                [sys.executable, "-c", _DETAIL_WORKER, str(ROOT), str(path), "a", str(ready_a), str(go)],
                cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            p2 = subprocess.Popen(
                [sys.executable, "-c", _DETAIL_WORKER, str(ROOT), str(path), "b", str(ready_b), str(go)],
                cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            deadline = time.monotonic() + 30
            while not (ready_a.exists() and ready_b.exists()) and time.monotonic() < deadline:
                time.sleep(0.01)
            go.write_text("go")
            _, err1 = p1.communicate(timeout=60)
            _, err2 = p2.communicate(timeout=60)
            self.assertEqual(p1.returncode, 0, err1[-1000:])
            self.assertEqual(p2.returncode, 0, err2[-1000:])
            saved = json.loads(path.read_text(encoding="utf-8"))["slot_details"]
            self.assertEqual(len(saved), 80)

            store = SlotDetailStore(str(path))
            store.writer_lock_timeout_seconds = 0.1
            holder = os.open(store.writer_lock_path, os.O_RDWR | os.O_CREAT, 0o660)
            try:
                fcntl.flock(holder, fcntl.LOCK_EX)
                started = time.monotonic()
                store.save_entries([SlotDetailCacheEntry(system_id="busy-test", slot=99, identifiers=["disk-99"])])
                self.assertLess(time.monotonic() - started, 1.0)
            finally:
                os.close(holder)
            self.assertNotIn("busy-test:default:99", json.loads(path.read_text(encoding="utf-8"))["slot_details"])
            with patch.object(fcntl, "flock", side_effect=OSError(errno.ENOLCK, "No locks available")):
                store.save_entries([SlotDetailCacheEntry(system_id="enolck-test", slot=1, identifiers=["disk-1"])])
            self.assertIn("enolck-test:default:1", json.loads(path.read_text(encoding="utf-8"))["slot_details"])

    def test_history_single_collector_and_takeover_on_stop_and_kill(self) -> None:
        hits: dict[str, int] = {}
        hits_lock = threading.Lock()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                who = self.headers.get("X-Worker", "unknown")
                if self.path.startswith("/api/inventory"):
                    with hits_lock:
                        hits[who] = hits.get(who, 0) + 1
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

        for stop_sig in (signal.SIGTERM, signal.SIGKILL):
            with self.subTest(stop_signal=stop_sig.name), tempfile.TemporaryDirectory() as tmp:
                with hits_lock:
                    hits.clear()
                srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
                port = srv.server_address[1]
                thread = threading.Thread(target=srv.serve_forever, daemon=True)
                thread.start()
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
                    if not _read_json(st1).get("last_success_at"):
                        err = p1.stderr.read() if p1.poll() is not None and p1.stderr else ""
                        self.fail(f"first collector did not complete a pass: rc={p1.poll()} err={err[-1000:]}")

                    p2 = subprocess.Popen(
                        [sys.executable, "-c", _HISTORY_WORKER, str(ROOT), str(db_path), str(port), "h2", str(st2)],
                        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    )
                    procs.append(p2)
                    deadline = time.monotonic() + 30
                    while _read_json(st2).get("notice") != HISTORY_SHARED_FOLDER_NOTICE and time.monotonic() < deadline:
                        if p2.poll() is not None:
                            break
                        time.sleep(0.05)
                    if p2.poll() is not None:
                        err = p2.stderr.read() if p2.stderr else ""
                        self.fail(f"second collector exited early: rc={p2.poll()} err={err[-1000:]}")
                    time.sleep(1.5)
                    self.assertEqual(_read_json(st2).get("notice"), HISTORY_SHARED_FOLDER_NOTICE, f"h2 status={_read_json(st2)} rc={p2.poll()}")
                    with hits_lock:
                        self.assertEqual(hits.get("h2", 0), 0, f"second collector polled UI: {hits}")

                    p1.send_signal(stop_sig)
                    p1.communicate(timeout=15)
                    deadline = time.monotonic() + 30
                    while not _read_json(st2).get("last_success_at") and time.monotonic() < deadline:
                        if p2.poll() is not None:
                            break
                        time.sleep(0.05)
                    if not _read_json(st2).get("last_success_at"):
                        err = p2.stderr.read() if p2.poll() is not None and p2.stderr else ""
                        self.fail(f"second collector did not take over: h2 status={_read_json(st2)} rc={p2.poll()} err={err[-1000:]}")
                    self.assertIsNone(_read_json(st2).get("notice"))
                finally:
                    for proc in procs:
                        if proc.poll() is None:
                            proc.kill()
                            proc.communicate(timeout=10)
                        for stream in (proc.stdout, proc.stderr):
                            if stream is not None and not stream.closed:
                                stream.close()
                    srv.shutdown()
                    srv.server_close()
