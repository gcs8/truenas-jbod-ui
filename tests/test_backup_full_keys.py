"""Synthetic encrypted FULLs through the production scheduler and restore transaction."""
import json
import os
import secrets
import signal
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from app.config import get_settings
from history_service import restore_marker
from history_service.backup_archive.editor import apply_editor_change, load_editor_view
from history_service.backup_archive.policy import load_backup_policy
from history_service.backup_scheduler.main import build_scheduler
from history_service.config import get_history_settings
from history_service.store import HistoryStore


class FullKeysTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.root / "config/config.yaml"
        self.db = self.root / "history/history.db"
        with tempfile.NamedTemporaryFile(dir=self.root, mode="w", delete=False) as fixture:
            fixture.write(secrets.token_hex(20))
            self.password_file = Path(fixture.name)
        self.password = self.password_file.read_text()
        for folder, mode in (("status", 0o2750), ("journal", 0o2770), ("remote", 0o700)):
            (self.root / folder).mkdir()
            (self.root / folder).chmod(mode)
        self.enterContext(patch.dict(os.environ, {
            "APP_CONFIG_PATH": str(self.config), "APP_GID": str(os.getegid()),
            "HISTORY_SQLITE_PATH": str(self.db), "BACKUP_ARCHIVE_DIR": str(self.root / "local"),
            "BACKUP_ARCHIVE_STATE_DIR": str(self.root / "state"),
            "BACKUP_ARCHIVE_STATUS_FILE": str(self.root / "status/archive.json"),
            "BACKUP_ARCHIVE_PASSPHRASE_FILE": str(self.password_file),
            "BACKUP_JOURNAL_PATH": str(self.root / "journal/changes.jsonl"),
        }, clear=True))
        for getter in (get_history_settings, get_settings):
            getter.cache_clear()
            self.addCleanup(getter.cache_clear)
        HistoryStore(str(self.db))
        self.files = {self.root / name: secrets.token_hex(45).encode() for name in (
            "config/ssh/id_truenas", "config/tls/trust.pem", "data/known_hosts")}
        for path, value in self.files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(value)
        self.key = next(iter(self.files))
        self.settings = ("systems:\n  - id: synthetic\n    ssh: {enabled: true, key_path: /run/ssh/id_truenas}\n"
                         f"    truenas: {{tls_ca_bundle_path: {self.root / 'config/tls/trust.pem'}}}\n")
        self.config.write_text(self.settings)
        self.unrelated = self.root / "data/unrelated"
        self.unrelated.write_bytes(os.urandom(24))
        self.before = self.unrelated.read_bytes()

    def scheduler(self):
        scheduler = build_scheduler(load_backup_policy(self.config, {}))
        self.addCleanup(scheduler.close)
        return scheduler

    def archive(self):
        scheduler = self.scheduler()
        self.service = scheduler.backup_service
        record = scheduler.run_now("full")
        self.archive_path = scheduler.paths.local_dir / record.name
        for folder in ("config", "history", "data"):
            (self.root / folder).rename(self.root / ("source-" + folder))
            (self.root / folder).mkdir()
        return scheduler, record

    def restore(self, password=None):
        return self.service.import_bundle_from_file(self.archive_path, passphrase=password or self.password)

    def assert_restored(self):
        for path, original in self.files.items():
            self.assertTrue(path.is_file(), path.name)
            self.assertTrue(path.read_bytes() == original)
            info = path.stat()
            self.assertEqual((info.st_mode & 0o777, info.st_uid, info.st_gid), (0o600, os.geteuid(), os.getegid()))
        self.assertEqual(self.unrelated.read_bytes(), self.before)
        self.assertTrue(self.db.is_file())
        self.assertIsNone(restore_marker.read(self.config.parent))

    def test_new_policy_empty_install_wrong_password_and_remote(self):
        view = load_editor_view(self.config, {})
        values = view["classes"]["full"]["values"]
        apply_editor_change(self.config, {"revision": view["revision"], "classes": {"full": {**values, "enabled": True}},
            "targets": [{"values": {"provider": "filesystem", "target_id": "copy", "label": "Copy",
                                    "root": str(self.root / "remote")}}]}, {}, write_lock=threading.Lock())
        scheduler, record = self.archive()
        wrong = secrets.token_hex(20)
        with self.assertRaises(ValueError) as error:
            self.restore(wrong)
        self.assertNotIn(wrong, str(error.exception))
        self.assertFalse(self.config.exists() or any(path.exists() for path in self.files))
        self.unrelated.write_bytes(self.before)
        original_open, created = os.open, []

        def observe(path, flags, *args, **kwargs):
            fd = original_open(path, flags, *args, **kwargs)
            if flags & os.O_CREAT and (Path(path).parent.name.startswith((".ssh.restore-", ".tls.restore-")) or
                                       Path(path).name.startswith(".known_hosts.restore-")):
                created.append(os.fstat(fd).st_mode & 0o777)
            return fd

        with patch.object(os, "open", observe):
            result = self.restore()
        self.assertEqual(created, [0o600] * len(self.files))
        self.assert_restored()
        self.assertEqual(result["key_notice"], "")
        library = scheduler.library()
        self.assertEqual(len(library["artifacts"]), 2)
        for item in library["artifacts"]:
            self.assertTrue(item["restorable"])
            self.assertEqual(set(item["key_groups"]), {"ssh_keys", "tls_trust", "known_hosts"})
            self.assertTrue(scheduler.verify(item["id"])["ok"])
        output = json.dumps([library, result, scheduler.detail(record.artifact_id)]).encode()
        output += b"".join(p.read_bytes() for p in (self.root / "status").glob("*.json"))
        self.assertFalse(any(v in output for v in (*self.files.values(), self.password.encode())))

    def test_existing_key_and_read_only_trust_folder(self):
        self.archive()
        self.config.write_text(self.settings + "# hardened file\n")
        self.config.chmod(0o444)
        self.key.parent.mkdir()
        newer = os.urandom(70)
        self.key.write_bytes(newer)
        trust = self.root / "config/tls"
        trust.mkdir()
        trust.chmod(0o500)
        self.addCleanup(trust.chmod, 0o700)
        result = self.restore()
        self.assertTrue(self.key.read_bytes() == newer)
        self.assertFalse(list(trust.iterdir()))
        self.assertNotIn("Config", result["key_notice"])
        self.assertEqual(self.config.read_text(), self.settings)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o444)
        self.assertIn("SSH", result["key_notice"])
        self.assertIn("TLS", result["key_notice"])
        self.assertTrue((self.root / "data/known_hosts").exists())

    def test_manual_export_refuses_incomplete_groups(self):
        service = self.scheduler().backup_service
        for path, key, label in zip(self.files, ("ssh_keys", "tls_trust", "known_hosts"),
                                    ("SSH Keys", "TLS Trust", "Known Hosts")):
            with self.subTest(group=key):
                saved = path.with_suffix(".original")
                path.rename(saved)
                path.symlink_to(saved)
                try:
                    with self.assertRaisesRegex(ValueError, f"{label}.*access.*clear"):
                        service.export_bundle(encrypt=True, passphrase=self.password, included_paths=[key])
                finally:
                    saved.replace(path)
        archive = service.export_bundle(encrypt=True, passphrase=self.password,
                                        included_paths=["config_file", "history_db"])
        self.assertFalse(any(group["sensitive"] and group["present"] for group in archive.manifest["groups"]))

    def test_manual_export_names_every_unreadable_group_before_copying_history(self):
        service = self.scheduler().backup_service
        for path in self.files:
            saved = path.with_suffix(".original")
            path.rename(saved)
            path.symlink_to(saved)
        keys = ["ssh_keys", "tls_trust", "known_hosts"]
        every = "SSH Keys, TLS Trust, Known Hosts.*access.*clear those selections"
        with patch.object(service, "_build_history_snapshot_to_directory", side_effect=AssertionError("copied")) as hot, \
                patch.object(service, "_build_segmented_history_snapshot_to_directory", side_effect=AssertionError("copied")) as segmented, \
                self.assertRaisesRegex(ValueError, every):
            service.export_bundle(encrypt=True, passphrase=self.password, included_paths=["history_db", *keys])
        hot.assert_not_called()
        segmented.assert_not_called()
        with self.assertRaisesRegex(ValueError, every):
            service.export_bundle(encrypt=True, passphrase=self.password, included_paths=keys)

    def test_read_only_settings_folder_is_kept_and_reported(self):
        self.archive()
        self.config.write_text("systems: []\n")
        self.config.parent.chmod(0o555)
        self.addCleanup(self.config.parent.chmod, 0o755)
        result = self.restore()
        self.assertIn("Config", result["key_notice"])
        self.assertEqual(self.config.read_text(), "systems: []\n")
        self.assertTrue(self.db.exists())

    def test_readable_hardened_settings_are_replaceable(self):
        self.archive()
        self.config.write_text("systems: []\n")
        self.config.chmod(0o400)
        self.restore()
        self.assertEqual(self.config.read_text(), self.settings)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o400)

    def test_populated_key_mount_and_read_only_config_mount_are_kept(self):
        self.archive()
        self.config.write_text("systems: []\n")
        self.config.chmod(0o444)
        self.key.parent.mkdir()
        newer = os.urandom(40)
        self.key.write_bytes(newer)
        mounts = self.root / "mountinfo"
        mounts.write_text(f"40 31 252:0 / {self.key.parent} rw - tmpfs tmpfs rw\n"
                          f"41 31 252:0 / {self.config} ro - tmpfs tmpfs ro\n")
        with patch.object(restore_marker, "_MOUNTINFO", mounts):
            result = self.restore()
        self.assertIn("Config", result["key_notice"])
        self.assertIn("SSH", result["key_notice"])
        self.assertEqual(self.config.read_text(), "systems: []\n")
        self.assertTrue(self.key.read_bytes() == newer)
        self.assertTrue((self.root / "config/tls/trust.pem").is_file())

    def test_same_backup_uid_keeps_keys_private(self):
        self.archive()
        uid, gid = os.geteuid(), os.getegid()
        os.environ.update(APP_UID=str(uid), APP_GID=str(gid), BACKUP_UID=str(uid), APP_SERVICE_ROLE="admin")
        self.restore()
        for path in self.files:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_only_separate_backup_identity_can_read_with_app_group(self):
        self.archive()
        uid, gid = os.geteuid(), os.getegid()
        os.environ.update(APP_UID=str(uid), APP_GID=str(gid), BACKUP_UID=str(uid + 1), APP_SERVICE_ROLE="admin")
        self.restore()
        for path in self.files:
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)
            self.assertTrue(path.read_bytes() == self.files[path])

    def test_read_only_key_folder_does_not_block_other_groups(self):
        self.archive()
        self.key.parent.mkdir(mode=0o500)
        self.addCleanup(self.key.parent.chmod, 0o700)
        result = self.restore()
        self.assertFalse(self.key.exists())
        self.assertIn("read-only", result["key_notice"])
        self.assertIn("Provide SSH key for synthetic", result["key_notice"])
        self.assertTrue((self.root / "config/tls/trust.pem").is_file())

    def test_separate_mount_is_left_out_and_reported(self):
        self.config.write_text(self.settings + "backups: {full: {enabled: true, include_keys: true}}\n")
        mounts = self.root / "mountinfo"
        mounts.write_text(f"40 31 252:0 / {self.key.parent} ro - tmpfs tmpfs ro\n")
        with patch.object(restore_marker, "_MOUNTINFO", mounts):
            scheduler, record = self.archive()
        self.assertNotIn("ssh_keys", record.contents)
        self.assertIn("Provide SSH key for synthetic", self.restore()["key_notice"])
        self.assertFalse(self.key.exists())

    def test_killed_after_each_group_then_retry(self):
        self.archive()
        replace = os.replace
        for target in (self.key.parent, self.root / "config/tls", self.root / "data/known_hosts"):
            def interrupt(src, dst, *args, **kwargs):
                replace(src, dst, *args, **kwargs)
                if Path(dst) == target:
                    os.kill(os.getpid(), signal.SIGKILL)

            child = os.fork()
            if child == 0:
                try:
                    with patch.object(os, "replace", interrupt):
                        self.restore()
                finally:
                    os._exit(1)
            self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), -signal.SIGKILL)
            self.assertTrue(restore_marker.read(self.config.parent))
            for path, value in self.files.items():
                if path.exists():
                    self.assertTrue(path.read_bytes() == value)
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.unrelated.write_bytes(self.before)
        self.restore()
        self.assert_restored()

    def test_v02410_and_opt_out_and_settings(self):
        self.config.write_text('backups:\n  full:\n    enabled: true\n    schedule: "0 3 * * *"\n'
                               '    local_keep: 14\n    archive_format: tar.zst\n')
        self.assertIs(load_editor_view(self.config, {})["classes"]["full"]["values"]["include_keys"], False)
        self.assertFalse(load_backup_policy(self.root / "not-saved", {"BACKUP_FULL_ENABLED": "true"}).full.include_keys)
        for opt_out in (False, True):
            if opt_out:
                with self.config.open("a") as output:
                    output.write("    include_keys: false\n")
            scheduler = self.scheduler()
            full = scheduler.run_now("full")
            self.assertEqual(scheduler.serialize(full)["key_groups"], [])
            self.assertTrue(scheduler.serialize(full)["restorable"])
            scheduler.close()
        self.config.write_text("backups: {full: {include_keys: true}}\n")
        scheduler = self.scheduler()
        settings = scheduler.run_now("config")
        self.assertFalse(settings.contents & {"ssh_keys", "tls_trust", "known_hosts"})
        self.password_file.unlink()
        with self.assertRaisesRegex(ValueError, "passphrase"):
            scheduler.run_now("full")

    def test_no_keys_in_plain_or_debug_even_without_scrubbing(self):
        service = self.scheduler().backup_service
        for export in (service.export_bundle_to_file, service.export_debug_bundle_to_file):
            options = {"scrub_secrets": False} if export == service.export_debug_bundle_to_file else {}
            archive = export(packaging="zip", encrypt=False, **options)
            self.addCleanup(archive.cleanup)
            with zipfile.ZipFile(archive.path) as packed:
                self.assertEqual(sum(value in packed.read(name) for name in packed.namelist()
                                     for value in self.files.values()), 0)
        with self.assertRaises(ValueError):
            service.export_debug_bundle(encrypt=True, passphrase=self.password, scrub_secrets=False,
                                        included_paths=["ssh_keys"])

    def test_unreadable_key_does_not_displace_complete_full(self):
        self.config.write_text("backups: {full: {enabled: true, include_keys: true, local_keep: 1}}\n")
        scheduler = self.scheduler()
        complete = scheduler.run_now("full")
        self.key.chmod(0)
        self.addCleanup(self.key.chmod, 0o600)
        partial = scheduler.run_now("full")
        self.assertNotIn("ssh_keys", partial.contents)
        self.assertIn("tls_trust", partial.contents)
        self.assertTrue(scheduler.verify(complete.artifact_id)["ok"])
        self.assertTrue(scheduler.serialize(partial)["restorable"])
        self.assertTrue(any("SSH" in warning for warning in scheduler.library()["warnings"]))
