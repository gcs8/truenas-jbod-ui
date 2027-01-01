"""The saved details of backups stay bounded and never run ahead of the disk (#2045)."""

from __future__ import annotations

import json
import os
import signal
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

from history_service import work_folders
from history_service.backup_scheduler import service
from tests import test_backup_integration as fixtures

BEFORE_REPLACEMENT = ("temp_open", "json_partial", "file_fsync", "replace")
AFTER_REPLACEMENT = ("replace_ack_lost", "directory_open", "directory_fsync")


class BackupDetailsTests(fixtures.SchedulerTestBase):
    metadata_save_fault = fixtures.SchedulerPreservationTests.metadata_save_fault

    def start(self):
        return self.make({"full": {"enabled": True, "local_keep": 2, "remote_keep": 2}, "targets": [fixtures.TARGET]})

    def night(self, scheduler):
        self.now += timedelta(days=1)
        return scheduler.run_now("full")

    def saved(self, scheduler) -> dict:
        path = scheduler._meta_path
        return json.loads(path.read_text()) if path.exists() else {}

    def test_churn_at_a_small_limit_keeps_only_live_details(self) -> None:
        scheduler = self.start()
        for _ in range(3):
            self.night(scheduler)
        limit = scheduler._meta_path.stat().st_size * 2
        with mock.patch.object(service, "MAX_ARTIFACT_META_BYTES", limit):
            for _ in range(12):
                scheduler.verify(self.night(scheduler).artifact_id)
            live = {record.artifact_id for record in scheduler.catalog.list()}
            self.assertEqual(set(self.saved(scheduler)), live)
            self.assertEqual(len(live), 4)

    def test_details_left_by_deleted_copies_make_room_and_recovery_intents_stay(self) -> None:
        scheduler = fixtures.SchedulerPreservationTests.real_scheduler(self).service
        record = self.night(scheduler)
        intent = {"publication": {
            **{key: 1 for key in ("size", "device", "inode", "parent_device", "parent_inode")},
            "backup_class": "full", "name": "full/interrupted.7z", "created_at": self.now.isoformat(),
            "sha256": "0" * 64, "change_ids": [],
        }}
        # A crash after a deletion, or an earlier release, leaves details nobody needs.
        left = {f"deleted-{number:04d}": {"groups": ["config_file"]} for number in range(200)}
        scheduler._save_meta({**scheduler._meta, **left, "interrupted": intent})
        limit = scheduler._meta_path.stat().st_size + 10
        with mock.patch.object(service, "MAX_ARTIFACT_META_BYTES", limit):
            newer = self.night(scheduler)
        saved = self.saved(scheduler)
        self.assertEqual(saved.pop("interrupted"), intent)
        self.assertEqual(set(saved), {newer.artifact_id})
        self.assertIsNone(scheduler.catalog.get(record.artifact_id))

    def test_a_failed_save_never_shows_what_a_restart_would_lose(self) -> None:
        for step in ("local", "remote", "verify"):
            for seam in (*BEFORE_REPLACEMENT, *AFTER_REPLACEMENT):
                with self.subTest(step=step, seam=seam):
                    self.fail_one_save(step, seam)

    def fail_one_save(self, step: str, seam: str) -> None:
        scheduler = self.start()
        before = self.saved(scheduler)
        self.enterContext(mock.patch.object(scheduler, "_load_meta", side_effect=OSError("read failed")))
        if step == "local":
            with self.metadata_save_fault(scheduler, seam), self.assertRaises(OSError):
                self.night(scheduler)
        elif step == "remote":
            real = scheduler._catalog_remote

            def failing(*args, **kwargs):
                with self.metadata_save_fault(scheduler, seam):
                    real(*args, **kwargs)

            with mock.patch.object(scheduler, "_catalog_remote", failing), \
                    mock.patch.object(scheduler, "_clean_up_after_backup"):
                self.night(scheduler)
            self.assertFalse(scheduler.library()["targets"][0]["last_run"]["ok"])
        else:
            record = self.night(scheduler)
            before = self.saved(scheduler)
            with self.metadata_save_fault(scheduler, seam), self.assertRaises(OSError):
                scheduler.verify(record.artifact_id)
        shown = scheduler._metadata_snapshot()
        self.assertEqual(shown, self.saved(scheduler))
        if step != "remote":
            self.assertEqual(shown != before, seam in AFTER_REPLACEMENT)
        # The copy itself is catalogued, so clean-up goes on counting it.
        self.assertTrue(all(record.contents for record in scheduler.catalog.list()))
        scheduler.close()
        self.night(self.start())  # later runs still save

    def test_rechecking_an_older_full_does_not_publish_unsaved_history_details(self) -> None:
        fixture = fixtures.SchedulerPreservationTests.real_scheduler(self)
        scheduler = fixture.service
        record = self.night(scheduler)
        earlier = self.saved(scheduler)
        earlier[record.artifact_id].pop("history_checked")
        scheduler._save_meta(earlier)
        fixture.producer.preflight_scheduled_bundle_file.return_value["history_started_at"] = self.now.isoformat()
        runner = scheduler._runner("full", before_publish=mock.Mock())
        with mock.patch.object(scheduler, "_load_meta", side_effect=OSError("read failed")), \
                self.metadata_save_fault(scheduler, "replace"), self.assertRaises(OSError):
            scheduler._check_claimed_history(runner)
        self.assertEqual(scheduler._metadata_snapshot(), self.saved(scheduler))

    def test_leftovers_on_a_target_are_looked_for_after_the_local_backup_is_recorded(self) -> None:
        # A network folder can hang. The local backup must be done by then.
        with tempfile.TemporaryDirectory() as directory:
            target = {**fixtures.TARGET, "root": directory}
            scheduler = fixtures.SchedulerPreservationTests.real_scheduler(self, [target]).service
            seen = []

            def look(folder, **_options):
                seen.append((str(folder).startswith(os.path.realpath(directory)), bool(scheduler._status["classes"].get("full"))))
                return 0, 0

            with mock.patch.object(service.work_folders, "remove_abandoned_backups", look):
                self.night(scheduler)
        self.assertEqual(seen, [(False, False)] * 2 + [(True, True)] * 2)

    def test_a_restart_removes_only_the_file_of_a_scheduler_that_was_killed(self) -> None:
        folder = self._paths.local_dir / "full"
        folder.mkdir(parents=True, mode=0o700)
        archive = "jbod-scheduled-backup-20260923T120000Z-1234abcd.tar.zst.enc"
        others = {folder / archive, folder / f".{archive}.{'a' * 32}.tmp"}  # finished, and the one-shot job's
        for path in others:
            path.write_bytes(b"synthetic")

        def restart() -> set:
            fixtures.SchedulerPreservationTests.real_scheduler(self).service.close()
            return {path for path in folder.iterdir() if "jbod-" in path.name}

        ready, tell = os.pipe()
        child = os.fork()
        if child == 0:
            def stop(_source, target, **_options):
                target.write(b"partial")
                target.flush()
                os.write(tell, b"x")
                signal.pause()

            try:
                with mock.patch("history_service.scheduled_backup.shutil.copyfileobj", stop):
                    fixtures.SchedulerPreservationTests.real_scheduler(self).service.run_now("full")
            finally:
                os._exit(1)
        os.close(tell)
        try:
            self.assertEqual(os.read(ready, 1), b"x")
            self.assertEqual(len(restart() - others), 1, "the writer still runs")
        finally:
            os.kill(child, signal.SIGKILL)
            os.waitpid(child, 0)
            os.close(ready)
        self.assertEqual(restart(), others)

    def test_only_the_same_container_counts_as_restarted(self) -> None:
        note, archive = self.root / "note.json", self.root / "finished.7z"
        archive.write_bytes(b"finished")
        note.symlink_to(archive)
        writer = {"boot": "b", "pids": "pid:[1]", "pid": 1, "started": 50, "container": ["c" * 64, "/layers/1"]}
        with mock.patch.object(work_folders, "_this_process", lambda: writer):
            work_folders.note_writer(note, "file")
        self.assertEqual(archive.read_bytes(), b"finished")
        for change, ended in (
            ({"pids": "pid:[2]"}, True),
            ({"boot": "a restored copy of this machine", "pids": "pid:[2]"}, False),
            ({"pids": "pid:[2]", "container": ["d" * 64, "/layers/1"]}, False),  # another Docker on this system
            ({"pids": "pid:[2]", "container": ["c" * 64, "/layers/2"]}, False),  # shares the network
        ):
            with self.subTest(change), mock.patch.object(work_folders, "_this_process", lambda now=writer | change: now):
                self.assertEqual(work_folders.file_of_ended_writer(note), "file" if ended else None)


class UnfinishedRunTests(fixtures.SchedulerTestBase):
    """A run that fails or meets another one leaves nothing for a restart to settle (#2007)."""

    def test_failed_run_settles_its_own_publication_without_a_restart(self):
        scheduler = fixtures.SchedulerPreservationTests.real_scheduler(self).service
        full = self._paths.local_dir / "full"

        # The disk fills up just before the file gets its final name: nothing was saved.
        with mock.patch("history_service.scheduled_backup.os.link", side_effect=OSError(28, "No space left on device")):
            with self.assertRaisesRegex(OSError, "No space left"):
                scheduler.run_now("full")
        library = scheduler.library()
        self.assertEqual((library["artifacts"], library["detail"]), ([], None))
        self.assertEqual(list(full.glob("*.tar.zst.enc*")), [])

        # Saved, but not catalogued: the copy is real, so it is listed, kept and can be verified.
        self.now += timedelta(hours=1)
        add, failures = scheduler.catalog.add, [OSError("synthetic catalog failure")]

        def fail_once(record, **kwargs):
            if failures:
                raise failures.pop()
            return add(record, **kwargs)

        with mock.patch.object(scheduler.catalog, "add", side_effect=fail_once):
            with self.assertRaisesRegex(OSError, "catalog failure"):
                scheduler.run_now("full")
        library = scheduler.library()
        self.assertEqual((len(library["artifacts"]), library["detail"]), (1, None))
        record = scheduler.catalog.list()[0]
        self.assertTrue(record.preserved and not record.verified)
        self.assertTrue(scheduler.verify(record.artifact_id)["ok"])
        self.assertIs(scheduler._status["classes"]["full"]["ok"], False)

    def test_next_run_settles_a_publication_the_full_disk_left_behind(self):
        scheduler = fixtures.SchedulerPreservationTests.real_scheduler(self).service
        save, disk_full = scheduler._save_meta, []

        def link(*_args, **_kwargs):
            disk_full.append(True)
            raise OSError(28, "No space left on device")

        def save_meta(metadata):
            if disk_full:
                raise OSError(28, "No space left on device")
            save(metadata)

        with mock.patch.object(scheduler, "_save_meta", side_effect=save_meta):
            with mock.patch("history_service.scheduled_backup.os.link", side_effect=link), self.assertRaises(OSError):
                scheduler.run_now("full")
            self.assertEqual(len(scheduler._pending_publications()), 1)
        self.now += timedelta(hours=1)
        record = scheduler.run_now("full")
        library = scheduler.library()
        self.assertEqual(([a["id"] for a in library["artifacts"]], library["detail"]), ([record.artifact_id], None))

    def test_manual_config_run_during_an_automatic_one_still_makes_a_backup(self) -> None:
        scheduler = self.make({"config": {"enabled": True, "debounce_seconds": 1, "max_delay_seconds": 10}})
        scheduler.journal.append("system.save", "s1")
        scheduler.coalescer.poll()
        self.mono[0] += 20
        recorded = []

        def snapshot():
            # The automatic run has started, but does not hold the job yet.
            if not recorded:
                recorded.append(None)
                scheduler.start_run("config").join(10)
                recorded[0] = scheduler._status["classes"].get("config")
            return self.snapshot

        with mock.patch.object(scheduler.coalescer, "_snapshot_config", side_effect=snapshot):
            scheduler.tick()
        self.assertTrue(recorded[0] and recorded[0]["ok"], recorded)
        self.assertEqual(scheduler.journal.pending(), [])


if __name__ == "__main__":
    unittest.main()
