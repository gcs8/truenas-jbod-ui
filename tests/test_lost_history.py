"""An empty History folder on an installation that has used History (#2059).

The real History start, the real backup jobs and a real restore, with made-up
readings in temporary folders. A night is one FULL in the scheduler and one run of
the one-shot job. Nights before the loss have dates in the past, later ones in the
future, so that a new database is created between them.
"""

from __future__ import annotations

import asyncio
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
from unittest.mock import patch

from admin_service import main as admin_main
from admin_service import route_support, routes as admin_routes
from app.services.backup_health import backup_archive_problems
from history_service import lost_history, recovery, scheduled_backup_main
from history_service import main as history_main
from history_service.backup_archive.policy import load_backup_policy
from history_service.backup_scheduler.main import build_scheduler
from history_service.collector import HistoryCollector
from history_service.config import get_history_settings
from history_service.scheduled_backup import ScheduledBackupRunner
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

    def nights(self, *days: float, one_shot: bool = True) -> None:
        for day in days:
            with self.scheduler(day) as scheduler:
                scheduler.run_now("full")
            if one_shot:
                now = self.start + timedelta(days=day)
                with patch.object(ScheduledBackupRunner, "_now", lambda _self, now=now: now), patch.object(
                    scheduled_backup_main, "configure_service_logging"
                ), self.assertLogs(scheduled_backup_main.logger) as logs:
                    self.assertEqual(scheduled_backup_main.main(), 0)
                self.said = "\n".join(logs.output)

    def files(self) -> dict[str, set[str]]:
        folders = {"scheduler": self.archive.parents[1] / "local" / "full", "one-shot": self.dest}
        return {name: {p.name for p in folder.glob("jbod-*")} for name, folder in folders.items()}

    # -- what a person sees --

    def admin(self, method: str, path: str, body: object = None) -> tuple[int, dict]:
        """Admin's real route, over the real scheduler."""
        with self.scheduler() as scheduler:
            def request(*_args, **_options) -> SimpleNamespace:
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
                    but=() if aware else ("History health", "History page", "one-shot log"),
                )
                # Settings are still backed up.
                with self.scheduler(5) as scheduler:
                    self.assertIn("config_file", scheduler.run_now("config").contents)
                    self.assertIn("config_file", scheduler.catalog.list(backup_class="full")[-1].contents)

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

        with self.subTest("a second copy on another folder"):
            first = self.db
            self.history(HISTORY_SQLITE_PATH=str(first.parents[1] / "second" / "history.db"), HISTORY_BACKUP_DIR="",
                         SCHEDULED_BACKUP_STATUS_FILE="")
            self.assertIsNone(lost_history.known_loss(self.store, self.settings))
            self.assertIs(self.store.quarantine_recovery_status()["history_recovery_required"], False)

        with self.subTest("a restore to a new server"):
            self.setUp()
            self.history(readings=0)
            self.nights(1)
            self.restore(bundle)
            self.history(readings=1)
            self.nights(2, 3)
            self.assert_said(False)

    def restore(self, bundle: Path) -> None:
        SystemBackupService(get_history_settings(), HistoryStore(
            str(self.db), recover_unreadable_database=False, initialize=False,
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
            scheduler._save_meta()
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
            scheduler._save_meta()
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
        lost_history.start_over(store)
        store.create_backup(self.own, snapshot_label=(self.start + timedelta(days=20)).isoformat(), retention_count=2)
        self.assertEqual(len(list(self.own.glob("*.sqlite3"))), 2)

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


if __name__ == "__main__":
    unittest.main()
