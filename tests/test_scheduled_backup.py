from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import stat
import sys
import tempfile
import threading
import unittest
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from history_service.backup_capacity import NoSpaceError
from history_service.config import load_scheduled_backup_settings
from history_service.scheduled_backup import (
    ScheduledBackupRunner,
    ScheduledBackupSettings,
    read_scheduled_backup_status,
)
from history_service.scheduled_rotation import OneShotRotation
from history_service.system_backup import FileBackupArtifact


class HistoryBackupAccessContractTests(unittest.TestCase):
    """Real local file operations plus source-projected POSIX identities, not Docker."""

    @staticmethod
    def services(overlay=False):
        import yaml

        root = Path(__file__).resolve().parents[1]
        base = yaml.safe_load((root / "docker-compose.yml").read_text())["services"]
        if overlay:
            hardened = yaml.safe_load((root / "docker-compose.nonroot.yml").read_text())["services"]
            for name, values in hardened.items():
                base[name].update(values)
        return base

    @staticmethod
    def resolve(value, environment):
        # Only the ${NAME:-default} identity syntax used in these Compose files.
        return re.sub(r"\$\{(\w+):-([^}]+)\}",
                      lambda match: environment.get(match[1]) or match[2], value)

    @classmethod
    def identity(cls, service, environment):
        uid, gid = map(int, cls.resolve(service["user"], environment).split(":"))
        groups = {gid, *(int(cls.resolve(group, environment))
                         for group in service.get("group_add", []))}
        return uid, gid, groups

    @staticmethod
    def permissions(mode, owner, reader):
        # No root bypass: backup drops ALL capabilities. Owner bits still apply.
        uid, _, groups = reader
        shift = 6 if uid == owner[0] else 3 if owner[1] in groups else 0
        return (mode >> shift) & 7

    def test_default_backup_can_open_fresh_and_legacy_root_history(self):
        from history_service.store import HistoryStore

        services = self.services()
        root = Path(__file__).resolve().parents[1]
        example = dict(line.split("=", 1) for line in (root / ".env.example").read_text().splitlines()
                       if line and not line.startswith("#") and "=" in line)
        for environment in ({}, example):
            producer = self.identity(services["enclosure-history"], environment)
            reader = self.identity(services["enclosure-backup"], environment)
            for legacy in (False, True):
                for parent_mode in (0o700, 0o770, 0o2770):
                    with self.subTest(example=bool(environment), legacy=legacy, parent=oct(parent_mode)):
                        with tempfile.TemporaryDirectory() as temp:
                            parent = Path(temp) / "history"
                            parent.mkdir(mode=parent_mode)
                            parent.chmod(parent_mode)
                            path = parent / "history.db"
                            if legacy:
                                path.write_bytes(b"synthetic legacy state")
                                path.chmod(0o660)
                            before = path.stat() if legacy else None
                            store = object.__new__(HistoryStore)
                            store.file_path = path
                            store.shared_file_mode = 0o660
                            store._create_database_file_for_shared_access()
                            metadata = path.stat()
                            self.assertEqual(stat.S_IMODE(metadata.st_mode), 0o660)
                            self.assertEqual(metadata.st_uid, os.geteuid())
                            self.assertEqual(metadata.st_gid, os.getegid())
                            if before:
                                self.assertEqual(metadata, before)
                                self.assertEqual(path.read_bytes(), b"synthetic legacy state")
                            # Actual kernel access as the local owner, not a claim of UID 0 execution.
                            fd = os.open(path, os.O_RDWR)
                            os.close(fd)
                            # Project that observed creation onto the source's root-owned mount.
                            owner = (0, 0) if legacy else producer[:2]
                            self.assertEqual(self.permissions(parent_mode, (0, 0), reader) & 3, 3,
                                             "backup needs parent traversal and SQLite sidecar creation")
                            self.assertEqual(self.permissions(metadata.st_mode, owner, reader) & 6, 6,
                                             "backup needs database read/write without ownership repair")

    def test_hardened_backup_defaults_and_explicit_identities_remain_usable(self):
        for environment in ({}, {"APP_UID": "12001", "APP_GID": "12002",
                                 "BACKUP_UID": "12003", "BACKUP_GID": "12004"}):
            services = self.services(overlay=True)
            producer = self.identity(services["enclosure-history"], environment)
            reader = self.identity(services["enclosure-backup"], environment)
            self.assertEqual(reader[0], int(environment.get("BACKUP_UID", "1000")))
            self.assertEqual(reader[1], int(environment.get("BACKUP_GID", "1000")))
            self.assertEqual(self.permissions(0o770, producer[:2], reader) & 3, 3)
            self.assertEqual(self.permissions(0o660, producer[:2], reader) & 6, 6)
            self.assertEqual(self.permissions(0o750, producer[:2], reader) & 5, 5)
            self.assertEqual(self.permissions(0o640, producer[:2], reader), 4)
            self.assertEqual(self.permissions(0o700, producer[:2], reader), 0)
            base_reader = self.identity(self.services()["enclosure-backup"], environment)
            if environment:
                self.assertEqual(base_reader, reader, "explicit backup IDs must not be overridden")

    def test_owner_access_projection_does_not_assume_root_capability_bypass(self):
        reader = self.identity(self.services()["enclosure-backup"], {})
        self.assertEqual(self.permissions(0o700, (12345, 12345), reader), 0)
        self.assertEqual(self.permissions(0o600, (12345, 12345), reader), 0)
        self.assertEqual(self.permissions(0o000, (reader[0], reader[1]), reader), 0)
        service = self.services()["enclosure-backup"]
        self.assertEqual(service["cap_drop"], ["ALL"])
        self.assertNotIn("cap_add", service)
        self.assertEqual(service["security_opt"], ["no-new-privileges:true"])
        self.assertTrue(service["read_only"])
        self.assertEqual(service["network_mode"], "none")


class ScheduledBackupSettingsTests(unittest.TestCase):
    def test_schedule_is_disabled_by_default_and_independent_of_admin_settings(self) -> None:
        settings = ScheduledBackupSettings()

        self.assertFalse(settings.enabled)
        self.assertIsNone(settings.destination_dir)
        self.assertIsNone(settings.status_file)
        self.assertEqual(settings.retention_count, 0)
        self.assertEqual(settings.included_groups, [])
        self.assertIsNone(settings.passphrase_file)
        self.assertIsNone(settings.app_gid)

        admin_config = (Path(__file__).resolve().parents[1] / "admin_service/config.py").read_text(
            encoding="utf-8"
        )
        admin_main = "".join(
            (Path(__file__).resolve().parents[1] / relative).read_text(encoding="utf-8")
            for relative in ("admin_service/main.py", "admin_service/route_support.py")
        )
        self.assertNotIn("scheduled_backup", admin_config)
        self.assertNotIn("ScheduledBackup", admin_main)

    def test_enabled_schedule_requires_explicit_one_shot_configuration(self) -> None:
        with self.assertRaisesRegex(ValueError, "SCHEDULED_BACKUP_DIR in .env must be set"):
            ScheduledBackupSettings(enabled=True)
        with self.assertRaisesRegex(ValueError, "SCHEDULED_BACKUP_STATUS_FILE in .env must be set"):
            ScheduledBackupSettings(enabled=True, destination_dir="/var/backups/jbod")
        with self.assertRaisesRegex(ValueError, "SCHEDULED_BACKUP_RETENTION_COUNT in .env must be 1 or more"):
            ScheduledBackupSettings(
                enabled=True,
                destination_dir="/var/backups/jbod",
                status_file="/var/lib/jbod-backup/status.json",
            )
        with self.assertRaisesRegex(ValueError, "SCHEDULED_BACKUP_INCLUDED_GROUPS_JSON in .env must name at least one"):
            ScheduledBackupSettings(
                enabled=True,
                destination_dir="/var/backups/jbod",
                status_file="/var/lib/jbod-backup/status.json",
                retention_count=7,
            )
        with self.assertRaisesRegex(ValueError, "SCHEDULED_BACKUP_PASSPHRASE_FILE in .env must be set"):
            ScheduledBackupSettings(
                enabled=True,
                destination_dir="/var/backups/jbod",
                status_file="/var/lib/jbod-backup/status.json",
                retention_count=7,
                included_groups=["config_file", "mapping_file"],
            )
        with self.assertRaisesRegex(ValueError, "SCHEDULED_BACKUP_INCLUDED_GROUPS_JSON in .env must name each group once"):
            ScheduledBackupSettings(
                enabled=True,
                destination_dir="/var/backups/jbod",
                status_file="/var/lib/jbod-backup/status.json",
                retention_count=7,
                included_groups=["mapping_file", "mapping_file"],
                passphrase_file="/run/backup-secrets/passphrase",
            )
        with self.assertRaisesRegex(ValueError, "APP_GID in .env must be a positive whole number"):
            ScheduledBackupSettings(
                enabled=True,
                destination_dir="/var/backups/jbod",
                status_file="/var/lib/jbod-backup/status.json",
                retention_count=7,
                included_groups=["config_file", "mapping_file"],
                passphrase_file="/run/backup-secrets/passphrase",
            )

        settings = ScheduledBackupSettings(
            enabled=True,
            destination_dir="/var/backups/jbod",
            status_file="/var/lib/jbod-backup/status.json",
            retention_count=7,
            included_groups=["config_file", "mapping_file"],
            passphrase_file="/run/backup-secrets/passphrase",
            app_gid=10001,
        )
        self.assertTrue(settings.enabled)
        self.assertEqual(settings.app_gid, 10001)


class ScheduledBackupStatusReaderTests(unittest.TestCase):
    @staticmethod
    def _status() -> dict[str, object]:
        return {
            "schema_version": 1,
            "enabled": True,
            "included_groups": ["config_file", "history_db"],
            "success_count": 1,
            "failure_count": 0,
            "last_attempt_at": "2030-01-02T03:04:05+00:00",
            "last_success_at": "2030-01-02T03:04:05+00:00",
            "last_failure_at": None,
            "last_size_bytes": 123,
            "last_sha256": "a" * 64,
            "last_artifact_name": "jbod-scheduled-backup-20300102T030405Z-00000001.7z",
            "last_absent_groups": [],
            "last_retention_removed": 0,
            "last_error_code": None,
        }

    @unittest.skipUnless(hasattr(os, "O_NONBLOCK"), "requires nonblocking open")
    def test_reader_requests_nonblocking_open_before_inspecting_status(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "scheduled-backup.json"
            path.write_text(json.dumps(self._status()), encoding="utf-8")
            path.chmod(0o600)
            with patch("os.open", wraps=os.open) as opened:
                self.assertEqual(read_scheduled_backup_status(path), self._status())
            self.assertTrue(opened.call_args.args[1] & os.O_NONBLOCK)

    def test_reader_accepts_private_valid_status(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "scheduled-backup.json"
            path.write_text(json.dumps(self._status()), encoding="utf-8")
            path.chmod(0o600)

            self.assertEqual(read_scheduled_backup_status(path), self._status())

    def test_reader_rejects_success_without_complete_artifact_evidence(self) -> None:
        invalid_updates = (
            {"success_count": 0},
            {"last_size_bytes": None},
            {"last_size_bytes": 0},
            {"last_sha256": None},
            {"last_artifact_name": None},
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "scheduled-backup.json"
            for updates in invalid_updates:
                with self.subTest(updates=updates):
                    status = self._status()
                    status.update(updates)
                    path.write_text(json.dumps(status), encoding="utf-8")
                    path.chmod(0o600)
                    self.assertIsNone(read_scheduled_backup_status(path))

    def test_reader_fails_closed_for_unsafe_or_unbounded_status_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            path = root / "scheduled-backup.json"
            path.write_text(json.dumps(self._status()), encoding="utf-8")
            path.chmod(0o622)
            self.assertIsNone(read_scheduled_backup_status(path))

            path.unlink()
            target = root / "actual.json"
            target.write_text(json.dumps(self._status()), encoding="utf-8")
            target.chmod(0o600)
            path.symlink_to(target)
            self.assertIsNone(read_scheduled_backup_status(path))

            path.unlink()
            path.write_bytes(b"{" + b" " * (64 * 1024))
            path.chmod(0o600)
            self.assertIsNone(read_scheduled_backup_status(path))


class ScheduledBackupRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp(prefix="scheduled-backup-test-"))
        self.destination = self.temp_dir / "destination"
        self.status_dir = self.temp_dir / "status"
        self.status_file = self.status_dir / "scheduled-backup.json"
        self.status_dir.mkdir(mode=0o2750)
        self.status_dir.chmod(0o2750)
        self.passphrase_file = self.temp_dir / "passphrase"
        self.passphrase_file.write_text("correct horse battery staple\n", encoding="utf-8")
        self.passphrase_file.chmod(0o600)
        self.workspace = self.temp_dir / "artifact-workspace"
        self.workspace.mkdir()
        self.artifact_path = self.workspace / "source.tar.zst.enc"
        self.artifact_path.write_bytes(b"authenticated-encrypted-archive")
        self.backup_service = MagicMock()
        self.backup_service.export_scheduled_bundle_to_file.return_value = FileBackupArtifact(
            filename="source.tar.zst.enc",
            path=self.artifact_path,
            media_type="application/octet-stream",
            manifest={"schema_version": 1},
            cleanup_root=self.workspace,
        )
        self.backup_service.preflight_scheduled_bundle_file.side_effect = lambda path, **_: {
            "selected_groups": ["config_file", "mapping_file", "profile_file"],
            "absent_groups": [],
            "contents": ["config_file", "mapping_file", "profile_file"],
            "sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest(),
        }
        self.now = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_runner_defaults_to_the_fast_full_format_and_keeps_7z_choice(self) -> None:
        # #397: tar.zst is the default FULL format; 7z is passed when chosen.
        self._runner().run_once()
        self.assertEqual(
            self.backup_service.export_scheduled_bundle_to_file.call_args.kwargs["archive_format"],
            "tar.zst",
        )
        self.backup_service.export_scheduled_bundle_to_file.reset_mock()
        self.workspace.mkdir(exist_ok=True)  # the first run's artifact cleanup removed it
        self.artifact_path.write_bytes(b"authenticated-encrypted-archive")
        self._runner(archive_format="7z").run_once()
        self.assertEqual(
            self.backup_service.export_scheduled_bundle_to_file.call_args.kwargs["archive_format"],
            "7z",
        )

    def _runner(self, **overrides: object) -> ScheduledBackupRunner:
        payload: dict[str, object] = {
            "backup_service": self.backup_service,
            "destination_dir": self.destination,
            "status_file": self.status_file,
            "passphrase_file": self.passphrase_file,
            "included_groups": ["config_file", "mapping_file", "profile_file"],
            "retention_count": 2,
            "app_gid": self.status_dir.stat().st_gid,
            "clock": lambda: self.now,
            "rotation": OneShotRotation,
        }
        payload.update(overrides)
        return ScheduledBackupRunner(**payload)

    def _published_archives(self) -> list[Path]:
        if not self.destination.exists():
            return []
        return sorted(self.destination.glob("jbod-scheduled-backup-*.tar.zst.enc"))

    def test_run_once_preflights_copy_then_publishes_private_archive_and_status(self) -> None:
        runner = self._runner()

        result = runner.run_once()

        archives = self._published_archives()
        self.assertEqual(len(archives), 1)
        self.assertRegex(
            archives[0].name,
            r"^jbod-scheduled-backup-20300102T030405Z-[0-9a-f]{8}\.tar\.zst\.enc$",
        )
        self.assertEqual(archives[0].read_bytes(), b"authenticated-encrypted-archive")
        self.assertEqual(stat.S_IMODE(archives[0].stat().st_mode), 0o600)
        self.assertFalse(any(path.name.endswith(".tmp") for path in self.destination.iterdir()))
        self.backup_service.export_scheduled_bundle_to_file.assert_called_once_with(
            passphrase="correct horse battery staple",
            included_paths=["config_file", "mapping_file", "profile_file"],
            archive_format="tar.zst",
        )
        preflight_path = self.backup_service.preflight_scheduled_bundle_file.call_args.args[0]
        self.assertEqual(Path(preflight_path).parent, self.destination)
        self.assertEqual(
            self.backup_service.preflight_scheduled_bundle_file.call_args.kwargs,
            {
                "passphrase": "correct horse battery staple",
                "expected_groups": ["config_file", "mapping_file", "profile_file"],
            },
        )
        self.assertFalse(self.workspace.exists())
        self.assertEqual(result["last_success_at"], "2030-01-02T03:04:05+00:00")
        self.assertEqual(result["last_size_bytes"], len(b"authenticated-encrypted-archive"))
        self.assertEqual(result["success_count"], 1)
        self.assertEqual(result["failure_count"], 0)
        persisted = json.loads(self.status_file.read_text(encoding="utf-8"))
        self.assertEqual(persisted, result)
        self.assertEqual(stat.S_IMODE(self.status_file.stat().st_mode), 0o640)
        self.assertEqual(self.status_file.stat().st_gid, self.status_dir.stat().st_gid)
        serialized = json.dumps(result, sort_keys=True)
        self.assertNotIn("correct horse battery staple", serialized)
        self.assertNotIn(str(self.passphrase_file), serialized)
        self.assertNotIn(str(self.destination), serialized)

    def test_segmented_full_waits_for_retention_without_recording_a_failure(self) -> None:
        import sqlite3
        from contextlib import ExitStack, closing

        from history_service.config import HistorySettings
        from history_service.migration_lock import history_write_lock
        from history_service.segment_migration import migrate_segmented_history
        from history_service.store import HistoryStore
        from history_service.system_backup import SystemBackupService

        hot = self.temp_dir / "history.db"
        segments = self.temp_dir / "segments"
        HistoryStore(str(hot))
        with closing(sqlite3.connect(hot)) as connection:
            connection.execute(
                "INSERT INTO slot_events (observed_at, system_id, enclosure_key, slot, slot_label, event_type, details_json) "
                "VALUES ('2025-01-01T00:00:00+00:00', 'synthetic', '', 1, '1', 'state_change', '{}')"
            )
            connection.commit()
        migrate_segmented_history(
            source=hot, segments_directory=segments, cutoff=self.now.isoformat(),
            key_id="synthetic-key", apply=True,
        )
        settings = HistorySettings(sqlite_path=str(hot), segment_catalog_path=str(segments / "catalog.json"))
        store = HistoryStore(str(hot), segment_catalog_path=settings.segment_catalog_path)
        runner = self._runner(backup_service=SystemBackupService(settings, store), included_groups=["history_db"])
        with ExitStack() as retention, patch("history_service.migration_lock.time") as clock:
            retention.enter_context(store.segmented_retention_write_lock())
            clock.monotonic.return_value = 0
            clock.sleep.side_effect = lambda _: retention.close()
            runner.run_once()
        status = read_scheduled_backup_status(self.status_file)
        assert status is not None
        self.assertEqual(status["success_count"], 1)
        self.assertEqual(status["failure_count"], 0)
        self.assertIsNone(status["last_error_code"])
        self.assertEqual(len(self._published_archives()), 1)

        # A different address in the same directory contends only on flock,
        # as a separate container would. Exhaustion must not look like success.
        with (
            history_write_lock(hot.with_name("other.db"), blocking=False),
            patch("history_service.migration_lock.time") as clock,
        ):
            clock.monotonic.side_effect = [0, 300]
            with self.assertRaisesRegex(sqlite3.OperationalError, "lock still busy"):
                runner.run_once()
        status = read_scheduled_backup_status(self.status_file)
        assert status is not None
        self.assertEqual(status["last_error_code"], "HistoryWriteLockBusy")
        self.assertEqual(status["failure_count"], 1)
        self.assertEqual(len(self._published_archives()), 1)

    def test_retention_removes_only_old_owned_regular_archives_after_success(self) -> None:
        self.destination.mkdir(mode=0o700)
        owned = (
            "jbod-scheduled-backup-20290101T000000Z-00000001.tar.zst.enc",
            "jbod-scheduled-backup-20290201T000000Z-00000002.tar.zst.enc",
        )
        for name in owned:
            path = self.destination / name
            path.write_bytes(name.encode("ascii"))
            path.chmod(0o600)
        unrelated = self.destination / "unrelated.tar.zst.enc"
        unrelated.write_bytes(b"keep")
        symlink = self.destination / "jbod-scheduled-backup-20280101T000000Z-00000000.tar.zst.enc"
        symlink.symlink_to(unrelated)

        result = self._runner().run_once()

        names = {path.name for path in self.destination.iterdir()}
        self.assertNotIn(owned[0], names)
        self.assertIn(owned[1], names)
        self.assertIn(unrelated.name, names)
        self.assertIn(symlink.name, names)
        self.assertEqual(result["last_retention_removed"], 1)

    def test_passphrase_file_rejects_unsafe_modes_symlinks_nul_and_ambiguous_newlines(self) -> None:
        self.passphrase_file.chmod(0o640)
        with self.assertRaisesRegex(ValueError, "private regular file"):
            self._runner().run_once()
        status = json.loads(self.status_file.read_text(encoding="utf-8"))
        self.assertEqual(status["failure_count"], 1)
        self.assertEqual(status["last_error_code"], "ValueError")

        self.passphrase_file.unlink()
        target = self.temp_dir / "actual-passphrase"
        target.write_text("secret", encoding="utf-8")
        target.chmod(0o600)
        self.passphrase_file.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "private regular file"):
            self._runner().run_once()

        self.passphrase_file.unlink()
        self.passphrase_file.write_bytes(b"secret\x00value")
        self.passphrase_file.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "invalid characters"):
            self._runner().run_once()

        self.passphrase_file.write_text("first\nsecond\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "ambiguous newline"):
            self._runner().run_once()

    def test_destination_and_status_directories_must_be_private(self) -> None:
        self.destination.mkdir(mode=0o777)
        self.destination.chmod(0o777)
        with self.assertRaisesRegex(ValueError, "private directory"):
            self._runner().run_once()
        self.backup_service.export_scheduled_bundle_to_file.assert_not_called()

        self.destination.chmod(0o700)
        self.status_dir.chmod(0o777)
        with self.assertRaisesRegex(ValueError, "status directory"):
            self._runner().run_once()

    def test_status_directory_must_be_shared_setgid_and_not_group_writable(self) -> None:
        for unsafe_mode in (0o700, 0o750, 0o2770):
            with self.subTest(mode=oct(unsafe_mode)):
                self.status_dir.chmod(unsafe_mode)
                with self.assertRaisesRegex(ValueError, "shared status directory"):
                    self._runner().validate_configuration()

        self.status_dir.chmod(0o2750)
        self.assertEqual(
            self._runner().validate_configuration(),
            "correct horse battery staple",
        )

    def test_status_directory_requires_the_configured_application_gid(self) -> None:
        metadata = os.stat_result((stat.S_IFDIR | 0o2750, 0, 0, 1, 2000, 2000, 0, 0, 0, 0))
        with (
            patch.object(Path, "lstat", return_value=metadata),
            patch.object(Path, "is_symlink", return_value=False),
            patch("history_service.scheduled_backup.os.geteuid", return_value=2000),
            patch("history_service.scheduled_backup.os.getegid", return_value=2000),
            patch("history_service.scheduled_backup.os.getgroups", return_value=[10001]),
            self.assertRaisesRegex(ValueError, "application group"),
        ):
            ScheduledBackupRunner._ensure_shared_status_directory(
                Path("/synthetic/status"),
                app_gid=10001,
            )

    def test_full_destination_keeps_last_verified_archive_and_reports_failure(self) -> None:
        runner = self._runner(retention_count=1)
        first = runner.run_once()
        self.workspace.mkdir()
        self.artifact_path.write_bytes(b"next")
        usage = shutil.disk_usage(self.destination)._replace(free=1)
        with patch.object(shutil, "disk_usage", return_value=usage), self.assertRaisesRegex(
            ValueError, "Scheduled backup needs about 4 bytes free.*1 bytes is available"
        ):
            runner.run_once()
        status = json.loads(self.status_file.read_text())
        self.assertEqual(status["failure_count"], 1)
        self.assertEqual(status["success_count"], 1)
        self.assertEqual([p.name for p in self._published_archives()], [first["last_artifact_name"]])
        self.assertFalse(any(p.suffix == ".tmp" for p in self.destination.iterdir()))

    def test_failure_writes_sanitized_durable_status_and_preserves_last_success(self) -> None:
        runner = self._runner()
        first = runner.run_once()
        first_name = first["last_artifact_name"]
        self.now += timedelta(hours=1)
        self.workspace.mkdir()
        self.artifact_path.write_bytes(b"next")
        self.backup_service.export_scheduled_bundle_to_file.side_effect = RuntimeError(
            "secret value and private path"
        )

        with self.assertRaises(RuntimeError):
            runner.run_once()

        status = json.loads(self.status_file.read_text(encoding="utf-8"))
        self.assertEqual(status["last_error_code"], "RuntimeError")
        self.assertEqual(status["last_failure_at"], "2030-01-02T04:04:05+00:00")
        self.assertEqual(status["last_success_at"], "2030-01-02T03:04:05+00:00")
        self.assertEqual(status["last_artifact_name"], first_name)
        self.assertEqual(status["success_count"], 1)
        self.assertEqual(status["failure_count"], 1)
        self.assertNotIn("secret value", json.dumps(status))
        self.assertEqual(len(self._published_archives()), 1)

    def test_reordered_included_groups_keep_the_same_status_identity(self) -> None:
        first = self._runner().run_once()
        self.now += timedelta(hours=1)
        self.workspace.mkdir()
        self.artifact_path.write_bytes(b"reordered-scope")
        reordered_groups = ["profile_file", "config_file", "mapping_file"]

        result = self._runner(included_groups=reordered_groups).run_once()

        self.assertEqual(result["included_groups"], reordered_groups)
        self.assertEqual(result["success_count"], first["success_count"] + 1)
        self.assertEqual(result["last_size_bytes"], len(b"reordered-scope"))
        self.assertEqual(len(self._published_archives()), 2)
        self.assertEqual(
            self.backup_service.export_scheduled_bundle_to_file.call_args.kwargs[
                "included_paths"
            ],
            reordered_groups,
        )

    def test_changed_included_groups_run_with_a_new_compatible_success(self) -> None:
        first = self._runner().run_once()
        self.now += timedelta(hours=1)
        self.workspace.mkdir()
        self.artifact_path.write_bytes(b"expanded-scope")
        expanded_groups = [
            "config_file",
            "mapping_file",
            "profile_file",
            "history_db",
        ]

        result = self._runner(included_groups=expanded_groups).run_once()

        self.assertEqual(result["included_groups"], expanded_groups)
        self.assertEqual(result["success_count"], first["success_count"] + 1)
        self.assertEqual(result["last_size_bytes"], len(b"expanded-scope"))
        self.assertEqual(len(self._published_archives()), 2)
        self.assertEqual(
            self.backup_service.export_scheduled_bundle_to_file.call_args.kwargs[
                "included_paths"
            ],
            expanded_groups,
        )

    def test_changed_included_groups_clear_incompatible_success_before_failure(self) -> None:
        first = self._runner().run_once()
        self.now += timedelta(hours=1)
        expanded_groups = [
            "config_file",
            "mapping_file",
            "profile_file",
            "history_db",
        ]
        self.backup_service.export_scheduled_bundle_to_file.reset_mock()
        self.backup_service.export_scheduled_bundle_to_file.side_effect = RuntimeError(
            "synthetic export failure"
        )

        with self.assertRaisesRegex(RuntimeError, "synthetic export failure"):
            self._runner(included_groups=expanded_groups).run_once()

        self.backup_service.export_scheduled_bundle_to_file.assert_called_once()
        status = json.loads(self.status_file.read_text(encoding="utf-8"))
        self.assertEqual(status["included_groups"], expanded_groups)
        self.assertEqual(status["success_count"], first["success_count"])
        self.assertEqual(status["failure_count"], 1)
        self.assertIsNone(status["last_success_at"])
        self.assertIsNone(status["last_size_bytes"])
        self.assertIsNone(status["last_sha256"])
        self.assertIsNone(status["last_artifact_name"])
        self.assertEqual(status["last_absent_groups"], [])
        self.assertEqual(status["last_error_code"], "RuntimeError")
        self.assertEqual(read_scheduled_backup_status(self.status_file), status)
        self.assertEqual(len(self._published_archives()), 1)

    def test_malformed_durable_status_fails_before_export_and_is_not_overwritten(self) -> None:
        malformed = b'{"schema_version":1,"success_count":"not-an-integer"}\n'
        self.status_file.write_bytes(malformed)
        self.status_file.chmod(0o600)

        with self.assertRaisesRegex(ValueError, "status is invalid"):
            self._runner().run_once()

        self.backup_service.export_scheduled_bundle_to_file.assert_not_called()
        self.assertEqual(self.status_file.read_bytes(), malformed)

    def test_concurrent_runners_use_destination_lock(self) -> None:
        export_started = threading.Event()
        release_export = threading.Event()
        original_artifact = self.backup_service.export_scheduled_bundle_to_file.return_value

        def blocking_export(**_kwargs: object) -> FileBackupArtifact:
            export_started.set()
            self.assertTrue(release_export.wait(timeout=2))
            return original_artifact

        self.backup_service.export_scheduled_bundle_to_file.side_effect = blocking_export
        first = self._runner()
        second = self._runner()
        first_error: list[BaseException] = []

        def run_first() -> None:
            try:
                first.run_once()
            except BaseException as exc:  # noqa: BLE001  # pragma: no cover - surfaced below
                first_error.append(exc)

        thread = threading.Thread(target=run_first)
        thread.start()
        self.assertTrue(export_started.wait(timeout=1))
        with self.assertRaisesRegex(RuntimeError, "already running"):
            second.run_once()
        release_export.set()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(first_error, [])
        self.assertEqual(len(self._published_archives()), 1)

    def test_post_publish_identity_race_fails_closed_and_preserves_evidence(self) -> None:
        real_link = os.link
        raced_original = self.destination / "raced-original.tar.zst.enc"

        def replace_after_link(
            source: str | os.PathLike[str],
            target: str | os.PathLike[str],
            *,
            follow_symlinks: bool = True,
        ) -> None:
            real_link(source, target, follow_symlinks=follow_symlinks)
            os.replace(target, raced_original)
            Path(target).write_bytes(b"replacement")

        runner = self._runner()
        with (
            patch("history_service.scheduled_backup.os.link", side_effect=replace_after_link),
            self.assertRaisesRegex(RuntimeError, "publication identity"),
        ):
            runner.run_once()

        archives = self._published_archives()
        self.assertEqual(len(archives), 1)
        self.assertEqual(raced_original.read_bytes(), b"authenticated-encrypted-archive")
        self.assertEqual(archives[0].read_bytes(), b"replacement")
        evidence_files = [path for path in self.destination.iterdir() if path.name.endswith(".tmp")]
        self.assertEqual(len(evidence_files), 1)
        self.assertEqual(evidence_files[0].read_bytes(), b"authenticated-encrypted-archive")
        status = json.loads(self.status_file.read_text(encoding="utf-8"))
        self.assertEqual(status["last_error_code"], "RuntimeError")

    def test_post_open_path_rebind_cannot_publish_unvalidated_bytes(self) -> None:
        runner = self._runner()
        real_open = os.open
        replacement = b"unvalidated replacement"
        rebound_target: list[Path] = []

        def rebind_after_open(
            path: str | os.PathLike[str],
            flags: int,
            *args: int,
            **kwargs: int,
        ) -> int:
            descriptor = real_open(path, flags, *args, **kwargs)
            candidate = Path(path)
            if (
                candidate.parent == self.destination
                and candidate.name.startswith("jbod-scheduled-backup-")
                and not rebound_target
            ):
                candidate.unlink()
                candidate.write_bytes(replacement)
                candidate.chmod(0o600)
                rebound_target.append(candidate)
            return descriptor

        with (
            patch("history_service.scheduled_backup.os.open", side_effect=rebind_after_open),
            self.assertRaisesRegex(RuntimeError, "publication identity changed"),
        ):
            runner.run_once()

        self.assertEqual(len(rebound_target), 1)
        self.assertEqual(rebound_target[0].read_bytes(), replacement)
        self.assertTrue(list(self.destination.glob(".*.tmp")))
        status = json.loads(self.status_file.read_text(encoding="utf-8"))
        self.assertEqual(status["success_count"], 0)
        self.assertEqual(status["failure_count"], 1)


class OneShotRotationTests(unittest.TestCase):
    """The rotation of #2065 over many nights. An archive here is a line of JSON that names its contents."""

    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = root
        self.dest = root / "dest"
        self.dest.mkdir(mode=0o700)
        self.status_file = root / "status" / "scheduled-backup.json"
        self.status_file.parent.mkdir()
        self.status_file.parent.chmod(0o2750)
        self.files_file = self.status_file.with_name("scheduled-backup-files.json")
        self.phrase = root / "passphrase"
        self.phrase.write_text("synthetic")
        self.phrase.chmod(0o600)
        self.now = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self.reads: list[str] = []
        self.no_space = self.short_read = False
        self.logger = self.enterContext(patch("history_service.scheduled_rotation.logger"))

    def archive(self, letters: str) -> bytes:
        return json.dumps({"contents": letters, "at": self.now.isoformat()}).encode()

    def preflight(self, path: Path, *, expected_groups: list[str] | None, **_: object) -> dict[str, object]:
        from history_service.backup_capacity import NoSpaceError

        if expected_groups is None:
            self.reads.append(Path(path).name)
            if self.no_space:
                raise RuntimeError("clean-up failed too") from NoSpaceError("synthetic")
            if self.short_read:
                raise OSError(5, "synthetic")
        content = Path(path).read_bytes()
        if b"locked" in content:
            raise ValueError("synthetic: another passphrase")
        names = {"c": "config_file", "h": "history_db", "s": "ssh_keys"}
        return {"contents": [names[c] for c in json.loads(content)["contents"]],
                "sha256": hashlib.sha256(content).hexdigest(), "absent_groups": []}

    def night(self, letters: str, keep: int) -> str:
        """One run; returns the contents of what is left, oldest first ("?" when it is no archive of ours)."""
        self.now += timedelta(days=1)
        source = self.root / "export"
        source.write_bytes(self.archive(letters))
        service = MagicMock()
        service.preflight_scheduled_bundle_file.side_effect = self.preflight
        service.export_scheduled_bundle_to_file.return_value = MagicMock(
            path=source, filename="synthetic.tar.zst.enc", manifest={},
        )
        ScheduledBackupRunner(
            service, destination_dir=self.dest, status_file=self.status_file, passphrase_file=self.phrase,
            included_groups=["config_file", "history_db"], retention_count=keep, app_gid=os.getegid(),
            clock=lambda: self.now, rotation=OneShotRotation,
        ).run_once()
        return self.left()

    def left(self) -> str:
        words = []
        for path in sorted(self.dest.glob("jbod-*")):
            try:
                words.append(json.loads(path.read_bytes())["contents"])
            except ValueError:
                words.append("?")
        return " ".join(words)

    def kept(self) -> dict:
        self.assertIsNotNone(read_scheduled_backup_status(self.status_file), "installed versions still read the status")
        return json.loads(self.files_file.read_text())["kept"]

    def why(self) -> list[str]:
        kept = self.kept() or {"count": 0, "reasons": []}
        self.assertEqual(kept["count"], sum(reason["count"] for reason in kept["reasons"]))
        self.assertTrue(all(reason["count"] == len(reason["files"]) for reason in kept["reasons"]))
        return [f"{reason['count']}: {reason['why']}" for reason in kept["reasons"]]

    def put(self, days_ago: int, content: bytes, suffix: str = ".tar.zst.enc") -> Path:
        stamp = (self.now - timedelta(days=days_ago)).strftime("%Y%m%dT%H%M%SZ")
        path = self.dest / f"jbod-scheduled-backup-{stamp}-{abs(days_ago):08x}{suffix}"
        path.write_bytes(content)
        return path

    def test_what_is_left_after_many_nights(self) -> None:
        for keep in (1, 2, 7):
            def some(letters: str, count: int = keep) -> list[str]:
                return [letters] * count

            for nights, expected in (
                (some("ch", 3 * keep), some("ch")),
                (some("c", 3 * keep), some("c")),
                # Any number of nights without History leaves the last good ones.
                (some("ch") + some("c", 3 * keep), some("ch") + some("c")),
                # Two halves do not make a whole.
                (some("ch") + some("c", keep + 1) + some("h", keep + 1), some("ch") + some("c") + some("h")),
                # Once History is back in enough backups, the rest may go.
                (some("ch") + some("c", 3 * keep) + some("ch"), some("ch")),
            ):
                with self.subTest(keep=keep, nights=" ".join(nights)):
                    for path in (*self.dest.glob("jbod-*"), *self.status_file.parent.iterdir()):
                        path.unlink()
                    for letters in nights:
                        left = self.night(letters, keep)
                    self.assertEqual(left, " ".join(expected))
                    extra = len(expected) - keep
                    self.assertEqual((self.kept() or {"count": 0})["count"], extra)

    def test_archives_from_before_the_update_are_read_once_and_a_few_at_a_time(self) -> None:
        good = [self.put(days, self.archive("ch")) for days in range(20, 10, -1)]
        damaged = self.put(30, b"not an archive")
        packed = self.put(31, self.archive("c"), ".7z")
        link = self.dest / "jbod-scheduled-backup-20200101T000000Z-00000000.tar.zst.enc"
        link.symlink_to(self.phrase)
        other = self.dest / "jbod-backup-20200101T000000Z.tar.zst.enc"
        other.write_bytes(b"not ours")

        self.no_space = True
        self.night("ch", 4)
        self.assertEqual(self.reads, [good[-1].name], "one attempt shows that there is no room")
        self.no_space = False
        self.reads.clear()
        counts = []
        for _ in range(5):
            before = len(self.reads)
            self.night("ch", 4)
            counts.append(len(self.reads) - before)
        self.assertEqual(counts, [3, 3, 3, 2, 0])
        self.assertEqual(sorted(self.reads), sorted(p.name for p in (*good, damaged)))
        self.assertTrue(all(path.exists() for path in (packed, link, other)))
        for path in (link, other):
            path.unlink()
        self.assertEqual(self.left(), "c ? ch ch ch ch")
        self.assertIn("could not be read", str(self.logger.log.call_args))
        kept = self.kept()
        self.assertEqual(self.why(), ["2: could not be read (7z format, hard link, another passphrase or damage)."])
        self.assertEqual(kept["reasons"][0]["files"], [damaged.name, packed.name])
        self.assertEqual(kept["can_delete"], [])
        self.assertEqual(kept["since"], "2030-01-02T00:00:00+00:00")
        # Deleting them by hand settles it.
        damaged.unlink()
        packed.unlink()
        self.assertEqual(self.night("ch", 4), "ch ch ch ch")
        self.assertIsNone(self.kept())

    def test_a_replacement_that_changed_on_disk_replaces_nothing(self) -> None:
        for letters in ("ch", "ch", "ch"):
            self.night(letters, 3)
        first, second, third = sorted(self.dest.glob("jbod-*"))
        third.write_bytes(b"X" * third.stat().st_size)
        # Only one of the two backups that could replace the first one is still good.
        self.night("c", 2)
        self.assertTrue(first.exists() and second.exists())
        self.assertEqual(self.kept()["count"], 2)
        self.night("ch", 2)
        self.assertEqual(self.left(), "ch ? c ch")
        self.assertTrue(second.exists())

    def test_the_report_says_when_a_person_has_to_act(self) -> None:
        for days in (6, 5, 4, 3, 2):
            self.put(days, self.archive("ch"))
        self.night("ch", 1)
        self.assertEqual(self.why(), ["2: not read yet. Each run reads up to 3."])
        self.assertTrue(self.kept()["reasons"][0]["what_to_do"].startswith("Nothing"))
        self.assertEqual(self.night("ch", 1), "ch")
        self.assertIsNone(self.kept())
        # The only newer backup with History cannot be read back.
        self.night("ch", 2)
        with patch("history_service.scheduled_rotation.local_payload_digest", side_effect=OSError("synthetic")):
            self.night("c", 1)
        self.assertEqual(self.left(), "ch ch c")
        self.assertEqual(self.why(), [
            "1: the newest readable backup does not contain History.",
            "1: a newer backup that replaces them could not be read back.",
        ])
        self.assertEqual(self.kept()["can_delete"], [], "its replacement could not be read back")

    # -- following the advice ------------------------------------------------

    def message(self) -> str:
        """What the last run logged about the files it keeps."""
        calls = self.logger.log.call_args_list
        return calls[-1].args[1] % calls[-1].args[2:] if calls else ""

    def good(self) -> list[tuple[Path, set[str]]]:
        """Every undamaged backup, also with another passphrase or in another folder, and what is in it."""
        found = []
        for path in (*self.dest.glob("jbod-*"), *self.root.glob("elsewhere/jbod-*")):
            try:
                found.append((path, set(json.loads(path.read_bytes())["contents"])))
            except ValueError:
                pass
        return found

    def follow(self, move: bool) -> str:
        """Do literally what the message says to do with files. Returns the message."""
        text = self.message()
        if not text:
            return text
        names = r"jbod-scheduled-backup-[0-9TZ]+-[0-9a-f]{8}(?:\.tar\.zst\.enc|\.7z)"
        reasons, _, rest = text.partition("If you need the space, you can delete:")
        delete = rest.partition("Keep:")[0]
        # That one sentence is the only advice to delete anything.
        self.assertNotRegex(reasons.replace("could not finish deleting them", ""), r"(?i)delet|remov")
        keep = set(re.findall(names, text.partition("Keep:")[2]))
        for name in re.findall(names, delete):
            self.assertNotIn(name, keep)
            (self.dest / name).unlink()
        if move:
            (self.root / "elsewhere").mkdir(exist_ok=True)
            for listed, advice in re.findall(r"\d+ \(([^)]*)\): (.*?)(?= \d+ \(jbod|$)", reasons):
                if "to another folder" in advice:
                    for name in re.findall(names, listed):
                        if (self.dest / name).exists():
                            (self.dest / name).rename(self.root / "elsewhere" / name)
        return text

    def assert_nothing_lost(self, before: list[tuple[Path, set[str]]]) -> None:
        after = [contents for _path, contents in self.good()]
        for path, contents in before:
            self.assertTrue(any(contents <= other for other in after), f"{path.name} {contents} {self.message()}")

    def fresh(self) -> None:
        for path in (*self.dest.glob("jbod-*"), *self.root.glob("elsewhere/*"), *self.status_file.parent.iterdir()):
            path.unlink()
        self.logger.reset_mock()

    def test_whoever_follows_a_message_keeps_a_copy_of_everything(self) -> None:
        unread = "could not be read (7z format, hard link, another passphrase or damage)."
        lacks = "the newest readable backup does not contain "
        few = "fewer than 2 newer backups contain everything in them."

        def rot(path: Path) -> None:
            path.write_bytes(b"X" + path.read_bytes()[1:])

        def newest(letter: str) -> Path:
            return max(p for p, contents in self.good() if letter in contents)

        # Nights, oldest first; what happens then; the last night; what is said; what may be deleted, oldest first.
        for label, nights, then, last, said, delete in (
            ("all is well", "ch ch", None, "ch", [], ""),
            ("History gone", "ch ch c", None, "c", [f"2: {lacks}History."], "ch"),
            ("SSH keys gone, one of two kinds", "chs ch c", None, "ch", [f"1: {lacks}SSH keys.", f"1: {few}"], "ch"),
            ("one lacks, one waits", "ch h c", None, "c", [f"2: {lacks}History."], ""),
            ("one lacks, one only needs time", "chs c ch", None, "ch", [f"1: {lacks}SSH keys."], ""),
            ("back again", "ch ch c c", None, "ch", [f"1: {few}"], "ch"),
            ("the newest with History is damaged", "ch ch c", lambda: rot(newest("h")), "c", [f"1: {lacks}History.", f"1: {unread}"], ""),
            ("another passphrase, dated in the future", "ch c", lambda: self.put(-9000, b'{"contents": "chs", "locked": 1}'), "ch", [f"1: {few}", f"1: {unread}"], "ch"),
            ("7z", "ch ch", lambda: self.put(50, b'{"contents": "chs"}', ".7z"), "ch", [f"1: {unread}"], ""),
            ("no real date", "ch ch", lambda: (self.dest / "jbod-scheduled-backup-20269999T999999Z-99999999.tar.zst.enc").write_bytes(b'{"contents": "s"}'), "ch", [f"1: {unread}"], ""),
            ("dated in the future", "ch ch", lambda: self.put(-9000, b'{"contents": "chs"}'), "ch",
             ["1: dated later than the backup just made, so they do not count."], ""),
            ("no room", "ch ch", lambda: (self.put(50, b'{"contents": "chs"}'), setattr(self, "no_space", True)), "ch",
             ["1: not read, because there is too little room for temporary files."], ""),
            ("still to be read", "ch ch", lambda: [self.put(50 + n, b'{"contents": "chs"}') for n in range(5)], "ch",
             [f"2: {lacks}SSH keys.", "2: not read yet. Each run reads up to 3."], "chs"),
        ):
            for move in (False, True):
                with self.subTest(label, move=move):
                    self.fresh()
                    self.no_space = False
                    for letters in nights.split():
                        self.night(letters, 9)
                    if then is not None:
                        then()
                    before = self.good()
                    self.logger.reset_mock()
                    self.night(last, 2)
                    self.assertEqual(self.why(), said)
                    self.assertEqual(bool(self.message()), bool(said))
                    may = (self.kept() or {"can_delete": []})["can_delete"]
                    words = [json.loads((self.dest / name).read_bytes())["contents"] for name in sorted(may)]
                    self.assertEqual(" ".join(words), delete)
                    if said:
                        quiet = all("not read yet" in reason or "fewer than" in reason for reason in said)
                        self.assertEqual(self.logger.log.call_args.args[0], logging.INFO if quiet else logging.WARNING)
                    self.follow(move)
                    self.assert_nothing_lost(before)
                    # Without the cause, the next nights end it, or it is still the same reason.
                    self.no_space = False
                    self.logger.reset_mock()
                    self.night("chs", 2)
                    self.follow(move)
                    self.assert_nothing_lost(before)

    def test_random_nights_and_a_person_who_follows_every_message(self) -> None:
        import random

        from history_service.backup_archive.lifecycle import LocalBackupDirectory, local_payload_digest
        from history_service.scheduled_rotation import REASONS

        rng = random.Random(2065)
        # File names have a random part, and they decide the order within one second.
        self.enterContext(patch(
            "history_service.scheduled_backup.uuid.uuid4", lambda: uuid.UUID(int=rng.getrandbits(128), version=4)
        ))
        delete, seen, mixed, deleted = LocalBackupDirectory.delete, set(), 0, 0
        why = {key: text.split("{")[0] for key, (text, _what, _settles) in REASONS.items()}
        for _case in range(45):
            self.fresh()
            move, start = rng.random() < .3, self.now
            for _night in range(12):
                keep = rng.choice([1, 2, 2, 3])
                files = sorted(self.dest.glob("jbod-*"))
                event = rng.choice(["", "", "", "rot", "locked", "future", "old", "forget", "other", "no_space",
                                    "unreadable", "unreadable", "stuck", "clock", "learn", "flaky", "same_second"])
                if event == "rot" and files:
                    path = rng.choice(files)
                    path.write_bytes(b"X" + path.read_bytes()[1:])
                elif event in ("locked", "future", "old", "no_space"):
                    content = {"contents": rng.choice(["c", "ch", "chs", "s"])} | ({"locked": 1} if event == "locked" else {})
                    self.put(-rng.randrange(1, 40) if event == "future" else rng.randrange(20, 60), json.dumps(content).encode())
                elif event == "forget":
                    self.files_file.unlink(missing_ok=True)
                elif event == "other" and self.files_file.exists():
                    # A newer version that uses the same words for something else.
                    payload = json.loads(self.files_file.read_text()) | {"schema_version": 2}
                    for entry in payload["archives"].values():
                        entry["contents"] = ["config_file", "history_db", "ssh_keys"]
                    self.files_file.write_text(json.dumps(payload))
                elif event == "clock":
                    self.now = start - timedelta(days=rng.randrange(1, 9))
                elif event == "same_second":
                    self.now -= timedelta(days=1)
                elif event == "flaky":
                    self.put(rng.randrange(20, 60), json.dumps({"contents": rng.choice(["c", "ch", "chs", "s"])}).encode())
                before = self.good()
                self.no_space = event == "no_space"
                self.short_read = event == "flaky"
                self.logger.reset_mock()
                target = rng.choice(files).name if files else ""

                def digest(record, folder, event=event, target=target):
                    if event == "unreadable" and record.name >= target:
                        raise OSError("synthetic")
                    return local_payload_digest(record, folder)

                def remove(folder, name, event=event):
                    if event == "stuck":
                        raise PermissionError("synthetic")
                    delete(folder, name)

                with patch("history_service.scheduled_rotation.local_payload_digest", digest), patch.object(
                    LocalBackupDirectory, "delete", remove
                ):
                    if event == "learn":
                        with patch.object(OneShotRotation, "_learn", side_effect=OSError("synthetic")):
                            self.night(rng.choice(["c", "ch", "ch", "chs"]), keep)
                    else:
                        self.night(rng.choice(["c", "ch", "ch", "chs"]), keep)
                self.assert_nothing_lost(before)
                status = read_scheduled_backup_status(self.status_file)
                assert status is not None
                self.assertTrue((self.dest / status["last_artifact_name"]).exists(), "the new backup stays")
                now = self.good()
                text = self.follow(move)
                self.assert_nothing_lost(before)
                self.assert_nothing_lost(now)
                deleted += len(now) - len(self.good())
                reasons = {key for key, words in why.items() if words in text}
                mixed += len(reasons) > 1
                seen |= reasons
        self.assertEqual(seen, set(REASONS), "every message was followed")
        self.assertGreater(mixed, 50)
        self.assertGreater(deleted, 50)

    def test_only_entries_in_the_exact_shape_are_used(self) -> None:
        good = self.night("ch", 9)
        self.night("c", 9)
        first, second = sorted(path.name for path in self.dest.glob("jbod-*"))
        written = json.loads(self.files_file.read_text())
        entry = written["archives"][second]
        lie, content = entry | {"contents": ["config_file", "history_db"]}, (self.dest / second).read_bytes()
        for label, payload in (
            ("a newer version", written | {"schema_version": 2, "archives": written["archives"] | {second: lie}}),
            ("a version that is no number", written | {"schema_version": True, "archives": written["archives"] | {second: lie}}),
            ("no version", {"archives": written["archives"] | {second: lie}}),
            *(
                (f"an entry with {change}", written | {"archives": written["archives"] | {second: lie | change}})
                for change in ({"new": 1}, {"tries": 0}, {"size": True}, {"sha256": "0"}, {"contents": lie["contents"] * 2},
                               {"contents": [*lie["contents"], 1]}, {"contents": "history_db"})
            ),
            ("a list", written | {"archives": [lie]}),
        ):
            with self.subTest(label):
                for path in self.dest.glob("jbod-*"):
                    if path.name not in (first, second):
                        path.unlink()
                (self.dest / second).write_bytes(content)
                self.files_file.write_text(json.dumps(payload))
                self.night("c", 1)
                self.assertTrue((self.dest / first).exists(), good)

    def test_after_publication_nothing_turns_the_run_into_a_failure(self) -> None:
        for days in (3, 2):
            self.put(days, self.archive("ch"))
        reading, module = self.preflight, "history_service.scheduled_rotation."

        def vanish(path: Path, **options: object) -> dict[str, object]:
            if options["expected_groups"] is None:
                Path(path).unlink()
            return reading(path, **options)  # type: ignore[arg-type]

        full = OSError(28, "synthetic")
        for count, (label, change, problem) in enumerate((
            ("a file disappears", patch.object(self, "preflight", vanish), None),
            ("reading fails", patch.object(OneShotRotation, "_learn", side_effect=ValueError("synthetic")), "reading older backups"),
            ("no room to decide", patch(module + "tempfile.TemporaryDirectory", side_effect=full), "deleting older backups"),
            # Nothing newer is known, so the last answer stays on record.
            ("the report fails", patch.object(OneShotRotation, "_report", side_effect=full), "deleting older backups"),
        ), start=1):
            with self.subTest(label):
                self.put(4, self.archive("ch"))
                self.logger.reset_mock()
                with change:
                    self.night("ch", 1)
                status = read_scheduled_backup_status(self.status_file)
                assert status is not None
                self.assertEqual((status["success_count"], status["failure_count"], status["last_error_code"]), (count, 0, None))
                self.assertTrue((self.dest / status["last_artifact_name"]).exists())
                self.assertEqual(self.logger.error.called, label != "a file disappears")
                self.assertFalse(self.logger.warning.called)
                found = json.loads(self.files_file.read_text())["problem"]
                self.assertEqual(found and found["error"].split(":")[0], problem)
        self.night("ch", 1)
        self.assertIsNone(json.loads(self.files_file.read_text())["problem"])
        # The status file cannot be written a second time.
        with patch.object(ScheduledBackupRunner, "_write_status", side_effect=[None, full]) as writes:
            with self.assertLogs("history_service.scheduled_backup", logging.ERROR):
                self.night("ch", 1)
        self.assertEqual(writes.call_count, 2)

    def test_a_failed_clean_up_shows_in_health_and_metrics_until_one_works(self) -> None:
        from app.metrics import ScheduledBackupStatusCollector
        from app.services.backup_health import backup_archive_problems
        from history_service.backup_archive.lifecycle import LocalBackupDirectory

        def shown() -> tuple[int, list[float]]:
            """How many problems /healthz has, and the value of the metric if there is one."""
            with patch.dict(os.environ, {"SCHEDULED_BACKUP_STATUS_FILE": str(self.status_file)}):
                metrics = {metric.name: metric.samples[0].value for metric in ScheduledBackupStatusCollector().collect()}
                self.assertEqual(metrics["truenas_jbod_ui_scheduled_backup_last_error"], 0, "the backup itself is fine")
                return (
                    len(backup_archive_problems(self.root / "absent.json")),
                    [value for name, value in metrics.items() if name.endswith("_cleanup_error")],
                )

        self.night("ch", 1)
        self.assertEqual(shown(), (0, [0]))
        with patch.object(LocalBackupDirectory, "delete", side_effect=PermissionError(13, "synthetic")):
            self.night("ch", 1)
        self.assertEqual(shown(), (1, [1]))
        # It does not go away while the next run is still at work.
        with patch.object(OneShotRotation, "run", side_effect=lambda *_: self.assertEqual(shown(), (1, [1])) or 0):
            self.night("ch", 1)
        # The backup scheduler took over and writes the same status file: the old answer no longer counts.
        status = self.status_file.read_text()
        other = json.loads(status) | {"last_artifact_name": "jbod-scheduled-backup-20310101T000000Z-00000000.tar.zst.enc"}
        self.status_file.write_text(json.dumps(other))
        self.assertEqual(shown(), (0, []))
        self.status_file.write_text(status)
        self.night("ch", 1)
        self.assertEqual(shown(), (0, [0]))
        # Without room to read older backups, none of them can go.
        old = self.put(50, self.archive("ch"))
        self.no_space = True
        self.night("ch", 1)
        self.assertEqual((old.exists(), shown()), (True, (1, [1])))
        self.no_space = False
        self.night("ch", 1)
        self.assertEqual((old.exists(), shown()), (False, (0, [0])))

    def test_the_new_backup_stays_and_dates_in_the_future_take_no_place(self) -> None:
        for days in (-9000, -9001):
            self.put(days, self.archive("ch"))
        for keep in (1, 2):
            for _ in range(4):
                self.night("ch", keep)
                status = read_scheduled_backup_status(self.status_file)
                assert status is not None
                self.assertTrue((self.dest / status["last_artifact_name"]).exists())
            self.assertEqual(self.left(), " ".join(["ch"] * (keep + 2)), "the limit of good ones, and these two")

    def test_unmounted_backup_disk_stops_writes_and_keeps_app_disk_folders_working(self) -> None:
        if not (
            os.path.isdir("/dev/shm")
            and os.access("/dev/shm", os.W_OK)
            and len({os.stat(p).st_dev for p in ("/dev/shm", "/")}) == 2
            and os.stat("/dev/shm").st_dev != os.stat(self.root).st_dev
        ):
            self.skipTest("needs /dev/shm on a filesystem of its own")
        mount_point = self.root / "usb"
        disk = Path(tempfile.mkdtemp(prefix="jbod-oneshot-", dir="/dev/shm"))
        self.addCleanup(shutil.rmtree, disk, True)

        def mount(target: Path | None) -> None:
            if mount_point.is_symlink():
                mount_point.unlink()
            elif mount_point.exists():
                shutil.rmtree(mount_point)
            if target is None:
                mount_point.mkdir()
            else:
                mount_point.symlink_to(target, target_is_directory=True)

        self.status_file = self.status_file.with_name("target-disks.json")
        record = self.status_file.with_name(".target-disks.json.disk")
        # A folder that was always on the app's disk keeps working and writes no disk record.
        self.night("ch", 2)
        self.assertFalse(record.exists())

        # Once seen on its own disk, an unmounted disk stops the job before creating anything there.
        mount(disk)
        self.dest = mount_point / "scheduled"
        self.night("ch", 2)
        self.assertEqual(len(list(disk.rglob("jbod-*"))), 1)

        mount(None)
        with self.assertRaisesRegex(ConnectionError, "Mount the disk and run the backup again, or change the folder"):
            self.night("ch", 2)
        self.assertEqual(list(mount_point.iterdir()), [], "nothing may be written to the app's disk")
        self.assertTrue(record.is_file())
        self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o600)
        status = read_scheduled_backup_status(self.status_file)
        assert status is not None
        self.assertEqual((status["failure_count"], status["last_error_code"]), (1, "BackupDiskNotMounted"))

        from history_service.backup_health import evaluate_backup_health
        problem, = evaluate_backup_health(archive=None, scheduled=status, archive_expected=False, scheduled_expected=True)
        self.assertIn("Mount the disk and run the backup again, or change the folder.", problem.message)

        # Copying the status directory onto the still-mounted device is not an outage.
        mount(disk)
        original = self.status_file
        shutil.copytree(original.parent, disk / "status")
        self.status_file = disk / "status" / original.name
        self.night("ch", 2)
        self.status_file = original

        # A new empty disk works again; a different folder on the app's disk works on purpose.
        replacement = Path(tempfile.mkdtemp(prefix="jbod-oneshot-", dir="/dev/shm"))
        self.addCleanup(shutil.rmtree, replacement, True)
        mount(replacement)
        self.night("ch", 2)
        self.assertEqual(len(list(replacement.rglob("jbod-*"))), 1)
        status = read_scheduled_backup_status(self.status_file)
        assert status is not None
        self.assertIsNone(status["last_error_code"])

        mount(None)
        self.dest = mount_point / "on-purpose"
        self.night("ch", 2)
        self.assertEqual(len(list(self.dest.glob("jbod-*"))), 1)

    def test_a_run_killed_while_reading_has_recorded_its_backup_and_moves_on(self) -> None:
        bad = self.put(5, self.archive("ch"))
        reading = self.preflight

        def preflight(path: Path, **options: object) -> dict[str, object]:
            if Path(path).name == bad.name:
                os._exit(9)
            return reading(path, **options)

        self.preflight = preflight  # type: ignore[method-assign]
        for run in (1, 2):
            child = os.fork()
            if child == 0:
                try:
                    self.night("ch", 1)
                finally:
                    os._exit(1)
            self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), 9)
            self.now += timedelta(days=1)
            status = read_scheduled_backup_status(self.status_file)
            assert status is not None
            self.assertEqual(status["success_count"], run)
        # Two attempts are enough. The archive stays, and the others rotate again.
        self.assertEqual(self.night("ch", 1), "ch ch")
        self.assertEqual(self.kept()["reasons"][0]["files"], [bad.name])

    def test_a_kill_at_any_step_never_costs_a_backup_that_is_still_needed(self) -> None:
        """Fork the job and end it, without any clean-up, at each file operation in turn."""
        for days, letters in ((9, "ch"), (8, "ch"), (7, "c"), (6, "c")):
            self.put(days, self.archive(letters))
        start = self.root / "start"
        shutil.copytree(self.dest, start)
        step, finished = 0, False
        while not finished:
            step += 1
            for path in (*self.dest.iterdir(), *self.status_file.parent.iterdir()):
                path.unlink()
            shutil.copytree(start, self.dest, dirs_exist_ok=True)
            child = os.fork()
            if child == 0:
                seen = [0]

                def kill(event: str, args: tuple) -> None:
                    if event in {"open", "os.link", "os.remove", "os.rename", "os.mkdir"} and str(self.root) in str(args):
                        seen[0] += 1
                        if seen[0] == step:
                            os._exit(9)

                try:
                    sys.addaudithook(kill)
                    self.night("ch", 1)
                    os._exit(0)
                finally:
                    os._exit(1)
            code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
            self.assertIn(code, (0, 9))
            finished = code == 0
            with self.subTest(step=step):
                self.assertIn("ch", self.left().split())
                self.now += timedelta(hours=1)
                self.night("c", 1)
                self.assertIn("ch", self.left().split())
                for _ in range(2):
                    self.night("c", 1)
                self.assertEqual(self.left(), "ch c", "it settles whatever the kill left behind")
                self.assertEqual(self.kept()["count"], 1)
        self.assertGreater(step, 30)


@unittest.skipIf(os.geteuid() == 0, "root may give files away, a pod without root may not")
class KubernetesBackupTests(unittest.TestCase):
    """Split volumes that belong to root and the pod's fsGroup, as the kubelet leaves them (#1676)."""

    GROUP = next((group for group in os.getgroups() if group != os.getegid()), os.getegid())

    def pod(self, name: str) -> Path:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / name
        for volume in ("config", "data", "history", "backups", "secret/..data", "tmp"):
            (root / volume).mkdir(parents=True)
        (root / "secret/..data/passphrase").write_text("synthetic")
        (root / "secret/..data/passphrase").chmod(0o440)
        os.chown(root / "secret/..data/passphrase", -1, self.GROUP)
        (root / "secret/passphrase").symlink_to("..data/passphrase")
        self.mount(root)
        return root

    def mount(self, root: Path) -> None:
        for path in [path for volume in ("config", "data", "history", "backups") for path in (root / volume, *(root / volume).rglob("*"))]:
            os.chown(path, -1, self.GROUP)
            path.chmod(stat.S_IMODE(path.stat().st_mode) | (0o2770 if path.is_dir() else 0o660))

    def run_job(self, root: Path, main, *arguments: str, code: int = 0, **settings: str) -> str:
        from history_service.config import get_history_settings
        from history_service.system_backup import default_backup_included_paths

        volumes = {(root / name).stat().st_ino for name in ("config", "data", "history", "backups")}
        real_stat = os.stat

        def volumes_belong_to_root(*args, **kwargs):
            found = real_stat(*args, **kwargs)
            if found.st_ino not in volumes:
                return found
            return os.stat_result([*found[:4], 0, *found[5:]], {"st_mtime_ns": found.st_mtime_ns, "st_ctime_ns": found.st_ctime_ns})

        environment = {
            "KUBERNETES_SERVICE_HOST": "cluster.example.test", "APP_GID": str(self.GROUP),
            "APP_CONFIG_PATH": str(root / "config/config.yaml"), "HISTORY_SQLITE_PATH": str(root / "history/history.db"),
            "SCHEDULED_BACKUP_ENABLED": "true", "SCHEDULED_BACKUP_RETENTION_COUNT": "3",
            "SCHEDULED_BACKUP_DIR": str(root / "backups"), "SCHEDULED_BACKUP_STATUS_FILE": str(root / "backups/status.json"),
            "SCHEDULED_BACKUP_PASSPHRASE_FILE": str(root / "secret/passphrase"),
            "SCHEDULED_BACKUP_INCLUDED_GROUPS_JSON": json.dumps(default_backup_included_paths()),
        }
        if (root / "history/segments").exists():
            environment["HISTORY_SEGMENT_CATALOG_PATH"] = str(root / "history/segments/catalog.json")
        environment.update(settings)
        output = io.StringIO()
        get_history_settings.cache_clear()
        self.addCleanup(get_history_settings.cache_clear)
        with (
            patch.dict(os.environ, environment, clear=True), patch.object(tempfile, "tempdir", str(root / "tmp")),
            patch("os.stat", volumes_belong_to_root), patch.object(sys, "argv", ["job", *arguments]),
            patch("history_service.scheduled_backup_main.configure_service_logging"), contextlib.redirect_stdout(output),
        ):
            self.assertEqual(main(), code, output.getvalue())
        self.mount(root)  # The next pod.
        return output.getvalue()

    def fill(self, root: Path, name: str) -> None:
        from history_service.store import HistoryStore

        (root / "config/config.yaml").write_text(f"systems:\n  - id: {name}\n")
        store = HistoryStore(str(root / "history/history.db"))
        store.health_truth_upgrade_cutover(f"2026-01-01T00:00:00+00:00 {name}")
        self.mount(root)

    def content(self, root: Path) -> tuple[str, list[str]]:
        with closing(sqlite3.connect(root / "history/history.db")) as connection:
            return (root / "config/config.yaml").read_text(), list(connection.iterdump())

    def test_backup_and_restore_work_in_every_new_pod_and_keep_the_earlier_state(self) -> None:
        from history_service import restore_backup_main, scheduled_backup_main
        from history_service.config import HistorySettings
        from history_service.store import HistoryStore
        from history_service.system_backup import SystemBackupService

        source, fresh, used = self.pod("source"), self.pod("fresh"), self.pod("used")
        self.fill(source, "alpha")
        self.fill(used, "beta")
        for _ in range(2):
            self.run_job(source, scheduled_backup_main.main)
        status = source / "backups/status.json"
        self.assertIsNone(read_scheduled_backup_status(status))
        with patch.dict(os.environ, {"KUBERNETES_SERVICE_HOST": "cluster.example.test"}):
            self.assertEqual(read_scheduled_backup_status(status)["success_count"], 2)
        backup = str(next((source / "backups").glob("jbod-*.enc")))
        alpha, beta = self.content(source), self.content(used)

        self.run_job(fresh, restore_backup_main.main, backup, "--apply")
        self.assertEqual(self.content(fresh), alpha)
        self.assertIn("Nothing was changed.", self.run_job(used, restore_backup_main.main, backup))
        self.assertEqual(self.content(used), beta)
        database = used / "history/history.db"
        earlier = database.read_bytes()
        said = self.run_job(used, restore_backup_main.main, backup, "--apply")
        self.assertEqual(self.content(used), alpha)
        renamed, = database.parent.glob("history.db.before-restore-*")
        self.assertEqual(renamed.read_bytes(), earlier)
        self.assertIn(f"Kept earlier files: {renamed}", said)
        kept = next((used / "backups").glob("before-restore-*.enc"))
        self.run_job(used, restore_backup_main.main, kept.name, "--apply")
        self.assertEqual(self.content(used), beta)

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(source / "config/config.yaml")}):
            artifact = SystemBackupService(
                HistorySettings(sqlite_path=str(source / "history/history.db")), HistoryStore(str(source / "history/history.db")),
            ).export_bundle_to_file(included_paths=["config_file", "history_db"])
        self.addCleanup(artifact.cleanup)
        planted = used / "backups/jbod-scheduled-backup-planted.tar.zst.enc"
        shutil.copy(artifact.path, planted)
        before = {path: path.is_file() and path.read_bytes() for path in used.rglob("*")}
        for arguments in ((planted.name,), (planted.name, "--apply")):
            self.assertIn("not encrypted", self.run_job(used, restore_backup_main.main, *arguments, code=1))
            self.assertEqual({path: path.is_file() and path.read_bytes() for path in used.rglob("*")}, before)

    def stopped_at(self, root: Path, target: str, backup: str, before=lambda: None) -> int:
        """A restore in another process that stands still where it would call ``target``."""
        from history_service import restore_backup_main

        reached, tell = os.pipe()
        ended, running = os.pipe()  # Closes when this test ends, also if it is killed. Then the process ends too.
        self.addCleanup(os.close, reached)
        self.addCleanup(os.close, running)
        process = os.fork()
        if not process:
            os.close(running)

            def stop(*_args, **_kwargs):
                before()
                os.write(tell, b"x")
                os.read(ended, 1)
                os._exit(1)

            try:
                with patch(target, stop):
                    self.run_job(root, restore_backup_main.main, backup, "--apply")
            finally:
                os._exit(1)
        os.close(tell)
        os.close(ended)
        self.assertEqual(os.read(reached, 1), b"x")
        return process

    def kill(self, process: int, root: Path) -> None:
        os.kill(process, signal.SIGKILL)
        os.waitpid(process, 0)
        self.mount(root)

    def test_damaged_history_is_kept_and_replaced_also_after_a_kill(self) -> None:
        from history_service import restore_backup_main, scheduled_backup_main

        source = self.pod("source")
        self.fill(source, "alpha")
        self.run_job(source, scheduled_backup_main.main)
        backup, alpha = str(next((source / "backups").glob("jbod-*.enc"))), self.content(source)
        for lost_database in (False, True):
            with self.subTest(lost_database=lost_database):
                used = self.pod("used")
                self.fill(used, "beta")
                database = used / "history/history.db"
                damaged = Path(f"{database}-wal") if lost_database else database
                if lost_database:
                    database.unlink()
                damaged.write_bytes(b"damaged" * 100)
                self.mount(used)
                self.kill(self.stopped_at(used, "history_service.store.HistoryStore._publish_replacement", backup), used)
                self.run_job(used, restore_backup_main.main, backup, "--apply")
                self.assertEqual(self.content(used), alpha)
                copies, = (used / "history").glob("history-before-restore-*")
                self.assertEqual((copies / damaged.name).read_bytes(), b"damaged" * 100)

    def test_sound_history_that_cannot_be_backed_up_is_kept(self) -> None:
        from history_service import restore_backup_main, scheduled_backup_main

        source, used = self.pod("source"), self.pod("used")
        self.fill(source, "alpha")
        self.fill(used, "beta")
        self.run_job(used, scheduled_backup_main.main)
        with closing(sqlite3.connect(used / "history/history.db")) as connection:  # Older versions allowed this.
            connection.execute("UPDATE history_maintenance_state SET backup_at = backup_at || ?", ("x" * 300,))
            connection.commit()
        self.run_job(source, scheduled_backup_main.main)
        backup, before = str(next((source / "backups").glob("jbod-*.enc"))), self.content(used)[1]
        database = used / "history/history.db"
        real_copy, real_save = shutil.copy2, ScheduledBackupRunner.save_copy

        def rotate() -> None:
            shutil.copyfile(database, used / "tmp/new")
            os.replace(used / "tmp/new", database)

        def copy_then(action):
            def copy(*args, **kwargs):
                real_copy(*args, **kwargs)
                action()
            return patch("shutil.copy2", copy)

        def rotate_during_backup(runner, name):
            try:
                return real_save(runner, name)
            finally:
                rotate()

        def no_settings(runner, name):
            if "history_db" in runner.included_groups:
                return real_save(runner, name)
            raise OSError(errno.ENOSPC, "synthetic")

        @contextlib.contextmanager
        def open_writer():
            with closing(sqlite3.connect(database, isolation_level=None)) as connection:
                connection.execute("BEGIN IMMEDIATE")
                yield

        def files() -> dict[Path, bytes]:
            return {path: path.read_bytes() for folder in ("backups", "history", "config") for path in (used / folder).rglob("*")
                    if path.is_file()}

        for label, trouble, text in (
            ("no space", patch("history_service.restore_backup_main.require_space", side_effect=NoSpaceError("synthetic")), "could not be copied"),
            ("full halfway", copy_then(lambda: (_ for _ in ()).throw(OSError(errno.ENOSPC, "synthetic"))), "could not be copied"),
            ("settings fail", patch.object(ScheduledBackupRunner, "save_copy", no_settings), "No space left"),
            ("open writer", open_writer(), "still in use"),
            ("rotation during the copy", copy_then(rotate), "still in use"),
            ("rotation during the backup", patch.object(ScheduledBackupRunner, "save_copy", rotate_during_backup), "still in use"),
        ):
            with self.subTest(label), trouble:
                held = files()
                said = self.run_job(used, restore_backup_main.main, backup, "--apply", code=1)
                self.assertIn(text, said)
                self.assertEqual(files(), held)
                self.assertEqual(list((used / "history").glob("*history-before-restore-*")), [])
        said = self.run_job(used, restore_backup_main.main, backup, "--apply")
        self.assertEqual(self.content(used), self.content(source))
        kept, = (used / "history").glob("history-before-restore-*")
        with closing(sqlite3.connect(kept / "history.db")) as connection:
            self.assertEqual(list(connection.iterdump()), before)
        self.assertIn(str(kept), said)
        self.assertNotIn("damaged", said)

    def test_damaged_segmented_history_is_kept_and_replaced(self) -> None:
        from history_service import restore_backup_main, scheduled_backup_main
        from history_service.segment_migration import migrate_segmented_history

        def segmented(name: str) -> Path:
            root = self.pod(name)
            self.fill(root, name)
            with closing(sqlite3.connect(root / "history/history.db")) as connection:
                connection.execute(
                    "INSERT INTO metric_samples (observed_at, system_id, enclosure_key, slot, slot_label, metric_name, value_integer) "
                    "VALUES ('2026-01-01T00:00:00+00:00', ?, 'shelf', 1, '1', 'temperature_c', 30)", (name,))
                connection.commit()
                connection.execute("PRAGMA journal_mode=DELETE")
            migrate_segmented_history(
                source=root / "history/history.db", segments_directory=root / "history/segments",
                cutoff="2026-06-01T00:00:00+00:00", key_id="synthetic", apply=True,
            )
            self.mount(root)
            return root

        def files(folder: Path) -> dict[str, bytes]:
            return {str(path.relative_to(folder)): path.read_bytes() for path in folder.rglob("*")
                    if path.is_file() and path.parts[len(folder.parts)] in ("history.db", "segments")}

        source = segmented("alpha")
        self.run_job(source, scheduled_backup_main.main)
        backup, alpha = str(next((source / "backups").glob("jbod-*.enc"))), files(source / "history/segments")
        for damage in ("none, but a file that no backup holds", "database", "segment", "catalog", "only a segment left"):
            with self.subTest(damage=damage):
                used = segmented("beta")
                database, catalog = used / "history/history.db", used / "history/segments/catalog.json"
                if damage.startswith("none"):
                    (used / "history/segments/.v1-rollback.sqlite3").write_bytes(b"only here")
                elif damage == "database":
                    database.write_bytes(b"damaged")
                elif damage == "segment":
                    next((used / "history/segments").glob("segment-*")).unlink()
                elif damage == "catalog":
                    catalog.write_bytes(b"{damaged")
                else:
                    database.unlink()
                    catalog.unlink()
                self.mount(used)
                before = files(used / "history")
                said = self.run_job(used, restore_backup_main.main, backup, "--apply")
                self.assertEqual(files(used / "history/segments"), alpha)
                renamed, = (used / "history").glob("segments.before-restore-*")
                self.assertEqual(
                    {path.name: path.read_bytes() for path in renamed.iterdir()},
                    {Path(name).name: data for name, data in before.items() if name.startswith("segments/")})
                self.assertIn(str(renamed), said)
                for kept in (used / "history").glob("history-before-restore-*"):
                    self.assertEqual(files(kept), before)
                    self.assertIn(str(kept), said)

        used = segmented("beta")
        inside, link = used / "history/segments/backups", used / "backups/link"
        inside.mkdir(mode=0o700)
        link.symlink_to(inside)
        shutil.copy(backup, inside / "chosen.enc")
        before = files(used / "history")
        for folder, chosen in (
            (inside, "chosen.enc"), (used / "backups/../history/segments/backups", "chosen.enc"), (link, "chosen.enc"),
            (used / "history", backup), (used / "backups", str(inside / "chosen.enc")), (used / "backups", "link/chosen.enc"),
        ):
            with self.subTest(folder=folder, chosen=chosen):
                setting = {"SCHEDULED_BACKUP_DIR": str(folder)}
                refused = self.run_job(used, restore_backup_main.main, chosen, "--apply", code=1, **setting)
                self.assertIn("Nothing was changed.", refused)
                self.assertIn(str(used / "history/segments"), refused)
                shown = self.run_job(used, restore_backup_main.main, chosen, **setting)
                self.assertIn(refused.removeprefix("The backup was not restored. ValueError: ").strip(), shown)
                self.assertEqual(files(used / "history"), before)
                self.assertEqual([path for path in used.rglob("*before-restore-*")], [])

    def test_a_second_restore_stops_while_one_runs_and_works_after_a_kill(self) -> None:
        from history_service import restore_backup_main, scheduled_backup_main

        source, used = self.pod("source"), self.pod("used")
        self.fill(source, "alpha")
        self.fill(used, "beta")
        self.run_job(source, scheduled_backup_main.main)
        backup, alpha = str(next((source / "backups").glob("jbod-*.enc"))), self.content(source)
        unfinished = used / "backups/.before-restore-20260101T000000.000000Z.tar.zst.enc.synthetic.tmp"
        for target, keeps_copy in (
            ("history_service.scheduled_backup.ScheduledBackupRunner._publish", False),
            ("history_service.system_backup._ImportActivationTransaction.activate_history", True),
        ):
            with self.subTest(target=target):
                process = self.stopped_at(used, target, backup, lambda: unfinished.write_bytes(b"synthetic"))
                said = self.run_job(used, restore_backup_main.main, backup, "--apply", code=1)
                self.assertIn("Another restore is still running", said)
                self.assertNotIn("interrupted", said)
                self.assertEqual(len(list((used / "backups").glob("before-restore-*"))), int(keeps_copy))
                self.kill(process, used)
                # Another try runs. The first one's work folder still holds the earlier files.
                process = self.stopped_at(used, target, backup)
                before = {path: path.is_file() and path.read_bytes() for path in used.rglob("*")}
                self.run_job(used, restore_backup_main.main, backup)
                self.run_job(used, restore_backup_main.main, backup, "--apply", code=1)
                self.assertEqual({path: path.is_file() and path.read_bytes() for path in used.rglob("*")}, before)
                self.kill(process, used)
                before = {path: path.is_file() and path.read_bytes() for path in used.rglob("*")}
                self.run_job(used, restore_backup_main.main, backup)
                self.assertEqual({path: path.is_file() and path.read_bytes() for path in used.rglob("*")}, before)
                self.run_job(used, restore_backup_main.main, backup, "--apply")
                self.assertEqual(self.content(used), alpha)
                self.assertFalse(unfinished.exists())
                self.assertEqual(list((used / "tmp").iterdir()), [])
                for copy in (used / "backups").glob("before-restore-*"):
                    copy.unlink()


class ScheduledBackupDeploymentContractTests(unittest.TestCase):
    def test_disabled_one_shot_exits_without_opening_history_or_backup_state(self) -> None:
        from history_service import scheduled_backup_main

        with (
            patch.dict(os.environ, {"SCHEDULED_BACKUP_ENABLED": "false"}, clear=False),
            patch.object(scheduled_backup_main, "configure_service_logging"),
            patch.object(scheduled_backup_main, "get_history_settings") as get_history_settings,
        ):
            self.assertEqual(scheduled_backup_main.main(), 0)

        get_history_settings.assert_not_called()

    def test_enabled_one_shot_forwards_segment_catalog_to_history_store(self) -> None:
        from history_service import scheduled_backup_main

        settings = ScheduledBackupSettings(
            enabled=True,
            destination_dir="/tmp/scheduled-destination",
            status_file="/tmp/scheduled-status.json",
            retention_count=1,
            included_groups=["history_db"],
            passphrase_file="/tmp/scheduled-passphrase",
            app_gid=10001,
        )
        history_settings = MagicMock(
            sqlite_path="/tmp/hot.db",
            segment_catalog_path="/tmp/segments/catalog.json",
        )
        runner = MagicMock()
        runner.run_once.return_value = {
            "last_size_bytes": 1,
            "last_retention_removed": 0,
        }

        with (
            patch.object(scheduled_backup_main, "configure_service_logging"),
            patch.object(scheduled_backup_main, "load_scheduled_backup_settings", return_value=settings),
            patch.object(
                scheduled_backup_main,
                "get_history_settings",
                return_value=history_settings,
            ),
            patch.object(scheduled_backup_main, "HistoryStore") as history_store,
            patch.object(scheduled_backup_main, "SystemBackupService"),
            patch.object(
                scheduled_backup_main,
                "ScheduledBackupRunner",
                return_value=runner,
            ) as runner_factory,
        ):
            self.assertEqual(scheduled_backup_main.main(), 0)

        history_store.assert_called_once_with(
            "/tmp/hot.db",
            recover_unreadable_database=False,
            initialize=False,
            segment_catalog_path="/tmp/segments/catalog.json",
        )
        self.assertEqual(runner_factory.call_args.kwargs["app_gid"], 10001)
        # #397: the one-shot job defaults to the fast FULL format.
        self.assertEqual(runner_factory.call_args.kwargs["archive_format"], "tar.zst")

    def test_one_shot_archive_format_defaults_to_tar_zst_and_reads_the_env_switch(self) -> None:
        self.assertEqual(ScheduledBackupSettings().archive_format, "tar.zst")
        with patch.dict(os.environ, {"BACKUP_FULL_ARCHIVE_FORMAT": ""}, clear=False):
            self.assertEqual(load_scheduled_backup_settings(ScheduledBackupSettings).archive_format, "tar.zst")
        with patch.dict(os.environ, {"BACKUP_FULL_ARCHIVE_FORMAT": " 7Z "}, clear=False):
            self.assertEqual(load_scheduled_backup_settings(ScheduledBackupSettings).archive_format, "7z")
        with patch.dict(os.environ, {"BACKUP_FULL_ARCHIVE_FORMAT": "zip"}, clear=False):
            with self.assertRaisesRegex(ValueError, "BACKUP_FULL_ARCHIVE_FORMAT in .env must be one of 7z, tar.zst"):
                load_scheduled_backup_settings(ScheduledBackupSettings)

    def test_runner_module_has_no_network_server_or_docker_control_dependency(self) -> None:
        source = (Path(__file__).resolve().parents[1] / "history_service/scheduled_backup_main.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("uvicorn", source)
        self.assertNotIn("docker", source.lower())
        self.assertNotIn("admin_service", source)
        self.assertRegex(source, re.compile(r"def main\("))


class BackupJobsReadOnlyHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        from history_service.config import get_history_settings
        from history_service.system_backup import DEFAULT_BACKUP_GROUP_KEYS

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = root / "history" / "history.db"
        self.db.parent.mkdir(mode=0o770)
        self.config = root / "config.yaml"
        self.config.write_text(
            "systems:\n  - id: primary\n    label: Primary\n    truenas:\n      host: 127.0.0.1\n"
            "backups:\n  full:\n    enabled: true\n", encoding="utf-8",
        )
        status = root / "status"
        status.mkdir()
        status.chmod(0o2750)
        self.oneshot = status / "scheduled.json"
        self.archive = status / "archive.json"
        self.dest = root / "dest"
        phrase = root / "passphrase"
        phrase.write_text("synthetic-passphrase", encoding="utf-8")
        phrase.chmod(0o600)
        self.enterContext(patch.dict(os.environ, {
            "APP_CONFIG_PATH": str(self.config), "APP_GID": str(os.getegid()),
            "HISTORY_SQLITE_PATH": str(self.db), "HISTORY_BACKUP_DIR": str(root / "backups"),
            "SCHEDULED_BACKUP_ENABLED": "true", "SCHEDULED_BACKUP_DIR": str(self.dest),
            "SCHEDULED_BACKUP_STATUS_FILE": str(self.oneshot), "SCHEDULED_BACKUP_RETENTION_COUNT": "3",
            "SCHEDULED_BACKUP_INCLUDED_GROUPS_JSON": json.dumps(DEFAULT_BACKUP_GROUP_KEYS),
            "SCHEDULED_BACKUP_PASSPHRASE_FILE": str(phrase),
            "BACKUP_ARCHIVE_DIR": str(root / "local"), "BACKUP_ARCHIVE_STATE_DIR": str(root / "state"),
            "BACKUP_JOURNAL_PATH": str(root / "journal.jsonl"), "BACKUP_ARCHIVE_STATUS_FILE": str(self.archive),
            "BACKUP_ARCHIVE_PASSPHRASE_FILE": str(phrase),
        }))
        get_history_settings.cache_clear()
        self.addCleanup(get_history_settings.cache_clear)

    def _both_jobs(self, *, success: bool, advice: bool = True) -> dict:
        from history_service import scheduled_backup_main
        from history_service.backup_archive.policy import load_backup_policy
        from history_service.backup_scheduler.main import build_scheduler
        from history_service.backup_scheduler.service import read_archive_status
        from history_service.startup import HistoryStartupError

        before = sorted(self.db.parent.iterdir())
        self.oneshot.unlink(missing_ok=True)
        self.archive.unlink(missing_ok=True)
        with patch.object(scheduled_backup_main, "configure_service_logging"), self.assertLogs(scheduled_backup_main.logger) as logs:
            self.assertEqual(scheduled_backup_main.main(), 0 if success else 1)
        self.assertEqual(sorted(self.db.parent.iterdir()), before)
        status = read_scheduled_backup_status(self.oneshot)
        assert status is not None
        self.assertEqual(status["success_count"], int(success))
        self.assertEqual(status["failure_count"], int(not success))
        with closing(build_scheduler(load_backup_policy(self.config, os.environ))) as scheduler:
            if success:
                scheduler.run_now("full")
            else:
                with self.assertRaises((ValueError, sqlite3.DatabaseError, HistoryStartupError)):
                    scheduler.run_now("full")
        self.assertEqual(sorted(self.db.parent.iterdir()), before)
        result = read_archive_status(self.archive)
        assert result is not None
        self.assertIs(result["classes"]["full"]["ok"], success)
        if not success:
            # Both places a person looks say what to do, where a repair is needed.
            for text in (logs.output[-1], result["classes"]["full"]["detail"]):
                self.assertEqual("Restore a backup in Admin" in text, advice)
        return status

    def test_damaged_database_fails_and_stays_untouched_in_both_jobs(self) -> None:
        from history_service.store import HistoryStore

        HistoryStore(str(self.db))
        with closing(sqlite3.connect(self.db)) as history:
            root = history.execute("SELECT rootpage FROM sqlite_master WHERE name = 'slot_events'").fetchone()[0]
        healthy = self.db.read_bytes()
        page = healthy[:100] + b"\xff" * 100 + healthy[200:]
        table = (root - 1) * 4096
        found_after_the_copy = healthy[:table] + b"\xff" * 100 + healthy[table + 100:]
        for payload in (page, found_after_the_copy, b"damaged header!" * 50, b""):
            with self.subTest(damage="data page" if payload is found_after_the_copy else payload[:16]):
                self.db.write_bytes(payload)
                self._both_jobs(success=False)
                self.assertEqual(self.db.read_bytes(), payload)

    def _manual_export(self, *, debug: bool = False):
        from history_service.config import get_history_settings
        from history_service.store import HistoryStore
        from history_service.system_backup import SystemBackupService

        settings = get_history_settings()
        store = HistoryStore(
            str(self.db), recover_unreadable_database=False, initialize=False,
            segment_catalog_path=settings.segment_catalog_path,
        )
        service = SystemBackupService(settings, store)
        return (service.export_debug_bundle if debug else service.export_bundle)(packaging="tar.zst")

    def test_a_manual_export_refuses_the_damage_that_the_jobs_refuse(self) -> None:
        from history_service.store import HistoryStore

        HistoryStore(str(self.db))
        self.assertTrue(self._manual_export())
        with closing(sqlite3.connect(self.db)) as history:
            root = history.execute("SELECT rootpage FROM sqlite_master WHERE name = 'slot_events'").fetchone()[0]
        content = bytearray(self.db.read_bytes())
        content[(root - 1) * 4096:(root - 1) * 4096 + 100] = b"\xff" * 100
        self.db.write_bytes(content)
        with self.assertRaisesRegex(ValueError, "Restore a backup in Admin"):
            self._manual_export()
        self.assertEqual(self.db.read_bytes(), content)

    def test_a_manual_export_refuses_row_counts_that_a_restore_refuses(self) -> None:
        from history_service.store import HistoryStore, ImportCountError

        HistoryStore(str(self.db))
        with closing(sqlite3.connect(self.db)) as history, history:
            history.execute("UPDATE history_table_counts SET row_count = 1 WHERE table_name = 'slot_events'")
        with self.assertRaisesRegex(ImportCountError, "row counts do not match"):
            self._manual_export()
        self._both_jobs(success=False, advice=False)

    def test_history_of_a_newer_release_asks_for_that_release_and_for_no_restore(self) -> None:
        from history_service.store import CURRENT_SCHEMA_VERSION, HistoryStore

        HistoryStore(str(self.db))
        with closing(sqlite3.connect(self.db)) as history:
            history.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION + 1}")
        with self.assertRaisesRegex(ValueError, "too old for this History"):
            self._manual_export()
        self._both_jobs(success=False, advice=False)

    def _segmented_history(self) -> tuple[Path, Path]:
        from history_service.config import get_history_settings
        from history_service.store import HistoryStore
        from tests.test_segmented_history_reader import _populate_history_source, _write_covering_catalog

        HistoryStore(str(self.db))
        folder = self.db.parent / "segments"
        folder.mkdir(mode=0o700)
        segment, catalog = folder / "segment-1.sqlite3", folder / "catalog.json"
        _populate_history_source(segment, first_id=1, samples=(("2025-01-01T00:00:00+00:00", "temperature_c"),))
        _write_covering_catalog(catalog, [segment])
        content = json.loads(catalog.read_text(encoding="utf-8"))
        content["segments"][0]["sealed_at"] = "2025-02-01T00:00:00+00:00"
        catalog.write_text(json.dumps(content), encoding="utf-8")
        self.enterContext(patch.dict(os.environ, HISTORY_SEGMENT_CATALOG_PATH=str(catalog)))
        get_history_settings.cache_clear()
        return segment, catalog

    def test_a_missing_or_damaged_segment_gets_the_advice_for_segmented_history(self) -> None:
        from history_service.segment_reader import HistoryStorageUnavailableError, SegmentLimitError
        from history_service.store_backup import is_damage

        segment, catalog = self._segmented_history()
        healthy = segment.read_bytes()
        self._both_jobs(success=True)
        self.assertTrue(self._manual_export())
        for damage, left in (("missing", None), ("cut", healthy[:-1]), ("changed", healthy[:-1] + b"\xff")):
            with self.subTest(damage):
                segment.unlink(missing_ok=True)
                if left is not None:
                    segment.write_bytes(left)
                self._both_jobs(success=False)
                with self.assertRaisesRegex(ValueError, "A restart can't start a new one"):
                    self._manual_export()
        segment.write_bytes(healthy)
        limit = HistoryStorageUnavailableError("synthetic")
        limit.__cause__ = SegmentLimitError("synthetic")
        for no_damage in (limit, OSError(28, "No space left on device")):
            self.assertFalse(is_damage(no_damage))
        # A failed read of the catalog says nothing about its content; a cut one is damage.
        failed_read = OSError(5, "Input/output error")
        with patch("history_service.segment_reader.read_descriptor", side_effect=failed_read):
            with self.assertRaises(HistoryStorageUnavailableError):
                self._manual_export()
        catalog.write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "A restart can't start a new one"):
            self._manual_export()

    def test_pending_segmented_recovery_is_named_and_says_what_to_do(self) -> None:
        from history_service import restore_marker
        from history_service.backup_scheduler.service import MAX_DETAIL_CHARS, read_archive_status
        from history_service.segment_catalog import MIGRATION_PENDING_MARKER, activation_pending_path

        _segment, catalog = self._segmented_history()
        for marker, reason in (
            (activation_pending_path(self.db), "rotation or restore was interrupted.*Restart History.*log"),
            (catalog.parent / MIGRATION_PENDING_MARKER, "migration was interrupted.*finish or undo.*log"),
            (self.db.parent / restore_marker.NAME, "A restore was interrupted.*Admin"),
            (Path(f"{self.db}.damaged-before-restore-20260101T000000.000000Z.pending"), "restore was interrupted.*in Admin"),
        ):
            with self.subTest(reason):
                marker.write_text("{}", encoding="utf-8")
                for debug in (False, True):
                    with self.assertRaisesRegex(ValueError, reason) as raised:
                        self._manual_export(debug=debug)
                self._both_jobs(success=False, advice=False)
                status = read_archive_status(self.archive)
                assert status is not None
                detail = status["classes"]["full"]["detail"]
                self.assertTrue(detail.endswith(str(raised.exception)), detail)
                self.assertLess(len(detail), MAX_DETAIL_CHARS)
                marker.unlink()

    def test_files_beside_or_instead_of_a_healthy_segment_get_no_advice_to_restore(self) -> None:
        segment, _catalog = self._segmented_history()
        kept = self.db.parent.parent / "kept.sqlite3"

        def refused(message: str) -> None:
            for debug in (False, True):
                with self.assertRaisesRegex(ValueError, message) as raised:
                    self._manual_export(debug=debug)
                self.assertNotIn("Restore a backup", str(raised.exception))
            self._both_jobs(success=False, advice=False)

        for suffix in ("-shm", "-wal", "-journal"):
            with self.subTest(suffix):
                sidecar = Path(f"{segment}{suffix}")
                sidecar.touch()
                refused("has SQLite sidecar state")
                sidecar.unlink()
        with self.subTest("hard link"):
            os.link(segment, kept)
            refused("has a second name")
        with self.subTest("symbolic link"):
            segment.unlink()
            segment.symlink_to(kept)
            refused("must be a regular file")
        with self.subTest("folder"):
            segment.unlink()
            segment.mkdir()
            refused("must be a regular file")

    def test_locked_database_is_a_recorded_failure_not_an_endless_wait(self) -> None:
        from history_service.store import HistoryStore

        HistoryStore(str(self.db))
        connect = sqlite3.connect
        with closing(connect(self.db)) as writer:
            writer.execute("PRAGMA journal_mode=DELETE")
            writer.execute("BEGIN EXCLUSIVE")
            with patch("sqlite3.connect", lambda *args, **options: connect(*args, **{**options, "timeout": 0})):
                self._both_jobs(success=False, advice=False)
        self._both_jobs(success=True)

    def test_history_closing_as_the_copy_starts_leaves_no_log_behind(self) -> None:
        """An empty log owned by the backup user can keep History from opening its database."""
        from history_service.store import HistoryStore

        HistoryStore(str(self.db))
        jobs = HistoryStore(str(self.db), recover_unreadable_database=False, initialize=False)
        history = sqlite3.connect(self.db)
        history.execute("INSERT INTO history_maintenance_state VALUES ('synthetic', '', 'ready')")
        history.commit()

        def history_closes_first(connection: sqlite3.Connection) -> closing:
            history.close()
            return closing(connection)

        with patch("history_service.store_backup.closing", history_closes_first):
            self.assertIsNotNone(jobs.create_backup(self.dest))
        self.assertEqual(list(self.db.parent.iterdir()), [self.db])

    def test_install_without_history_backs_up_other_groups_without_creating_db(self) -> None:
        from history_service.config import get_history_settings

        absent = self._both_jobs(success=True)["last_absent_groups"]
        self.assertIn("history_db", absent)
        self.assertNotIn("config_file", absent)
        self.assertFalse(self.db.exists())
        # The record of an interrupted rotation has a hidden name, and is the only trace left here.
        marker = self.db.with_name(".history.db.segmented-activation-pending.json")
        marker.touch()
        self._both_jobs(success=False, advice=False)
        marker.unlink()
        # Only used History is ever segmented, so an empty folder is then a loss.
        with patch.dict(os.environ, HISTORY_SEGMENT_CATALOG_PATH=str(self.db.parent / "segments" / "catalog.json")):
            get_history_settings.cache_clear()
            self._both_jobs(success=False)

    @unittest.skipUnless(shutil.which("7z"), "real 7z executable unavailable")
    def test_an_empty_file_survives_a_7z_backup_of_both_jobs_and_a_restore(self) -> None:
        from history_service.config import get_history_settings
        from history_service.store import HistoryStore
        from history_service.system_backup import SystemBackupService

        self.config.write_text(self.config.read_text() + "    archive_format: 7z\n", encoding="utf-8")
        overrides = self.config.with_name("runtime-overrides.yaml")
        overrides.touch()
        with patch.dict(os.environ, BACKUP_FULL_ARCHIVE_FORMAT="7z"):
            self.assertNotIn("runtime_overrides_file", self._both_jobs(success=True)["last_absent_groups"])
        service = SystemBackupService(get_history_settings(), HistoryStore(str(self.db), initialize=False))
        archives = [*self.dest.glob("*.7z"), *(self.db.parents[1] / "local" / "full").glob("*.7z")]
        self.assertEqual(len(archives), 2)
        for archive in archives:
            for content in (None, b"{}\n"):
                with self.subTest(archive=archive.parent.name, before_restore=content):
                    overrides.unlink(missing_ok=True) if content is None else overrides.write_bytes(content)
                    service.import_bundle_from_file(archive, passphrase="synthetic-passphrase")
                    self.assertEqual(overrides.read_bytes(), b"")

    def test_healthy_history_backup_preserves_wal_rows(self) -> None:
        from history_service.config import get_history_settings
        from history_service.store import HistoryStore
        from history_service.system_backup import SystemBackupService

        store = HistoryStore(str(self.db))
        with closing(sqlite3.connect(self.db)) as writer:
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            writer.execute(
                "INSERT INTO slot_events (observed_at, system_id, enclosure_key, slot, slot_label, event_type, details_json) "
                "VALUES ('2026-09-01T00:00:00+00:00', 'primary', 'enc1', 1, '1', 'state_change', '{}')"
            )
            writer.commit()
            query = "SELECT count(*) FROM slot_events"
            with closing(sqlite3.connect(self.db.as_uri() + "?immutable=1", uri=True)) as main:
                self.assertEqual(main.execute(query).fetchone(), (0,))
            status = self._both_jobs(success=True)
            log = {path: path.read_bytes() for path in self.db.parent.iterdir() if path != self.db}
        service = SystemBackupService(get_history_settings(), store)
        archive = self.dest / status["last_artifact_name"]
        _, files, _, meta = service._read_archive_file(archive, passphrase="synthetic-passphrase")
        self.addCleanup(service._cleanup_extracted_archive, meta["_cleanup_root"])
        copied = files["history_db"]
        assert isinstance(copied, Path)
        with closing(sqlite3.connect(copied.as_uri() + "?immutable=1", uri=True)) as copy:
            self.assertEqual(copy.execute(query).fetchone(), (1,))
        # A stopped History must not inherit sidecars owned by the backup user.
        self.assertEqual(list(self.db.parent.iterdir()), [self.db])
        self._both_jobs(success=True)
        # A failed copy keeps the log beside the damaged database; so does a lost database.
        wal = Path(f"{self.db}-wal")
        for path, content in log.items():
            path.write_bytes(content)
        damaged = b"\xff" * 100 + self.db.read_bytes()[100:]
        self.db.write_bytes(damaged)
        self._both_jobs(success=False)
        self.assertEqual((self.db.read_bytes(), wal.read_bytes()), (damaged, log[wal]))
        self.db.unlink()
        self._both_jobs(success=False)
        self.assertEqual(wal.read_bytes(), log[wal])

    def test_every_state_of_history_keeps_the_last_good_full_and_can_be_restored_over(self) -> None:
        """The backup jobs, the clean-up rule (#2053) and a restore (#2010) together."""
        from app.services.backup_health import backup_archive_problems
        from history_service.backup_archive.policy import load_backup_policy
        from history_service.backup_scheduler.main import build_scheduler
        from history_service.config import get_history_settings
        from history_service.store import HistoryStore
        from history_service.system_backup import SystemBackupService

        self.config.write_text(self.config.read_text() + "    local_keep: 1\n", encoding="utf-8")
        HistoryStore(str(self.db))
        with closing(sqlite3.connect(self.db)) as history, history:
            history.execute("INSERT INTO history_maintenance_state VALUES ('synthetic', '', 'ready')")
            history.execute(
                "INSERT INTO slot_events (observed_at, system_id, enclosure_key, slot, slot_label, event_type, details_json) "
                "VALUES ('2025-01-01T00:00:00+00:00', 'primary', 'enc1', 1, '1', 'state_change', '{}')"
            )
        healthy = self.db.read_bytes()
        damaged = healthy[:100] + b"\xff" * 100 + healthy[200:]
        aside = f"{self.db}.damaged-before-restore-20260901T000000.000000Z"

        def copies() -> tuple[dict[str, bool], dict]:
            with closing(build_scheduler(load_backup_policy(self.config, os.environ))) as scheduler:
                records = scheduler.catalog.list(backup_class="full", location="local")
                return {r.name: "history_db" in (r.contents or ()) for r in records}, scheduler.library()

        def restore(source: Path) -> None:
            SystemBackupService(get_history_settings(), HistoryStore(
                str(self.db), recover_unreadable_database=False, initialize=False,
            )).import_bundle_from_file(source, passphrase="synthetic-passphrase")

        def marked() -> bool:
            with closing(sqlite3.connect(self.db)) as history:
                query = "SELECT count(*) FROM history_maintenance_state WHERE name = 'synthetic'"
                return history.execute(query).fetchone() == (1,)

        def archived_rows(archive: Path) -> set[tuple]:
            service = SystemBackupService(get_history_settings(), HistoryStore(str(self.db), initialize=False))
            _, files, _, meta = service._read_archive_file(archive, passphrase="synthetic-passphrase")
            self.addCleanup(service._cleanup_extracted_archive, meta["_cleanup_root"])
            with closing(sqlite3.connect(files["history_db"].as_uri() + "?immutable=1", uri=True)) as history:
                tables = [name for (name,) in history.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
                return {(name, *row) for name in tables for row in history.execute(f'SELECT * FROM "{name}"')}

        activate = SystemBackupService._activate_import_bundle

        def fail_late(*args, **options):
            activate(*args, **options)
            raise RuntimeError("synthetic late failure")

        # What is in the History folder, whether the jobs succeed, and whether that FULL contains History.
        for label, content, extra, success, contains in (
            ("healthy", healthy, None, True, True),
            ("folder empty", None, None, True, False),
            ("no bytes", b"", None, False, False),
            ("damaged", damaged, None, False, False),
            ("only the copy an earlier restore set aside", None, aside, False, False),
            ("restore interrupted", healthy, f"{aside}.pending", False, False),
            ("set aside by History", damaged, None, True, False),
            ("set aside by History, then a backup of the new one restored", damaged, None, True, False),
        ):
            with self.subTest(label):
                for path in self.db.parent.glob("history.db*"):
                    path.unlink()
                self.db.write_bytes(healthy)
                self._both_jobs(success=True)
                [good], _ = copies()
                source = self.db.parents[1] / "restore.tar.zst.enc"
                shutil.copy(self.db.parents[1] / "local" / good, source)
                self.db.unlink()
                if content is not None:
                    self.db.write_bytes(content)
                if extra is not None:
                    Path(extra).write_bytes(damaged)
                if label.startswith("set aside by History"):
                    HistoryStore(str(self.db))

                def check_jobs() -> None:
                    self._both_jobs(success=success, advice=label != "restore interrupted")
                    kept, library = copies()
                    # An undone restore over a file without a byte leaves one without a table.
                    lost = not self.db.exists() or (label == "no bytes" and self.db.stat().st_size > 0)
                    self.assertEqual(good in kept, not contains, "only a FULL with History replaces one with it")
                    self.assertEqual(list(kept.values()), [True] if contains or not success else [True, False])
                    self.assertEqual(bool(backup_archive_problems(self.archive)), lost or not success)
                    self.assertEqual(library["lost_history"] is not None, lost)
                    self.assertEqual(
                        any("does not contain History" in n for n in library["notices"]), success and not contains and not lost
                    )

                check_jobs()
                own_notice = label.endswith("restored")
                if own_notice:
                    [newer] = [name for name in copies()[0] if name != good]
                    shutil.copy(self.db.parents[1] / "local" / newer, source)
                with patch.object(SystemBackupService, "_activate_import_bundle", fail_late):
                    with self.assertRaisesRegex(RuntimeError, "synthetic late failure"):
                        restore(source)
                # The undone restore leaves the jobs exactly where they were.
                check_jobs()
                restore(source)
                self.assertEqual(marked(), not own_notice)
                self._both_jobs(success=True)
                kept, _ = copies()
                if own_notice:
                    # The restored History itself lacks what was set aside, so the older FULL stays.
                    self.assertEqual((good in kept, list(kept.values())), (True, [True, False]))
                    continue
                # A restore ends the notice about the History it replaced (#2096). The next FULL
                # counts again and replaces the older one, because it holds all of it.
                self.assertEqual((good in kept, list(kept.values())), (False, [True]))
                self.assertLessEqual(archived_rows(source), archived_rows(self.db.parents[1] / "local" / next(iter(kept))))

    def _one_shot(self, days: int, nights: int = 1) -> set[str]:
        """Run the real one-shot job on ``nights`` nights; the names that are left."""
        from history_service import scheduled_backup_main

        for night in range(nights):
            now = datetime(2026, 9, 1, tzinfo=timezone.utc) + timedelta(days=days + night)
            with patch.object(ScheduledBackupRunner, "_now", lambda _self, now=now: now), patch.object(
                scheduled_backup_main, "configure_service_logging"
            ):
                self.assertEqual(scheduled_backup_main.main(), 0)
        return {path.name for path in self.dest.glob("jbod-*")}

    def test_one_shot_keeps_the_last_history_and_an_install_without_history_rotates(self) -> None:
        """#2065 with the real job, also when it has to read what is in the archives."""
        from history_service.store import HistoryStore

        def used() -> None:
            HistoryStore(str(self.db))
            with closing(sqlite3.connect(self.db)) as history, history:
                history.execute(
                    "INSERT INTO slot_events (observed_at, system_id, enclosure_key, slot, slot_label, event_type, details_json) "
                    "VALUES ('2025-01-01T00:00:00+00:00', 'primary', 'enc1', 1, '1', 'state_change', '{}')"
                )

        def set_aside() -> None:
            content = self.db.read_bytes()
            self.db.write_bytes(content[:100] + b"\xff" * 100 + content[200:])
            HistoryStore(str(self.db))

        def nothing() -> None:
            pass

        self.enterContext(patch("history_service.scheduled_rotation.logger"))
        remembered = self.oneshot.with_name("scheduled-files.json")
        for label, start, then, kept in (
            ("folder lost", used, nothing, True),
            ("set aside after damage", used, set_aside, True),
            ("restarted with an empty database", used, lambda: HistoryStore(str(self.db)), True),
            # main made an empty database for an installation without History.
            ("never used", lambda: HistoryStore(str(self.db)), nothing, False),
        ):
            for forget in (False, True):
                with self.subTest(label, forget=forget), patch.dict(os.environ, SCHEDULED_BACKUP_RETENTION_COUNT="2"):
                    for path in (*self.db.parent.glob("history.db*"), *self.dest.glob("jbod-*"), *remembered.parent.iterdir()):
                        path.unlink()
                    start()
                    old = self._one_shot(0, 3)
                    self.assertEqual(len(old), 2)
                    if then is set_aside:
                        for path in self.db.parent.glob("history.db-*"):
                            path.unlink()
                    else:
                        for path in self.db.parent.glob("history.db*"):
                            path.unlink()
                    then()
                    if forget:
                        # As right after the update: nothing is known about the older archives.
                        remembered.unlink()
                    left = self._one_shot(3, 3)
                    self.assertEqual(left & old, old if kept else set())
                    self.assertEqual(len(left - old), 2)
                    report = json.loads(remembered.read_text())["kept"]
                    if not kept:
                        self.assertIsNone(report)
                        continue
                    self.assertEqual((report["count"], report["since"]), (2, "2026-09-04T00:00:00+00:00"))
                    [reason] = report["reasons"]
                    self.assertEqual(reason["why"], "the newest readable backup does not contain History.")
                    self.assertEqual(report["can_delete"], [min(old)])
                    self.assertIn(max(old), report["keep"])
                    # Two new backups with History, and the old ones may go.
                    for path in self.db.parent.glob("history.db*"):
                        path.unlink()
                    used()
                    self.assertEqual(self._one_shot(6, 2) & old, set())

    def test_lost_segmented_history_does_not_rotate_a_full(self) -> None:
        from history_service.config import get_history_settings
        from history_service.store import HistoryStore

        HistoryStore(str(self.db))
        with patch.dict(os.environ, SCHEDULED_BACKUP_RETENTION_COUNT="1"):
            good = self.dest / self._both_jobs(success=True)["last_artifact_name"]
            self.db.unlink()
            folder = self.db.parent / "segments"
            folder.mkdir()
            (folder / "seg-2025.sqlite3").touch()
            with patch.dict(os.environ, HISTORY_SEGMENT_CATALOG_PATH=str(folder / "catalog.json")):
                get_history_settings.cache_clear()
                self._both_jobs(success=False)
            self.assertTrue(good.is_file())

    def test_invalid_app_log_level_reports_one_line_configuration_error_in_both_backup_jobs(self) -> None:
        import subprocess
        import sys

        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"} | {"APP_LOG_LEVEL": "NOISE"}
        for module, code in (("history_service.scheduled_backup_main", 1), ("history_service.backup_scheduler.main", 2)):
            with self.subTest(module=module):
                done = subprocess.run(
                    [sys.executable, "-m", module],
                    cwd=Path(__file__).resolve().parents[1],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                combined = (done.stdout + done.stderr).strip()
                self.assertEqual(done.returncode, code, combined)
                self.assertNotIn("Traceback", combined)
                self.assertEqual(len(combined.splitlines()), 1, combined)
                self.assertIn("Configuration error: APP_LOG_LEVEL in .env must be one of", combined)


class BackupTruthRuntimeTests(unittest.TestCase):
    def test_scheduler_startup_report_clock_jump_unusable_history_and_admin_card(self) -> None:
        import asyncio
        from types import SimpleNamespace

        from admin_service.services.runtime_health import _probe_scheduler
        from app.services.backup_health import backup_archive_problems
        from history_service.backup_archive.catalog import LOCAL_LOCATION, ArtifactRecord
        from history_service.backup_archive.policy import policy_from_section
        from history_service.backup_health import NO_USABLE_HISTORY_MESSAGE
        from history_service.backup_scheduler.api import build_app
        from history_service.backup_scheduler.service import BackupScheduler, SchedulerPaths

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status_dir = root / "status"
            status_dir.mkdir(mode=0o750)
            os.chmod(status_dir, 0o2750)
            status_file = status_dir / "backup-archive.json"
            clock = [datetime(2036, 1, 1, 3, 0, tzinfo=timezone.utc)]
            policy = policy_from_section({"full": {"enabled": True, "schedule": "0 3 * * *"}}, source="test", environ={})
            paths = SchedulerPaths(
                local_dir=root / "local", state_dir=root / "state", journal_path=root / "j.jsonl",
                status_file=status_file, passphrase_file=None, runner_status_dir=status_dir,
            )
            sched = BackupScheduler(
                policy, SimpleNamespace(), paths,
                app_gid=os.getegid(), config_groups=["config_file"], full_groups=["config_file", "history_db"],
                snapshot_config=lambda: {}, clock=lambda: clock[0], local_tz=timezone.utc,
            )
            self.addCleanup(sched.close)
            # Startup writes an initial valid report (#2108).
            self.assertTrue(status_file.is_file())
            # Backward clock jump recalculates next_full_at (#1968).
            self.assertEqual(sched.next_full_at, datetime(2036, 1, 2, 3, 0, tzinfo=timezone.utc))
            clock[0] = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
            sched.tick()
            self.assertEqual(sched.next_full_at, datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc))
            # And missed backups count from the right time.
            late = backup_archive_problems(status_file, now=clock[0] + timedelta(days=4))
            self.assertIn("Full backup is late", " ".join(late))

            # Unusable History backup reported across /healthz, Backups page, and Admin card (#2075).
            (paths.local_dir / "full").mkdir(parents=True, exist_ok=True)
            name = "full/jbod-scheduled-backup-20261225T030000Z-11111111.tar.zst.enc"
            (paths.local_dir / name).write_bytes(b"synthetic")
            sched.catalog.add(ArtifactRecord(
                artifact_id="a1", backup_class="full", location=LOCAL_LOCATION, name=name,
                created_at=clock[0] - timedelta(days=1), size=9, sha256="a" * 64,
                verified=True, contents=frozenset({"config_file", "history_db"}),
            ))
            sched._last_full_ok_at = clock[0] - timedelta(days=1)
            sched._write_status()
            with patch.dict(os.environ, {"BACKUP_ARCHIVE_STATUS_FILE": str(status_file)}, clear=True):
                self.assertEqual(backup_archive_problems(status_file, now=clock[0]), [])
            sched.catalog.mark_unverified("a1")
            sched._write_status()
            with patch.dict(os.environ, {"BACKUP_ARCHIVE_STATUS_FILE": str(status_file)}, clear=True):
                self.assertEqual(backup_archive_problems(status_file, now=clock[0]), [NO_USABLE_HISTORY_MESSAGE])
            self.assertEqual(sched.library()["problems"], [NO_USABLE_HISTORY_MESSAGE])
            health_route = next(r for r in build_app(sched).routes if getattr(r, "path", None) == "/internal/healthz")
            import asyncio
            body = asyncio.run(health_route.endpoint())
            self.assertEqual(body["status"], "degraded")
            with patch("admin_service.services.runtime_health.BackupSchedulerClient.request", return_value=SimpleNamespace(status=200, payload=body)):
                card = _probe_scheduler(999999999.0)
            self.assertEqual((card["status"], card["label"]), ("degraded", "Degraded"))
            self.assertIn("No usable backup with History", card["status_text"])
            # Passing Verify clears it immediately.
            sched.catalog.mark_verified("a1", size=9, sha256="a" * 64)
            sched._write_status()
            with patch.dict(os.environ, {"BACKUP_ARCHIVE_STATUS_FILE": str(status_file)}, clear=True):
                self.assertEqual(backup_archive_problems(status_file, now=clock[0]), [])

    def test_oneshot_failure_degrades_ui_healthz_and_fifo_does_not_block(self) -> None:
        import time

        from app.services.backup_health import backup_archive_problems
        from history_service.backup_scheduler.service import read_archive_status
        from history_service.scheduled_backup import read_scheduled_backup_status

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fifo = root / "status.fifo"
            os.mkfifo(fifo)
            started = time.monotonic()
            self.assertIsNone(read_archive_status(fifo))
            self.assertIsNone(read_scheduled_backup_status(fifo))
            self.assertLess(time.monotonic() - started, 2.0)

            sched_file = root / "scheduled.json"
            payload = {
                "schema_version": 1, "enabled": True, "included_groups": ["history_db"],
                "success_count": 1, "failure_count": 1,
                "last_attempt_at": "2026-12-26T03:00:00+00:00",
                "last_success_at": "2026-12-25T03:00:00+00:00",
                "last_failure_at": "2026-12-26T03:00:00+00:00",
                "last_size_bytes": 4096, "last_sha256": "a" * 64,
                "last_artifact_name": "jbod-scheduled-backup-20261225T030000Z-1234abcd.tar.zst.enc",
                "last_absent_groups": [], "last_retention_removed": 0, "last_error_code": "RuntimeError",
            }
            sched_file.write_text(json.dumps(payload), encoding="utf-8")
            sched_file.chmod(0o640)
            with patch.dict(os.environ, {"SCHEDULED_BACKUP_STATUS_FILE": str(sched_file)}, clear=True):
                self.assertEqual(backup_archive_problems(root / "absent.json"), ["Scheduled full backup failed: RuntimeError"])
                payload["last_error_code"] = None
                sched_file.write_text(json.dumps(payload), encoding="utf-8")
                self.assertEqual(backup_archive_problems(root / "absent.json"), [])

    def test_history_daily_copy_ignores_future_dated_files_and_keeps_new_copy(self) -> None:
        from history_service.collector import HistoryCollector
        from history_service.config import HistorySettings
        from history_service.store import HistoryStore

        now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bdir = root / "backups"
            bdir.mkdir()
            store = HistoryStore(root / "history.db", initialize=True)
            future = bdir / "history-20360101T030000Z.sqlite3"
            future.write_bytes(b"placeholder")
            ts = datetime(2036, 1, 1, 3, 0, tzinfo=timezone.utc).timestamp()
            os.utime(future, (ts, ts))
            self.assertIsNone(store.latest_backup_snapshot_at(bdir, now=now))
            collector = HistoryCollector(
                HistorySettings(sqlite_path=str(root / "history.db"), backup_dir=str(bdir), backup_interval_seconds=86400),
                store,
            )
            self.assertTrue(collector._backup_due(now))
            created = store.create_backup(bdir, snapshot_label=now.isoformat(), retention_count=1)
            self.assertTrue(created.is_file())


if __name__ == "__main__":
    unittest.main()
