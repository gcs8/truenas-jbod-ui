"""Damage found while running pauses collection, durably, until recovery (#417).

Every database here is synthetic and lives in a temporary directory. Nothing
in this module deletes or rewrites history rows, and the recovery CLI is
exercised against copies only.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from history_service import main as history_main
from history_service import migration_lock, recovery
from history_service.collector import (
    COLLECTION_PAUSED_REASON,
    HistoryCollectionPaused,
    HistoryCollector,
)
from history_service.config import HistorySettings
from history_service.migration_lock import HistoryWriteLockBusy
from history_service.store import HistoryStore, is_database_corruption_error
from history_service.system_backup import (
    CONFIG_FILE_KEY,
    HISTORY_DB_KEY,
    SystemBackupService,
    _ImportActivationTransaction,
)

requires_posix_migration_lock = unittest.skipUnless(
    importlib.util.find_spec("fcntl") is not None,
    "History migration locking requires POSIX flock support.",
)

MALFORMED = sqlite3.DatabaseError("database disk image is malformed")
NOT_A_DATABASE = sqlite3.DatabaseError("file is not a database")


def _digest_tree(directory: Path) -> dict[str, str]:
    """Bytes of every file that holds data.

    Any SQLite reader of a WAL database, even `mode=ro`, creates the `-shm`
    index and an empty `-wal`; neither carries data, so `-shm` is left out and
    a `-wal` counts only when it holds frames.
    """

    digests: dict[str, str] = {}
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.name.endswith("-shm"):
            continue
        if path.name.endswith("-wal") and path.stat().st_size == 0:
            continue
        digests[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digests


class CorruptionClassifierTests(unittest.TestCase):
    def test_only_sqlite_damage_counts(self) -> None:
        self.assertTrue(is_database_corruption_error(MALFORMED))
        self.assertTrue(is_database_corruption_error(NOT_A_DATABASE))
        try:
            try:
                raise MALFORMED
            except sqlite3.DatabaseError as inner:
                raise RuntimeError("retention batch failed") from inner
        except RuntimeError as wrapped:
            self.assertTrue(is_database_corruption_error(wrapped))
        for ordinary in (
            sqlite3.OperationalError("database is locked"),
            sqlite3.OperationalError("attempt to write a readonly database"),
            sqlite3.OperationalError("database or disk is full"),
            OSError("database disk image is malformed"),  # not from SQLite
            None,
        ):
            self.assertFalse(is_database_corruption_error(ordinary), ordinary)


@requires_posix_migration_lock
class PauseMarkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.store = HistoryStore(str(self.root / "history.sqlite3"))

    def test_marker_is_durable_first_write_wins_and_holds_only_a_timestamp(self) -> None:
        self.assertEqual(self.store.read_collection_pause(), (False, None))
        first = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        self.assertEqual(self.store.record_collection_pause(first), first)
        self.assertEqual(
            self.store.record_collection_pause(datetime(2030, 2, 1, tzinfo=timezone.utc)),
            first,
        )
        restarted = HistoryStore(str(self.store.file_path), initialize=False)
        self.assertEqual(restarted.read_collection_pause(), (True, first))
        text = self.store.collection_pause_marker_path.read_text(encoding="ascii")
        self.assertEqual(datetime.fromisoformat(text.strip().replace("Z", "+00:00")), first)
        self.assertNotIn(str(self.root), text)
        self.assertLess(len(text), 64)

    def test_an_unreadable_marker_still_means_paused(self) -> None:
        self.store.collection_pause_marker_path.write_bytes(b"\xff not a time")
        self.assertEqual(self.store.read_collection_pause(), (True, None))
        self.store.collection_pause_marker_path.unlink()
        self.store.collection_pause_marker_path.mkdir()
        self.assertEqual(self.store.read_collection_pause(), (True, None))


def _collector(store: object) -> HistoryCollector:
    return HistoryCollector(HistorySettings(), store)  # type: ignore[arg-type]


@requires_posix_migration_lock
class CollectorPauseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.store = HistoryStore(str(self.root / "history.sqlite3"))

    def test_a_corrupt_write_during_a_pass_pauses_every_later_pass(self) -> None:
        collector = _collector(self.store)

        async def damaged_pass(**_: object) -> None:
            raise MALFORMED

        with patch.object(collector, "_run_once_unlocked", damaged_pass):
            with self.assertRaises(sqlite3.DatabaseError):
                asyncio.run(collector.run_once(collection_kind="background"))

        self.assertEqual(collector.collection_pause()[0], True)
        self.assertEqual(collector.degraded_reason(), COLLECTION_PAUSED_REASON)
        status = collector.status()
        self.assertIs(status["history_collection_paused"], True)
        self.assertIsNotNone(status["history_collection_paused_at"])

        untouched = MagicMock()
        with patch.object(collector, "_run_once_unlocked", untouched):
            with self.assertRaises(HistoryCollectionPaused):
                asyncio.run(collector.run_once(force_fast=True))
        untouched.assert_not_called()
        self.assertFalse(collector.collection_running)

        # A restart reads the marker, so the pause survives it.
        restarted = _collector(HistoryStore(str(self.store.file_path)))
        self.assertIs(restarted.status()["history_collection_paused"], True)
        with self.assertRaises(HistoryCollectionPaused):
            asyncio.run(restarted.run_once())

    def test_an_ordinary_failure_does_not_pause(self) -> None:
        collector = _collector(self.store)

        async def locked_pass(**_: object) -> None:
            raise sqlite3.OperationalError("database is locked")

        with patch.object(collector, "_run_once_unlocked", locked_pass):
            with self.assertRaises(sqlite3.OperationalError):
                asyncio.run(collector.run_once())
        self.assertEqual(collector.collection_pause(), (False, None))
        self.assertFalse(self.store.collection_pause_marker_path.exists())

    def test_damage_found_by_retention_pauses_collection(self) -> None:
        store = MagicMock(wraps=self.store)
        store.maintain_retention.side_effect = MALFORMED
        store.read_retention_wait_anchor.return_value = None
        collector = _collector(store)

        collector._run_retention_if_due(datetime(2030, 1, 1, tzinfo=timezone.utc), backup_succeeded=True)

        self.assertIs(collector.collection_pause()[0], True)
        self.assertTrue(self.store.collection_pause_marker_path.exists())

    def test_a_marker_that_cannot_be_written_still_pauses_this_process(self) -> None:
        store = MagicMock(wraps=self.store)
        store.record_collection_pause.side_effect = OSError("read-only file system")
        collector = _collector(store)
        with self.assertLogs("history_service.collector", level="ERROR"):
            collector._pause_for_damage(MALFORMED)
        paused, paused_at = collector.collection_pause()
        self.assertTrue(paused)
        self.assertIsNotNone(paused_at)


@requires_posix_migration_lock
class HealthAndRefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.store = HistoryStore(str(Path(self._temporary.name) / "history.sqlite3"))
        self.collector = _collector(self.store)
        self.store.record_collection_pause(datetime(2030, 1, 1, tzinfo=timezone.utc))

    def test_healthz_is_degraded_with_the_pause_reason_and_reads_stay_up(self) -> None:
        with (
            patch.object(history_main, "store", self.store),
            patch.object(history_main, "collector", self.collector),
            patch.object(history_main, "startup_failure_reason", None),
        ):
            response = asyncio.run(history_main.healthz())
            overview = asyncio.run(history_main.overview(exact_counts=False))
        payload = json.loads(response.body)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload["status"], "degraded")
        self.assertEqual(payload["detail"], COLLECTION_PAUSED_REASON)
        self.assertIs(payload["collector"]["history_collection_paused"], True)
        self.assertIn("counts", overview)
        self.assertNotIn(str(self.store.file_path.parent), response.body.decode())

    def test_manual_refresh_is_refused_while_paused_without_starting_the_cooldown(self) -> None:
        route = next(route for route in history_main.app.routes if route.path == "/api/history/refresh")
        request = MagicMock()
        admission = history_main.ManualRefreshAdmission(cooldown_seconds=900)
        with (
            patch.object(history_main, "collector", self.collector),
            patch.object(history_main, "refresh_admission", admission),
            patch.object(history_main, "authorize_refresh_request"),
            patch.object(history_main, "read_refresh_document", return_value="full"),
        ):
            response = asyncio.run(route.endpoint(request=request))
            self.assertEqual(response.status_code, 409)
            self.assertEqual(json.loads(response.body)["detail"], COLLECTION_PAUSED_REASON)
            # After recovery the first full refresh must be admitted at once.
            self.store.clear_collection_pause()
            decision = asyncio.run(admission.try_acquire("full"))
        self.assertTrue(decision.accepted, decision)


@requires_posix_migration_lock
class RecoveryCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.path = self.root / "history.sqlite3"
        self.store = HistoryStore(str(self.path))
        # closing(): sqlite3's own context manager commits but never closes,
        # and a late close would checkpoint the WAL in the middle of a test.
        with contextlib.closing(sqlite3.connect(self.path)) as connection:
            connection.execute(
                "INSERT INTO slot_events (observed_at, system_id, enclosure_key, slot, slot_label, "
                "event_type, details_json) VALUES ('2030-01-01T00:00:00+00:00', 'archive-core', "
                "'enc-a', 1, 'Slot 01', 'disk_inserted', '{}')"
            )
            connection.commit()
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.store.record_collection_pause(datetime(2030, 1, 1, tzinfo=timezone.utc))

    def _run(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = recovery.main(list(argv), store=HistoryStore(str(self.path), initialize=False))
        return code, out.getvalue(), err.getvalue()

    def test_status_only_reads(self) -> None:
        before = _digest_tree(self.root)
        code, out, _ = self._run("status")
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual(report["database_check"], "ok")
        self.assertIs(report["collection_paused"], True)
        self.assertNotIn(str(self.root), out)
        self.assertEqual(_digest_tree(self.root), before)

    def test_status_and_a_refused_acknowledge_leave_a_rollback_journal_database_untouched(self) -> None:
        # Ordinary reads switch a database to WAL; recovery inspection must not.
        with contextlib.closing(sqlite3.connect(self.path)) as connection:
            connection.execute("PRAGMA journal_mode=DELETE").fetchall()
        self.store.record_quarantine_recovery(datetime(2030, 1, 1, tzinfo=timezone.utc))
        with contextlib.closing(sqlite3.connect(self.path)) as connection:
            connection.execute("PRAGMA journal_mode=DELETE").fetchall()
        before = _digest_tree(self.root)

        code, out, _ = self._run("status")

        self.assertEqual(code, 0)
        self.assertIs(json.loads(out)["recovery_required"], True)
        self.assertEqual(_digest_tree(self.root), before)
        # A rollback-journal database gets no sidecars at all from inspection.
        self.assertEqual(sorted(path.name for path in self.root.iterdir() if path.name.endswith(("-wal", "-shm"))), [])
        with contextlib.closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "delete")

    def test_acknowledge_refuses_while_the_database_is_damaged_and_changes_nothing(self) -> None:
        # Damage a page past the header of a synthetic copy's own file.
        raw = bytearray(self.path.read_bytes())
        page_size = int.from_bytes(raw[16:18], "big") or 65536
        for offset in range(page_size, min(len(raw), page_size * 3)):
            raw[offset] = 0xA5
        self.path.write_bytes(bytes(raw))
        before = _digest_tree(self.root)

        code, _, err = self._run("acknowledge")

        self.assertEqual(code, recovery.EXIT_REFUSED)
        self.assertIn("Restore a full backup first", err)
        self.assertEqual(_digest_tree(self.root), before)
        self.assertTrue(self.store.collection_pause_marker_path.exists())

    def test_acknowledge_refuses_while_a_restore_is_interrupted(self) -> None:
        record = self.root / "history.sqlite3.damaged-before-restore-20300101T000000.000000Z.pending"
        record.touch()
        code, _, err = self._run("acknowledge")
        self.assertEqual(code, recovery.EXIT_REFUSED)
        self.assertIn("Restore the backup again in Admin", err)
        self.assertTrue(self.store.collection_pause_marker_path.exists())

    def test_acknowledge_after_recovery_clears_the_pause_and_keeps_rows(self) -> None:
        broken = self.root / "history.sqlite3.broken-20300101T000000.000000Z"
        broken.write_bytes(b"retained quarantine bytes")
        self.store.record_quarantine_recovery(datetime(2030, 1, 1, tzinfo=timezone.utc))

        code, out, _ = self._run("acknowledge")

        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertIs(report["cleared_collection_pause"], True)
        self.assertIs(report["acknowledged_quarantine"], True)
        self.assertIs(report["collection_paused"], False)
        self.assertIs(report["recovery_required"], False)
        self.assertFalse(self.store.collection_pause_marker_path.exists())
        self.assertEqual(broken.read_bytes(), b"retained quarantine bytes")
        with contextlib.closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM slot_events").fetchone()[0], 1)
        collector = _collector(HistoryStore(str(self.path)))
        self.assertEqual(collector.collection_pause(), (False, None))
        self.assertIsNone(collector.degraded_reason())


@requires_posix_migration_lock
class RestoreEndsPauseTests(unittest.TestCase):
    """A restored and checked database ends the pause without a command (#2096)."""

    DAMAGED_AT = datetime(2031, 1, 1, tzinfo=timezone.utc)

    def setUp(self) -> None:
        from tests import test_interrupted_restore_recovery as recovery_fixture
        from tests import test_restore_refusal_cleanup as refusal

        self.recovery_fixture, self.refusal = recovery_fixture, refusal
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        temporary = self.root / "tmp"
        temporary.mkdir()
        self.enterContext(patch.object(tempfile, "tempdir", str(temporary)))

    def _service(self, name: str, *, rows: int = 1) -> SystemBackupService:
        (self.root / f"{name}-history").mkdir()
        history = self.refusal._history_database(
            self.root / f"{name}-history" / "history.sqlite3", ["2030-01-01T00:00:00+00:00"] * rows,
        )
        return self.refusal.RollbackSnapshotTimestampBoundTests()._service(self.root / name, history)

    def _archive(self, source: SystemBackupService, groups: list[str]) -> Path:
        artifact = source.export_bundle_to_file(
            packaging="tar.zst", encrypt=True, passphrase=self.recovery_fixture.PASSPHRASE, included_paths=groups,
        )
        self.addCleanup(artifact.cleanup)
        return artifact.path

    def _restore(self, target: SystemBackupService, archive: Path) -> dict[str, Any]:
        return target.import_bundle_from_file(archive, passphrase=self.recovery_fixture.PASSPHRASE)

    def _damaged(self, name: str = "") -> tuple[SystemBackupService, Path, HistoryCollector]:
        """A deployment whose running History found damage, and a good backup of another one."""
        archive = self._archive(self._service(f"{name}source", rows=3), [HISTORY_DB_KEY])
        target = self._service(f"{name}target")
        target.store.file_path.write_bytes(b"damaged history" * 400)
        running = _collector(HistoryStore(str(target.store.file_path), initialize=False))
        with self.assertLogs("history_service.collector", level="ERROR"):
            running._pause_for_damage(MALFORMED)
        self.assertTrue(running.collection_pause()[0])
        return target, archive, running

    def _rows(self, service: SystemBackupService) -> int:
        return len(self.refusal._metric_rows(service.store.file_path))

    def test_restore_over_damage_ends_the_pause_of_a_running_history(self) -> None:
        target, archive, running = self._damaged()

        result = self._restore(target, archive)

        self.assertEqual(self._rows(target), 3)
        self.assertEqual(running.collection_pause(), (False, None))
        self.assertIsNone(running.degraded_reason())
        self.assertNotIn("history_follow_up", result)
        self.assertEqual(Path(result["set_aside_history_files"][0]).read_bytes(), b"damaged history" * 400)

    def test_restore_of_segmented_history_ends_the_pause(self) -> None:
        source = self.recovery_fixture._deployment(self.root / "source", "candidate")
        target = self.recovery_fixture._deployment(self.root / "target", "prior")
        target.service.store.record_collection_pause(self.DAMAGED_AT)

        result = self._restore(target.service, self._archive(source.service, [HISTORY_DB_KEY]))

        self.assertEqual(self.recovery_fixture._hot_events(target.hot), ["candidate-hot"])
        self.assertEqual(target.service.store.read_collection_pause(), (False, None))
        self.assertNotIn("history_follow_up", result)

    @unittest.skipUnless(shutil.which("7z"), "real 7z executable unavailable")  # a settings-only backup is a 7z file
    def test_restore_without_history_or_undone_or_refused_keeps_the_pause(self) -> None:
        # This database passes the check, but nobody restored it.
        source, other = self._service("settings"), self._service("other")
        Path(source.app_settings.config_file).write_text("default_system_id: restored\n")
        other.store.record_collection_pause(self.DAMAGED_AT)
        result = self._restore(other, self._archive(source, [CONFIG_FILE_KEY]))
        self.assertFalse(result["restored_history_database"])
        self.assertEqual(other.store.read_collection_pause(), (True, self.DAMAGED_AT))

        target, archive, _ = self._damaged()
        marker = target.store.collection_pause_marker_path
        before = marker.read_bytes(), marker.stat().st_ino
        with (
            patch.object(_ImportActivationTransaction, "commit", side_effect=ValueError("undo")),
            self.assertRaisesRegex(ValueError, "undo"),
        ):
            self._restore(target, archive)
        self.assertEqual(target.store.file_path.read_bytes(), b"damaged history" * 400)
        self.assertEqual((marker.read_bytes(), marker.stat().st_ino), before)

        with self.assertRaises(ValueError):
            target.import_bundle_from_file(archive, passphrase="wrong synthetic passphrase")
        self.assertEqual((marker.read_bytes(), marker.stat().st_ino), before)

    def test_restore_that_cannot_check_the_database_keeps_the_pause_and_says_so(self) -> None:
        busy = HistoryWriteLockBusy("synthetic busy History")
        for fault in (
            patch.object(HistoryStore, "quick_check", return_value="cannot check: disk I/O error"),
            patch.object(migration_lock, "history_snapshot_lock", side_effect=busy),
        ):
            with self.subTest(fault=fault.attribute):
                target, archive, running = self._damaged(str(fault.attribute))
                with fault, patch.object(recovery.logger, "exception"):
                    result = self._restore(target, archive)
                self.assertTrue(result["ok"])
                self.assertEqual(self._rows(target), 3)
                self.assertTrue(running.collection_pause()[0])
                self.assertRegex(result["history_follow_up"], r"could not be checked \(.+\), so History stays paused")

    def _settle_files(self, store: HistoryStore, exported_at: object = "2030-06-01T00:00:00+00:00") -> str:
        """The last step alone, over a database that is already in place."""
        with patch.object(recovery.logger, "exception"):
            result = recovery.end_pause_after_restore(
                store, {"restored_history_database": True, "exported_at": exported_at},
            )
        return result.get("history_follow_up", "")

    def test_a_database_that_fails_the_check_is_not_written_to(self) -> None:
        for mode in ("DELETE", "WAL"):
            for table in (True, False):
                with self.subTest(mode=mode, table=table):
                    store = self._service(f"{mode}{table}").store
                    path = store.file_path
                    with contextlib.closing(sqlite3.connect(path)) as connection:
                        if not table:
                            connection.execute("DROP TABLE history_maintenance_state")
                        page = connection.execute(
                            "SELECT rootpage FROM sqlite_master WHERE name = 'metric_samples'"
                        ).fetchone()[0]
                        size = connection.execute("PRAGMA page_size").fetchone()[0]
                        connection.execute(f"PRAGMA journal_mode={mode}").fetchall()
                    with path.open("r+b") as stream:
                        stream.seek((page - 1) * size)
                        stream.write(b"X" * 64)
                    store.record_collection_pause(self.DAMAGED_AT)
                    path.with_name("history.sqlite3.broken-20990101T000000Z").write_bytes(b"kept")
                    before = _digest_tree(path.parent)
                    self.assertEqual(path.read_bytes()[18:20], b"\1\1" if mode == "DELETE" else b"\2\2")

                    # As Admin after its start: this store has not opened the file yet.
                    admin = HistoryStore(str(path), recover_unreadable_database=False, initialize=False)
                    self.assertIn("so History stays paused", self._settle_files(admin))

                    self.assertEqual(_digest_tree(path.parent), before)

    def test_nothing_is_written_when_only_the_pause_ends(self) -> None:
        for table in (True, False):
            with self.subTest(table=table):
                store = self._service(f"readonly{table}").store
                path = store.file_path
                with contextlib.closing(sqlite3.connect(path)) as connection:
                    if not table:
                        connection.execute("DROP TABLE history_maintenance_state")
                    connection.execute("PRAGMA journal_mode=DELETE").fetchall()
                store.record_collection_pause(self.DAMAGED_AT)
                path.chmod(0o444)
                before = path.read_bytes()

                # Root may write to a 0444 file, so a writable open is refused here as well.
                with patch.object(HistoryStore, "_connect", side_effect=AssertionError("opened for writing")):
                    self.assertEqual(self._settle_files(store), "")

                self.assertEqual(store.read_collection_pause(), (False, None))
                self.assertEqual(path.read_bytes(), before)

    def test_a_backup_that_does_not_say_when_it_was_made_keeps_the_notice_and_ends_the_pause(self) -> None:
        for number, exported_at in enumerate((None, "", "yesterday", 20300601, "2030-06-01T00:00:00")):
            for notice in (True, False):
                with self.subTest(exported_at=exported_at, notice=notice):
                    store = self._service(f"date{number}{notice}").store
                    store.record_collection_pause(self.DAMAGED_AT)
                    if notice:
                        store.file_path.with_name("history.sqlite3.broken-20310101T000000Z").write_bytes(b"kept")

                    left = self._settle_files(store, exported_at)

                    self.assertEqual(store.read_collection_pause(), (False, None))
                    self.assertIs(store.quarantine_recovery_status()["history_recovery_required"], notice)
                    self.assertNotIn("could not be checked", left)
                    self.assertEqual("does not say when it was made, so a notice stays: on 2031-01-01" in left, notice)
                    self.assertEqual(bool(left), notice)

    def test_a_notice_that_cannot_be_acknowledged_does_not_keep_the_pause(self) -> None:
        store = self._service("target").store
        store.record_collection_pause(self.DAMAGED_AT)
        store.file_path.with_name("history.sqlite3.broken-20310101T000000Z").write_bytes(b"kept")
        full = sqlite3.OperationalError("database or disk is full")
        with patch.object(HistoryStore, "acknowledge_quarantine_recovery", side_effect=full):
            left = self._settle_files(store)
        self.assertEqual(store.read_collection_pause(), (False, None))
        self.assertIn("The notice about the replaced database stays (database or disk is full)", left)

    def test_restore_names_a_marker_that_cannot_be_removed(self) -> None:
        target, archive, running = self._damaged()
        marker = target.store.collection_pause_marker_path
        unlink = Path.unlink

        def refuse(path: Path, missing_ok: bool = False) -> None:
            if path == marker:
                raise PermissionError(errno.EACCES, "Permission denied")
            unlink(path, missing_ok=missing_ok)

        with patch.object(Path, "unlink", refuse), self.assertLogs(recovery.logger, "ERROR"):
            result = self._restore(target, archive)

        self.assertTrue(result["ok"])
        self.assertTrue(running.collection_pause()[0])
        self.assertIn(f"could not delete {marker} (Permission denied)", result["history_follow_up"])
        # The advice works, also for the History that is still running.
        marker.unlink()
        self.assertEqual(running.collection_pause(), (False, None))

    def test_a_kill_before_the_marker_is_removed_leaves_a_state_a_second_restore_ends(self) -> None:
        target, archive, _ = self._damaged()
        pid = os.fork()
        if pid == 0:  # pragma: no cover - runs only in the child
            HistoryStore.clear_collection_pause = lambda _store: os._exit(43)  # type: ignore[method-assign]
            try:
                self._restore(target, archive)
            finally:
                os._exit(44)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 43)
        self.assertEqual(self._rows(target), 3)
        restarted = _collector(HistoryStore(str(target.store.file_path)))
        self.assertTrue(restarted.collection_pause()[0])

        self._restore(target, archive)

        self.assertEqual(restarted.collection_pause(), (False, None))

    def test_a_notice_about_the_replaced_database_goes_with_it(self) -> None:
        target, archive, _ = self._damaged()
        for _restart in range(2):  # Damaged again after the first new start: two kept files.
            target.store.file_path.write_bytes(b"damaged history" * 400)
            with self.assertLogs("history_service.store", level="WARNING"):
                started = HistoryStore(str(target.store.file_path))
            self.assertTrue(started.quarantine_recovery_status()["history_recovery_required"])

        result = self._restore(target, archive)

        restarted = _collector(HistoryStore(str(target.store.file_path)))
        self.assertIsNone(restarted.degraded_reason())
        self.assertIs(restarted.status()["history_recovery_required"], False)
        self.assertNotIn("history_follow_up", result)
        self.assertEqual(len(list(target.store.file_path.parent.glob("*.broken-*"))), 2)

    def test_a_notice_the_backup_carries_stays_and_is_named(self) -> None:
        source, target = self._service("source", rows=3), self._service("target")
        source.store.record_quarantine_recovery(datetime(2025, 5, 1, 4, 30, tzinfo=timezone.utc))
        target.store.record_collection_pause(self.DAMAGED_AT)

        result = self._restore(target, self._archive(source, [HISTORY_DB_KEY]))

        self.assertEqual(target.store.read_collection_pause(), (False, None))
        self.assertIs(target.store.quarantine_recovery_status()["history_recovery_required"], True)
        self.assertIn("on 2025-05-01 04:30 UTC an earlier database was damaged", result["history_follow_up"])

    def test_a_backup_without_a_place_for_notices_ends_the_pause_too(self) -> None:
        source, target = self._service("source", rows=3), self._service("target")
        with contextlib.closing(sqlite3.connect(source.store.file_path)) as connection:
            connection.execute("DROP TABLE history_maintenance_state")
        target.store.record_collection_pause(self.DAMAGED_AT)
        (target.store.file_path.parent / "history.sqlite3.broken-20990101T000000Z").write_bytes(b"kept")

        result = self._restore(target, self._archive(source, [HISTORY_DB_KEY]))

        self.assertNotIn("history_follow_up", result)
        self.assertEqual(target.store.read_collection_pause(), (False, None))
        self.assertIs(target.store.quarantine_recovery_status()["history_recovery_required"], False)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
