"""An empty History folder on an installation that has used History (#2059).

The real History start, the real backup jobs and a real restore, with made-up
readings in temporary folders. A night is one FULL in the scheduler and one run of
the one-shot job. Nights before the loss have dates in the past, later ones in the
future, so that a new database is created between them.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import sqlite3
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from admin_service import main as admin_main
from admin_service import route_support, routes as admin_routes
from app.services.backup_health import backup_archive_problems
from history_service import lost_history, recovery, scheduled_backup_main
from history_service import main as history_main
from history_service.backup_archive.policy import load_backup_policy
from history_service.backup_scheduler.main import build_scheduler
from history_service.collector import HistoryCollector
from history_service.config import get_history_settings
from history_service.failed_disks import FailedDisk, FailedDiskMemory
from history_service.migration_lock import HistoryWriteLockBusy
from history_service.scheduled_backup import ScheduledBackupRunner
from history_service.segment_catalog import activation_pending_path
from history_service.segment_migration import migrate_segmented_history
from history_service.store import HistoryStore
from history_service.system_backup import SystemBackupService
from tests import test_scheduled_backup
from tests.test_backup_integration import asgi_call

GONE = "The earlier History is gone."


class LostHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        test_scheduled_backup.BackupJobsReadOnlyHistoryTests.setUp(self)
        self.own = self.db.parent / "backups"
        self.config.write_text(self.config.read_text() + "    local_keep: 2\n", encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {
            "SCHEDULED_BACKUP_RETENTION_COUNT": "2", "HISTORY_BACKUP_DIR": str(self.own),
        }))
        os.environ.pop("HISTORY_LONG_TERM_BACKUP_DIR", None)
        # Encryption is not what is tested here, and its key takes most of the time.
        self.enterContext(patch(
            "history_service.backup_archive.stream_envelope._derive_key",
            lambda _passphrase, salt, *_cost: salt.ljust(32, b"-")[:32],
        ))
        self.start = datetime.now(timezone.utc).replace(microsecond=0)
        self.said: str = ""
        self.has_scheduler = True

    # -- what happens --

    def history(self, *, readings: int = 1, **environ: str) -> HistoryStore:
        """Start History, and let it collect."""
        with patch.dict(os.environ, environ):
            get_history_settings.cache_clear()
            self.settings, store = history_main.open_history_runtime(attempts=1)
            get_history_settings.cache_clear()
        self.db = Path(self.settings.sqlite_path)
        for _ in range(readings):
            self.read()
        self.store = store
        return store

    def read(self) -> None:
        with closing(sqlite3.connect(self.db)) as history, history:
            history.execute(
                "INSERT INTO slot_events (observed_at, system_id, enclosure_key, slot, slot_label, event_type, details_json) "
                "VALUES ('2025-01-01T00:00:00+00:00', 'primary', 'enc1', 1, '1', 'state_change', '{}')"
            )

    def lose(self, *names: str) -> None:
        """Empty the folder, or remove only ``names``."""
        for path in list(self.db.parent.iterdir()):
            if names and path.name not in names:
                continue
            shutil.rmtree(path) if path.is_dir() else path.unlink()

    def scheduler(self, day: float = 0):
        scheduler = build_scheduler(load_backup_policy(self.config, os.environ))
        scheduler._clock = lambda: self.start + timedelta(days=day)
        return closing(scheduler)

    def nights(self, *days: float, scheduler: bool = True, works: bool = True) -> None:
        for day in days:
            if scheduler:
                with self.scheduler(day) as job, contextlib.nullcontext() if works else self.assertRaises(ValueError):
                    job.run_now("full")
            now = self.start + timedelta(days=day)
            with patch.object(ScheduledBackupRunner, "_now", lambda _self, now=now: now), patch.object(
                scheduled_backup_main, "configure_service_logging"
            ), self.assertLogs(scheduled_backup_main.logger) as logs:
                self.assertEqual(scheduled_backup_main.main(), 0 if works else 1)
            self.said = "\n".join(logs.output)

    def files(self) -> dict[str, set[str]]:
        folders = {"scheduler": self.archive.parents[1] / "local" / "full", "one-shot": self.dest}
        return {name: {p.name for p in folder.glob("jbod-*")} for name, folder in folders.items()}

    # -- what a person sees --

    def admin(self, method: str, path: str, body: object = None) -> tuple[int, dict]:
        """Admin's real route, over the real scheduler if there is one."""
        with self.scheduler() if self.has_scheduler else contextlib.nullcontext() as scheduler:
            def request(*_args, **_options) -> SimpleNamespace:
                if scheduler is None:
                    raise admin_routes.SchedulerUnavailableError("not running")
                return SimpleNamespace(status=200, payload=json.loads(json.dumps(scheduler.library())))

            get_history_settings.cache_clear()
            route_support.get_history_store.cache_clear()
            self.addCleanup(route_support.get_history_store.cache_clear)
            with patch.object(admin_routes, "get_backup_scheduler_client", lambda: SimpleNamespace(request=request)), patch.object(
                admin_main, "_request_origin_allowed", return_value=True
            ), patch.object(admin_main, "_basic_auth_matches", return_value=True):
                status, content = asgi_call(admin_main.app, method, path, body, {"origin": "http://test"})
        return status, json.loads(content)

    def pages(self) -> dict[str, bool]:
        """Every place that has to say it, and whether it does."""
        _, library = self.admin("GET", "/api/admin/backups")
        said = {"Backups page": " ".join(library["problems"]), "main health": " ".join(backup_archive_problems(self.archive))}
        if self.db.exists():
            collector = HistoryCollector(self.settings, self.store)
            with patch.multiple(
                history_main, settings=self.settings, store=self.store, collector=collector, startup_failure_reason=None
            ):
                health = json.loads(asyncio.run(history_main.healthz()).body)
                said["History health"] = health["detail"] if health["status"] == "degraded" else ""
                page = asgi_call(history_main.app, "GET", "/")[1].decode()
                banner = page.split('id="history-lost-notice"')[1].split("</div>")[0]
                said["History page"] = "" if " hidden>" in banner else banner
        said["one-shot log"] = self.said
        self.texts = said
        return {place: GONE in (text or "") for place, text in said.items()}

    def assert_said(self, expected: bool, *, date: datetime | None = None, but: tuple[str, ...] = ()) -> None:
        pages = self.pages()
        self.assertEqual(pages, {place: expected and place not in but for place in pages}, self.texts)
        if date is not None:
            for place in pages:
                if place not in but:
                    self.assertIn(f"{date:%Y-%m-%d %H:%M} UTC", self.texts[place], place)

    # -- the tests --

    def test_backups_with_the_old_history_stay_and_every_page_says_so(self) -> None:
        def damaged_leftover() -> None:
            self.lose("history.db", "history.db-wal", "history.db-shm")
            (self.db.parent / "history.db.damaged-before-restore-20260901T000000.000000Z").write_bytes(b"old")

        blind = {"BACKUP_ARCHIVE_STATUS_FILE": "", "SCHEDULED_BACKUP_STATUS_FILE": ""}
        for label, lose, start, aware in (
            ("folder empty, History collects", self.lose, lambda: self.history(readings=3), True),
            ("folder empty, no readings yet", self.lose, lambda: self.history(readings=0), True),
            ("folder empty, History off", self.lose, lambda: None, True),
            ("a set-aside file is left", damaged_leftover, self.history, True),
            # As with an older Compose file, where History does not see the status files.
            ("History cannot see the backups", self.lose, lambda: self.history(readings=3, **blind), False),
            ("a start was killed before the note", self.lose, lambda: (HistoryStore(str(self.db)), self.history()), True),
        ):
            with self.subTest(label):
                self.lose()
                for folder in (self.dest, self.archive.parent, self.archive.parents[1] / "local", self.archive.parents[1] / "state"):
                    if folder.exists():
                        for path in list(folder.iterdir()):
                            shutil.rmtree(path) if path.is_dir() else path.unlink()
                self.history()
                self.nights(-3, -2)
                good = self.files()
                self.assertEqual([len(names) for names in good.values()], [2, 2])
                self.assert_said(False)
                lose()
                start()
                self.nights(1, 2, 3, 4)
                for job, names in self.files().items():
                    self.assertEqual(names & good[job], good[job], job)
                    self.assertEqual(len(names), 4, f"{job}: the new ones still rotate")
                self.assert_said(
                    True, date=self.start - timedelta(days=2),
                    but=() if aware else ("History health", "History page"),
                )
                # Settings are still backed up.
                with self.scheduler(5) as scheduler:
                    self.assertIn("config_file", scheduler.run_now("config").contents)
                    self.assertIn("config_file", scheduler.catalog.list(backup_class="full")[-1].contents)

    def test_only_a_backup_that_is_still_there_is_named(self) -> None:
        """The catalogue remembers a checked FULL also after somebody moved or damaged its file."""
        self.history()
        self.nights(-3, -2)
        local = self.archive.parents[1] / "local" / "full"
        older, newest = sorted(path for path in local.glob("jbod-*") if path.suffix != ".json")
        self.lose()
        whole = newest.read_bytes()
        for label, change in (
            ("cut short", lambda: newest.write_bytes(whole[:-1])),
            ("moved away", newest.unlink),
        ):
            with self.subTest(label), self.scheduler(1) as scheduler:
                change()
                loss = scheduler._lost_history()
                self.assertEqual(loss["backup_at"], (self.start - timedelta(days=3)).isoformat())
        older.unlink()
        with self.subTest("none is left"), self.scheduler(1) as scheduler:
            loss = scheduler._lost_history()
            self.assertEqual((loss["backup_at"], loss["unchecked"]), (None, False))
        newest.write_bytes(whole)
        with self.subTest("one is back"), self.scheduler(1) as scheduler:
            self.assertEqual(scheduler._lost_history()["backup_at"], (self.start - timedelta(days=2)).isoformat())

    def test_the_scheduler_notices_a_loss_between_two_backups(self) -> None:
        self.history()
        self.nights(-2, -1)  # Two missed nights would be a finding of their own.
        with self.scheduler() as scheduler:
            scheduler.next_full_at = None
            clock = [1000.0]
            scheduler._monotonic = lambda: clock[0]
            scheduler.tick()
            self.assertEqual(backup_archive_problems(self.archive), [])
            self.lose()
            for seconds, said in ((30, False), (31, True)):
                clock[0] += seconds
                scheduler.tick()
                self.assertEqual(GONE in " ".join(backup_archive_problems(self.archive)), said, seconds)

    def test_a_first_start_a_second_copy_a_new_server_and_a_purge_show_nothing(self) -> None:
        self.history(readings=0)
        self.nights(1, 2)
        self.assert_said(False)  # on, but nothing to read yet
        self.read()
        self.nights(3, 4, 5)
        self.assert_said(False)
        self.assertEqual([len(names) for names in self.files().values()], [2, 2])
        archive = self.archive.parents[1] / "local" / "full" / sorted(self.files()["scheduler"])[-1]
        bundle = self.config.parent / "moved.tar.zst.enc"
        shutil.copy(archive, bundle)

        with self.subTest("purged, then restarted"):
            with closing(sqlite3.connect(self.db)) as history, history:
                history.execute("DELETE FROM slot_events")
            self.history(readings=0)
            self.nights(6, 7, 8)
            self.assert_said(False)
            self.assertEqual([len(names) for names in self.files().values()], [2, 2])

        first = self.db
        for shared in (self.archive, self.oneshot):
            with self.subTest("a second copy on another folder that shares a status file", file=shared.name):
                hidden = {"BACKUP_ARCHIVE_STATUS_FILE", "SCHEDULED_BACKUP_STATUS_FILE"} - {
                    name for name in os.environ if os.environ[name] == str(shared)
                }
                store = self.history(HISTORY_SQLITE_PATH=str(first.parents[1] / shared.stem / "history.db"),
                                     HISTORY_BACKUP_DIR="", **dict.fromkeys(hidden, ""))
                self.assertIsNone(lost_history.known_loss(store, self.settings))
                self.assertIs(store.quarantine_recovery_status()["history_recovery_required"], False)

        with self.subTest("a restore to a new server"):
            self.setUp()
            self.history(readings=0)
            self.nights(1)
            self.restore(bundle)
            self.history(readings=1)
            self.nights(2, 3)
            self.assert_said(False)

        with self.subTest("the same, after the new server backed up readings of its own"):
            shutil.copy(bundle, moved := self.config.parent / "moved.tar.zst.enc")
            self.lose()
            self.setUp()
            self.history()
            self.nights(1)
            self.restore(moved)
            self.history()
            self.nights(2, 3)
            self.assert_said(False)

        with self.subTest("a notice in the backup is not taken for decided"):
            self.lose()
            self.history()
            self.nights(4)
            shutil.copy(self.archive.parents[1] / "local" / "full" / max(self.files()["scheduler"]), moved)
            self.restore(moved)
            self.assertEqual(lost_history.live_history(self.history()).kind, "lost")

    def restore(self, bundle: Path) -> None:
        SystemBackupService(get_history_settings(), HistoryStore(
            str(self.db), recover_unreadable_database=False, initialize=False,
            segment_catalog_path=os.environ.get("HISTORY_SEGMENT_CATALOG_PATH"),
        )).import_bundle_from_file(bundle, passphrase="synthetic-passphrase")

    def test_an_installation_that_never_used_history_is_not_warned_after_the_update(self) -> None:
        """Earlier releases made an empty database for the backup and counted it as History."""
        self.settings, self.store = get_history_settings(), HistoryStore(str(self.db))
        self.nights(-9, -8)
        with self.scheduler() as scheduler:  # as those releases recorded it
            for record in scheduler.catalog.list():
                scheduler.catalog.record_contents(record.name, record.sha256, frozenset({"config_file", "history_db"}))
                scheduler._meta[record.artifact_id].update(history_replacement=True)
                scheduler._meta[record.artifact_id].pop("history_checked", None)
            scheduler._save_meta(scheduler._meta)
        self.nights(-7)
        self.assert_said(False)
        with self.scheduler() as scheduler:
            self.assertEqual(scheduler.library()["notices"], [])
        self.nights(-6, -5)
        self.assertEqual([len(names) for names in self.files().values()], [2, 2])
        # The same record is believed once the backup was opened and really has History.
        self.history()
        self.nights(1, 2)
        self.assert_said(False)

    def test_history_switched_on_right_after_the_update_is_a_first_start(self) -> None:
        """The older status files say History, but the database that the backup job made was never used."""
        HistoryStore(str(self.db))
        self.nights(-2)
        status = json.loads(self.archive.read_text())
        status.pop("history_backup", None)
        status["verified_full"] = {"created_at": (self.start - timedelta(days=2)).isoformat()}
        self.archive.write_text(json.dumps(status))
        store = self.history()
        self.assertIs(store.quarantine_recovery_status()["history_recovery_required"], False)
        self.assertIsNone(lost_history.known_loss(store, self.settings))

    def test_an_older_record_is_checked_before_a_loss_right_after_the_update_counts(self) -> None:
        self.history()
        self.nights(-3, -2)
        with self.scheduler() as scheduler:
            for meta in scheduler._meta.values():
                meta.pop("history_checked")
            scheduler._save_meta(scheduler._meta)
            damaged = scheduler._local_path(scheduler.catalog.list(backup_class="full")[-1])
        damaged.write_bytes(b"X" * damaged.stat().st_size)  # the next one is read instead
        good = self.files()
        self.lose()
        self.nights(1, 2, 3)
        self.assertLessEqual(good["scheduler"], self.files()["scheduler"])
        self.assert_said(True)
        self.assertIn(f"{self.start - timedelta(days=3):%Y-%m-%d %H:%M} UTC", self.texts["Backups page"])

    def test_history_keeps_its_own_old_copies_and_they_are_a_sign(self) -> None:
        store = self.history()
        copies = {}
        for label in ("2026-01-05T00:00:00+00:00", "2026-01-12T00:00:00+00:00"):
            path = store.create_backup(
                self.own, snapshot_label=label, retention_count=2, long_term_backup_dir=self.own / "long-term",
                weekly_retention_count=2, monthly_retention_count=2,
            )
            made = datetime.fromisoformat(label).timestamp()
            for copy in (path, *self.own.glob("long-term/*/*.sqlite3")):
                os.utime(copy, (made, made))
                copies[copy] = copy.read_bytes()
        self.lose("history.db", "history.db-wal", "history.db-shm")
        self.nights(1)  # with History off
        self.assert_said(True, date=datetime(2026, 1, 12, tzinfo=timezone.utc))
        broken = self.own / "history-20260119T000000Z.sqlite3"  # newer, but cut short
        broken.write_bytes(max(copies.values(), key=len)[:-4096])
        os.utime(broken, (1768780800, 1768780800))
        self.assert_said(True, date=datetime(2026, 1, 12, tzinfo=timezone.utc))
        broken.unlink()
        store = self.history()
        for day in range(1, 9):
            store.create_backup(
                self.own, snapshot_label=(self.start + timedelta(days=day)).isoformat(), retention_count=2,
                long_term_backup_dir=self.own / "long-term", weekly_retention_count=1, monthly_retention_count=1,
            )
        self.assertEqual({path: path.read_bytes() for path in copies if path.exists()}, copies)
        self.assertEqual(len(list(self.own.glob("*.sqlite3"))), 4)
        self.nights(2)
        self.assert_said(True, date=datetime(2026, 1, 12, tzinfo=timezone.utc))
        lost_history.settle(store)
        store.create_backup(self.own, snapshot_label=(self.start + timedelta(days=20)).isoformat(), retention_count=2)
        self.assertEqual(len(list(self.own.glob("*.sqlite3"))), 2)

    def test_old_copies_that_come_back_after_a_new_start_are_kept(self) -> None:
        """The database and the folder with History's copies were both gone at the start, and only the copies return."""
        def collect(day: float) -> None:
            collector = HistoryCollector(self.settings, self.store)
            collector.last_fast_metrics_at = collector.started_at
            collector._enumerate_scopes = AsyncMock(return_value=[])  # type: ignore[method-assign]
            now = self.start + timedelta(days=day)
            with patch("history_service.collector.utcnow", return_value=now):
                asyncio.run(collector.run_once(force_slow=True))
            self.assertIsNone(collector.last_backup_error)
            for path in self.own.rglob("*.sqlite3"):
                if abs(path.stat().st_mtime - time.time()) < 3600:  # just made
                    os.utime(path, (now.timestamp(), now.timestamp()))

        for remover in ("History", "scheduler"):
            with self.subTest(remover):
                if remover == "scheduler":
                    self.setUp()
                limits = {
                    "HISTORY_LONG_TERM_BACKUP_DIR": str(self.own / "long-term"), "HISTORY_BACKUP_RETENTION_COUNT": "15",
                    "HISTORY_WEEKLY_BACKUP_RETENTION_COUNT": "1", "HISTORY_MONTHLY_BACKUP_RETENTION_COUNT": "1",
                }
                self.history(**limits)
                for day in range(-15, 0):
                    collect(day)
                broken = self.own / "history-20200101T000000Z.sqlite3"
                broken.write_bytes(b"cut short")
                os.utime(broken, (1577836800, 1577836800))
                # As after the clock was set back: these copies are older than the start of their own History.
                self.assert_said(False)
                aside = self.config.parent / f"aside-{remover}"
                self.own.rename(aside)
                self.lose()
                self.history(**limits)
                self.assert_said(False)
                shutil.rmtree(self.own, ignore_errors=True)
                aside.rename(self.own)
                old = {path: path.read_bytes() for path in self.own.rglob("*.sqlite3")}
                self.assertGreater(len(old), 15)
                if remover == "History":
                    for day in (1, 2, 9, 40):
                        collect(day)
                else:
                    self.nights(1, 2, 3, 4)
                self.assertEqual([path.name for path, content in old.items() if not path.exists() or path.read_bytes() != content], [])
                self.said = GONE
                self.assert_said(True, but=("main health",) if remover == "History" else ())  # It reads the scheduler's file.

    def test_restoring_or_starting_over_settles_it(self) -> None:
        for way in ("restore", "Admin", "command"):
            with self.subTest(way):
                if way != "restore":
                    self.setUp()
                self.history()
                self.nights(-3, -2)
                good = self.files()
                self.lose()
                self.nights(1)
                status, refused = self.admin("POST", "/api/admin/history/start-over", {"confirm": True})
                self.assertEqual(status, 409)
                self.assertIn("Start History first", refused["detail"])
                self.assertFalse(self.offered())
                self.assertIn("or start History for a new one", self.pages() and self.texts["Backups page"])
                self.history()
                self.nights(2)
                self.assert_said(True)
                self.assertEqual(self.admin("POST", "/api/admin/history/start-over", {})[0], 400)
                self.assert_said(True)
                with self.scheduler(2) as scheduler:
                    if way == "restore":
                        self.restore(self.archive.parents[1] / "local" / "full" / sorted(good["scheduler"])[-1])
                    elif way == "Admin":
                        self.assertEqual(self.admin("POST", "/api/admin/history/start-over", {"confirm": True})[0], 200)
                    else:
                        with patch("builtins.print"):
                            self.assertEqual(recovery.main(["acknowledge"], store=self.store), 0)
                    # A running scheduler notices within a minute, not at the next backup.
                    scheduler._monotonic = lambda: time.monotonic() + 61
                    scheduler.next_full_at = None
                    scheduler.tick()
                self.history(readings=0)
                self.said = ""
                self.assert_said(False)
                self.nights(3, 4)
                self.assert_said(False)
                for job, names in self.files().items():
                    self.assertFalse(names & good[job], f"{job}: the usual limits apply again")

    BLIND = {"BACKUP_ARCHIVE_STATUS_FILE": "", "SCHEDULED_BACKUP_STATUS_FILE": ""}
    START_OVER = ("POST", "/api/admin/history/start-over", {"confirm": True})

    def offered(self) -> bool:
        return self.admin("GET", "/api/admin/backups")[1]["can_start_over"]

    def test_the_one_shot_job_and_admin_say_it_without_a_scheduler(self) -> None:
        """History has an older Compose file and cannot see the status files."""
        self.has_scheduler = False
        self.history()
        self.nights(-3, -2, scheduler=False)
        good = self.files()["one-shot"]
        self.assert_said(False)
        self.assertFalse(self.offered())
        self.lose()
        self.history(readings=3, **self.BLIND)
        self.assertTrue(self.offered())  # before the next night, too
        self.nights(1, 2, 3, scheduler=False)
        self.assertLessEqual(good, self.files()["one-shot"])
        self.assert_said(True, date=self.start - timedelta(days=2), but=("main health", "History health", "History page"))
        with self.subTest("a backup that was moved away is not named"):
            newest = self.dest / sorted(good)[-1]
            newest.rename(self.dest.parent / newest.name)
            self.nights(4, scheduler=False)
            self.assert_said(
                True, date=self.start - timedelta(days=3), but=("main health", "History health", "History page"))
            (self.dest.parent / newest.name).rename(newest)
        with self.subTest("History says it as well once it can see the files"):
            self.history(readings=0)
            self.assert_said(True, but=("main health",))
        self.assertEqual(self.admin(*self.START_OVER)[0], 200)
        self.assertFalse(self.offered())
        self.nights(5, 6, scheduler=False)
        self.assert_said(False)
        self.assertFalse(self.files()["one-shot"] & good, "the usual limits apply again")

    def test_a_record_without_a_path_keeps_the_backups_but_is_no_proof(self) -> None:
        """What an older version remembered may be about another History."""
        self.has_scheduler = False
        for second_sign in (False, True):
            with self.subTest(second_sign=second_sign):
                if second_sign:
                    self.setUp()
                    self.has_scheduler = False
                store = self.history()
                self.nights(-3, -2, scheduler=False)
                remembered = self.oneshot.with_name("scheduled-files.json")
                payload = json.loads(remembered.read_text())
                for entry in payload["archives"].values():
                    entry.pop("history_database")
                remembered.write_text(json.dumps(payload))
                good = self.files()["one-shot"]
                if second_sign:
                    copy = store.create_backup(self.own, snapshot_label="2026-01-05T00:00:00+00:00", retention_count=2)
                    os.utime(copy, (1767571200, 1767571200))
                self.lose("history.db", "history.db-wal", "history.db-shm")
                self.history(readings=3)
                self.nights(1, 2, 3, scheduler=False)
                self.assertLessEqual(good, self.files()["one-shot"])
                self.assert_said(second_sign, date=self.start - timedelta(days=2) if second_sign else None,
                                 but=("main health",))

    def test_copies_of_a_history_without_readings_are_no_sign(self) -> None:
        """An older version, switched on but without a reading so far, already copied its empty database."""
        store = HistoryStore(str(self.db))
        store.create_backup(self.own, snapshot_label="2026-01-05T00:00:00+00:00", retention_count=2)
        self.history(readings=0)
        self.assert_said(False)

    def test_starting_over_never_touches_a_pause_for_damage(self) -> None:
        self.history()
        self.nights(-2)
        for lost in (False, True):
            with self.subTest(lost=lost):
                if lost:
                    self.lose()
                    self.history()
                self.store.record_collection_pause(self.start)
                before = self.db.read_bytes(), sorted(self.db.parent.iterdir())
                status, refused = self.admin(*self.START_OVER)
                self.assertEqual(status, 409)
                self.assertIn("paused because its database was damaged", refused["detail"])
                self.assertTrue(self.store.read_collection_pause()[0])
                self.assertEqual((self.db.read_bytes(), sorted(self.db.parent.iterdir())), before)
                self.assertFalse(self.offered())
        self.assertIn("can't start over while History is paused", self.pages() and self.texts["Backups page"])
        self.store.clear_collection_pause()
        marker = activation_pending_path(self.db)
        marker.write_text("{}")
        self.assertIn("interrupted", self.admin(*self.START_OVER)[1]["detail"])
        marker.unlink()
        self.assertIs(self.store.quarantine_recovery_status()["history_recovery_required"], True)
        self.assertEqual(self.admin(*self.START_OVER)[0], 200)

    def test_a_lost_segmented_history_starts_over_only_where_it_works_afterwards(self) -> None:
        folder = self.db.parent / "segments"
        segmented = {"HISTORY_SEGMENT_CATALOG_PATH": str(folder / "catalog.json")}
        for way in ("restore", "turn it off", "only history.db is gone"):
            with self.subTest(way):
                if way != "restore":
                    self.setUp()
                    folder = self.db.parent / "segments"
                    segmented = {"HISTORY_SEGMENT_CATALOG_PATH": str(folder / "catalog.json")}
                self.history()
                with closing(sqlite3.connect(self.db)) as history:
                    history.execute("PRAGMA journal_mode=DELETE")
                migrate_segmented_history(
                    source=self.db, segments_directory=folder, cutoff="2025-06-01T00:00:00+00:00", key_id="k", apply=True)
                self.enterContext(patch.dict(os.environ, segmented))
                self.history()
                self.nights(-3, -2)
                good = self.files()
                if way == "only history.db is gone":
                    self.lose("history.db", "history.db-wal", "history.db-shm")
                    self.history()
                    self.nights(1)
                    self.assert_said(True)
                    self.assertTrue(self.offered())
                    self.assertEqual(self.admin(*self.START_OVER)[0], 200)
                else:
                    self.lose()
                    self.history()
                    self.nights(1, works=False)
                    self.assert_said(True, date=self.start - timedelta(days=2))
                    for place, text in self.texts.items():
                        self.assertIn("first turn segmented History off", text, place)
                    self.assertFalse(self.offered())
                    status, refused = self.admin(*self.START_OVER)
                    self.assertEqual(status, 409)
                    self.assertIn("HISTORY_SEGMENT_CATALOG_PATH", refused["detail"])
                    with patch("sys.stderr"):
                        self.assertEqual(recovery.main(["acknowledge"], store=self.store), recovery.EXIT_REFUSED)
                    self.assert_said(True)
                if way == "restore":
                    self.restore(self.archive.parents[1] / "local" / "full" / sorted(good["scheduler"])[-1])
                elif way == "turn it off":
                    os.environ.pop("HISTORY_SEGMENT_CATALOG_PATH")
                    self.history()
                    self.assert_said(True)
                    self.assertTrue(self.offered())
                    self.assertEqual(self.admin(*self.START_OVER)[0], 200)
                self.history()
                self.nights(3, 4)
                self.assert_said(False)
                for job, names in self.files().items():
                    self.assertFalse(names & good[job], f"{job}: full backups work, and the usual limits apply again")

    def test_asking_the_scheduler_for_its_health_does_not_swallow_a_loss(self) -> None:
        self.history()
        self.nights(-3, -2)
        status_file = Path(os.environ["BACKUP_ARCHIVE_STATUS_FILE"])
        with self.scheduler() as scheduler:
            scheduler.tick()
            self.lose()
            self.history()
            self.assertIn("lost_history", [finding.code for finding in scheduler.health_findings()])
            later = scheduler._monotonic() + 120
            scheduler._monotonic = lambda: later
            scheduler.next_full_at = None
            scheduler.tick()
            self.assertIsNotNone(json.loads(status_file.read_text())["lost_history"])

    def test_what_cannot_be_seen_is_not_called_fine(self) -> None:
        self.history()
        self.nights(-3, -2)
        with self.subTest("an unreadable database does not end the message"):
            self.lose()
            self.history()
            self.nights(1)
            content = self.db.read_bytes()
            self.db.write_bytes(b"")
            with self.scheduler(1) as scheduler:
                self.assertIsNotNone(scheduler._lost_history())
            self.has_scheduler = False
            self.assertIn("could not be read just now", self.admin("GET", "/api/admin/backups")[1]["problems"][-1])
            self.assertFalse(self.offered())
            self.has_scheduler = True
            self.db.write_bytes(content)
        with self.subTest("the folder was emptied while History ran on"):
            self.db.unlink()
            with closing(sqlite3.connect(self.db)) as history:
                history.execute("PRAGMA journal_mode=WAL")
            self.assertFalse(self.offered())
            self.assertIn("Start History first", self.admin(*self.START_OVER)[1]["detail"])
            self.assertIn(GONE, self.admin("GET", "/api/admin/backups")[1]["problems"][-1])
            self.db.write_bytes(content)
        with self.subTest("backups that failed their check are named as such"):
            with self.scheduler(1) as scheduler:
                for record in scheduler.catalog.list(backup_class="full"):
                    scheduler.catalog.mark_unverified(record.artifact_id)
                scheduler._write_status()
            self.pages()
            for place in ("Backups page", "main health"):
                self.assertIn("run Verify on it", self.texts[place])

    def test_a_start_that_waits_for_the_folder_still_sees_the_loss(self) -> None:
        """The first try made the database and then found the folder locked (#2099)."""
        self.history()
        self.nights(-2)
        self.lose()
        locked = HistoryStore._locked_write_connection
        tries = []

        def busy_at_first(store, **options):
            tries.append(store.file_path.exists())
            if len(tries) <= 3:
                raise HistoryWriteLockBusy("locked")
            return locked(store, **options)

        get_history_settings.cache_clear()
        with patch.object(HistoryStore, "_locked_write_connection", busy_at_first):
            self.settings, self.store = history_main.open_history_runtime(attempts=1, sleep=lambda _seconds: None)
        get_history_settings.cache_clear()
        self.assertGreater(len(tries), 3)
        self.read()
        self.nights(1)
        self.assert_said(True, date=self.start - timedelta(days=2))

    def test_an_unavailable_backup_status_and_a_lost_history_are_both_reported(self) -> None:
        self.history()
        self.nights(-2)
        self.lose()
        self.history()
        self.nights(1)
        for damaged in (False, True):
            with self.subTest("one-shot status missing" if not damaged else "scheduler status incomplete"):
                if damaged:
                    payload = json.loads(self.archive.read_text())
                    payload["targets"] = {"nas": "unreadable"}
                    self.archive.write_text(json.dumps(payload))
                self.oneshot.unlink(missing_ok=True)
                problems = backup_archive_problems(self.archive)
                expected = "Backup archive report" if damaged else "Scheduled full backup report"
                self.assertIn(expected, problems[0])
                self.assertIn(GONE, problems[-1])

    def test_starting_over_keeps_the_failed_disks_of_the_new_history(self) -> None:
        self.history()
        self.nights(-2)
        self.lose()
        store = self.history()
        failed = FailedDisk((("primary", "enc1", 1),), "2026-01-05T00:00:00+00:00", serial="SYNTHETIC-1")
        with store._locked_write_connection() as connection, connection:
            FailedDiskMemory._save(connection, [failed])
        self.nights(1)
        self.assert_said(True)
        self.assertEqual(self.admin(*self.START_OVER)[0], 200)
        self.nights(2)
        self.assert_said(False)
        memory = FailedDiskMemory(store)
        memory.load()
        self.assertEqual(memory.disks, [failed])

    def test_a_set_aside_database_keeps_its_own_words(self) -> None:
        self.history()
        self.nights(-2)
        content = self.db.read_bytes()
        self.lose()
        self.db.write_bytes(content[:100] + b"\xff" * 100 + content[200:])
        self.history()
        self.nights(1)
        self.assert_said(False)
        self.assertEqual(self.texts["History health"], "Earlier history was quarantined; recovery is required.")
        self.assertEqual(self.admin("POST", "/api/admin/history/start-over", {"confirm": True})[0], 409)

    def test_looking_at_a_live_database_leaves_nothing_beside_it(self) -> None:
        self.history()
        before = sorted(self.db.parent.iterdir())
        self.assertEqual(lost_history.live_history(self.store).kind, "fine")
        self.assertEqual(sorted(self.db.parent.iterdir()), before)

    def test_uncounted_full_marks_history_absent_at_first_write_and_keeps_retention_waiting(self) -> None:
        from history_service.scheduled_backup import read_scheduled_backup_status

        writes: list[list[str]] = []
        real_write = ScheduledBackupRunner._write_status

        def spy_write(runner: ScheduledBackupRunner, status: dict[str, object]) -> None:
            if runner.status_file == self.oneshot and status.get("last_success_at"):
                writes.append(list(status["last_absent_groups"]))
            real_write(runner, status)

        def run_both(day: float) -> tuple[list[list[str]], list[list[str]]]:
            writes.clear()
            with patch.object(ScheduledBackupRunner, "_write_status", spy_write), self.scheduler(day) as job:
                job.run_now("full")
            sched_writes = list(writes)
            writes.clear()
            with patch.object(ScheduledBackupRunner, "_write_status", spy_write):
                self.nights(day, scheduler=False)
            return sched_writes, list(writes)

        # Healthy baseline: History counts in both jobs.
        self.history()
        sw, ow = run_both(-2)
        self.assertTrue(sw and all("history_db" not in g for g in sw), sw)
        self.assertTrue(ow and all("history_db" not in g for g in ow), ow)

        # Case 1: Quarantined, lost, and blind-another-history -> both jobs list history_db in every status write.
        self.store.record_quarantine_recovery(self.start - timedelta(days=1))
        for label, day in (("quarantined", 0.5), ("lost", 1), ("blind-another-history", 2)):
            if label == "lost":
                self.lose()
                self.history()
            elif label == "blind-another-history":
                self.lose()
                with patch.dict(os.environ, BACKUP_ARCHIVE_STATUS_FILE="", SCHEDULED_BACKUP_STATUS_FILE=""):
                    self.history()
                get_history_settings.cache_clear()
                self.settings = get_history_settings()
                self.assertIs(self.store.quarantine_recovery_status()["history_recovery_required"], False)
            sw, ow = run_both(day)
            with self.subTest(case=label):
                self.assertTrue(sw and all("history_db" in g for g in sw), sw)
                self.assertTrue(ow and all("history_db" in g for g in ow), ow)
                status = read_scheduled_backup_status(self.oneshot)
                assert status is not None
                self.assertIn("history_db", status["last_absent_groups"])
                collector = HistoryCollector(self.settings, self.store)
                now = self.start + timedelta(days=day, minutes=5)
                self.assertIsNone(collector._scheduled_full_backup_at(now, max_age=timedelta(days=7)))

        # After Start over, the next FULL counts again and retention gets a backup timestamp.
        self.assertEqual(self.admin(*self.START_OVER)[0], 200)
        sw, ow = run_both(4)
        self.assertTrue(sw and all("history_db" not in g for g in sw), sw)
        self.assertTrue(ow and all("history_db" not in g for g in ow), ow)
        collector = HistoryCollector(self.settings, self.store)
        self.assertIsNotNone(collector._scheduled_full_backup_at(self.start + timedelta(days=4, minutes=5), max_age=timedelta(days=7)))
        self.assertEqual(backup_archive_problems(self.archive), [])

        # After Restore over a lost History, the next FULL also counts again.
        good_bundle = sorted((self.archive.parents[1] / "local" / "full").glob("jbod-*"))[-1]
        saved = self.config.parent / "saved-full.tar.zst.enc"
        shutil.copy(good_bundle, saved)
        self.lose()
        self.history()
        self.restore(saved)
        self.history(readings=0)
        sw, ow = run_both(5)
        self.assertTrue(sw and all("history_db" not in g for g in sw), sw)
        self.assertTrue(ow and all("history_db" not in g for g in ow), ow)

    def test_running_history_reports_lost_history_when_backup_status_appears_without_restart(self) -> None:
        from admin_service.services import runtime_health

        # Start History blindly (before backup status files exist), then write an earlier backup record.
        self.history()
        self.nights(-2)
        self.lose()
        archive_bytes = self.archive.read_bytes()
        oneshot_files = self.oneshot.with_name(f"{self.oneshot.stem}-files.json")
        oneshot_files_bytes = oneshot_files.read_bytes()
        self.archive.unlink()
        oneshot_files.unlink()
        self.oneshot.unlink(missing_ok=True)

        # Running History starts with no sign of the earlier one -> ok, no false alarm.
        self.history()
        self.assertIs(self.store.quarantine_recovery_status()["history_recovery_required"], False)
        collector = HistoryCollector(self.settings, self.store)

        def check_live() -> tuple[dict[str, object], str, str]:
            with patch.multiple(
                history_main, settings=self.settings, store=self.store, collector=collector, startup_failure_reason=None
            ):
                health = json.loads(asyncio.run(history_main.healthz()).body)
                page = asgi_call(history_main.app, "GET", "/")[1].decode()
            probe_result = {"status": "degraded", "problem": health["detail"]} if health["status"] == "degraded" else {"status": "up"}
            with patch.object(runtime_health, "_probe", return_value=probe_result):
                card = runtime_health.with_history_problem("Health check passed.", "http://127.0.0.1:8001/livez", 1.0)
            return health, page, card

        health, page, card = check_live()
        self.assertEqual(health["status"], "ok")
        self.assertIn('id="history-lost-notice" class="collector-banner" role="status" aria-live="polite" hidden>', page)
        self.assertEqual(card, "Health check passed.")

        for source, restore_status in (
            ("scheduler", lambda: (self.archive.write_bytes(archive_bytes), self.archive.chmod(0o640))),
            ("one-shot", lambda: (oneshot_files.write_bytes(oneshot_files_bytes), oneshot_files.chmod(0o640))),
        ):
            with self.subTest(source=source):
                self.archive.unlink(missing_ok=True)
                oneshot_files.unlink(missing_ok=True)
                restore_status()
                # Without restarting History, /healthz, the page, and Admin's card immediately report the loss.
                health, page, card = check_live()
                self.assertEqual(health["status"], "degraded")
                self.assertIn(GONE, health["detail"])
                self.assertTrue(health["collector"]["history_recovery_required"])
                self.assertIn(GONE, health["collector"]["history_lost_notice"])
                banner = page.split('id="history-lost-notice"')[1].split("</div>")[0]
                self.assertNotIn(" hidden>", banner)
                self.assertIn(GONE, banner)
                self.assertIn("yes, the earlier history is gone", page)
                self.assertIn(f"History reports a problem: {GONE}", card)

        # Start over clears the notice on the running History without a restart.
        self.assertEqual(self.admin(*self.START_OVER)[0], 200)
        health, page, card = check_live()
        self.assertEqual(health["status"], "ok")
        self.assertIn('id="history-lost-notice" class="collector-banner" role="status" aria-live="polite" hidden>', page)
        self.assertEqual(card, "Health check passed.")


if __name__ == "__main__":
    unittest.main()
