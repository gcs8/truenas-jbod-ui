"""The saved details of backups stay bounded and never run ahead of the disk (#2045)."""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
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

    def _spawn_writer(self, mode: str, *, lock_target: Path | None = None) -> subprocess.Popen[str]:
        script = (
            "import fcntl,os,shutil,sys,tempfile\n"
            "from datetime import datetime,timezone\n"
            "from pathlib import Path\n"
            "from unittest.mock import Mock\n"
            "mode,root_s=sys.argv[1:3]\n"
            "root=Path(root_s)\n"
            "if mode=='file_lock':\n"
            " t=Path(sys.argv[3])\n"
            " fd=os.open(t,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)\n"
            " os.write(fd,b'held-by-live-writer');os.fsync(fd)\n"
            " fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)\n"
            " print(t.name,flush=True);sys.stdin.read();os.close(fd);raise SystemExit(0)\n"
            "from history_service.backup_archive.policy import policy_from_section\n"
            "from history_service.backup_scheduler.service import BackupScheduler,SchedulerPaths\n"
            "from history_service.scheduled_backup import ScheduledBackupRunner\n"
            "from history_service.scheduled_rotation import OneShotRotation\n"
            "from history_service.system_backup import FileBackupArtifact\n"
            "p=Mock()\n"
            "def exp(**_):\n"
            " w=Path(tempfile.mkdtemp(dir=root));s=w/'synthetic.tar.zst.enc'\n"
            " s.write_bytes(b'synthetic-full-backup-bytes'*256)\n"
            " return FileBackupArtifact(s.name,s,'application/octet-stream',{'schema_version':1},w)\n"
            "p.export_scheduled_bundle_to_file.side_effect=exp\n"
            "p.preflight_scheduled_bundle_file.return_value={'absent_groups':[],'contents':['config_file','history_db'],'sha256':'0'*64}\n"
            "real_copy=shutil.copyfileobj\n"
            "def paused(src,dst,length=0):\n"
            " c=src.read(4096)\n"
            " if c: dst.write(c);dst.flush()\n"
            " print('ready',flush=True);sys.stdin.read()\n"
            " return real_copy(src,dst,length)\n"
            "shutil.copyfileobj=paused\n"
            "now=lambda: datetime(2027,1,1,12,0,tzinfo=timezone.utc)\n"
            "if mode=='scheduler':\n"
            " pol=policy_from_section({'full':{'enabled':True,'local_keep':2,'remote_keep':1},'targets':[]},source='synthetic',environ={})\n"
            " s=BackupScheduler(pol,p,SchedulerPaths(local_dir=root/'local',state_dir=root/'state',"
            "journal_path=root/'journal'/'config-changes.jsonl',status_file=root/'status'/'backup-archive.json',"
            "passphrase_file=root/'passphrase',runner_status_dir=root/'status'),"
            "app_gid=os.getegid(),config_groups=['config_file'],full_groups=['config_file','history_db'],snapshot_config=lambda:{},clock=now)\n"
            " try: s.run_now('full')\n"
            " finally: s.close()\n"
            "else:\n"
            " ScheduledBackupRunner(p,destination_dir=root/'local'/'full',status_file=root/'status'/'scheduled-backup.json',"
            "passphrase_file=root/'passphrase',included_groups=['config_file','history_db'],retention_count=2,"
            "app_gid=os.getegid(),clock=now,rotation=OneShotRotation).run_once()\n"
        )
        args = [sys.executable, "-c", script, mode, str(self.root)]
        if lock_target is not None:
            args.append(str(lock_target))
        env = {**os.environ, "PYTHONPATH": str(fixtures.REPO_ROOT)}
        return subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)

    def _wait_line(self, proc: subprocess.Popen[str]) -> str:
        assert proc.stdout is not None
        ready, _, _ = select.select([proc.stdout], [], [], 15.0)
        if not ready:
            proc.kill()
            proc.wait(timeout=5)
            self.fail("timed out waiting for writer process")
        line = proc.stdout.readline().strip()
        if not line:
            _, err = proc.communicate(timeout=5)
            self.fail(f"writer exited early ({proc.returncode}): {err!r}")
        return line

    def test_killed_full_backup_unfinished_file_is_removed_at_next_start(self) -> None:
        self._paths.passphrase_file.write_text("synthetic-test-passphrase\n", encoding="utf-8")
        self._paths.passphrase_file.chmod(0o600)
        full_dir = self._paths.local_dir / "full"
        full_dir.mkdir(parents=True, mode=0o700)
        finished = full_dir / "jbod-scheduled-backup-20261231T000000Z-1234abcd.tar.zst.enc"
        finished.write_bytes(b"existing-finished-backup")
        finished.chmod(0o600)
        with self._spawn_writer("scheduler") as proc:
            try:
                self._wait_line(proc)
                in_flight = [p for p in full_dir.iterdir() if p.name.endswith(".job.tmp")]
                self.assertEqual(len(in_flight), 1)
                self.assertGreater(in_flight[0].stat().st_size, 0)
                proc.kill()
                proc.wait(timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
        self.assertTrue(in_flight[0].exists())
        restarted = fixtures.SchedulerPreservationTests.real_scheduler(self).service
        self.assertEqual([p.name for p in full_dir.iterdir() if p.name.endswith(".tmp")], [])
        self.assertEqual(finished.read_bytes(), b"existing-finished-backup")
        record = restarted.run_now("full")
        self.assertTrue((self._paths.local_dir / record.name).is_file())

    def test_live_writer_and_unproved_unfinished_files_are_kept(self) -> None:
        self._paths.passphrase_file.write_text("synthetic-test-passphrase\n", encoding="utf-8")
        self._paths.passphrase_file.chmod(0o600)
        full_dir = self._paths.local_dir / "full"
        full_dir.mkdir(parents=True, mode=0o700)
        with self._spawn_writer("one_shot") as proc:
            try:
                self._wait_line(proc)
                in_flight = [p for p in full_dir.iterdir() if p.name.endswith(".job.tmp")]
                self.assertEqual(len(in_flight), 1)
                with self.assertLogs(work_folders.logger, level="INFO") as logs:
                    scheduler = fixtures.SchedulerPreservationTests.real_scheduler(self).service
                self.assertTrue(in_flight[0].exists())
                self.assertTrue(logs.output)
                scheduler.close()
                _, err = proc.communicate(input="", timeout=15)
                self.assertEqual(proc.returncode, 0, f"one-shot writer failed: {err!r}")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
        self.assertEqual([p.name for p in full_dir.iterdir() if p.name.endswith(".tmp")], [])
        finished = next(p for p in full_dir.iterdir() if p.name.startswith("jbod-scheduled-backup-"))

        held_path = full_dir / f".jbod-scheduled-backup-20270101T120000Z-aaaa1111.tar.zst.enc.{'a' * 32}.job.tmp"
        with self._spawn_writer("file_lock", lock_target=held_path) as holder:
            try:
                self._wait_line(holder)
                with self.assertLogs(work_folders.logger, level="INFO") as logs:
                    scheduler = fixtures.SchedulerPreservationTests.real_scheduler(self).service
                self.assertEqual(held_path.read_bytes(), b"held-by-live-writer")
                self.assertTrue(logs.output)
                scheduler.close()
                holder.communicate(input="", timeout=10)
                held_path.unlink(missing_ok=True)
            finally:
                if holder.poll() is None:
                    holder.kill()
                    holder.wait(timeout=5)

        outside = self.root / "outside"
        outside.mkdir(mode=0o700)
        outside_file = outside / "keep-me.bin"
        outside_file.write_bytes(b"outside-data")
        unproved = full_dir / f".jbod-scheduled-backup-20270101T120000Z-bbbb2222.tar.zst.enc.{'b' * 32}.tmp"
        unproved.write_bytes(b"unproved")
        unproved.chmod(0o600)
        shared_mode = full_dir / f".jbod-scheduled-backup-20270101T120000Z-cccc3333.tar.zst.enc.{'c' * 32}.job.tmp"
        shared_mode.write_bytes(b"shared")
        shared_mode.chmod(0o640)
        hard_linked = full_dir / f".jbod-scheduled-backup-20270101T120000Z-dddd4444.tar.zst.enc.{'d' * 32}.job.tmp"
        os.link(finished, hard_linked)
        sym_leaf = full_dir / f".jbod-scheduled-backup-20270101T120000Z-eeee5555.tar.zst.enc.{'e' * 32}.job.tmp"
        sym_leaf.symlink_to(outside_file)
        with self.assertLogs(work_folders.logger, level="WARNING") as logs:
            scheduler = fixtures.SchedulerPreservationTests.real_scheduler(self).service
        scheduler.close()
        for path in (unproved, shared_mode, hard_linked):
            self.assertTrue(path.exists(), path)
        self.assertTrue(sym_leaf.is_symlink())
        self.assertEqual(outside_file.read_bytes(), b"outside-data")
        self.assertGreaterEqual(len(logs.output), 4)

        outside_tmp = outside / f".jbod-scheduled-backup-20270101T120000Z-ffff6666.tar.zst.enc.{'f' * 32}.job.tmp"
        outside_tmp.write_bytes(b"outside-tmp")
        outside_tmp.chmod(0o600)
        link_folder = self.root / "linked-full"
        link_folder.symlink_to(outside)
        with self.assertLogs(work_folders.logger, level="WARNING") as logs:
            self.assertEqual(work_folders.remove_abandoned_backups(link_folder), (0, 0))
        self.assertTrue(outside_tmp.exists())
        self.assertTrue(logs.output)


if __name__ == "__main__":
    unittest.main()
