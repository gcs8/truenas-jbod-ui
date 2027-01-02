"""A copy kept after an uncertain publication records the provider that took it (#1415).

When a filesystem target publishes the archive, reads it back and matches it,
but cannot confirm that the directory entry is durable, the scheduler keeps the
copy as preserved and unverified (#1288 follow-up). Its record must still say
which provider took the upload: the read-back presentation is read only from
that record, and a record that names no provider is presented as "provider
checksum or read-back" (#1288). Without the recorded provider, the preserved
copy would lose its truthful read-back presentation.

Synthetic local-directory targets in the temporary directory only; the failing
directory barrier is simulated, nothing leaves the test's temporary tree.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import unittest
from pathlib import Path

from history_service.backup_archive.transport import LocalDirectoryTarget

import tests.test_backup_integration as backup_fixtures

UNCERTAIN_REASON = "Remote publication has uncertain directory durability; verify before releasing preservation."


class UncertainBarrierTarget(LocalDirectoryTarget):
    """The real filesystem upload and read-back, with a directory barrier that fails."""

    @staticmethod
    def _fsync_dir(path) -> None:
        raise OSError(errno.EIO, "synthetic directory barrier failure")


class UncertainPublicationRecordsItsProviderTests(backup_fixtures.SchedulerTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.uncertain_targets: set[str] = {"nas"}

    def open_target(self, settings):
        @contextlib.contextmanager
        def opened():
            kind = UncertainBarrierTarget if settings.target_id in self.uncertain_targets else LocalDirectoryTarget
            yield kind(self.remote_root / settings.target_id)

        return opened()

    def _config(self, *, provider: str = "filesystem"):
        target = dict(backup_fixtures.TARGET)
        if provider == "s3":
            access, secret = self.root / "synthetic-access", self.root / "synthetic-secret"
            for path in (access, secret):
                path.write_text("synthetic-only")
                path.chmod(0o600)
            target.update(provider="s3", root="archive", bucket="synthetic",
                          access_key_id_file=str(access), secret_access_key_file=str(secret))
        return {"full": {"enabled": True}, "targets": [target]}

    def _uncertain_copy(self, scheduler):
        scheduler.run_now("full")
        (copy,) = scheduler.catalog.list(location="nas")
        return copy

    def _views(self, scheduler, artifact_id):
        """The copy as the scheduler, its HTTP list and its HTTP details present it."""

        from history_service.backup_scheduler.api import build_app

        app = build_app(scheduler)
        status, body = backup_fixtures.asgi_call(app, "GET", "/internal/backups")
        self.assertEqual(status, 200)
        listed = next(item for item in json.loads(body)["artifacts"] if item["id"] == artifact_id)
        status, body = backup_fixtures.asgi_call(app, "GET", f"/internal/backups/{artifact_id}")
        self.assertEqual(status, 200)
        library = next(item for item in scheduler.library()["artifacts"] if item["id"] == artifact_id)
        return {"library": library, "http list": listed, "http details": json.loads(body)}

    def _assert_presented(self, scheduler, artifact_id, *, verified, passed):
        for name, view in self._views(scheduler, artifact_id).items():
            with self.subTest(view=name):
                self.assertEqual(view["upload_check"], "readback")
                self.assertIs(view["verified"], verified)
                self.assertIs(view["preserved"], True)
                self.assertEqual(view["preserve_reason"], UNCERTAIN_REASON)
                if passed:
                    self.assertIs(view["last_verify"]["ok"], True)
                else:
                    self.assertIsNone(view["last_verify"])

    def test_the_preserved_copy_records_the_filesystem_provider_and_keeps_its_readback(self) -> None:
        scheduler = self.make(self._config())
        copy = self._uncertain_copy(scheduler)
        # The uncertain path was taken: the target failed, the copy is kept unverified.
        self.assertFalse(scheduler.library()["targets"][0]["last_run"]["ok"])
        self.assertTrue(copy.preserved)
        self.assertFalse(copy.verified)
        meta = scheduler._metadata_snapshot(copy.artifact_id)
        self.assertEqual(meta.get("upload_check"), "readback")
        self.assertEqual(meta.get("upload_provider"), "filesystem")
        self._assert_presented(scheduler, copy.artifact_id, verified=False, passed=False)

        # Its own Verify re-reads it; the recorded check is unchanged.
        self.uncertain_targets.clear()
        self.assertTrue(scheduler.verify(copy.artifact_id)["ok"])
        self._assert_presented(scheduler, copy.artifact_id, verified=True, passed=True)

    def test_the_recorded_provider_survives_a_restart_and_a_provider_change(self) -> None:
        scheduler = self.make(self._config())
        copy = self._uncertain_copy(scheduler)
        scheduler.close()

        # The record, not the target's current settings, decides the presentation.
        for provider in ("filesystem", "s3"):
            with self.subTest(current_provider=provider):
                scheduler = self.make(self._config(provider=provider))
                self.assertEqual(scheduler._metadata_snapshot(copy.artifact_id).get("upload_provider"), "filesystem")
                self._assert_presented(scheduler, copy.artifact_id, verified=False, passed=False)
                scheduler.close()

    def test_control_the_same_copy_without_a_recorded_provider_is_presented_as_either(self) -> None:
        scheduler = self.make(self._config())
        copy = self._uncertain_copy(scheduler)
        with scheduler._state_lock:
            scheduler._meta[copy.artifact_id].pop("upload_provider", None)
            scheduler._save_meta(scheduler._meta)
        for name, view in self._views(scheduler, copy.artifact_id).items():
            with self.subTest(view=name):
                self.assertEqual(view["upload_check"], "provider_checksum_or_readback")

    def test_mismatched_remote_upload_is_cleaned_quarantined_or_preserves_existing_copy(self) -> None:
        from dataclasses import replace

        for mode in ("clean", "refuse-delete", "keep-existing"):
            with self.subTest(mode=mode):
                deletes: list[str] = []
                remote_dir = self.remote_root / f"nas-{mode}"

                class MismatchTarget(LocalDirectoryTarget):
                    def put(self, local_path, name):
                        stored = super().put(local_path, name)
                        damaged = Path(remote_dir / name)
                        damaged.write_bytes(b"x" + damaged.read_bytes()[1:])
                        return replace(stored, sha256=hashlib.sha256(damaged.read_bytes()).hexdigest())

                    def delete(self, name):
                        deletes.append(name)
                        if mode == "refuse-delete":
                            raise PermissionError("cleanup refused")
                        return super().delete(name)

                scheduler = self.make({"full": {"enabled": True}, "targets": [backup_fixtures.TARGET]})
                self.addCleanup(scheduler.close)
                scheduler._open_target = lambda _s, d=remote_dir: contextlib.nullcontext(MismatchTarget(d))
                record = scheduler.run_now("full")
                if mode == "keep-existing":
                    scheduler.catalog.add(replace(record, artifact_id="good-remote", location="nas"))
                    deletes.clear()
                    (remote_dir / record.name).parent.mkdir(parents=True, exist_ok=True)
                    (remote_dir / record.name).write_bytes(b"good")
                    self.assertEqual(scheduler._ship(record), ["nas"])
                    self.assertEqual(deletes, [])
                    self.assertTrue((remote_dir / record.name).exists())
                elif mode == "clean":
                    self.assertEqual(deletes, [record.name])
                    self.assertFalse((remote_dir / record.name).exists())
                    self.assertEqual(scheduler.catalog.list(location="nas"), [])
                else:
                    self.assertEqual(deletes, [record.name])
                    self.assertTrue((remote_dir / record.name).exists())
                    (quarantined,) = scheduler.catalog.list(location="nas")
                    self.assertFalse(quarantined.verified)
                    self.assertEqual((quarantined.size, quarantined.sha256), (record.size, record.sha256))
                    # A later check reads the copy itself and must not call it good: clean-up would keep it for a good one.
                    with contextlib.suppress(Exception):
                        scheduler.verify(quarantined.artifact_id)
                    self.assertFalse(scheduler.catalog.get(quarantined.artifact_id).verified)

    def test_a_failed_look_at_the_list_of_one_target_does_not_stop_the_next(self) -> None:
        from unittest.mock import patch

        second = {**backup_fixtures.TARGET, "target_id": "offsite", "label": "Offsite", "root": "/unused-two"}
        scheduler = self.make({"full": {"enabled": True}, "targets": [backup_fixtures.TARGET, second]})
        self.addCleanup(scheduler.close)
        scheduler._open_target = lambda settings: contextlib.nullcontext(LocalDirectoryTarget(self.remote_root / "offsite"))
        listed, ship, results = scheduler.catalog.list, scheduler._ship, []

        def broken(**wanted):
            if wanted.get("location") == "nas":
                raise RuntimeError("synthetic catalogue fault")
            return listed(**wanted)

        def ship_with_fault(record):
            with patch.object(scheduler.catalog, "list", side_effect=broken), \
                    patch.object(scheduler, "_record_target", side_effect=lambda target, _class, run: results.append((target, run.ok))):
                return ship(record)

        with patch.object(scheduler, "_ship", side_effect=ship_with_fault):
            record = scheduler.run_now("full")
        self.assertEqual(results, [("nas", False), ("offsite", True)])
        self.assertTrue((self.remote_root / "offsite" / record.name).exists())


if __name__ == "__main__":
    unittest.main()
