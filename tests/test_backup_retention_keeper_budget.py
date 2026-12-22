"""Retention keeper checks stay bounded and fail closed (#1188).

Before a retention deletion, grooming reads back the newest kept copy and stops
as soon as one kept copy matches. A missing or mismatching keeper is downgraded
and the next one is tried, but only a small fixed number of reads per class and
location; running out of reads refuses the deletions. Synthetic files only: the
remote target is the real filesystem transport over a temporary directory.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import http.client
import json
import os
import shutil
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from history_service.backup_archive.catalog import ArtifactRecord
from history_service.backup_archive.lifecycle import (
    ApplyResult,
    LifecycleManager,
    RetentionRule,
    local_payload_digest,
    local_target_resolver,
)
from history_service.backup_archive.transport import ArchiveTransportError, LocalDirectoryTarget
from history_service.backup_scheduler import service as scheduler_service
from tests.test_backup_archive_lifecycle import NOW, CatalogCase
from tests.test_backup_integration import TARGET, FakeRunner, SchedulerTestBase, asgi_call
from tests.wait_bounds import HANG_TIMEOUT_SECONDS

BUDGET_REASON = "keeper-check-budget-exhausted"


class KeeperReadScopeTests(CatalogCase):
    """One passing keeper is enough; the reads per class and location are capped."""

    def setUp(self) -> None:
        super().setUp()
        self.backup_dir = Path(self._tmp.name) / "backups"
        (self.backup_dir / "full").mkdir(parents=True)
        self.reads: list[str] = []

    def add_copy(self, age_days: int, *, corrupt: bool = False) -> tuple[ArtifactRecord, Path]:
        content = f"synthetic full archive {age_days:04d}".encode()
        name = f"full/copy-{age_days:04d}.tar.zst"
        path = self.backup_dir / name
        path.write_bytes(b"X" * len(content) if corrupt else content)
        record = ArtifactRecord(
            artifact_id=f"full-{age_days:04d}",
            backup_class="full",
            location="local",
            name=name,
            created_at=NOW - timedelta(days=age_days),
            size=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
            verified=True,
            contents=frozenset({"history_db"}),
        )
        return self.catalog.add(record, now=NOW), path

    def counting_digest(self, record: ArtifactRecord, target) -> tuple[int, str]:
        self.reads.append(record.artifact_id)
        return local_payload_digest(record, target)

    def groom(self, keep_count: int) -> ApplyResult:
        manager = LifecycleManager(
            self.catalog,
            (RetentionRule("full", "local", keep_count=keep_count),),
            payload_digest=self.counting_digest,
        )
        return manager.apply(manager.plan(NOW), local_target_resolver(self.backup_dir), now=lambda: NOW)

    def test_a_passing_newest_keeper_ends_the_check(self) -> None:
        newest, _ = self.add_copy(1)
        self.add_copy(2, corrupt=True)  # a later keeper that is never read
        self.add_copy(3)
        older = [self.add_copy(day) for day in (4, 5)]

        result = self.groom(keep_count=3)

        self.assertEqual(self.reads, [newest.artifact_id], "only the newest verified keeper is read")
        self.assertTrue(result.complete)
        self.assertEqual(
            sorted(item.record.artifact_id for item in result.deleted),
            sorted(record.artifact_id for record, _path in older),
        )
        self.assertEqual(result.downgraded, ())

    def test_reading_stops_once_no_deletion_remains(self) -> None:
        newest, _ = self.add_copy(1, corrupt=True)
        middle, _ = self.add_copy(2, corrupt=True)
        oldest, oldest_path = self.add_copy(3)

        result = self.groom(keep_count=1)

        # Two downgrades leave nothing to delete, so the oldest copy is not read.
        self.assertEqual(self.reads, [newest.artifact_id, middle.artifact_id])
        self.assertEqual(result.deleted, ())
        self.assertEqual(result.failed_locations, {})
        self.assertTrue(oldest_path.exists())
        self.assertTrue(self.catalog.get(oldest.artifact_id).verified)

    def test_cascading_corrupt_keepers_stop_at_the_read_budget(self) -> None:
        corrupt = [self.add_copy(day, corrupt=True)[0] for day in range(1, 20)]
        oldest, oldest_path = self.add_copy(20)

        result = self.groom(keep_count=1)

        self.assertEqual(self.reads, [record.artifact_id for record in corrupt[:3]])
        self.assertEqual(result.deleted, ())
        self.assertTrue(oldest_path.exists())
        self.assertIn(BUDGET_REASON, result.failed_locations["local"])
        self.assertEqual([record.artifact_id for record in result.downgraded], self.reads)
        for record in corrupt[3:]:
            self.assertTrue(self.catalog.get(record.artifact_id).verified, "unread copies keep their flag")

    def test_running_out_of_reads_never_permits_a_deletion(self) -> None:
        for day in (1, 2, 3):
            self.add_copy(day, corrupt=True)
        good, good_path = self.add_copy(4)  # would pass, but lies past the budget
        older = [self.add_copy(day) for day in (5, 6)]

        result = self.groom(keep_count=1)

        self.assertEqual(len(self.reads), 3)
        self.assertNotIn(good.artifact_id, self.reads)
        self.assertEqual(result.deleted, ())
        self.assertIn(BUDGET_REASON, result.failed_locations["local"])
        self.assertTrue(good_path.exists())
        for record, path in older:
            self.assertTrue(path.exists(), "budget exhaustion deleted a copy")
            self.assertIsNotNone(self.catalog.get(record.artifact_id))


class SchedulerKeeperCheckTests(SchedulerTestBase):
    """Keeper checks through the scheduler and the real filesystem transport."""

    def two_remote_fulls(self) -> tuple[ArtifactRecord, ArtifactRecord]:
        scheduler = self.make({"full": {"enabled": True, "local_keep": 2, "remote_keep": 2}, "targets": [TARGET]})
        scheduler.run_now("full")
        self.now += timedelta(hours=1)
        scheduler.run_now("full")
        older, newest = scheduler.catalog.list(backup_class="full", location="nas")
        scheduler.close()
        return older, newest

    def remote_keep_one(self):
        return self.make({"full": {"enabled": True, "local_keep": 2, "remote_keep": 1}, "targets": [TARGET]})

    def scratch_dirs(self) -> list[str]:
        return sorted(p.name for p in self._paths.state_dir.iterdir() if p.name.startswith("keeper-check-"))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs POSIX FIFOs")
    def test_remote_filesystem_fifo_keeper_is_refused_without_blocking(self) -> None:
        older, newest = self.two_remote_fulls()
        remote_dir = self.remote_root / "nas"
        fifo = remote_dir / newest.name
        fifo.unlink()
        os.mkfifo(fifo)
        scheduler = self.remote_keep_one()
        token = scheduler.plan()[0]
        outcome: list = []
        worker = threading.Thread(target=lambda: outcome.append(scheduler.apply(token)), daemon=True)
        worker.start()
        worker.join(HANG_TIMEOUT_SECONDS)
        if worker.is_alive():
            # Give the blocked reader a writer so the thread can finish, then fail.
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            worker.join(HANG_TIMEOUT_SECONDS)
            self.fail("a FIFO in place of a remote filesystem keeper blocked grooming")

        [result] = outcome
        self.assertEqual(result.deleted, ())
        self.assertIn("keeper-readback-failed", result.failed_locations["nas"])
        self.assertTrue((remote_dir / older.name).exists())
        self.assertTrue(scheduler.catalog.get(newest.artifact_id).verified, "an unchecked keeper is not downgraded")
        self.assertIsNone(scheduler.running)
        self.assertEqual(self.scratch_dirs(), [])

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs POSIX FIFOs")
    def test_filesystem_target_get_refuses_a_fifo_without_blocking(self) -> None:
        root = self.root / "fifo-target"
        (root / "full").mkdir(parents=True)
        os.mkfifo(root / "full" / "copy.tar.zst")
        target = LocalDirectoryTarget(root)
        errors: list[BaseException] = []

        def read() -> None:
            try:
                target.get("full/copy.tar.zst", self.root / "readback", limit=16)
            except BaseException as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)

        worker = threading.Thread(target=read, daemon=True)
        worker.start()
        worker.join(HANG_TIMEOUT_SECONDS)
        if worker.is_alive():
            os.close(os.open(root / "full" / "copy.tar.zst", os.O_WRONLY | os.O_NONBLOCK))
            worker.join(HANG_TIMEOUT_SECONDS)
            self.fail("opening a FIFO as a transport source blocked")
        [error] = errors
        self.assertIsInstance(error, ArchiveTransportError)
        self.assertFalse((self.root / "readback").exists())

    def test_sidecar_credit_check_caps_attempted_reads(self) -> None:
        scheduler = self.make({"full": {"enabled": True, "local_keep": 100}})
        records = []
        for _ in range(21):
            records.append(scheduler.run_now("full"))
            self.now += timedelta(days=1)
        # The 20 newest are corrupted without a size change; the oldest is intact.
        for record in records[1:]:
            (self._paths.local_dir / record.name).write_bytes(b"X" * record.size)
        reads: list[str] = []

        def counting(record, target):
            reads.append(record.artifact_id)
            return local_payload_digest(record, target)

        with patch.object(scheduler_service, "local_payload_digest", side_effect=counting):
            credit = scheduler._verified_local_full_count()

        self.assertEqual(len(reads), scheduler_service.HISTORY_REPLACEMENT_COPIES)
        self.assertEqual(credit, 0, "credit counts only copies inside the attempt cap")
        self.assertTrue(scheduler.catalog.get(records[0].artifact_id).verified, "the unread copy keeps its flag")

    def test_sidecar_credit_check_on_empty_dir_does_not_downgrade_fulls(self) -> None:
        scheduler = self.make({"full": {"enabled": True, "local_keep": 100}})
        records = []
        for _ in range(3):
            records.append(scheduler.run_now("full"))
            self.now += timedelta(days=1)
        oldest, middle, newest = records

        # Remove files after _artifact_state runs so the FileNotFoundError path executes.
        def missing_digest(record, _target):
            raise FileNotFoundError(record.name)

        with patch.object(scheduler_service, "local_payload_digest", side_effect=missing_digest):
            self.assertEqual(scheduler._verified_local_full_count(), 0)
        self.assertTrue(all(scheduler.catalog.get(r.artifact_id).verified for r in records))

        # A corrupt copy alone does not authorize downgrading missing copies.
        (self._paths.local_dir / newest.name).write_bytes(b"X" * newest.size)

        def corrupt_and_missing(record, target):
            if record.artifact_id == newest.artifact_id:
                return local_payload_digest(record, target)
            raise FileNotFoundError(record.name)

        with patch.object(scheduler_service, "local_payload_digest", side_effect=corrupt_and_missing):
            self.assertEqual(scheduler._verified_local_full_count(), 0)
        self.assertFalse(scheduler.catalog.get(newest.artifact_id).verified)
        self.assertTrue(scheduler.catalog.get(middle.artifact_id).verified)
        self.assertTrue(scheduler.catalog.get(oldest.artifact_id).verified)

        # Control: an intact matching copy authorizes downgrading a missing copy.
        def match_and_missing(record, target):
            if record.artifact_id == middle.artifact_id:
                return local_payload_digest(record, target)
            raise FileNotFoundError(record.name)

        with patch.object(scheduler_service, "local_payload_digest", side_effect=match_and_missing):
            self.assertEqual(scheduler._verified_local_full_count(), 1)
        self.assertTrue(scheduler.catalog.get(middle.artifact_id).verified)
        self.assertFalse(scheduler.catalog.get(oldest.artifact_id).verified)

    def test_credit_check_downgrade_unpublishes_the_full_receipt(self) -> None:
        scheduler = self.make({"full": {"enabled": True, "local_keep": 100}})
        real_ship = scheduler._ship

        def ship_then_corrupt(record):
            failures = real_ship(record)
            # The just-published FULL is damaged in place without a size change
            # before the run's sidecar credit check reads it.
            (self._paths.local_dir / record.name).write_bytes(b"X" * record.size)
            return failures

        with patch.object(scheduler, "_ship", side_effect=ship_then_corrupt):
            record = scheduler.run_now("full")

        self.assertFalse(scheduler.catalog.get(record.artifact_id).verified)
        status = json.loads(self._paths.status_file.read_text())
        self.assertNotIn("verified_full", status, "a receipt for a known-bad FULL stayed published")

    def test_leftover_keeper_scratch_is_removed_before_a_remote_check(self) -> None:
        older, _newest = self.two_remote_fulls()
        leftover = self._paths.state_dir / "keeper-check-interrupted"
        leftover.mkdir(mode=0o700)
        (leftover / "archive").write_bytes(b"partial readback from a killed run")
        scheduler = self.remote_keep_one()

        result = scheduler.apply(scheduler.plan()[0])

        self.assertEqual([item.record.artifact_id for item in result.deleted], [older.artifact_id])
        self.assertEqual(self.scratch_dirs(), [])

    def test_apply_response_reports_a_safety_replan(self) -> None:
        from history_service.backup_scheduler.api import build_app

        scheduler = self.make({"full": {"enabled": True, "local_keep": 2}})
        older = scheduler.run_now("full")
        self.now += timedelta(hours=1)
        newest = scheduler.run_now("full")
        (self._paths.local_dir / newest.name).unlink()
        scheduler.close()
        scheduler = self.make({"full": {"enabled": True, "local_keep": 1}})
        app = build_app(scheduler)
        plan = json.loads(asgi_call(app, "GET", "/internal/backups/lifecycle/plan")[1])

        status, body = asgi_call(app, "POST", "/internal/backups/lifecycle/apply", {"plan_token": plan["plan_token"]})

        self.assertEqual(status, 200)
        response = json.loads(body)
        # The safe replan is still a complete run, but it says what it found.
        self.assertTrue(response["ok"])
        self.assertIn("downgraded", response, "the safety replan is not reported")
        self.assertEqual(response["deleted"], [])
        self.assertEqual(response["downgraded"], [newest.artifact_id])
        self.assertEqual(response["kept_after_replan"], [older.artifact_id])
        self.assertTrue((self._paths.local_dir / older.name).exists())

    def test_one_full_run_reads_at_most_fourteen_full_copies(self) -> None:
        scheduler = self.make({"full": {"enabled": True, "local_keep": 100}})
        for _ in range(17):
            scheduler.run_now("full")
            self.now += timedelta(days=1)
        prior_newest = scheduler.catalog.list(backup_class="full", location="local")[-1]
        (self._paths.local_dir / prior_newest.name).write_bytes(b"X" * prior_newest.size)
        scheduler.close()
        scheduler = self.make({"full": {"enabled": True, "local_keep": 14}})
        real_ship = scheduler._ship
        reads: list[str] = []

        def ship_then_corrupt(record):
            failures = real_ship(record)
            (self._paths.local_dir / record.name).write_bytes(b"X" * record.size)
            return failures

        def counting(record, target):
            reads.append(record.artifact_id)
            return local_payload_digest(record, target)

        with patch.object(scheduler, "_ship", side_effect=ship_then_corrupt), patch.object(
            scheduler_service, "local_payload_digest", side_effect=counting
        ):
            new = scheduler.run_now("full")

        # Keeper check and sidecar credit together stay within one 14-read
        # allowance; a copy read by the keeper check is not read again.
        self.assertLessEqual(len(reads), scheduler_service.HISTORY_REPLACEMENT_COPIES)
        self.assertEqual(len(reads), len(set(reads)))
        self.assertEqual(reads[:2], [new.artifact_id, prior_newest.artifact_id])
        self.assertFalse(scheduler.catalog.get(new.artifact_id).verified)
        self.assertFalse(scheduler.catalog.get(prior_newest.artifact_id).verified)
        self.assertTrue((self._paths.local_dir / new.name).exists())
        self.assertTrue((self._paths.local_dir / prior_newest.name).exists())

    def test_grooming_detail_counts_downgraded_copies_in_plain_words(self) -> None:
        from types import SimpleNamespace

        scheduler = self.make({"full": {"enabled": True}})
        for count, expected in (
            # "N of the copies meant to stay", so the count cannot read as a tally of kept copies.
            (1, "1 of the copies meant to stay was damaged or not found and is now marked unverified."),
            (3, "3 of the copies meant to stay were damaged or not found and are now marked unverified."),
        ):
            with self.subTest(count=count):
                result = SimpleNamespace(
                    failed_locations={}, failed=None, error=None, deleted=(), already_missing=(),
                    downgraded=tuple(object() for _ in range(count)),
                )
                scheduler._record_grooming_result(result)
                grooming = json.loads(self._paths.status_file.read_text())["grooming"]
                self.assertTrue(grooming["ok"])
                self.assertEqual(grooming["detail"], expected)
        source = (Path(__file__).resolve().parents[1] / "history_service/backup_scheduler/service.py").read_text()
        self.assertFalse("kept backup copy/copies" in source or "kept copy/copies" in source, "copy/copies shortcut")

    def test_sidecar_removal_log_counts_one_full_copy_in_the_singular(self) -> None:
        scheduler = self.make({"full": {"enabled": True}})
        backup_dir = self._paths.history_backup_dir
        backup_dir.mkdir(parents=True, exist_ok=True)
        for age in range(14, 0, -1):
            created = self.now - timedelta(days=age)
            path = backup_dir / f"history-{created:%Y%m%dT%H%M%S}Z.sqlite3"
            path.write_bytes(f"sidecar {age}".encode())
            os.utime(path, (created.timestamp(), created.timestamp()))

        with self.assertLogs(scheduler_service.logger, level="INFO") as logs:
            scheduler.run_now("full")

        removal = [line for line in logs.output if "replaced history sidecar" in line]
        self.assertEqual(len(removal), 1, logs.output)
        self.assertIn("Removed 1 replaced history sidecar backup copy; 1 digest-checked local FULL copy remains.",
                      removal[0])

    def test_remote_check_refuses_when_scratch_space_is_short(self) -> None:
        older, newest = self.two_remote_fulls()
        scheduler = self.remote_keep_one()

        for attempt in range(2):
            with self.subTest(attempt=attempt), patch.object(
                scheduler_service, "_scratch_free_bytes", return_value=newest.size
            ):
                result = scheduler.apply(scheduler.plan()[0])
                self.assertEqual(result.deleted, ())
                self.assertIn("keeper-scratch-capacity", result.failed_locations["nas"])
                self.assertTrue((self.remote_root / "nas" / older.name).exists())
                self.assertTrue(scheduler.catalog.get(newest.artifact_id).verified)
                self.assertEqual(self.scratch_dirs(), [])
        grooming = json.loads(self._paths.status_file.read_text())["grooming"]
        self.assertIn("keeper-scratch-capacity", grooming["failed_locations"]["nas"])


class _LateScheduler:
    """A Unix socket that reads one request and answers only when released."""

    def __init__(self, path: Path) -> None:
        import socket

        self.path = path
        self.release = threading.Event()
        self.requests: list[bytes] = []
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(path))
        self.server.listen(1)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        try:
            connection, _ = self.server.accept()
        except OSError:
            return
        with connection:
            self.requests.append(connection.recv(65536))
            self.release.wait(HANG_TIMEOUT_SECONDS)
            body = CLEANUP_RESULT_BODY
            try:
                connection.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                    + body
                )
            except OSError:
                pass

    def close(self) -> None:
        self.release.set()
        self.server.close()
        self.thread.join(HANG_TIMEOUT_SECONDS)


# The one thing the admin apply route says when no usable answer to a clean-up
# came back, whatever the reason. It asks the scheduler nothing more.
CLEANUP_STATE_UNKNOWN = (
    "No answer came back for this clean-up. It may have run, may still be running, or may not have "
    "started. Reload this page in a few minutes and check Last clean-up before starting another."
)
NO_ANSWER = {"state": "cleanup_state_unknown", "detail": CLEANUP_STATE_UNKNOWN}
NOT_AVAILABLE = "The backup scheduler service is not available."
CLEANUP_RESULT_BODY = (
    b'{"ok": true, "deleted": [], "already_missing": [], "failed": null, "not_attempted": [], '
    b'"downgraded": [], "kept_after_replan": []}'
)
ROOT = Path(__file__).resolve().parents[1]


def _apply_deadline(module, seconds: float):
    """A scaled-down apply deadline."""

    return patch.object(module, "LIFECYCLE_APPLY_DEADLINE_SECONDS", seconds)


class AdminCleanupApplyWaitTests(unittest.TestCase):
    """A manual clean-up apply gets its own deadline; a missing answer is never read as a state."""

    def setUp(self) -> None:
        import tempfile

        from admin_service import main as admin_main
        from admin_service import route_support
        from admin_service import routes as admin_routes
        from admin_service.services import backup_scheduler_client as client_module

        self.admin_main = admin_main
        self.admin_routes = admin_routes
        self.client_module = client_module
        route_support.get_backup_scheduler_client.cache_clear()
        self.addCleanup(route_support.get_backup_scheduler_client.cache_clear)
        # Short directory: Unix socket paths have a small length limit.
        self.temp = tempfile.TemporaryDirectory(prefix="ka-")
        self.addCleanup(self.temp.cleanup)
        self.socket_path = Path(self.temp.name) / "s.sock"

    def call(self, method: str, path: str, body=None):
        with patch.object(self.admin_main, "_request_origin_allowed", return_value=True), \
                patch.object(self.admin_main, "_basic_auth_matches", return_value=True):
            return asgi_call(self.admin_main.app, method, path, body, {"origin": "http://test"})

    def test_apply_deadline_leaves_margin_inside_the_page_timer(self) -> None:
        apply_deadline = self.client_module.LIFECYCLE_APPLY_DEADLINE_SECONDS
        self.assertFalse(hasattr(self.client_module, "CLEANUP_STATUS_READ_DEADLINE_SECONDS"))
        source = (ROOT / "admin_service/static/admin_backups.js").read_text()
        self.assertIn("const LONG_TIMEOUT_MS = 15 * 60 * 1000;", source)
        page_seconds = 15 * 60
        self.assertGreater(apply_deadline, self.client_module.DEFAULT_TIMEOUT_SECONDS)
        # The admin service answers at least a minute before the page gives up.
        self.assertLessEqual(apply_deadline + 60, page_seconds)

    def test_late_answer_is_reported_as_not_known(self) -> None:
        late = _LateScheduler(self.socket_path)
        self.addCleanup(late.close)
        client = self.client_module.BackupSchedulerClient(str(self.socket_path), timeout=0.5)
        with patch.object(self.admin_routes, "get_backup_scheduler_client", return_value=client), \
                _apply_deadline(self.client_module, 0.5):
            status, body = self.call("POST", "/api/admin/backups/lifecycle/apply", {"plan_token": "t"})

        self.assertTrue(late.requests and late.requests[0].startswith(b"POST /internal/backups/lifecycle/apply"))
        self.assertEqual(status, 202, body)
        self.assertEqual(json.loads(body), NO_ANSWER)

    def test_scheduler_answer_inside_the_wait_is_forwarded(self) -> None:
        late = _LateScheduler(self.socket_path)
        self.addCleanup(late.close)
        client = self.client_module.BackupSchedulerClient(str(self.socket_path))
        threading.Timer(0.3, late.release.set).start()
        with patch.object(self.admin_routes, "get_backup_scheduler_client", return_value=client), patch.object(
            client, "timeout", 0.1
        ):
            status, body = self.call("POST", "/api/admin/backups/lifecycle/apply", {"plan_token": "t"})

        # The ordinary 0.1 s wait would have given up; the apply wait does not.
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["deleted"], [])

    def test_missing_scheduler_socket_still_reports_unavailable(self) -> None:
        client = self.client_module.BackupSchedulerClient(str(self.socket_path))
        with patch.object(self.admin_routes, "get_backup_scheduler_client", return_value=client):
            status, body = self.call("POST", "/api/admin/backups/lifecycle/apply", {"plan_token": "t"})

        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body)["detail"], "The backup scheduler service is not available.")

    def assert_not_sent(self, status, body) -> None:
        payload = json.loads(body)
        self.assertEqual(status, 503, payload)
        self.assertRegex(str(payload.get("request_id")), r"^[0-9a-f]{32}$")
        self.assertEqual(
            payload, {"ok": False, "state": "cleanup_not_sent", "detail": NOT_AVAILABLE, "request_id": payload["request_id"]}
        )

    def test_a_clean_up_that_was_never_sent_says_so_in_a_fixed_state(self) -> None:
        # No connection opened, so no byte left. The 503 carries a fixed state
        # the page can tell apart from a gateway's 503, at each such stage.
        import socket

        bound = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(bound.close)
        bound.bind(str(self.socket_path))  # a socket file nobody listens on
        missing = self.client_module.BackupSchedulerClient(str(Path(self.temp.name) / "gone.sock"))
        present = self.client_module.BackupSchedulerClient(str(self.socket_path))
        never_connect = patch.object(self.client_module._UnixConnection, "connect", side_effect=AssertionError("connect"))
        connect_times_out = patch.object(self.client_module._UnixConnection, "connect", side_effect=TimeoutError("timed out"))
        stages = {
            "socket file missing": (missing, never_connect),
            "connect refused": (present, contextlib.nullcontext()),
            "connect timed out": (present, connect_times_out),
            "deadline passed before connect": (present, never_connect),
        }
        for name, (client, connect) in stages.items():
            deadline = _apply_deadline(self.client_module, 0.0 if "deadline" in name else 5.0)
            with self.subTest(name), connect, deadline, patch.object(
                self.admin_routes, "get_backup_scheduler_client", return_value=client
            ):
                status, body = self.call("POST", "/api/admin/backups/lifecycle/apply", {"plan_token": "t"})
                self.assert_not_sent(status, body)

    def test_other_scheduler_routes_keep_their_not_available_answer_byte_for_byte(self) -> None:
        from admin_service import route_support

        client = self.client_module.BackupSchedulerClient(str(self.socket_path))  # no socket file
        request_id = "0123456789abcdef0123456789abcdef"
        expected = (
            b'{"ok":false,"detail":"The backup scheduler service is not available.","request_id":"'
            + request_id.encode()
            + b'"}'
        )
        siblings = (
            ("POST", "/api/admin/backups/run", {"backup_class": "full"}),
            ("GET", "/api/admin/backups/lifecycle/plan", None),
            ("POST", "/api/admin/backups/targets/t1/test", None),
            ("POST", "/api/admin/backups/b1/verify", None),
        )
        with patch.object(self.admin_routes, "get_backup_scheduler_client", return_value=client), patch.object(
            route_support, "admin_request_id", return_value=request_id
        ):
            for method, path, body in siblings:
                with self.subTest(path):
                    self.assertEqual(self.call(method, path, body), (503, expected))

    def test_page_uses_the_same_words_as_the_route(self) -> None:
        import re

        page = (ROOT / "admin_service/static/admin_backups.js").read_text()
        model = (ROOT / "admin_service/static/admin_backup_model.js").read_text()
        route = (ROOT / "admin_service/routes.py").read_text()
        # Join the "..." + "..." (page) and adjacent "..." "..." (route) string pieces.
        joined_page = re.sub(r'"\s*\+\s*"', "", " ".join(page.split()))
        joined_route = re.sub(r'"\s+"', "", " ".join(route.split()))
        self.assertTrue(f'"{CLEANUP_STATE_UNKNOWN}"' in joined_page)
        self.assertTrue(f'"{CLEANUP_STATE_UNKNOWN}"' in joined_route)
        # One message: no running, not-running or settled state is left after a lost answer.
        for name, source in (("page", page), ("model", model), ("route", route)):
            for gone in ("cleanup_running", "cleanup_not_running", "no longer running"):
                with self.subTest(source=name, gone=gone):
                    self.assertFalse(gone in " ".join(source.split()), gone)


class _SchedulerBridge:
    """Serves the real scheduler app over a Unix socket, one thread per connection.

    It stands in for the scheduler's HTTP server so a test can hold the body of
    an apply answer after the scheduler has really finished (and released its
    job reservation).
    """

    def __init__(self, path: Path, app) -> None:
        import socket

        self.app = app
        self.release = threading.Event()
        self.hold_apply_body = False
        self.seen: list[tuple[str, str]] = []
        self.apply_finished = threading.Event()
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(path))
        self.server.listen(8)
        self.server.settimeout(0.05)  # so close() can stop the accept loop
        self.closed = threading.Event()
        self.workers: list[threading.Thread] = []
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def _accept(self) -> None:
        while not self.closed.is_set():
            try:
                connection, _ = self.server.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            connection.settimeout(None)
            worker = threading.Thread(target=self._serve, args=(connection,), daemon=True)
            self.workers.append(worker)
            worker.start()

    def _serve(self, connection) -> None:
        with connection:
            connection.settimeout(HANG_TIMEOUT_SECONDS)
            data = b""
            try:
                while b"\r\n\r\n" not in data:
                    chunk = connection.recv(65536)
                    if not chunk:
                        return
                    data += chunk
                head, _, rest = data.partition(b"\r\n\r\n")
                lines = head.decode("latin-1").split("\r\n")
                method, path, _version = lines[0].split(" ", 2)
                length = 0
                for line in lines[1:]:
                    name, _, value = line.partition(":")
                    if name.strip().lower() == "content-length":
                        length = int(value.strip())
                while len(rest) < length:
                    chunk = connection.recv(65536)
                    if not chunk:
                        return
                    rest += chunk
            except OSError:
                return
            self.seen.append((method, path))
            status, content = asgi_call(self.app, method, path, json.loads(rest) if rest else None)
            is_apply = path == "/internal/backups/lifecycle/apply"
            if is_apply:
                self.apply_finished.set()
            response = (
                f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(content)}\r\nConnection: close\r\n\r\n"
            ).encode()
            try:
                if is_apply and self.hold_apply_body:
                    connection.sendall(response + content[:1])
                    self.release.wait(HANG_TIMEOUT_SECONDS)
                    return
                connection.sendall(response + content)
            except OSError:
                pass

    def close(self) -> None:
        self.release.set()
        self.closed.set()
        self.thread.join(HANG_TIMEOUT_SECONDS)
        self.server.close()
        for worker in self.workers:
            worker.join(HANG_TIMEOUT_SECONDS)


class AdminCleanupNoAnswerTests(SchedulerTestBase):
    """When no usable answer to a clean-up arrives, the route says it is not known and asks nothing more.

    The real admin route, the real Unix-socket client and the real scheduler app
    and scheduler; only the socket server in between can hold part of an answer.
    """

    APPLY_WAIT = 0.4

    def setUp(self) -> None:
        import tempfile

        super().setUp()
        from admin_service import main as admin_main
        from admin_service import route_support
        from admin_service import routes as admin_routes
        from admin_service.services import backup_scheduler_client as client_module

        self.admin_main = admin_main
        self.admin_routes = admin_routes
        self.client_module = client_module
        route_support.get_backup_scheduler_client.cache_clear()
        self.addCleanup(route_support.get_backup_scheduler_client.cache_clear)
        sockets = tempfile.TemporaryDirectory(prefix="kb-")
        self.addCleanup(sockets.cleanup)
        self.socket_path = Path(sockets.name) / "s.sock"

    def two_local_fulls(self):
        """Two local FULLs and a scheduler that keeps one: the plan deletes the older."""

        scheduler = self.make({"full": {"enabled": True, "local_keep": 2}})
        older = scheduler.run_now("full")
        self.now += timedelta(hours=1)
        newest = scheduler.run_now("full")
        scheduler.close()
        return older, newest, self.make({"full": {"enabled": True, "local_keep": 1}})

    def bridge(self, scheduler) -> _SchedulerBridge:
        from history_service.backup_scheduler.api import build_app

        bridge = _SchedulerBridge(self.socket_path, build_app(scheduler))
        self.addCleanup(bridge.close)
        return bridge

    def plan_token(self, bridge: _SchedulerBridge) -> str:
        return json.loads(asgi_call(bridge.app, "GET", "/internal/backups/lifecycle/plan")[1])["plan_token"]

    def status_reads(self, bridge: _SchedulerBridge) -> int:
        return [path for _method, path in bridge.seen].count("/internal/backups")

    def apply(self, token: str):
        client = self.client_module.BackupSchedulerClient(str(self.socket_path), timeout=2.0)
        with patch.object(self.admin_routes, "get_backup_scheduler_client", return_value=client), \
                _apply_deadline(self.client_module, self.APPLY_WAIT), \
                patch.object(self.admin_main, "_request_origin_allowed", return_value=True), \
                patch.object(self.admin_main, "_basic_auth_matches", return_value=True):
            status, body = asgi_call(
                self.admin_main.app, "POST", "/api/admin/backups/lifecycle/apply", {"plan_token": token},
                {"origin": "http://test"},
            )
        return status, json.loads(body)

    def hold_lifecycle_apply(self):
        """Hold the real apply inside the scheduler's job reservation until released."""

        gate = threading.Event()
        entered = threading.Event()
        real_apply = LifecycleManager.apply

        def held(manager, *args, **kwargs):
            entered.set()
            gate.wait(HANG_TIMEOUT_SECONDS)
            return real_apply(manager, *args, **kwargs)

        holder = patch.object(LifecycleManager, "apply", held)
        holder.start()
        self.addCleanup(holder.stop)
        self.addCleanup(gate.set)
        return gate, entered

    def test_answer_body_lost_after_a_finished_success_is_not_known(self) -> None:
        older, newest, scheduler = self.two_local_fulls()
        bridge = self.bridge(scheduler)
        bridge.hold_apply_body = True

        status, payload = self.apply(self.plan_token(bridge))

        self.assertTrue(bridge.apply_finished.wait(HANG_TIMEOUT_SECONDS))
        self.assertIsNone(scheduler.running)
        grooming = scheduler.library()["grooming"]
        self.assertTrue(grooming["ok"])
        self.assertEqual(grooming["deleted"], 1)
        # Nothing runs, but that is not said: no result was received.
        self.assertEqual(status, 202, payload)
        self.assertEqual(payload, NO_ANSWER)
        self.assertEqual(self.status_reads(bridge), 0)

    def test_answer_body_lost_after_a_finished_failure_is_not_known(self) -> None:
        scheduler = self.make({"full": {"enabled": True, "local_keep": 2, "remote_keep": 2}, "targets": [TARGET]})
        scheduler.run_now("full")
        self.now += timedelta(hours=1)
        scheduler.run_now("full")
        scheduler.close()
        scheduler = self.make({"full": {"enabled": True, "local_keep": 2, "remote_keep": 1}, "targets": [TARGET]})
        bridge = self.bridge(scheduler)
        bridge.hold_apply_body = True
        token = self.plan_token(bridge)

        with patch.object(scheduler_service, "_scratch_free_bytes", return_value=0):
            status, payload = self.apply(token)
            self.assertTrue(bridge.apply_finished.wait(HANG_TIMEOUT_SECONDS))

        self.assertIsNone(scheduler.running)
        grooming = scheduler.library()["grooming"]
        self.assertFalse(grooming["ok"])
        self.assertIn("keeper-scratch-capacity", grooming["failed_locations"]["nas"])
        self.assertEqual(status, 202, payload)
        self.assertEqual(payload, NO_ANSWER)
        self.assertEqual(self.status_reads(bridge), 0)

    def test_answer_headers_late_while_the_scheduler_runs_the_clean_up(self) -> None:
        older, newest, scheduler = self.two_local_fulls()
        bridge = self.bridge(scheduler)
        token = self.plan_token(bridge)
        gate, entered = self.hold_lifecycle_apply()

        status, payload = self.apply(token)

        self.assertTrue(entered.wait(HANG_TIMEOUT_SECONDS))
        # The scheduler is running it, but the route does not ask and does not say.
        self.assertEqual(status, 202, payload)
        self.assertEqual(payload, NO_ANSWER)
        self.assertEqual(self.status_reads(bridge), 0)
        self.assertEqual(scheduler.running["backup_class"], "lifecycle")
        gate.set()
        self.assertTrue(bridge.apply_finished.wait(HANG_TIMEOUT_SECONDS))
        self.assertFalse((self._paths.local_dir / older.name).exists())

    def test_accepted_clean_up_that_has_not_reserved_yet_is_not_known(self) -> None:
        # The plan token is used, but the job is not reserved yet; the clean-up still deletes later.
        older, newest, scheduler = self.two_local_fulls()
        bridge = self.bridge(scheduler)
        token = self.plan_token(bridge)
        gate = threading.Event()
        entered = threading.Event()
        real_reserve = scheduler._reserve

        def stalled(label):
            entered.set()
            gate.wait(HANG_TIMEOUT_SECONDS)
            return real_reserve(label)

        with patch.object(scheduler, "_reserve", stalled):
            try:
                status, payload = self.apply(token)
                self.assertTrue(entered.wait(HANG_TIMEOUT_SECONDS))
                self.assertIsNone(scheduler.running)
                self.assertNotIn(token, scheduler._plans)
                self.assertTrue((self._paths.local_dir / older.name).exists())
                self.assertEqual(status, 202, payload)
                self.assertEqual(payload, NO_ANSWER)
                self.assertEqual(self.status_reads(bridge), 0)
            finally:
                gate.set()
            self.assertTrue(bridge.apply_finished.wait(HANG_TIMEOUT_SECONDS))
        # The text said copies may still be deleted, and one was.
        self.assertFalse((self._paths.local_dir / older.name).exists())

    def route_with(self, apply_answer):
        """Drive the route with a client whose apply call gives ``apply_answer`` (raised if an exception)."""

        class Client:
            def __init__(self) -> None:
                self.calls: list[tuple[str, str]] = []

            def request(self, method, path, **_kwargs):
                self.calls.append((method, path))
                if path == "/internal/backups/lifecycle/apply":
                    if isinstance(apply_answer, BaseException):
                        raise apply_answer
                    return apply_answer
                raise AssertionError(f"unexpected scheduler request {method} {path}")

        client = Client()
        with patch.object(self.admin_routes, "get_backup_scheduler_client", return_value=client), patch.object(
            self.admin_main, "_request_origin_allowed", return_value=True
        ), patch.object(self.admin_main, "_basic_auth_matches", return_value=True):
            status, body = asgi_call(
                self.admin_main.app, "POST", "/api/admin/backups/lifecycle/apply", {"plan_token": "t"},
                {"origin": "http://test"},
            )
        return status, json.loads(body), client.calls

    def test_only_the_expected_result_or_a_known_refusal_is_an_answer(self) -> None:
        from admin_service.services.backup_scheduler_client import SchedulerResponse

        result = json.loads(CLEANUP_RESULT_BODY)
        # The scheduler's own refusals before anything starts pass through, with no status read.
        for code, detail in ((400, "Request body must be a JSON object."),
                             (409, "The grooming plan expired or was already used; preview it again."),
                             (409, "A backup or grooming run is already in progress.")):
            with self.subTest(refusal=code, detail=detail[:20]):
                status, payload, calls = self.route_with(SchedulerResponse(status=code, payload={"detail": detail}))
                self.assertEqual((status, payload["detail"]), (code, detail))
                self.assertEqual(len(calls), 1)
        with self.subTest("the expected result"):
            status, payload, calls = self.route_with(SchedulerResponse(status=200, payload=result))
            self.assertEqual((status, payload), (200, result))
            self.assertEqual(len(calls), 1)
        unusable = {
            "unavailable after delivery": SchedulerResponse(status=503, payload={"detail": "not available"}),
            "server error": SchedulerResponse(status=500, payload={"detail": "boom"}),
            "not found": SchedulerResponse(status=404, payload={"detail": "Not Found"}),
            "bad gateway": SchedulerResponse(status=502, payload={"detail": "x"}),
            "gateway timeout": SchedulerResponse(status=504, payload={"detail": "x"}),
            "another success code": SchedulerResponse(status=202, payload=result),
            "empty body": SchedulerResponse(status=200, payload={}),
            "not an object": SchedulerResponse(status=200, payload=[]),
            "result without lists": SchedulerResponse(status=200, payload={"ok": True}),
            "deleted not a list": SchedulerResponse(status=200, payload={**result, "deleted": "all"}),
            "ok not a flag": SchedulerResponse(status=200, payload={**result, "ok": "yes"}),
            "failed not an object": SchedulerResponse(status=200, payload={**result, "failed": "x"}),
            "refusal without words": SchedulerResponse(status=409, payload={}),
            "refusal not an object": SchedulerResponse(status=400, payload=["x"]),
        }
        lost = {
            "no answer in time": self.client_module.SchedulerTimeoutError("no answer"),
            "no usable answer": self.client_module.SchedulerNoAnswerError("no answer"),
        }
        for name, answer in {**unusable, **lost}.items():
            with self.subTest(name):
                status, payload, calls = self.route_with(answer)
                self.assertEqual(status, 202, payload)
                self.assertEqual(payload, NO_ANSWER)
                # One request: nothing is asked after the apply.
                self.assertEqual(calls, [("POST", "/internal/backups/lifecycle/apply")])

    def test_wrong_status_after_delivery_is_not_known(self) -> None:
        # The real request reaches the real scheduler, whose clean-up is held
        # before deleting; the answer that comes back is a 503 with valid JSON.
        older, newest, scheduler = self.two_local_fulls()
        bridge = self.bridge(scheduler)
        token = self.plan_token(bridge)
        gate, entered = self.hold_lifecycle_apply()
        real_getresponse = http.client.HTTPConnection.getresponse

        class Unavailable:
            status = 503

            def read(self, *_args):
                return b'{"detail": "The backup scheduler service is not available."}'

        def wrong_status(connection):
            if connection._method == "POST":
                self.assertTrue(entered.wait(HANG_TIMEOUT_SECONDS))
                return Unavailable()
            return real_getresponse(connection)

        try:
            with patch.object(http.client.HTTPConnection, "getresponse", wrong_status):
                status, payload = self.apply(token)
            self.assertEqual(status, 202, payload)
            self.assertEqual(payload, NO_ANSWER)
            self.assertEqual(self.status_reads(bridge), 0)
        finally:
            gate.set()
        self.assertTrue(bridge.apply_finished.wait(HANG_TIMEOUT_SECONDS))
        self.assertFalse((self._paths.local_dir / older.name).exists())

    def test_connection_reset_after_sending_is_not_known(self) -> None:
        older, newest, scheduler = self.two_local_fulls()
        bridge = self.bridge(scheduler)
        token = self.plan_token(bridge)
        real_getresponse = http.client.HTTPConnection.getresponse

        def reset_for_apply(connection):
            if connection._method == "POST":
                bridge.apply_finished.wait(HANG_TIMEOUT_SECONDS)
                raise ConnectionResetError("reset")
            return real_getresponse(connection)

        with patch.object(http.client.HTTPConnection, "getresponse", reset_for_apply):
            status, payload = self.apply(token)

        self.assertEqual(status, 202, payload)
        self.assertEqual(payload, NO_ANSWER)
        self.assertEqual(self.status_reads(bridge), 0)

    def test_connect_timeout_means_nothing_started(self) -> None:
        # The connection never opened, so no byte left: that alone is still "not available".
        older, newest, scheduler = self.two_local_fulls()
        bridge = self.bridge(scheduler)
        token = self.plan_token(bridge)
        with patch.object(self.client_module._UnixConnection, "connect", side_effect=TimeoutError("timed out")):
            status, payload = self.apply(token)
        self.assertEqual(status, 503, payload)
        self.assertEqual((payload.get("state"), payload.get("detail")), ("cleanup_not_sent", NOT_AVAILABLE))
        self.assertEqual(bridge.seen, [])
        self.assertIn(token, scheduler._plans)
        self.assertTrue((self._paths.local_dir / older.name).exists())

    def test_a_deadline_that_passes_after_connect_but_before_the_request_is_not_sent(self) -> None:
        # The connection opens, but the deadline passes before the client holds
        # the socket, so it never makes the request: nothing was sent.
        import time

        older, newest, scheduler = self.two_local_fulls()
        bridge = self.bridge(scheduler)
        token = self.plan_token(bridge)
        real_connect = self.client_module._UnixConnection.connect
        real_request = http.client.HTTPConnection.request
        requests: list[tuple] = []

        def slow_connect(connection):
            real_connect(connection)
            time.sleep(self.APPLY_WAIT + 0.3)

        def counted(connection, *args, **kwargs):
            requests.append(args[:2])
            return real_request(connection, *args, **kwargs)

        with patch.object(self.client_module._UnixConnection, "connect", slow_connect), patch.object(
            http.client.HTTPConnection, "request", counted
        ):
            status, payload = self.apply(token)
        self.assertEqual(requests, [])
        self.assertEqual(status, 503, payload)
        self.assertEqual((payload.get("state"), payload.get("detail")), ("cleanup_not_sent", NOT_AVAILABLE))
        self.assertEqual(bridge.seen, [])
        self.assertIn(token, scheduler._plans)
        self.assertTrue((self._paths.local_dir / older.name).exists())

    def send_that_fails_once_connected(self, whole: bool) -> None:
        # A failed send does not show how much the scheduler received. Withhold
        # the body's last byte (nothing can start), or send it all and wait
        # until the real clean-up has deleted the older copy: either way the
        # send then times out, and the route says the same thing.
        older, newest, scheduler = self.two_local_fulls()
        bridge = self.bridge(scheduler)
        token = self.plan_token(bridge)
        real_send = http.client.HTTPConnection.send
        sent: list[bytes] = []

        def failing(connection, data):
            if isinstance(data, bytes) and data.startswith(b"{"):
                real_send(connection, data if whole else data[:-1])
                sent.append(data if whole else data[:-1])
                if whole:
                    self.assertTrue(bridge.apply_finished.wait(HANG_TIMEOUT_SECONDS))
                raise TimeoutError("timed out")
            sent.append(data)
            return real_send(connection, data)

        with patch.object(self.client_module._UnixConnection, "send", failing):
            status, payload = self.apply(token)

        self.assertTrue(sent and sent[0].startswith(b"POST /internal/backups/lifecycle/apply"))
        self.assertEqual(sent[-1], json.dumps({"plan_token": token}).encode()[: None if whole else -1])
        self.assertEqual(status, 202, payload)
        self.assertEqual(payload, NO_ANSWER)
        self.assertEqual(self.status_reads(bridge), 0)
        self.assertEqual(token in scheduler._plans, not whole)
        self.assertEqual((self._paths.local_dir / older.name).exists(), not whole)

    def test_a_send_cut_short_once_connected_is_not_known(self) -> None:
        self.send_that_fails_once_connected(whole=False)

    def test_a_send_that_fails_after_the_whole_request_went_out_is_not_known(self) -> None:
        self.send_that_fails_once_connected(whole=True)

    def test_the_apply_wait_is_an_elapsed_deadline_not_a_socket_timeout(self) -> None:
        # The answer headers come late, just inside one socket timeout, and the
        # body never comes: the admin must still answer by its deadline,
        # inside the page's timer scaled by the same factor, asking nothing more.
        import asyncio
        import time

        older, newest, scheduler = self.two_local_fulls()
        bridge = self.bridge(scheduler)
        token = self.plan_token(bridge)
        real_app = bridge.app

        async def late_headers(scope, receive, send):
            async def delayed(message):
                if scope["path"].endswith("/lifecycle/apply") and message["type"] == "http.response.start":
                    await asyncio.sleep(0.6)
                await send(message)

            await real_app(scope, receive, delayed)

        bridge.app = late_headers
        bridge.hold_apply_body = True
        page_timer = 0.8 * 900 / 600  # the page's 15 minutes at the apply deadline's scale
        with patch.object(self, "APPLY_WAIT", 0.8):
            started = time.monotonic()
            status, payload = self.apply(token)
            elapsed = time.monotonic() - started
        self.assertEqual(status, 202, payload)
        self.assertEqual(payload, NO_ANSWER)
        self.assertEqual(self.status_reads(bridge), 0)
        self.assertLess(elapsed, page_timer, f"admin answered after {elapsed:.3f} s")
        self.assertGreaterEqual(elapsed, 0.8)

    def test_library_reads_running_together_with_the_stored_clean_up_result(self) -> None:
        # A library read that spans the end of a clean-up must not pair the
        # earlier stored result with the later idle state.
        older, newest, scheduler = self.two_local_fulls()
        before = scheduler.library()["grooming"]
        token = scheduler.plan()[0]
        gate, entered = self.hold_lifecycle_apply()
        worker = threading.Thread(target=scheduler.apply, args=(token,))
        worker.start()
        self.addCleanup(worker.join, HANG_TIMEOUT_SECONDS)
        self.assertTrue(entered.wait(HANG_TIMEOUT_SECONDS))
        paused = threading.Event()
        resume = threading.Event()
        self.addCleanup(resume.set)

        class SlowCoalescer:
            def poll(self_inner):
                paused.set()
                resume.wait(HANG_TIMEOUT_SECONDS)
                return 0

        scheduler.coalescer = SlowCoalescer()
        answers: list[dict] = []
        reader = threading.Thread(target=lambda: answers.append(scheduler.library()))
        reader.start()
        self.assertTrue(paused.wait(HANG_TIMEOUT_SECONDS))
        gate.set()
        worker.join(HANG_TIMEOUT_SECONDS)
        self.assertIsNone(scheduler.running)
        resume.set()
        reader.join(HANG_TIMEOUT_SECONDS)
        scheduler.coalescer = None

        answer = answers[0]
        self.assertEqual(answer["grooming"], before)
        # One moment: the clean-up was still running when its result was read.
        self.assertEqual((answer["running"] or {}).get("backup_class"), "lifecycle", answer["running"])


class SchedulerClientUnreadableLengthTests(unittest.TestCase):
    """An answer whose Content-Length ``int()`` refuses is unusable; any other ValueError still escapes."""

    def setUp(self) -> None:
        from admin_service.services import backup_scheduler_client as client_module

        self.client_module = client_module
        self.client = client_module.BackupSchedulerClient()
        self.length_error = ValueError("Exceeds the limit (4300 digits) for integer string conversion")
        self.connection = Mock()
        self.connection.getresponse.side_effect = self.length_error
        connect = patch.object(self.client, "_connection", return_value=self.connection)
        connect.start()
        self.addCleanup(connect.stop)
        self.refused = client_module.SchedulerResponse(
            status=502,
            payload={"detail": "The backup scheduler returned an invalid Content-Length."},
        )

    def outcome(self, method, *args, **kwargs):
        """What the call returns, or the exact class of the error it raises."""

        try:
            return method(*args, **kwargs)
        except (self.client_module.SchedulerUnavailableError, ValueError) as exc:
            return type(exc)

    def test_download_to_refuses_the_answer_before_anything_local_runs(self) -> None:
        destination, preflight = Mock(), Mock()

        outcome = self.outcome(self.client.download_to, "abc123", destination, preflight=preflight)

        self.assertEqual(outcome, self.refused)
        preflight.assert_not_called()
        destination.write.assert_not_called()
        self.connection.close.assert_called_once_with()

    def test_stream_refuses_the_answer_without_an_iterator(self) -> None:
        self.assertEqual(self.outcome(self.client.stream, "abc123"), (self.refused, None))
        self.connection.close.assert_called_once_with()

    def test_request_reports_no_usable_answer(self) -> None:
        # Not the plain SchedulerUnavailableError: the clean-up route reads that as "never sent".
        outcome = self.outcome(self.client.request, "GET", "/internal/backups")

        self.assertEqual(outcome, self.client_module.SchedulerNoAnswerError)
        self.connection.close.assert_called_once_with()

    def test_request_past_its_deadline_reports_a_timeout(self) -> None:
        with patch.object(self.client_module.threading, "Timer") as timer:

            def answer_after_the_deadline():
                _seconds, expire = timer.call_args.args
                expire()
                raise self.length_error

            self.connection.getresponse.side_effect = answer_after_the_deadline
            outcome = self.outcome(self.client.request, "GET", "/internal/backups", deadline=float("inf"))

        self.assertEqual(outcome, self.client_module.SchedulerTimeoutError)
        self.connection.close.assert_called_once_with()

    def test_a_value_error_while_sending_escapes(self) -> None:
        self.connection.request.side_effect = ValueError("bad header")
        calls = {
            "download_to": (self.client.download_to, "abc123", Mock()),
            "stream": (self.client.stream, "abc123"),
            "request": (self.client.request, "GET", "/internal/backups"),
        }
        for name, (method, *args) in calls.items():
            with self.subTest(name):
                self.assertEqual(self.outcome(method, *args), ValueError)
        self.connection.getresponse.assert_not_called()

    def saving_with(self, destination, before_write):
        """Download one chunk of a good answer into ``destination``."""

        response = Mock(status=200)
        response.getheader.return_value = None
        response.read.side_effect = [b"data", b""]
        self.connection.getresponse.side_effect = None
        self.connection.getresponse.return_value = response
        return self.outcome(self.client.download_to, "abc123", destination, before_write=before_write)

    def test_a_value_error_from_before_write_escapes(self) -> None:
        destination = Mock()

        outcome = self.saving_with(destination, Mock(side_effect=ValueError("no space budget")))

        self.assertEqual(outcome, ValueError)
        destination.write.assert_not_called()
        self.connection.close.assert_called_once_with()

    def test_a_value_error_from_the_destination_escapes(self) -> None:
        destination = Mock()
        destination.write.side_effect = ValueError("I/O operation on closed file")

        outcome = self.saving_with(destination, None)

        self.assertEqual(outcome, ValueError)
        destination.write.assert_called_once_with(b"data")
        self.connection.close.assert_called_once_with()


class CoverageSchedulerTests(SchedulerTestBase):
    def policy(self, keep=1):
        return {"full": {"enabled": True, "local_keep": keep, "remote_keep": keep}, "targets": [TARGET]}

    def night(self, scheduler, *absent, kind="full"):
        FakeRunner.absent_groups = list(absent)
        self.now += timedelta(days=1)
        return scheduler.run_now(kind).name

    def survivors(self, scheduler, names, *, locations=("local", "nas"), kind="full"):
        for location in locations:
            root = self._paths.local_dir if location == "local" else self.remote_root / location
            files = [p.relative_to(root).as_posix() for p in (root / kind).glob("jbod-*")]
            self.assertCountEqual(files, names, location)
            rows = scheduler.catalog.list(location=location, backup_class=kind)
            self.assertCountEqual([r.name for r in rows], names, location)

    def test_alternating_contents_and_last_group_stay_bounded(self):
        from app.services.backup_health import backup_archive_problems

        scheduler = self.make(self.policy())
        for _ in range(15):
            mapping = self.night(scheduler, "config_file")
            config = self.night(scheduler, "mapping_file")
            self.survivors(scheduler, [mapping, config])
        self.assertEqual(len(scheduler._metadata_snapshot()), 4)
        lacks = "the newest full backup does not contain Mappings. Older copies that do are kept for that reason."
        stays = "2 older copies stay because newer ones are not known to contain everything in them."
        self.assertEqual(scheduler.library()["notices"], [f"Local: {lacks}", f"Office NAS: {lacks}", stays])
        self.assertEqual(backup_archive_problems(self._paths.status_file), [])
        scheduler.close()
        local = self.make({"full": {"enabled": True, "local_keep": 1}})
        newest = self.night(local, "mapping_file")
        self.survivors(local, [mapping, newest], locations=("local",))
        self.assertEqual(local.library()["notices"], [f"Local: {lacks}", stays.replace(
            "2 older copies stay", "1 older copy stays").replace("in them", "in it")])
        complete = self.night(local)
        self.survivors(local, [complete], locations=("local",))
        self.assertEqual(local.library()["notices"], [])

    def test_a_group_removed_on_purpose_is_a_notice_and_never_a_health_problem(self):
        from app.services.backup_health import backup_archive_problems

        both = {"enabled": True, "local_keep": 2, "remote_keep": 2}
        scheduler = self.make({"full": both, "config": both, "targets": [TARGET]})
        old = {kind: [self.night(scheduler, kind=kind) for _ in range(2)] for kind in ("full", "config")}
        # The last FULL that has it is damaged as well. No later backup can replace it.
        last = scheduler.catalog.list(backup_class="full", location="nas")[-1]
        (self.remote_root / "nas" / last.name).write_bytes(b"X" * last.size)
        scheduler.catalog.mark_unverified(last.artifact_id)
        for night in range(40):
            for kind in ("full", "config"):
                old[kind] = old[kind][:2] + [*old[kind][2:], self.night(scheduler, "mapping_file", kind=kind)][-2:]
                self.assertEqual(backup_archive_problems(self._paths.status_file), [], (night, kind))
        for kind, names in old.items():
            self.survivors(scheduler, names, kind=kind)
        notices = scheduler.library()["notices"]
        self.assertEqual([n.split(" does not contain Mappings. Older")[0] for n in notices[:-2]], [
            f"{place}: the newest {name}" for place in ("Local", "Office NAS") for name in ("full backup", "settings backup")
        ])
        self.assertEqual(notices.pop(), "1 damaged or missing copy is still listed because newer ones "
                                        "are not known to contain everything it had.")
        self.assertEqual(
            notices[-1], "7 older copies stay because newer ones are not known to contain everything in them."
        )
        # Only a pinned copy still has it: that one stays because of the pin.
        for record in scheduler.catalog.list():
            if record.name in (*old["full"][:2], *old["config"][:2]):
                scheduler.preserve(record.artifact_id, reason="hold", actor="test")
        notices = scheduler.library()["notices"]
        self.assertEqual(len(notices), 4)
        self.assertTrue(all(notice.endswith("does not contain Mappings.") for notice in notices), notices)

    def test_a_copy_nothing_can_replace_is_quiet_only_when_damaged_or_missing(self):
        from app.services.backup_health import backup_archive_problems
        from history_service.backup_archive.lifecycle import KeeperCheckUnavailable

        both = {"enabled": True, "local_keep": 1, "remote_keep": 1}
        scheduler = self.make({"full": both, "config": both, "targets": [TARGET]})
        name = self.night(scheduler)
        only = scheduler.catalog.list(backup_class="full", location="nas")[0]
        scheduler.catalog.mark_unverified(only.artifact_id)
        inner = scheduler._keeper_digest
        state = ""

        def digest(local_digests=None):
            def read(record, target):
                if record.artifact_id == only.artifact_id:
                    if state == "unreadable":
                        raise KeeperCheckUnavailable("keeper-readback-failed")
                    if state == "missing":
                        raise FileNotFoundError(record.name)
                    return record.size, "0" * 64
                return inner(local_digests)(record, target)

            return read

        with patch.object(scheduler, "_keeper_digest", digest):
            for state in ("damaged", "unreadable", "missing", "unreadable", "damaged"):
                newest = self.night(scheduler, "mapping_file")
                # The settings backups after it repeat what that run found.
                for kind in ("full", "config", "config"):
                    if kind == "config":
                        self.night(scheduler, kind=kind)
                    with self.subTest(state=state, kind=kind):
                        problems = " ".join(backup_archive_problems(self._paths.status_file))
                        (self.assertIn if state == "unreadable" else self.assertNotIn)(name, problems)
                        self.assertEqual(bool(problems), state == "unreadable")
        self.survivors(scheduler, [name, newest], locations=("nas",))

    def test_a_settings_backup_keeps_the_finding_that_the_newest_full_is_damaged(self):
        from app.services.backup_health import backup_archive_problems

        rule = {"enabled": True, "local_keep": 9, "remote_keep": 2}
        policy = {"full": rule, "config": {**rule, "remote_keep": 9}, "targets": [TARGET]}
        scheduler = self.make(policy)
        names = [self.night(scheduler) for _ in range(2)]
        scheduler.close()
        rule["remote_keep"] = 1
        scheduler = self.make(policy)
        path = self.remote_root / "nas" / names[1]
        path.write_bytes(b"X" * path.stat().st_size)
        self.assertEqual(scheduler.apply(scheduler.plan()[0]).deleted, ())
        finding = scheduler.library()["grooming"]
        self.assertIn("1 of the copies meant to stay", finding["detail"])
        for hours in (1, 5, 17):
            self.now += timedelta(hours=hours)
            scheduler.run_now("config")
            after = scheduler.library()["grooming"]
            self.assertEqual((after["ok"], after["detail"]), (finding["ok"], finding["detail"]), hours)
        # A day old: from now on it is a copy without a replacement.
        for _ in range(3):
            self.night(scheduler, kind="config")
            self.assertIn(names[1], " ".join(backup_archive_problems(self._paths.status_file)))
        newest = self.night(scheduler)
        self.survivors(scheduler, [newest], locations=("nas",))
        self.night(scheduler, kind="config")
        self.assertEqual(backup_archive_problems(self._paths.status_file), [])
        self.assertIsNone(scheduler.library()["grooming"]["detail"])

    def test_the_notice_gives_the_reason_only_when_it_is_the_reason(self):
        lacks = "Office NAS: the newest full backup does not contain "
        reason = " Older copies that do are kept for that reason."
        # What each night lacks, oldest first; "^" pins that copy afterwards.
        m, h = "mapping_file", "history_db"
        for label, keep, nights, expected in (
            ("over the limit", 1, ("", m), "Mappings." + reason),
            ("below the keep number", 3, ("", m), "Mappings."),
            ("no limit", None, ("", m, m), "Mappings."),
            ("only a pinned copy has it", 1, ("^", m), "Mappings."),
            ("one of two parts only in a pinned copy", 1, (f"^{m}", h, f"{m} {h}"), "History, Mappings."),
            ("both parts in ordinary copies", 1, (m, h, f"{m} {h}"), "History, Mappings." + reason),
            ("the newest is pinned", 1, ("", h, f"^{m}"), "Mappings."),
        ):
            with self.subTest(label):
                shutil.rmtree(self._paths.state_dir, ignore_errors=True)
                rule = {"enabled": True, "local_keep": 9} | ({"remote_keep": keep} if keep else {})
                scheduler = self.make({"full": rule, "targets": [TARGET]})
                for night in nights:
                    self.night(scheduler, *night.strip("^").split())
                    if "^" in night:
                        newest = scheduler.catalog.list(backup_class="full", location="nas")[-1]
                        scheduler.preserve(newest.artifact_id, reason="hold", actor="test")
                notices = [n for n in scheduler.library()["notices"] if n.startswith("Office NAS")]
                self.assertEqual(notices, [lacks + expected])
                scheduler.close()

    def test_the_last_copy_with_something_is_never_called_kept_when_it_cannot_be_used(self):
        """#2075: what the page and /healthz say in each state of the last copies with History."""
        from app.services.backup_health import backup_archive_problems

        lacks = "{}: the newest full backup does not contain History."
        kept = lacks + " Older copies that do are kept for that reason"
        lost = "{}: the last full backup with History can't be used. It was {} when last checked."
        local, nas = "Local", "Office NAS"
        stays = "{} because newer ones are not known to contain everything in {}."
        one, two = stays.format("1 older copy stays", "it"), stays.format("2 older copies stay", "them")
        unsure = ", but it is not known whether all of them can be used."
        elsewhere = " A copy that passed its last check is in: {} (full backup)."

        def path(place, index=0):
            root = self._paths.local_dir if place == "local" else self.remote_root / place
            return root / self.scheduler.catalog.list(backup_class="full", location=place)[index].name

        def record(place, index=0):
            return self.scheduler.catalog.list(backup_class="full", location=place)[index]

        def rot(place, index=0):
            path(place, index).write_bytes(b"X" * record(place, index).size)
            self.scheduler.catalog.mark_unverified(record(place, index).artifact_id)

        def shorten(place):
            path(place).write_bytes(b"X")

        def unread(place):
            self.scheduler.catalog._connection.execute(
                "UPDATE artifacts SET verified = 0 WHERE artifact_id = ?", (record(place).artifact_id,))

        def lose(place):
            unread(place)
            path(place).unlink()

        def out_of_sight(place):
            unread(place)
            root = self.remote_root / place
            root.rename(self.root / "offline")
            root.mkdir()

        def pin(place):
            self.scheduler.preserve(record(place).artifact_id, reason="hold", actor="test")

        def retire(_place):
            self.scheduler.close()
            self.targets = []

        # Steps after one good FULL (twice where it says so), then two nights without History, then more steps
        # and a clean-up. Expected: /healthz, and what else the page says.
        for label, places, before, after, health, notices in (
            ("both good", "local nas", [], [], [], [kept.format(local) + ".", kept.format(nas) + ".", two]),
            ("damaged", "local", [(rot, "local")], [], [lost.format(local, "damaged")], []),
            ("damaged remotely", "nas", [(rot, "nas"), (rot, "local")], [],
             [lost.format(local, "damaged"), lost.format(nas, "damaged")], []),
            ("one place damaged, one fine", "local nas", [(rot, "nas")], [], [],
             [kept.format(local) + ".", lost.format(nas, "damaged") + elsewhere.format(local), one]),
            ("the fine place is switched off", "local nas", [(rot, "local")], [(retire, "nas")], [],
             [lost.format(local, "damaged") + elsewhere.format("nas")]),
            ("wrong size, seen without a read", "local", [(shorten, "local")], [], [lost.format(local, "damaged")], []),
            ("missing", "local", [(lose, "local")], [], [lost.format(local, "missing")], []),
            ("missing remotely", "nas", [(lose, "nas"), (rot, "local")], [],
             [lost.format(local, "damaged"), lost.format(nas, "missing")], []),
            ("missing but marked as good", "local", [], [(lambda place: path(place).unlink(), "local")],
             [lost.format(local, "missing")], []),
            ("not checked yet", "local", [], [(unread, "local")], [], None),
            ("place out of sight", "local nas", [(rot, "local")], [(out_of_sight, "nas")], None, None),
            ("two, one damaged", "local local", [(rot, "local")], [], [],
             [kept.format(local) + ".", one]),
            ("two, both damaged", "local local", [(rot, "local"), (lambda p: rot(p, 1), "local")], [],
             ["Local: the last 2 full backups with History can't be used. They were damaged when last checked."], []),
            ("damaged and pinned", "local", [(rot, "local"), (pin, "local")], [], [lost.format(local, "damaged")], []),
            ("good and pinned", "local", [(pin, "local")], [], [], [lacks.format(local)]),
            ("damaged, then removed by a person", "local", [(rot, "local")], [(lambda p: path(p).unlink(), "local")], [], []),
            ("damaged and pinned, then removed", "local", [(rot, "local"), (pin, "local")],
             [(lambda p: path(p).unlink(), "local")], [], []),
            ("removed remotely", "nas", [(rot, "nas"), (rot, "local")],
             [(lambda p: path(p).unlink(), "nas"), (lambda p: path(p).unlink(), "local")], [], []),
        ):
            with self.subTest(label):
                for folder in (self._paths.state_dir, self._paths.local_dir, self.remote_root, self.root / "offline"):
                    shutil.rmtree(folder, ignore_errors=True)
                self._paths.status_file.unlink(missing_ok=True)
                self.targets = [TARGET] if "nas" in places else []
                keep = {"enabled": True, "local_keep": 1, "remote_keep": 1}

                def start(keep=keep):
                    self.scheduler = self.make({"full": keep, "targets": self.targets})

                keep["local_keep"] = 2 if places == "local local" else 1
                start()
                for _ in range(keep["local_keep"]):
                    self.night(self.scheduler)
                for step, place in before:
                    step(place)
                for _ in range(keep["local_keep"] + 1):
                    self.night(self.scheduler, "history_db")
                for step, place in after:
                    step(place)
                    if step is retire:
                        start()
                before_plan = self.scheduler.plan()[2]
                self.scheduler._note_findings()
                self.assertEqual(self.scheduler.plan()[2].items, before_plan.items, "only for display")
                self.scheduler._groom_locked()
                page = self.scheduler.library()
                found = [text for text in backup_archive_problems(self._paths.status_file) if "grooming" not in text]
                if health is not None:
                    self.assertEqual(found, health)
                    self.assertEqual([text.partition(" Find out")[0] for text in page["problems"]], health)
                if notices is not None:
                    self.assertEqual(page["notices"], notices)
                if label == "not checked yet":
                    # The clean-up reads it. Before that, only what is known is said.
                    self.assertEqual(page["notices"], [kept.format(local) + ".", one])
                    unread("local")
                    self.assertEqual(self.scheduler.library()["notices"][0], kept.format(local) + unsure)
                    self.assertEqual(self.scheduler.library()["problems"], [])
                if label == "place out of sight":
                    self.assertEqual(page["problems"], [])
                    self.assertEqual(found, [])
                    self.assertIn("It is not known whether the copy in Office NAS (full backup) can be used.", page["notices"][0])
                    self.assertEqual(page["notices"][1], kept.format(nas) + unsure)
                    shutil.rmtree(self.remote_root / "nas")
                    (self.root / "offline").rename(self.remote_root / "nas")
                    self.scheduler._groom_locked()
                    self.assertEqual(self.scheduler.library()["notices"][1], kept.format(nas) + ".")
                # A new backup with History ends every one of these.
                self.night(self.scheduler)
                self.assertEqual(backup_archive_problems(self._paths.status_file), [])
                self.assertEqual(self.scheduler.library()["problems"], [])
                self.scheduler.close()

    def test_a_local_folder_out_of_sight_and_a_changed_target_list_make_no_false_report(self):
        from app.services.backup_health import backup_archive_problems

        keep = {"enabled": True, "local_keep": 1, "remote_keep": 1}
        scheduler = self.make({"full": keep, "targets": [TARGET]})
        self.night(scheduler)
        self.night(scheduler, "history_db")
        for path in (self.remote_root / "nas" / "full").glob("*0001*"):
            path.unlink()
        self._paths.local_dir.rename(self.root / "offline")
        (self._paths.local_dir / "full").mkdir(parents=True)
        # Not one local file is there, so the drive is probably just not mounted.
        scheduler._groom_locked()
        self.assertEqual(scheduler.library()["problems"], [])
        self.assertIn("whether all of them can be used", scheduler.library()["notices"][0])
        shutil.rmtree(self._paths.local_dir)
        (self.root / "offline").rename(self._paths.local_dir)
        # Now both copies with History are known to be gone or damaged.
        for record in scheduler.catalog.list(backup_class="full"):
            if "history_db" in record.contents:
                scheduler.catalog.mark_unverified(record.artifact_id)
        scheduler._groom_locked()
        [local, nas] = backup_archive_problems(self._paths.status_file)
        self.assertTrue(local.startswith("Local: the last") and nas.startswith("Office NAS: the last"))
        scheduler.close()
        # The start already drops a place that is not used any more.
        self.make({"full": keep})
        self.assertEqual(backup_archive_problems(self._paths.status_file), [local])

    def test_an_older_catalogue_row_is_described_by_what_is_known(self):
        from history_service.backup_scheduler.notices import Copy, describe
        from tests.test_backup_archive_lifecycle import make_record

        config, both = frozenset({"config_file"}), frozenset({"config_file", "history_db"})

        def copy(index, contents, state, old=False, stays=False):
            made = dataclasses.replace(make_record(index, backup_class="full"), contents=None if old else contents)
            return Copy(made, contents, state, stays)

        lost = "Local: the last full backup with History can't be used. It was damaged when last checked."
        listed = ("1 damaged or missing copy is still listed because newer ones are not known to contain "
                  "everything it had.")
        for label, copies, problems, notices in (
            ("newest is an old row", [copy(2, both, "damaged"), copy(1, config, "good", old=True)], [],
             [f"{lost} It is not known whether newer backups contain it."]),
            ("newest is unknown", [copy(2, both, "damaged"), copy(1, None, "good", old=True)], [],
             [f"{lost.replace('with History', 'known to contain Config, History')} It is not known whether newer backups contain it."]),
            ("newest is an old row, older one good", [copy(2, both, "good"), copy(1, config, "good", old=True)], [],
             ["Local: the newest full backup is not known to contain History."]),
            ("damaged one is an old row", [copy(2, both, "damaged", old=True), copy(1, config, "good")], [lost], []),
            ("the good one is pinned", [copy(3, both, "damaged", stays=True), copy(2, both, "good"), copy(1, config, "good")], [],
             ["Local: the newest full backup does not contain History.", listed]),
            ("damaged one is unknown", [copy(2, None, "damaged", old=True, stays=True), copy(1, config, "good")], [], [listed]),
        ):
            with self.subTest(label):
                found, said = describe(copies, {"local": "Local"}, {})
                self.assertEqual(([what for what, _advice in found], said), (problems, notices))

    def test_ordinary_limits_leave_no_notice(self):
        for policy in (self.policy(2), {"full": {"enabled": True, "local_keep": 2, "remote_max_age_days": 1},
                                        "targets": [TARGET]}):
            with self.subTest(policy=policy):
                scheduler = self.make(policy)
                for _ in range(6):
                    self.night(scheduler)
                    self.assertEqual(scheduler.library()["notices"], [])
                self.now += timedelta(days=30)
                self.assertEqual(scheduler.library()["notices"], [])
                scheduler.close()

    def test_a_settings_backup_does_not_download_a_damaged_full_again_or_hide_it(self):
        from app.services.backup_health import backup_archive_problems

        both = {"enabled": True, "local_keep": 5, "remote_keep": 5}
        scheduler = self.make({"full": both, "config": both, "targets": [TARGET]})
        name = self.night(scheduler)
        damaged = scheduler.catalog.list(backup_class="full", location="nas")[0]
        (self.remote_root / "nas" / name).write_bytes(b"X" * damaged.size)
        scheduler.catalog.mark_unverified(damaged.artifact_id)
        self.now += timedelta(days=2)
        reads = []
        inner = scheduler._keeper_digest

        def counted(local_digests=None):
            digest = inner(local_digests)

            def read(record, target):
                if record.backup_class == "full":
                    reads.append(record.artifact_id)
                return digest(record, target)

            return read

        with patch.object(scheduler, "_keeper_digest", counted):
            self.night(scheduler, kind="config")
            self.assertEqual(reads, [])
            self.assertFalse(scheduler.apply(scheduler.plan()[0]).complete)
            self.assertEqual(reads, [damaged.artifact_id])
            for _ in range(5):
                self.night(scheduler, kind="config")
                self.assertIn(name, " ".join(backup_archive_problems(self._paths.status_file)))
            self.assertEqual(reads, [damaged.artifact_id])
            newest = self.night(scheduler)
        self.survivors(scheduler, [newest], locations=("nas",))
        self.assertEqual(backup_archive_problems(self._paths.status_file), [])

    def test_a_failure_in_one_class_is_not_reported_for_the_other(self):
        rule = {"enabled": True, "local_keep": 9, "remote_keep": 2}
        scheduler = self.make({"full": rule, "config": rule, "targets": [TARGET]})
        for kind in ("full", "config"):
            for _ in range(2):
                self.night(scheduler, kind=kind)
        scheduler.close()
        rule["remote_keep"] = 1
        scheduler = self.make({"full": rule, "config": rule, "targets": [TARGET]})
        token, _, plan = scheduler.plan()
        self.assertEqual([item.record.backup_class for item in plan.items], ["full", "config"])
        scheduler.preserve(plan.items[0].record.artifact_id, reason="hold", actor="test")
        for path in (self.remote_root / "nas" / "config").glob("jbod-*"):
            path.unlink()
        result = scheduler.apply(token)
        self.assertEqual(result.kept_after_replan, plan.items[:1])
        self.assertEqual(result.failed, plan.items[1])
        self.assertIn("keeper-all-missing", result.failed_locations["nas"])

    def test_settings_backups_do_not_rotate_out_the_last_mapping(self):
        scheduler = self.make({"config": {"enabled": True, "local_keep": 1, "remote_keep": 1}, "targets": [TARGET]})
        good = self.night(scheduler, kind="config")
        for _ in range(8):
            newest = self.night(scheduler, "mapping_file", kind="config")
        self.survivors(scheduler, [good, newest], kind="config")

    def test_crash_after_catalog_insert_and_loss_of_all_details(self):
        scheduler = self.make(self.policy())
        good = self.night(scheduler)
        for location in ("local", "nas"):
            add = scheduler.catalog.add

            def interrupt(record, **kwargs):
                stored = add(record, **kwargs)
                if record.location == location:
                    self.assertNotIn("history_db", scheduler.catalog.get(record.artifact_id).contents)
                    raise SystemExit
                return stored

            with patch.object(scheduler.catalog, "add", side_effect=interrupt), self.assertRaises(SystemExit):
                self.night(scheduler, "history_db")
            scheduler.close()
            scheduler = self.make(self.policy())
            newest = self.night(scheduler, "history_db")
            self.survivors(scheduler, [good, newest])
        scheduler.close()
        (self._paths.state_dir / "artifact-meta.json").unlink()
        scheduler = self.make(self.policy())
        newest = self.night(scheduler, "history_db")
        self.survivors(scheduler, [good, newest])
        self.assertEqual(scheduler._verified_local_full_count(), 1)

    def test_legacy_only_upgrade_protects_config_and_history_not_optional_selections(self):
        import sqlite3

        scheduler = self.make(self.policy(3))
        old = [self.night(scheduler) for _ in range(3)]
        scheduler.close()
        # Recreate the old schema. Only legacy selection and replacement metadata remain.
        with contextlib.closing(sqlite3.connect(self._paths.state_dir / "catalog.sqlite3")) as db, db:
            db.execute("ALTER TABLE artifacts DROP COLUMN contents")
            db.execute("ALTER TABLE artifacts DROP COLUMN probe_order")
            db.execute("ALTER TABLE artifacts DROP COLUMN check_failed")
            db.execute("ALTER TABLE tombstones DROP COLUMN contents")
        scheduler = self.make(self.policy(3))
        without_history = [self.night(scheduler, "history_db") for _ in range(3)]
        without_config = [self.night(scheduler, "config_file") for _ in range(3)]
        self.survivors(scheduler, old + without_history + without_config)
        recovered = [self.night(scheduler, "mapping_file") for _ in range(3)]
        self.survivors(scheduler, recovered + without_history + without_config)

    def test_upgrade_with_lost_details_never_trades_history_for_config(self):
        import sqlite3

        scheduler = self.make(self.policy(3))
        old = [self.night(scheduler) for _ in range(3)]
        scheduler.close()
        with contextlib.closing(sqlite3.connect(self._paths.state_dir / "catalog.sqlite3")) as db, db:
            db.execute("UPDATE artifacts SET contents = NULL")
        (self._paths.state_dir / "artifact-meta.json").unlink()
        scheduler = self.make(self.policy(3))
        # Nothing here says what the old FULLs hold, and no new one has History.
        reset = [self.night(scheduler, "history_db") for _ in range(6)]
        self.survivors(scheduler, old + reset[-3:])
        whole = [self.night(scheduler) for _ in range(3)]
        self.survivors(scheduler, whole)

    def test_the_newest_three_hidden_for_a_night_or_damaged_after_a_gap(self):
        scheduler = self.make({"full": {"enabled": True, "local_keep": 3, "remote_max_age_days": 90},
                               "targets": [TARGET]})
        names = [self.night(scheduler) for _ in range(8)]
        remote = self.remote_root / "nas"
        self.now += timedelta(days=100)
        for name in names[-3:]:
            (remote / name).rename(self.root / Path(name).name)
        self.assertEqual(scheduler.apply(scheduler.plan()[0]).deleted, ())
        for name in names[-3:]:
            (self.root / Path(name).name).rename(remote / name)
        self.survivors(scheduler, names, locations=("nas",))
        # Copies 2 and 3 are damaged: the floor is not whole, so nothing goes
        # until three others are confirmed in later runs.
        for name in names[-3:-1]:
            (remote / name).write_bytes(b"X" * (remote / name).stat().st_size)
        self.assertEqual(scheduler.apply(scheduler.plan()[0]).deleted, ())
        self.survivors(scheduler, names, locations=("nas",))
        for _ in range(3):
            scheduler.apply(scheduler.plan()[0])
        self.survivors(scheduler, [names[3], names[4], names[7]], locations=("nas",))

    def test_copies_pinned_after_an_age_preview_are_not_spent(self):
        scheduler = self.make({"full": {"enabled": True, "local_keep": 9, "remote_max_age_days": 90},
                               "targets": [TARGET]})
        names = [self.night(scheduler) for _ in range(5)]
        self.now += timedelta(days=120)
        token, _, plan = scheduler.plan()
        self.assertEqual([item.record.name for item in plan.items], names[:2])
        for record in scheduler.catalog.list(location="nas")[2:4]:
            scheduler.preserve(record.artifact_id, reason="hold", actor="test")
        self.assertEqual(scheduler.apply(token).deleted, ())
        self.survivors(scheduler, names, locations=("nas",))

    def test_a_segmented_full_counts_history_unless_the_archived_copy_needs_recovery(self):
        from types import SimpleNamespace

        from tests import test_system_backup

        service, *_ = test_system_backup.SystemBackupServiceTests._build_segmented_debug_service(
            SimpleNamespace(temp_dir=self.root)
        )
        for step, expected in (
            (lambda: None, ["history_db"]),
            (lambda: service.store.record_quarantine_recovery(self.now), []),
            (service.store.acknowledge_quarantine_recovery, ["history_db"]),
        ):
            step()
            scope = {"passphrase": "synthetic-contents-test"}
            artifact = service.export_scheduled_bundle_to_file(
                **scope, included_paths=["history_db"], archive_format="tar.zst"
            )
            self.addCleanup(artifact.cleanup)
            result = service.preflight_scheduled_bundle_file(artifact.path, **scope, expected_groups=["history_db"])
            with self.subTest(expected=expected):
                self.assertEqual((result["contents"], result["absent_groups"]), (expected, []))

    def test_what_older_details_prove(self):
        from history_service.backup_archive.contents import known_contents
        from tests.test_backup_archive_lifecycle import make_record

        record = make_record(1, backup_class="full")
        self.assertEqual(known_contents(record, {}), record.contents)
        record = dataclasses.replace(record, contents=None)
        both = ["config_file", "mapping_file", "history_db"]
        for meta, expected in (
            ({}, None),
            ({"history_replacement": False}, None),
            ({"groups": both}, None),  # before the History flag existed
            ({"groups": ["mapping_file"]}, None),
            ({"groups": both, "history_replacement": False}, {"config_file"}),
            ({"groups": both, "history_replacement": True}, {"config_file", "history_db"}),
            ({"groups": ["config_file", "mapping_file"]}, {"config_file"}),
        ):
            with self.subTest(meta=meta):
                self.assertEqual(known_contents(record, meta), expected)

    def test_stale_preview_after_pin_or_interrupted_claim_never_spends_the_same_slot(self):
        scheduler = self.make(self.policy(3))
        names = [self.night(scheduler) for _ in range(3)]
        scheduler.close()
        scheduler = self.make(self.policy(2))
        token, _, plan = scheduler.plan()
        self.assertEqual([i.record.name for i in plan.items], [names[0], names[0]])
        scheduler.preserve(scheduler.catalog.list(location="local")[1].artifact_id, reason="hold", actor="test")
        scheduler.catalog.claim_deletion(scheduler.catalog.list(location="nas")[1], actor="test")
        self.assertEqual(scheduler.apply(token).deleted, ())
        self.survivors(scheduler, names)

    def test_one_ten_and_twenty_empty_nights_then_a_year_ahead_and_back(self):
        scheduler = self.make({"full": {"enabled": True, "local_keep": 3, "remote_max_age_days": 90},
                               "targets": [TARGET]})
        names = [self.night(scheduler) for _ in range(8)]
        remote = self.remote_root / "nas"
        for nights in (1, 10, 20):
            # The files are briefly invisible when already past their age limit.
            self.now += timedelta(days=100)
            remote.rename(self.root / "offline")
            remote.mkdir()
            for _ in range(nights):
                self.now += timedelta(days=1)
                result = scheduler.apply(scheduler.plan()[0])
                self.assertEqual((result.deleted, result.downgraded), ((), ()))
                self.assertIn("keeper-all-missing", result.failed_locations["nas"])
            remote.rmdir()
            (self.root / "offline").rename(remote)
            self.survivors(scheduler, names, locations=("nas",))
            scheduler.apply(scheduler.plan()[0])
            self.survivors(scheduler, names[-3:], locations=("nas",))
            names = [self.night(scheduler) for _ in range(5)]
        self.now += timedelta(days=365)
        future = self.night(scheduler)
        self.survivors(scheduler, names[-2:] + [future], locations=("nas",))
        self.now -= timedelta(days=365)
        back = self.night(scheduler)
        self.survivors(scheduler, names[-2:] + [future, back], locations=("nas",))

    def test_archived_recovery_marker_wins_over_live_acknowledgement(self):
        from history_service.backup_archive.policy import policy_from_section
        from history_service.config import HistorySettings
        from history_service.store import HistoryStore
        from history_service.system_backup import SystemBackupService

        path = self.root / "history.db"
        store = HistoryStore(str(path))
        service = SystemBackupService(HistorySettings(sqlite_path=str(path), backup_dir=str(self.root / "side")), store)
        config = self.root / "config.yaml"
        config.write_text("systems: []\n")
        self._paths.passphrase_file.write_text("synthetic-capture-test")
        self._paths.passphrase_file.chmod(0o600)
        scheduler = self._BackupScheduler(policy_from_section(self.policy(), source="synthetic", environ={}),
            service, self._paths, app_gid=os.getegid(), config_groups=["config_file"],
            full_groups=["config_file", "mapping_file", "history_db"], snapshot_config=lambda: {},
            open_target_fn=self.open_target, clock=lambda: self.now)
        self.addCleanup(scheduler.close)
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(config)}):
            good = self.night(scheduler)
            store.record_quarantine_recovery(self.now)
            original = scheduler._remember_publication

            def acknowledge(*args):
                self.assertTrue(store.acknowledge_quarantine_recovery())
                original(*args)

            with patch.object(scheduler, "_remember_publication", side_effect=acknowledge):
                reset = self.night(scheduler)
            self.survivors(scheduler, [good, reset])
            self.assertEqual(scheduler.catalog.list(location="local")[-1].contents, {"config_file"})
            self.assertEqual(scheduler._verified_local_full_count(), 1)
            self.assertIn("Local: the newest full backup does not contain History.", scheduler.library()["notices"][0])
            # Looking for the marker leaves nothing beside the live database.
            self.assertEqual([p.name for p in self.root.glob("history.db-*")], [])
            self.survivors(scheduler, [self.night(scheduler)])


class _FakeS3NoSuchKey(Exception):
    def __init__(self, code: str = "NoSuchKey") -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class _StubS3Client:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def upload_fileobj(self, fileobj, _bucket, key, **_kwargs) -> None:
        self.objects[key] = fileobj.read()

    def head_object(self, Bucket, Key) -> dict[str, object]:
        if Key not in self.objects:
            raise _FakeS3NoSuchKey()
        data = self.objects[Key]
        return {"ContentLength": len(data), "ETag": f'"{hashlib.md5(data, usedforsecurity=False).hexdigest()}"', "Metadata": {}}

    def get_object(self, Bucket, Key) -> dict[str, object]:
        import io

        if Key not in self.objects:
            raise _FakeS3NoSuchKey()
        return {"Body": io.BytesIO(self.objects[Key])}

    def delete_object(self, Bucket, Key) -> dict[str, object]:
        self.objects.pop(Key, None)
        return {}


class _MiniFtpServer:
    """Minimal loopback FTP server for end-to-end readback and rotation."""

    def __init__(self, root: Path) -> None:
        import posixpath
        import socket
        import socketserver

        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        server_ref = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                cwd, rnfr, pasv = "/", None, None
                self.wfile.write(b"220 ready\r\n")
                self.wfile.flush()

                def real(path: str) -> Path:
                    rel = posixpath.normpath(path if path.startswith("/") else posixpath.join(cwd, path)).lstrip("/")
                    return server_ref.root / rel if rel else server_ref.root

                def accept_data():
                    nonlocal pasv
                    conn, _ = pasv.accept()
                    pasv.close()
                    pasv = None
                    return conn

                while line := self.rfile.readline():
                    cmd, _, arg = line.decode("utf-8", "replace").strip().partition(" ")
                    cmd = cmd.upper()
                    if cmd in ("USER", "PASS", "TYPE", "SYST", "NOOP"):
                        reply = "331 ok" if cmd == "USER" else ("230 ok" if cmd == "PASS" else "200 ok")
                    elif cmd == "PWD":
                        reply = f'257 "{cwd}"'
                    elif cmd == "CWD":
                        p = real(arg)
                        if p.is_dir():
                            rel = posixpath.relpath(str(p), str(server_ref.root))
                            cwd = "/" if rel == "." else "/" + rel
                            reply = "250 ok"
                        else:
                            reply = "550 missing"
                    elif cmd == "MKD":
                        p = real(arg)
                        if p.exists():
                            reply = "550 exists"
                        else:
                            p.mkdir(parents=True, exist_ok=True)
                            reply = f'257 "{arg}"'
                    elif cmd == "PASV":
                        if pasv is not None:
                            pasv.close()
                        pasv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                        pasv.bind(("127.0.0.1", 0))
                        pasv.listen(1)
                        port = pasv.getsockname()[1]
                        reply = f"227 Entering Passive Mode (127,0,0,1,{port // 256},{port % 256})."
                    elif cmd == "STOR":
                        p = real(arg)
                        p.parent.mkdir(parents=True, exist_ok=True)
                        self.wfile.write(b"150 ok\r\n")
                        self.wfile.flush()
                        data = bytearray()
                        with accept_data() as conn:
                            while chunk := conn.recv(65536):
                                data.extend(chunk)
                        p.write_bytes(bytes(data))
                        reply = "226 done"
                    elif cmd == "SIZE":
                        p = real(arg)
                        reply = f"213 {p.stat().st_size}" if p.is_file() else "550 missing"
                    elif cmd == "RNFR":
                        rnfr, reply = real(arg), "350 ready"
                    elif cmd == "RNTO":
                        rnfr.rename(real(arg))
                        rnfr, reply = None, "250 renamed"
                    elif cmd == "RETR":
                        p = real(arg)
                        if not p.is_file():
                            reply = "550 missing"
                        else:
                            self.wfile.write(b"150 opening\r\n")
                            self.wfile.flush()
                            aborted = False
                            with accept_data() as conn:
                                data = p.read_bytes()
                                try:
                                    for off in range(0, len(data), 16384):
                                        conn.sendall(data[off : off + 16384])
                                except OSError:
                                    aborted = True
                            reply = "426 aborted" if aborted else "226 done"
                    elif cmd == "DELE":
                        p = real(arg)
                        if p.is_file():
                            p.unlink()
                            reply = "250 deleted"
                        else:
                            reply = "550 missing"
                    elif cmd == "MLSD":
                        p = real(arg)
                        if not p.is_dir():
                            reply = "550 missing"
                        else:
                            self.wfile.write(b"150 listing\r\n")
                            self.wfile.flush()
                            rows = [
                                f"type={'dir' if c.is_dir() else 'file'};size={c.stat().st_size};modify=20260924120000; {c.name}\r\n"
                                for c in sorted(p.iterdir())
                            ]
                            with accept_data() as conn:
                                conn.sendall("".join(rows).encode())
                            reply = "226 done"
                    elif cmd == "QUIT":
                        self.wfile.write(b"221 bye\r\n")
                        self.wfile.flush()
                        break
                    else:
                        reply = "502 unsupported"
                    self.wfile.write(f"{reply}\r\n".encode())
                    self.wfile.flush()
                if pasv is not None:
                    pasv.close()

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=HANG_TIMEOUT_SECONDS)


class SchedulerRetentionRecoveryTests(SchedulerTestBase):
    """End-to-end retention recovery sequences through the real BackupScheduler."""

    def _make_with_opener(self, backups, opener):
        with patch.object(self, "open_target", opener):
            return self.make(backups)

    def test_s3_missing_unverified_copy_does_not_block_keep_5(self) -> None:
        from history_service.backup_archive.transport import S3Target

        s3 = _StubS3Client()
        target_cfg = {
            "target_id": "s3t", "label": "S3", "provider": "s3", "bucket": "bkt",
            "region": "us-east-1", "root": "jbod", "access_key_id_file": "/unused/id", "secret_access_key_file": "/unused/key",
        }

        @contextlib.contextmanager
        def opener(settings):
            yield S3Target(s3, settings.bucket, "jbod", transfer_config=object(), encrypted=True, connection_errors=())

        sch = self._make_with_opener({"full": {"enabled": True, "local_keep": 10, "remote_keep": 5}, "targets": [target_cfg]}, opener)
        sch.run_now("full")
        self.now += timedelta(days=1)
        bad = sch.run_now("full")
        bad_remote = next(r for r in sch.catalog.list(backup_class="full", location="s3t") if r.name == bad.name)
        s3.objects.pop(f"jbod/{bad_remote.name}")
        sch.catalog.mark_unverified(bad_remote.artifact_id)
        for _ in range(12):
            self.now += timedelta(days=1)
            sch.run_now("full")
        expected = [f"jbod/{r.name}" for r in sch.catalog.list(backup_class="full", location="s3t") if r.verified]
        self.assertEqual(sorted(s3.objects), sorted(expected))
        self.assertEqual(len(s3.objects), 5)
        self.assertIn(bad_remote.name, sch.library()["grooming"]["failed_locations"]["s3t"])

    def test_ftp_corrupt_unverified_copy_keeps_5(self) -> None:
        from history_service.backup_archive.transport import open_target

        ftp_root = self.root / "ftp-root"
        server = _MiniFtpServer(ftp_root)
        self.addCleanup(server.close)
        target_cfg = {
            "target_id": "ftpt", "label": "FTP", "provider": "ftp", "hostname": "127.0.0.1",
            "port": server.port, "username": "u", "root": "/backups",
        }
        sch = self._make_with_opener({"full": {"enabled": True, "local_keep": 10, "remote_keep": 5}, "targets": [target_cfg]}, open_target)
        sch.run_now("full")
        self.now += timedelta(days=1)
        bad = sch.run_now("full")
        bad_remote = next(r for r in sch.catalog.list(backup_class="full", location="ftpt") if r.name == bad.name)
        (ftp_root / "backups" / bad_remote.name).write_bytes(b"X" * bad_remote.size)
        sch.catalog.mark_unverified(bad_remote.artifact_id)
        for _ in range(12):
            self.now += timedelta(days=1)
            sch.run_now("full")
        files = sorted(p.relative_to(ftp_root / "backups").as_posix() for p in (ftp_root / "backups").rglob("*") if p.is_file())
        expected = sorted(r.name for r in sch.catalog.list(backup_class="full", location="ftpt"))
        self.assertEqual(files, expected)
        self.assertEqual(len(files), 5)
        self.assertTrue(sch.library()["grooming"]["ok"])

    def test_replaced_disk_config_all_missing_does_not_block_full(self) -> None:
        import shutil

        sch = self.make({
            "config": {"enabled": True, "local_keep": 5, "remote_max_age_days": 10},
            "full": {"enabled": True, "local_keep": 5, "remote_max_age_days": 10},
            "targets": [TARGET],
        })
        for _ in range(5):
            sch.run_now("config")
            self.now += timedelta(hours=1)
        shutil.rmtree(self.remote_root / "nas")
        (self.remote_root / "nas").mkdir(parents=True)
        for _ in range(40):
            self.now += timedelta(days=1)
            sch.run_now("full")
        files = sorted(p.relative_to(self.remote_root / "nas").as_posix() for p in (self.remote_root / "nas" / "full").rglob("*") if p.is_file())
        expected = sorted(r.name for r in sch.catalog.list(backup_class="full", location="nas"))
        self.assertEqual(files, expected)
        self.assertEqual(len(files), 11)
        self.assertIn("keeper-all-missing", sch.library()["grooming"]["failed_locations"]["nas"])
        self.assertEqual(len(sch.catalog.list(backup_class="config", location="nas")), 5)

    def test_mixed_order_unverified_recovers_and_corrupt_never_drops_missing(self) -> None:
        # 1. Oldest unverified missing + 13 intact, 0 verified -> bounded convergence across reopen.
        sch = self.make({"full": {"enabled": True, "local_keep": 20, "remote_keep": 20}, "targets": [TARGET]})
        for _ in range(14):
            sch.run_now("full")
            self.now += timedelta(days=1)
        rows = sch.catalog.list(backup_class="full", location="nas")
        for r in rows:
            sch.catalog.mark_unverified(r.artifact_id)
        (self.remote_root / "nas" / rows[0].name).unlink()
        self.now += timedelta(days=3)
        sch.close()
        all_restored: list[str] = []
        for _ in range(6):
            sch = self.make({"full": {"enabled": True, "local_keep": 20, "remote_keep": 20}, "targets": [TARGET]})
            plan = sch.plan()[0]
            res = sch.apply(plan)
            all_restored.extend(r.name for r in res.restored)
            sch.close()
        sch = self.make({"full": {"enabled": True, "local_keep": 20, "remote_keep": 20}, "targets": [TARGET]})
        self.assertEqual(sorted(all_restored), sorted(r.name for r in rows[1:]))
        self.assertEqual(
            sorted(r.name for r in sch.catalog.list(backup_class="full", location="nas") if r.verified),
            sorted(r.name for r in rows[1:]),
        )
        self.assertIsNone(sch.catalog.get(rows[0].artifact_id))

        # 2. Corrupt copy alone never authorizes tombstoning a missing unverified copy.
        for r in sch.catalog.list(backup_class="full", location="nas"):
            sch.catalog.record_deletion(r.artifact_id, reason="reset", actor="test", now=self.now)
        pair = []
        for _ in range(2):
            sch.run_now("full")
            self.now += timedelta(days=1)
        pair = sch.catalog.list(backup_class="full", location="nas")
        for r in pair:
            sch.catalog.mark_unverified(r.artifact_id)
        (self.remote_root / "nas" / pair[0].name).write_bytes(b"Z" * pair[0].size)
        (self.remote_root / "nas" / pair[1].name).unlink()
        self.now += timedelta(days=3)
        res = sch.apply(sch.plan()[0])
        self.assertEqual(res.deleted, ())
        self.assertTrue((self.remote_root / "nas" / pair[0].name).exists())
        self.assertEqual(res.already_missing, ())
        self.assertIsNotNone(sch.catalog.get(pair[1].artifact_id))
        self.assertIn("no confirmed replacement", res.failed_locations["nas"])

    def test_age_floor_multi_delete_stale_preview_and_single_rotation(self) -> None:
        sch = self.make({"full": {"enabled": True, "local_keep": 10, "remote_max_age_days": 90}, "targets": [TARGET]})
        for _ in range(5):
            sch.run_now("full")
            self.now += timedelta(days=1)
        a, b, c, d, e = sch.catalog.list(backup_class="full", location="nas")
        self.now += timedelta(days=120)

        # (a) C and D missing -> nothing deleted by age; A, B, E survive by name.
        (self.remote_root / "nas" / c.name).unlink()
        (self.remote_root / "nas" / d.name).unlink()
        res = sch.apply(sch.plan()[0])
        self.assertEqual(res.deleted, ())
        surviving = sorted(p.relative_to(self.remote_root / "nas").as_posix() for p in (self.remote_root / "nas" / "full").rglob("*") if p.is_file())
        self.assertEqual(surviving, sorted([a.name, b.name, e.name]))
        self.assertFalse(sch.catalog.get(c.artifact_id).verified)
        self.assertFalse(sch.catalog.get(d.artifact_id).verified)

        # Restore C and D for (b) stale preview after unverify/pin/claim.
        for rec in (c, d):
            (self.remote_root / "nas" / rec.name).write_bytes((self._paths.local_dir / rec.name).read_bytes())
            sch.catalog.mark_verified(rec.artifact_id, sha256=rec.sha256, size=rec.size, now=self.now)
        token = sch.plan()[0]
        sch.catalog.mark_unverified(c.artifact_id)
        sch.catalog.mark_unverified(d.artifact_id)
        res_stale = sch.apply(token)
        self.assertEqual(res_stale.deleted, ())
        self.assertEqual(
            sorted(p.relative_to(self.remote_root / "nas").as_posix() for p in (self.remote_root / "nas" / "full").rglob("*") if p.is_file()),
            sorted([a.name, b.name, c.name, d.name, e.name]),
        )

        # (c) 5-intact control -> C, D, E survive by name.
        for rec in (c, d):
            sch.catalog.mark_verified(rec.artifact_id, sha256=rec.sha256, size=rec.size, now=self.now)
        res_ok = sch.apply(sch.plan()[0])
        self.assertTrue(res_ok.complete)
        self.assertEqual(
            sorted(p.relative_to(self.remote_root / "nas").as_posix() for p in (self.remote_root / "nas" / "full").rglob("*") if p.is_file()),
            sorted([c.name, d.name, e.name]),
        )

        # (d) Ordinary 1-copy age rotation reads only the newest copy.
        self.now += timedelta(days=1)
        reads: list[str] = []
        orig_get = LocalDirectoryTarget.get

        def counting_get(self_t, name, dest, *, limit=None):
            reads.append(name)
            return orig_get(self_t, name, dest, limit=limit)

        with patch.object(LocalDirectoryTarget, "get", counting_get):
            sch.run_now("full")
        newest = sch.catalog.list(backup_class="full", location="nas")[-1]
        self.assertEqual(reads, [newest.name])
        self.assertEqual(
            sorted(p.relative_to(self.remote_root / "nas").as_posix() for p in (self.remote_root / "nas" / "full").rglob("*") if p.is_file()),
            sorted([d.name, e.name, newest.name]),
        )

    def test_sixteen_unverified_fulls_respect_remote_and_local_budgets(self) -> None:
        sch = self.make({"full": {"enabled": True, "local_keep": 20, "remote_keep": 20}, "targets": [TARGET]})
        for _ in range(16):
            sch.run_now("full")
            self.now += timedelta(days=1)
        for r in sch.catalog.list(backup_class="full", location="nas"):
            sch.catalog.mark_unverified(r.artifact_id)
        self.now += timedelta(days=3)
        reads: list[str] = []
        orig_get = LocalDirectoryTarget.get

        def counting_get(self_t, name, dest, *, limit=None):
            reads.append(name)
            return orig_get(self_t, name, dest, limit=limit)

        with patch.object(LocalDirectoryTarget, "get", counting_get):
            res = sch.apply(sch.plan()[0])
        self.assertEqual(len(reads), 3)
        self.assertEqual(len(res.restored), 3)
        self.assertEqual(len(sch.plan()[2].unverified_items), 13)
        local_rows = sch.catalog.list(backup_class="full", location="local")
        prior = {r.artifact_id: (r.size, r.sha256) for r in local_rows}
        self.assertEqual(len(sch._verify_local_full_candidates(prior)), scheduler_service.HISTORY_REPLACEMENT_COPIES)



if __name__ == "__main__":
    unittest.main()
