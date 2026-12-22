from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from history_service.scheduled_backup import (
    ScheduledBackupRunner,
    ScheduledBackupSettings,
    read_scheduled_backup_status,
)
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
        with self.assertRaisesRegex(ValueError, "destination"):
            ScheduledBackupSettings(enabled=True)
        with self.assertRaisesRegex(ValueError, "status"):
            ScheduledBackupSettings(enabled=True, destination_dir="/var/backups/jbod")
        with self.assertRaisesRegex(ValueError, "retention"):
            ScheduledBackupSettings(
                enabled=True,
                destination_dir="/var/backups/jbod",
                status_file="/var/lib/jbod-backup/status.json",
            )
        with self.assertRaisesRegex(ValueError, "included groups"):
            ScheduledBackupSettings(
                enabled=True,
                destination_dir="/var/backups/jbod",
                status_file="/var/lib/jbod-backup/status.json",
                retention_count=7,
            )
        with self.assertRaisesRegex(ValueError, "passphrase file"):
            ScheduledBackupSettings(
                enabled=True,
                destination_dir="/var/backups/jbod",
                status_file="/var/lib/jbod-backup/status.json",
                retention_count=7,
                included_groups=["config_file", "mapping_file"],
            )
        with self.assertRaisesRegex(ValueError, "unique"):
            ScheduledBackupSettings(
                enabled=True,
                destination_dir="/var/backups/jbod",
                status_file="/var/lib/jbod-backup/status.json",
                retention_count=7,
                included_groups=["mapping_file", "mapping_file"],
                passphrase_file="/run/backup-secrets/passphrase",
            )
        with self.assertRaisesRegex(ValueError, "application group"):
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
        self.backup_service.preflight_scheduled_bundle_file.return_value = {
            "selected_groups": ["config_file", "mapping_file", "profile_file"],
            "absent_groups": [],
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
            patch.object(
                scheduled_backup_main.ScheduledBackupSettings,
                "from_environment",
                return_value=settings,
            ),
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
            segment_catalog_path="/tmp/segments/catalog.json",
            initialize=False,
        )
        self.assertEqual(runner_factory.call_args.kwargs["app_gid"], 10001)
        # #397: the one-shot job defaults to the fast FULL format.
        self.assertEqual(runner_factory.call_args.kwargs["archive_format"], "tar.zst")

    def test_one_shot_archive_format_defaults_to_tar_zst_and_reads_the_env_switch(self) -> None:
        self.assertEqual(ScheduledBackupSettings().archive_format, "tar.zst")
        with patch.dict(os.environ, {"BACKUP_FULL_ARCHIVE_FORMAT": ""}, clear=False):
            self.assertEqual(ScheduledBackupSettings.from_environment().archive_format, "tar.zst")
        with patch.dict(os.environ, {"BACKUP_FULL_ARCHIVE_FORMAT": " 7Z "}, clear=False):
            self.assertEqual(ScheduledBackupSettings.from_environment().archive_format, "7z")
        with patch.dict(os.environ, {"BACKUP_FULL_ARCHIVE_FORMAT": "zip"}, clear=False):
            with self.assertRaisesRegex(ValueError, "BACKUP_FULL_ARCHIVE_FORMAT must be 7z or tar.zst"):
                ScheduledBackupSettings.from_environment()

    def test_runner_module_has_no_network_server_or_docker_control_dependency(self) -> None:
        source = (Path(__file__).resolve().parents[1] / "history_service/scheduled_backup_main.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("uvicorn", source)
        self.assertNotIn("docker", source.lower())
        self.assertNotIn("admin_service", source)
        self.assertRegex(source, re.compile(r"def main\("))


class BackupJobsReadOnlyHistoryTests(unittest.TestCase):
    """Backup jobs open history read-only without creating, upgrading, or moving it (#1965)."""

    def setUp(self) -> None:
        from history_service.config import get_history_settings

        get_history_settings.cache_clear()
        self.addCleanup(get_history_settings.cache_clear)
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        self.config_dir = self.root / "config"
        self.config_dir.mkdir(parents=True)
        self.config_file = self.config_dir / "config.yaml"
        self.config_file.write_text(
            "systems:\n  - id: primary\n    label: Primary\n    truenas:\n      host: 127.0.0.1\n"
            "backups:\n  full:\n    enabled: true\n",
            encoding="utf-8",
        )
        (self.config_dir / "mappings.json").write_text('{"enclosures": {}}\n', encoding="utf-8")
        self.db_path = self.root / "history" / "history.db"
        self.backup_dir = self.root / "history" / "backups"
        self.status_dir = self.root / "status"
        self.status_dir.mkdir()
        os.chmod(self.status_dir, 0o2750)
        self.passphrase_file = self.root / "passphrase"
        self.passphrase_file.write_text("synthetic-passphrase\n", encoding="utf-8")
        self.passphrase_file.chmod(0o600)

    def _seed_history(self, *, remove_wal_sidecars: bool = False) -> None:
        import shutil
        import sqlite3
        from contextlib import closing

        from history_service.store import HistoryStore

        if self.db_path.parent.exists():
            shutil.rmtree(self.db_path.parent)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        HistoryStore(str(self.db_path))
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "INSERT INTO slot_events (observed_at, system_id, enclosure_key, slot, slot_label, event_type, details_json) "
                "VALUES ('2026-09-01T00:00:00+00:00', 'primary', 'enc1', 1, '1', 'state_change', '{}')"
            )
            conn.commit()
            if remove_wal_sidecars:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if remove_wal_sidecars:
            for suffix in ("-wal", "-shm"):
                self.db_path.with_name(self.db_path.name + suffix).unlink(missing_ok=True)

    def _oneshot_env(self, *, extra: dict[str, str] | None = None) -> dict[str, str]:
        from history_service.system_backup import DEFAULT_BACKUP_GROUP_KEYS

        env = {
            "APP_CONFIG_PATH": str(self.config_file),
            "HISTORY_SQLITE_PATH": str(self.db_path),
            "HISTORY_BACKUP_DIR": str(self.backup_dir),
            "SCHEDULED_BACKUP_ENABLED": "true",
            "SCHEDULED_BACKUP_DIR": str(self.root / "dest"),
            "SCHEDULED_BACKUP_STATUS_FILE": str(self.status_dir / "scheduled-backup.json"),
            "SCHEDULED_BACKUP_RETENTION_COUNT": "3",
            "SCHEDULED_BACKUP_INCLUDED_GROUPS_JSON": json.dumps(list(DEFAULT_BACKUP_GROUP_KEYS)),
            "SCHEDULED_BACKUP_PASSPHRASE_FILE": str(self.passphrase_file),
            "APP_GID": str(os.getegid()),
        }
        if extra:
            env.update(extra)
        return env

    def _scheduler_env(self, *, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            "APP_CONFIG_PATH": str(self.config_file),
            "HISTORY_SQLITE_PATH": str(self.db_path),
            "HISTORY_BACKUP_DIR": str(self.backup_dir),
            "BACKUP_ARCHIVE_DIR": str(self.root / "local"),
            "BACKUP_ARCHIVE_STATE_DIR": str(self.root / "state"),
            "BACKUP_JOURNAL_PATH": str(self.root / "journal.jsonl"),
            "BACKUP_ARCHIVE_STATUS_FILE": str(self.status_dir / "backup-archive.json"),
            "BACKUP_ARCHIVE_PASSPHRASE_FILE": str(self.passphrase_file),
            "APP_GID": str(os.getegid()),
        }
        if extra:
            env.update(extra)
        return env

    def _run_scheduler(self, env: dict[str, str]) -> tuple[dict[str, object] | None, Exception | None]:
        from history_service.backup_archive.policy import load_backup_policy
        from history_service.backup_scheduler import main as scheduler_main
        from history_service.backup_scheduler.service import read_archive_status
        from history_service.config import get_history_settings

        get_history_settings.cache_clear()
        with patch.dict(os.environ, env):
            policy = load_backup_policy(self.config_file, env)
            scheduler = scheduler_main.build_scheduler(policy)
            try:
                scheduler.run_now("full")
                error: Exception | None = None
            except Exception as exc:  # noqa: BLE001
                error = exc
            finally:
                scheduler.close()
        return read_archive_status(env["BACKUP_ARCHIVE_STATUS_FILE"]), error

    def test_damaged_database_fails_and_stays_untouched_in_both_jobs(self) -> None:
        from history_service import scheduled_backup_main
        from history_service.config import get_history_settings

        cases = {
            "damaged_header": b"damaged header!" * 50,
            "damaged_page1": None,
            "zero_bytes": b"",
        }
        for label, payload in cases.items():
            with self.subTest(label):
                self._seed_history(remove_wal_sidecars=True)
                raw = bytearray(self.db_path.read_bytes())
                if label == "damaged_page1":
                    # Preserve SQLite header magic so schema read passes, corrupt b-tree page 1 header.
                    raw[100:200] = b"\xff" * 100
                    payload = bytes(raw)
                assert payload is not None
                self.db_path.write_bytes(payload)
                before_names = sorted(p.name for p in self.db_path.parent.iterdir())

                oneshot_env = self._oneshot_env()
                Path(oneshot_env["SCHEDULED_BACKUP_STATUS_FILE"]).unlink(missing_ok=True)
                get_history_settings.cache_clear()
                with patch.dict(os.environ, oneshot_env):
                    rc = scheduled_backup_main.main()
                self.assertEqual(rc, 1)
                self.assertEqual(self.db_path.read_bytes(), payload)
                oneshot_status = read_scheduled_backup_status(oneshot_env["SCHEDULED_BACKUP_STATUS_FILE"])
                assert oneshot_status is not None
                self.assertEqual(oneshot_status["failure_count"], 1)
                self.assertEqual(oneshot_status["success_count"], 0)
                self.assertEqual(sorted(p.name for p in self.db_path.parent.iterdir()), before_names)

                sched_env = self._scheduler_env()
                Path(sched_env["BACKUP_ARCHIVE_STATUS_FILE"]).unlink(missing_ok=True)
                status, error = self._run_scheduler(sched_env)
                self.assertIsNotNone(error)
                self.assertEqual(self.db_path.read_bytes(), payload)
                self.assertIsNotNone(status)
                self.assertFalse(status["classes"]["full"]["ok"])
                self.assertEqual(sorted(p.name for p in self.db_path.parent.iterdir()), before_names)
                self.assertEqual(list(self.db_path.parent.glob("*.broken-*")), [])

    def test_busy_history_lock_waits_or_records_failure(self) -> None:
        from contextlib import ExitStack

        from history_service import scheduled_backup_main
        from history_service.config import get_history_settings
        from history_service.migration_lock import history_write_lock

        self._seed_history()
        oneshot_env = self._oneshot_env()
        get_history_settings.cache_clear()
        # Released inside the timeout -> succeeds cleanly.
        with ExitStack() as lock_stack, patch("history_service.store.time") as clock:
            lock_stack.enter_context(history_write_lock(self.db_path, blocking=False))
            clock.monotonic.return_value = 0.0
            clock.sleep.side_effect = lambda _: lock_stack.close()
            with patch.dict(os.environ, oneshot_env):
                self.assertEqual(scheduled_backup_main.main(), 0)
        status = read_scheduled_backup_status(oneshot_env["SCHEDULED_BACKUP_STATUS_FILE"])
        assert status is not None
        self.assertEqual(status["success_count"], 1)
        self.assertEqual(status["failure_count"], 0)

        # Held past the timeout -> records failure in both jobs.
        import itertools

        with history_write_lock(self.db_path, blocking=False), patch("history_service.store.time") as clock:
            clock.monotonic.side_effect = itertools.count(0.0, 10.0)
            get_history_settings.cache_clear()
            with patch.dict(os.environ, oneshot_env):
                self.assertEqual(scheduled_backup_main.main(), 1)
            sched_status, error = self._run_scheduler(self._scheduler_env())
        status = read_scheduled_backup_status(oneshot_env["SCHEDULED_BACKUP_STATUS_FILE"])
        assert status is not None
        self.assertEqual(status["failure_count"], 1)
        self.assertEqual(status["last_error_code"], "OperationalError")
        self.assertIsNotNone(error)
        self.assertIsNotNone(sched_status)
        self.assertFalse(sched_status["classes"]["full"]["ok"])

    def test_install_without_history_backs_up_other_groups_without_creating_db(self) -> None:
        from history_service import scheduled_backup_main
        from history_service.config import get_history_settings

        for mode, extra in (
            ("unsegmented", {}),
            ("segmented", {"HISTORY_SEGMENT_CATALOG_PATH": str(self.root / "history" / "segments" / "catalog.json")}),
        ):
            with self.subTest(mode):
                oneshot_env = self._oneshot_env(extra=extra)
                get_history_settings.cache_clear()
                with patch.dict(os.environ, oneshot_env):
                    self.assertEqual(scheduled_backup_main.main(), 0)
                self.assertFalse(self.db_path.exists())
                status = read_scheduled_backup_status(oneshot_env["SCHEDULED_BACKUP_STATUS_FILE"])
                assert status is not None
                self.assertIn("history_db", status["last_absent_groups"])
                self.assertNotIn("config_file", status["last_absent_groups"])

                sched_status, error = self._run_scheduler(self._scheduler_env(extra=extra))
                self.assertIsNone(error)
                self.assertFalse(self.db_path.exists())
                self.assertIsNotNone(sched_status)
                self.assertTrue(sched_status["classes"]["full"]["ok"])

    def test_healthy_history_backup_preserves_wal_rows(self) -> None:
        import sqlite3
        from contextlib import closing

        from history_service import scheduled_backup_main
        from history_service.config import get_history_settings
        from history_service.store import HistoryStore
        from history_service.system_backup import SystemBackupService

        self._seed_history()
        oneshot_env = self._oneshot_env()
        get_history_settings.cache_clear()
        with patch.dict(os.environ, oneshot_env):
            self.assertEqual(scheduled_backup_main.main(), 0)
        status = read_scheduled_backup_status(oneshot_env["SCHEDULED_BACKUP_STATUS_FILE"])
        assert status is not None
        self.assertNotIn("history_db", status["last_absent_groups"])
        self.assertNotIn("config_file", status["last_absent_groups"])

        dest = Path(oneshot_env["SCHEDULED_BACKUP_DIR"])
        archive = dest / status["last_artifact_name"]
        history_settings = get_history_settings()
        service = SystemBackupService(
            history_settings,
            HistoryStore(history_settings.sqlite_path, initialize=False, recover_unreadable_database=False),
        )
        manifest, extracted, _pkg, meta = service._read_archive_file(
            archive, passphrase=self.passphrase_file.read_text(encoding="utf-8").strip()
        )
        try:
            self.assertEqual(manifest["format"], "truenas-jbod-ui-backup")
            with closing(sqlite3.connect(f"file:{extracted['history_db']}?mode=ro&immutable=1", uri=True)) as conn:
                rows = conn.execute("SELECT system_id, enclosure_key, slot FROM slot_events").fetchall()
            self.assertEqual(rows, [("primary", "enc1", 1)])
        finally:
            service._cleanup_extracted_archive(meta.get("_cleanup_root"))


if __name__ == "__main__":
    unittest.main()
