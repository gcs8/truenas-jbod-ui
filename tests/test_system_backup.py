from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
import shutil
import sqlite3
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
import warnings
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml
from prometheus_client import REGISTRY

from tests import heap_probe
from app.config import PathConfig, Settings, get_settings
from app.models.domain import (
    DebugBundleExportRequest,
    DemoSystemRequest,
    ManualMapping,
    SystemBackupExportRequest,
    SystemSetupBootstrapRequest,
    SystemSetupRequest,
)
from app.services.demo_system_factory import DemoSystemFactory
from app.services.ssh_key_manager import SSHKeyManager
from app.services.system_setup import PRESERVE_SECRET_SENTINEL, SystemSetupService
from history_service.scheduled_backup import ScheduledBackupRunner
from history_service.config import HistorySettings
from history_service import segment_migration, system_backup as system_backup_module
from history_service.domain import MetricSample, SlotStateRecord
from history_service.migration_lock import history_write_lock
from history_service.store import SCHEMA, HistoryStore
from history_service.system_backup import (
    BACKUP_GROUP_METADATA,
    BUNDLE_FORMAT,
    BUNDLE_SCHEMA_VERSION,
    BundleMember,
    CONFIG_FILE_KEY,
    DEBUG_BUNDLE_FORMAT,
    DEBUG_README_KEY,
    DebugScrubber,
    ENCRYPTED_BACKUP_MAGIC,
    ENCRYPTED_BACKUP_NONCE_BYTES,
    ENCRYPTED_BACKUP_SALT_BYTES,
    HISTORY_DB_KEY,
    MAPPING_FILE_KEY,
    PROFILE_FILE_KEY,
    RUNTIME_OVERRIDES_FILE_KEY,
    SAS_FABRIC_ALIAS_FILE_KEY,
    SEGMENT_FILE_MODE,
    SEVEN_ZIP_SIGNATURE,
    SEVEN_ZIP_CREATE_MIN_BYTES_PER_SECOND,
    SEVEN_ZIP_TIMEOUT_SECONDS,
    seven_zip_create_timeout_seconds,
    SLOT_DETAIL_FILE_KEY,
    SSH_KEYS_KEY,
    TLS_TRUST_KEY,
    KNOWN_HOSTS_KEY,
    MAX_BACKUP_ARCHIVE_BYTES,
    MAX_ARCHIVE_MEMBER_COUNT,
    SystemBackupService,
    _ImportActivationTransaction,
)


LEGACY_EXPANDED_LIMIT = 6 * 1024**3

MARKER_ALPHA = "marker-alpha"
MARKER_BRAVO = "marker-bravo"
MARKER_CHARLIE = "marker-charlie"
MARKER_DELTA = "marker-delta"
MARKER_ECHO = "marker-echo"
MARKER_FOXTROT = "marker-foxtrot"
MARKER_GOLF = "marker-golf"
MARKER_HOTEL = "marker-hotel"
MARKER_INDIA = "marker-india"


def write_yaml(path: Path, payload: dict[str, object]) -> None:
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


class SystemBackupServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.config_path = self.temp_dir / "config.yaml"
        self.runtime_overrides_path = self.temp_dir / "runtime-overrides.yaml"
        self.profile_path = self.temp_dir / "profiles.yaml"
        self.mapping_path = self.temp_dir / "slot_mappings.json"
        self.slot_detail_path = self.temp_dir / "slot_detail_cache.json"
        self.log_path = self.temp_dir / "app.log"
        self.history_db_path = self.temp_dir / "history.db"
        self.history_backup_dir = self.temp_dir / "history-backups"
        self.ssh_dir = self.temp_dir / "ssh"
        self.tls_dir = self.temp_dir / "tls"
        self.known_hosts_path = self.temp_dir / "known_hosts"

        write_yaml(
            self.config_path,
            {
                "default_system_id": "archive-core",
                "systems": [
                    {
                        "id": "archive-core",
                        "label": "Archive CORE",
                        "default_profile_id": "supermicro-cse-946-top-60",
                        "storage_views": [
                            {
                                "id": "front-bays",
                                "label": "Front Bays",
                                "kind": "ses_enclosure",
                                "template_id": "ses-auto",
                                "profile_id": "supermicro-cse-946-top-60",
                                "enabled": True,
                                "order": 10,
                                "render": {
                                    "show_in_main_ui": True,
                                    "show_in_admin_ui": True,
                                    "default_collapsed": False,
                                },
                                "binding": {
                                    "mode": "auto",
                                    "enclosure_ids": ["enc-a"],
                                    "pool_names": [],
                                    "serials": [],
                                    "pcie_addresses": [],
                                    "device_names": [],
                                },
                            }
                        ],
                        "truenas": {
                            "host": "https://archive-core.local",
                            "api_key": "API-KEY-1",
                            "platform": "core",
                            "verify_ssl": True,
                        },
                        "ssh": {
                            "enabled": True,
                            "host": "archive-core.local",
                            "user": "jbodmap",
                            "key_path": "/run/ssh/id_truenas",
                            "known_hosts_path": "/app/data/known_hosts",
                            "strict_host_key_checking": True,
                            "commands": [
                                "/sbin/glabel status",
                                "/usr/local/sbin/zpool status -gP",
                            ],
                        },
                    }
                ],
                "paths": {
                    "mapping_file": str(self.mapping_path),
                    "log_file": str(self.log_path),
                    "profile_file": str(self.profile_path),
                    "slot_detail_cache_file": str(self.slot_detail_path),
                },
            },
        )
        write_yaml(
            self.profile_path,
            {
                "profiles": [
                    {
                        "id": "custom-lab-1x1",
                        "label": "Custom Lab 1x1",
                        "rows": 1,
                        "columns": 1,
                        "slot_layout": [[0]],
                    }
                ]
            },
        )
        write_yaml(
            self.runtime_overrides_path,
            {"app": {"source_bundle_cache_ttl_seconds": 123}},
        )
        self.mapping_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "slot_mappings": {
                        "archive-core:enc-a:0": {
                            "system_id": "archive-core",
                            "enclosure_id": "enc-a",
                            "slot": 0,
                            "serial": "SERIAL-0",
                            "updated_at": "2026-04-17T10:00:00+00:00",
                            "source": "manual",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        self.slot_detail_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "slot_details": {
                        "archive-core:enc-a:0": {
                            "system_id": "archive-core",
                            "enclosure_id": "enc-a",
                            "slot": 0,
                            "identifiers": ["SERIAL-0"],
                            "slot_fields": {"model": "Drive 0"},
                            "smart_fields": {"temperature_c": 31},
                            "updated_at": "2026-04-17T10:00:00+00:00",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        self.ssh_dir.mkdir(parents=True, exist_ok=True)
        (self.ssh_dir / "id_truenas").write_text("PRIVATE-KEY\n", encoding="utf-8")
        (self.ssh_dir / "id_truenas.pub").write_text("ssh-ed25519 PUBLIC-KEY demo\n", encoding="utf-8")
        self.tls_dir.mkdir(parents=True, exist_ok=True)
        (self.tls_dir / "archive-core.pem").write_text(
            "-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----\n",
            encoding="utf-8",
        )
        self.known_hosts_path.write_text("archive-core.local ssh-ed25519 AAAATEST\n", encoding="utf-8")

        self.store = HistoryStore(str(self.history_db_path))
        self.store.upsert_slot_state(
            SlotStateRecord(
                system_id="archive-core",
                system_label="Archive CORE",
                enclosure_key="enc-a",
                enclosure_id="enc-a",
                enclosure_label="Front Shelf",
                slot=0,
                slot_label="00",
                present=True,
                state="healthy",
                identify_active=False,
                device_name="da0",
                serial="SERIAL-0",
                model="Drive 0",
                gptid="gptid/0",
                pool_name="tank",
                vdev_name="raidz2-0",
                health="ONLINE",
            ),
            "2026-04-17T10:05:00+00:00",
        )
        self.store.insert_metric_samples(
            [
                MetricSample(
                    observed_at="2026-04-17T10:05:00+00:00",
                    system_id="archive-core",
                    system_label="Archive CORE",
                    enclosure_key="enc-a",
                    enclosure_id="enc-a",
                    enclosure_label="Front Shelf",
                    slot=0,
                    slot_label="00",
                    metric_name="temperature_c",
                    value_integer=31,
                    value_real=None,
                    device_name="da0",
                    serial="SERIAL-0",
                    model="Drive 0",
                    state="healthy",
                )
            ]
        )
        self.backup_service = SystemBackupService(
            HistorySettings(
                sqlite_path=str(self.history_db_path),
                backup_dir=str(self.history_backup_dir),
                startup_grace_seconds=0,
            ),
            self.store,
        )

    def tearDown(self) -> None:
        get_settings.cache_clear()

    def test_blank_catalog_keeps_v1_reads_and_file_backups_working(self) -> None:
        settings = HistorySettings(
            sqlite_path=str(self.history_db_path),
            segment_catalog_path="",
            backup_dir=str(self.history_backup_dir),
            startup_grace_seconds=0,
        )
        self.assertIsNone(settings.segment_catalog_path)
        store = HistoryStore(
            settings.sqlite_path,
            recover_unreadable_database=False,
            segment_catalog_path=settings.segment_catalog_path,
        )
        self.assertEqual(store.counts()["metric_sample_count"], 1)
        service = SystemBackupService(settings, store)

        artifact = service.export_bundle_to_file(
            packaging="zip",
            included_paths=[HISTORY_DB_KEY],
        )
        try:
            self.assertEqual(artifact.manifest["schema_version"], 1)
        finally:
            artifact.cleanup()

        with patch.object(
            service,
            "_run_7z_command",
            side_effect=self._fake_7z_command,
        ):
            scheduled_artifact = service.export_scheduled_bundle_to_file(
                passphrase="hot-only scheduled backup test passphrase",
                included_paths=[HISTORY_DB_KEY],
            )
        try:
            self.assertEqual(scheduled_artifact.manifest["schema_version"], 1)
        finally:
            scheduled_artifact.cleanup()

    def _build_segmented_debug_service(
        self,
    ) -> tuple[SystemBackupService, Path, Path]:
        segmented_root = Path(
            tempfile.mkdtemp(prefix="segmented-debug-", dir=self.temp_dir)
        )
        source = segmented_root / "history.db"
        segments_directory = segmented_root / "segments"
        with sqlite3.connect(source) as connection:
            connection.executescript(SCHEMA)
            for event_id, observed_at, marker in (
                (1, "2025-01-01T00:00:00+00:00", "SEGMENT-PRIVATE-SERIAL"),
                (2, "2025-01-02T00:00:00+00:00", "HOT-PRIVATE-SERIAL"),
            ):
                connection.execute(
                    """
                    INSERT INTO slot_events (
                        id, observed_at, system_id, enclosure_key,
                        slot, slot_label, event_type, details_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        observed_at,
                        "synthetic-system",
                        "synthetic-enclosure",
                        1,
                        "slot-1",
                        "state_change",
                        json.dumps({"serial": marker}),
                    ),
                )
        segment_migration.migrate_segmented_history(
            source=source,
            segments_directory=segments_directory,
            cutoff="2025-01-02T00:00:00+00:00",
            key_id="synthetic-key-1",
            apply=True,
        )
        catalog_path = segments_directory / "catalog.json"
        settings = HistorySettings(
            sqlite_path=str(source),
            segment_catalog_path=str(catalog_path),
            backup_dir=str(segmented_root / "backups"),
            startup_grace_seconds=0,
        )
        service = SystemBackupService(
            settings,
            HistoryStore(
                str(source),
                recover_unreadable_database=False,
                segment_catalog_path=catalog_path,
            ),
        )
        return service, catalog_path, segments_directory / "segment-0001.sqlite3"

    def test_segmented_file_inspection_aggregates_hot_and_segment_counts(self) -> None:
        service, _catalog_path, _segment_path = self._build_segmented_debug_service()
        artifact = service.export_bundle_to_file(
            packaging="zip",
            included_paths=[HISTORY_DB_KEY],
        )
        try:
            result = service.inspect_bundle_file(artifact.path)
        finally:
            artifact.cleanup()

        self.assertEqual(result["schema_version"], 2)
        self.assertEqual(
            result["aggregate_counts"]["history"],
            {
                "tracked_slots": 0,
                "event_count": 2,
                "metric_sample_count": 0,
                "metric_rollup_count": 0,
            },
        )

    def test_segmented_debug_export_scrubs_hot_and_segment_history(self) -> None:
        service, _catalog_path, _segment_path = self._build_segmented_debug_service()
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            artifact = service.export_debug_bundle_to_file(
                packaging="zip",
                included_paths=[HISTORY_DB_KEY, DEBUG_README_KEY],
                scrub_secrets=False,
                scrub_disk_identifiers=True,
            )
        try:
            self.assertEqual(artifact.manifest["format"], DEBUG_BUNDLE_FORMAT)
            self.assertEqual(artifact.manifest["schema_version"], 1)
            self.assertNotIn("generation", artifact.manifest)
            self.assertNotIn("history_catalog", artifact.manifest)
            file_keys = {entry["key"] for entry in artifact.manifest["files"]}
            self.assertEqual(
                file_keys,
                {
                    HISTORY_DB_KEY,
                    DEBUG_README_KEY,
                    "history-segment-catalog",
                    "history-segment:segment-0001",
                },
            )
            with zipfile.ZipFile(artifact.path) as archive:
                self.assertEqual(
                    set(archive.namelist()),
                    {
                        "manifest.json",
                        "debug/README.txt",
                        "history/history.sqlite3",
                        "history/segments/catalog.json",
                        "history/segments/segment-0001.sqlite3",
                    },
                )
                self.assertIn(
                    "not a restore bundle",
                    archive.read("debug/README.txt").decode("utf-8"),
                )
                debug_catalog = json.loads(
                    archive.read("history/segments/catalog.json")
                )
                segment_content = archive.read(
                    "history/segments/segment-0001.sqlite3"
                )
                self.assertEqual(
                    debug_catalog["segments"][0]["size_bytes"],
                    len(segment_content),
                )
                self.assertEqual(
                    debug_catalog["segments"][0]["sha256"],
                    hashlib.sha256(segment_content).hexdigest(),
                )
                exported_databases = {
                    "hot": archive.read("history/history.sqlite3"),
                    "segment": segment_content,
                }
            for label, content in exported_databases.items():
                database_path = self.temp_dir / f"debug-{label}.sqlite3"
                database_path.write_bytes(content)
                with sqlite3.connect(database_path) as connection:
                    details = [row[0] for row in connection.execute("SELECT details_json FROM slot_events")]
                self.assertTrue(details, label)
                self.assertNotIn("SEGMENT-PRIVATE-SERIAL", "".join(details))
                self.assertNotIn("HOT-PRIVATE-SERIAL", "".join(details))
        finally:
            artifact.cleanup()

    def test_segmented_debug_export_supports_encrypted_packaging(self) -> None:
        service, _catalog_path, _segment_path = self._build_segmented_debug_service()
        passphrase = "synthetic segmented debug passphrase"
        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False),
            patch.object(service, "_run_7z_command", side_effect=self._fake_7z_command),
        ):
            get_settings.cache_clear()
            artifact = service.export_debug_bundle_to_file(
                encrypt=True,
                passphrase=passphrase,
                packaging="zip",
                included_paths=[HISTORY_DB_KEY],
                scrub_secrets=False,
                scrub_disk_identifiers=False,
            )
        try:
            payload = json.loads(
                artifact.path.read_bytes()[len(SEVEN_ZIP_SIGNATURE) :].decode("utf-8")
            )
            self.assertTrue(payload["encrypted"])
            self.assertEqual(payload["passphrase_kdf"], self._fake_7z_passphrase_token(passphrase))
            self.assertEqual(
                set(payload["files"]),
                {
                    "manifest.json",
                    "history/history.sqlite3",
                    "history/segments/catalog.json",
                    "history/segments/segment-0001.sqlite3",
                },
            )
        finally:
            artifact.cleanup()

    def test_scrubbed_history_snapshot_removes_deleted_identifier_residue(self) -> None:
        service, _catalog_path, _segment_path = self._build_segmented_debug_service()
        source_path = Path(service.history_settings.sqlite_path)
        private_nonce = b"ZXQ9PRIVATE7MKR-FREELIST-6c24f8"
        with sqlite3.connect(source_path) as connection:
            connection.execute("PRAGMA secure_delete=OFF")
            connection.execute("CREATE TABLE deleted_private_residue(value BLOB)")
            connection.executemany(
                "INSERT INTO deleted_private_residue(value) VALUES (?)",
                [(private_nonce + (b"X" * 3000),)] * 32,
            )
            connection.commit()
            connection.execute("DROP TABLE deleted_private_residue")
            connection.commit()
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.assertGreater(connection.execute("PRAGMA freelist_count").fetchone()[0], 0)

        self.assertTrue(
            private_nonce in source_path.read_bytes(),
            "synthetic source must retain deleted identifier bytes before scrubbing",
        )
        scrubbed_path = self.temp_dir / "scrubbed-deleted-residue.sqlite3"

        service._build_scrubbed_history_snapshot_file(
            source_path,
            DebugScrubber(scrub_secrets=True, scrub_disk_identifiers=True),
            scrubbed_path,
        )

        self.assertFalse(
            private_nonce in scrubbed_path.read_bytes(),
            "scrubbed debug database must not retain deleted identifier bytes",
        )

    def test_segmented_snapshot_rejects_unreferenced_segment_file(self) -> None:
        service, catalog_path, segment_path = self._build_segmented_debug_service()
        orphan_path = catalog_path.parent / "segment-orphan.sqlite3"
        shutil.copyfile(segment_path, orphan_path)

        with self.assertRaisesRegex(ValueError, "unreferenced"):
            service._build_segmented_history_snapshot_to_directory(
                self.temp_dir / "unreferenced-segment-snapshot"
            )

    def test_history_export_ignores_the_sqlite_temporary_directory(self) -> None:
        # #1094: history startup keeps SQLite's temporary files in a private
        # dot-named directory on the history volume. Exports never pick it up,
        # even when it holds something that looks like a segment.
        service, catalog_path, _segment_path = self._build_segmented_debug_service()
        for directory in (catalog_path.parent.parent, catalog_path.parent):
            temporary = directory / ".sqlite-tmp"
            temporary.mkdir(mode=0o700)
            (temporary / "etilqs_stalesortrun").write_bytes(b"stale sort run")
            shutil.copyfile(_segment_path, temporary / "segment-stray.sqlite3")

        artifact = service.export_bundle_to_file(
            encrypt=False,
            packaging="zip",
            included_paths=[HISTORY_DB_KEY],
        )
        try:
            with zipfile.ZipFile(artifact.path) as archive:
                self.assertEqual(
                    set(archive.namelist()),
                    {
                        "manifest.json",
                        "history/history.sqlite3",
                        "history/segments/segment-0001.sqlite3",
                    },
                )
        finally:
            artifact.cleanup()

    def test_segmented_snapshot_rejects_catalog_change_during_copy(self) -> None:
        service, catalog_path, segment_path = self._build_segmented_debug_service()
        real_copy = SystemBackupService._copy_and_hash_segment

        def copy_then_change_catalog(
            source_path: Path,
            destination_path: Path,
        ) -> tuple[int, str]:
            copied = real_copy(source_path, destination_path)
            if Path(source_path) == segment_path:
                catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
                catalog["generation_id"] = "generation-changed"
                catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
            return copied

        with (
            patch.object(SystemBackupService, "_copy_and_hash_segment", side_effect=copy_then_change_catalog),
            self.assertRaisesRegex(ValueError, "catalog changed"),
        ):
            service._build_segmented_history_snapshot_to_directory(
                self.temp_dir / "changed-catalog-snapshot"
            )

    def test_segmented_history_export_emits_schema_v2_hot_and_segment_members(self) -> None:
        segmented_root = self.temp_dir / "segmented-export"
        segmented_root.mkdir()
        source = segmented_root / "history.db"
        segments_directory = segmented_root / "segments"
        with sqlite3.connect(source) as connection:
            connection.executescript(SCHEMA)
            for event_id, observed_at in (
                (1, "2025-01-01T00:00:00+00:00"),
                (2, "2025-01-02T00:00:00+00:00"),
            ):
                connection.execute(
                    """
                    INSERT INTO slot_events (
                        id, observed_at, system_id, enclosure_key,
                        slot, slot_label, event_type, details_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        observed_at,
                        "archive-core",
                        "enc-a",
                        1,
                        "slot-1",
                        "state_change",
                        "{}",
                    ),
                )
        segment_migration.migrate_segmented_history(
            source=source,
            segments_directory=segments_directory,
            cutoff="2025-01-02T00:00:00+00:00",
            key_id="test-key-1",
            apply=True,
        )
        catalog_path = segments_directory / "catalog.json"
        history_settings = HistorySettings(
            sqlite_path=str(source),
            segment_catalog_path=str(catalog_path),
            backup_dir=str(segmented_root / "backups"),
            startup_grace_seconds=0,
        )
        service = SystemBackupService(
            history_settings,
            HistoryStore(
                str(source),
                recover_unreadable_database=False,
                segment_catalog_path=catalog_path,
            ),
        )

        artifact = service.export_bundle_to_file(
            encrypt=False,
            packaging="zip",
            included_paths=[HISTORY_DB_KEY],
        )
        try:
            self.assertEqual(artifact.manifest["schema_version"], 2)
            self.assertTrue(artifact.manifest["generation"]["complete"])
            self.assertEqual(
                [segment["segment_id"] for segment in artifact.manifest["history_catalog"]["segments"]],
                ["segment-0001"],
            )
            file_keys = {entry["key"] for entry in artifact.manifest["files"]}
            self.assertEqual(
                file_keys,
                {HISTORY_DB_KEY, "history-segment:segment-0001"},
            )
            with zipfile.ZipFile(artifact.path) as archive:
                self.assertEqual(
                    set(archive.namelist()),
                    {
                        "manifest.json",
                        "history/history.sqlite3",
                        "history/segments/segment-0001.sqlite3",
                    },
                )
            target_root = self.temp_dir / "segmented-import"
            target_root.mkdir()
            target_source = target_root / "history.db"
            with sqlite3.connect(target_source) as connection:
                connection.executescript(SCHEMA)
            target_catalog = target_root / "segments" / "catalog.json"
            target_settings = HistorySettings(
                sqlite_path=str(target_source),
                segment_catalog_path=str(target_catalog),
                backup_dir=str(target_root / "backups"),
                startup_grace_seconds=0,
            )
            target_store = HistoryStore(
                str(target_source),
                recover_unreadable_database=False,
                segment_catalog_path=target_catalog,
            )
            target_service = SystemBackupService(target_settings, target_store)
            original_target_bytes = target_source.read_bytes()
            original_activate_prepared_target = (
                _ImportActivationTransaction._activate_prepared_target
            )
            activation_count = 0

            def fail_before_segment_activation(transaction, *args, **kwargs) -> None:
                nonlocal activation_count
                activation_count += 1
                if activation_count == 2:
                    raise RuntimeError("injected segment activation failure")
                original_activate_prepared_target(transaction, *args, **kwargs)

            with patch.object(
                _ImportActivationTransaction,
                "_activate_prepared_target",
                autospec=True,
                side_effect=fail_before_segment_activation,
            ):
                with self.assertRaisesRegex(RuntimeError, "injected segment activation failure"):
                    target_service.import_bundle(artifact.path.read_bytes())

            self.assertEqual(target_source.read_bytes(), original_target_bytes)
            self.assertFalse(target_catalog.exists())
            self.assertFalse((target_catalog.parent / "segment-0001.sqlite3").exists())

            result = target_service.import_bundle(artifact.path.read_bytes())

            self.assertEqual(result["schema_version"], 2)
            self.assertTrue(target_catalog.is_file())
            self.assertTrue((target_catalog.parent / "segment-0001.sqlite3").is_file())
            self.assertEqual(
                [event["id"] for event in target_store.list_slot_events("archive-core", "enc-a", 1)],
                [2, 1],
            )
            with sqlite3.connect(source) as connection:
                connection.execute(
                    """
                    INSERT INTO slot_events (
                        id, observed_at, system_id, enclosure_key,
                        slot, slot_label, event_type, details_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        3,
                        "2025-01-03T00:00:00+00:00",
                        "archive-core",
                        "enc-a",
                        1,
                        "slot-1",
                        "state_change",
                        "{}",
                    ),
                )
            successor_artifact = service.export_bundle_to_file(
                encrypt=False,
                packaging="zip",
                included_paths=[HISTORY_DB_KEY],
            )
            visible_during_activation: list[list[int]] = []
            read_errors: list[str] = []
            split_activation_count = 0

            def reject_segment_directory(transaction, *args: Any, **kwargs: Any) -> None:
                nonlocal split_activation_count
                split_activation_count += 1
                if split_activation_count == 1:
                    original_activate_prepared_target(transaction, *args, **kwargs)
                    return
                try:
                    visible_during_activation.append(
                        [
                            event["id"]
                            for event in target_store.list_slot_events(
                                "archive-core",
                                "enc-a",
                                1,
                            )
                        ]
                    )
                except ValueError as exc:
                    read_errors.append(str(exc))
                raise RuntimeError("injected split-generation activation failure")

            try:
                with patch.object(
                    _ImportActivationTransaction,
                    "_activate_prepared_target",
                    autospec=True,
                    side_effect=reject_segment_directory,
                ):
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "injected split-generation activation failure",
                    ):
                        target_service.import_bundle(successor_artifact.path.read_bytes())
            finally:
                successor_artifact.cleanup()

            self.assertEqual(visible_during_activation, [])
            self.assertTrue(any("activation" in error.lower() for error in read_errors))
            self.assertEqual(
                [event["id"] for event in target_store.list_slot_events("archive-core", "enc-a", 1)],
                [2, 1],
            )
            with (
                patch.object(
                    service,
                    "_run_7z_command",
                    side_effect=self._fake_7z_command,
                ),
                patch.object(
                    target_service,
                    "_run_7z_command",
                    side_effect=self._fake_7z_command,
                ),
            ):
                encrypted_artifact = service.export_scheduled_bundle_to_file(
                    passphrase="segmented round trip passphrase",
                    included_paths=[HISTORY_DB_KEY],
                )
                try:
                    encrypted_result = target_service.import_bundle_from_file(
                        encrypted_artifact.path,
                        passphrase="segmented round trip passphrase",
                    )
                    self.assertEqual(encrypted_result["schema_version"], 2)
                    self.assertTrue(encrypted_result["encrypted"])
                    self.assertEqual(
                        [
                            event["id"]
                            for event in target_store.list_slot_events(
                                "archive-core",
                                "enc-a",
                                1,
                            )
                        ],
                        [3, 2, 1],
                    )
                finally:
                    encrypted_artifact.cleanup()
        finally:
            artifact.cleanup()

    def test_segmented_history_export_releases_write_lock_before_segment_copy(self) -> None:
        segmented_root = self.temp_dir / "segmented-export-lock"
        segmented_root.mkdir()
        source = segmented_root / "history.db"
        segments_directory = segmented_root / "segments"
        with sqlite3.connect(source) as connection:
            connection.executescript(SCHEMA)
            for event_id, observed_at in (
                (1, "2025-01-01T00:00:00+00:00"),
                (2, "2025-01-02T00:00:00+00:00"),
            ):
                connection.execute(
                    """
                    INSERT INTO slot_events (
                        id, observed_at, system_id, enclosure_key,
                        slot, slot_label, event_type, details_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (event_id, observed_at, "system-1", "enc-1", 1, "slot-1", "state_change", "{}"),
                )
        segment_migration.migrate_segmented_history(
            source=source,
            segments_directory=segments_directory,
            cutoff="2025-01-02T00:00:00+00:00",
            key_id="test-key-1",
            apply=True,
        )
        catalog_path = segments_directory / "catalog.json"
        store = HistoryStore(
            str(source),
            recover_unreadable_database=False,
            segment_catalog_path=catalog_path,
        )
        service = SystemBackupService(
            HistorySettings(
                sqlite_path=str(source),
                segment_catalog_path=str(catalog_path),
                backup_dir=str(segmented_root / "backups"),
                startup_grace_seconds=0,
            ),
            store,
        )
        segment_path = segments_directory / "segment-0001.sqlite3"
        expected_segment_bytes = segment_path.read_bytes()
        real_copy = SystemBackupService._copy_and_hash_segment
        copied_without_write_lock = False

        def copy_after_lock_release(
            source_path: Path,
            destination_path: Path,
        ) -> tuple[int, str]:
            nonlocal copied_without_write_lock
            if Path(source_path) == segment_path:
                with history_write_lock(source, blocking=False):
                    copied_without_write_lock = True
            return real_copy(source_path, destination_path)

        with patch.object(SystemBackupService, "_copy_and_hash_segment", side_effect=copy_after_lock_release):
            snapshot = service._build_segmented_history_snapshot_to_directory(
                segmented_root / "snapshot"
            )

        self.assertTrue(copied_without_write_lock)
        self.assertEqual(snapshot.segment_paths[0].read_bytes(), expected_segment_bytes)

    @staticmethod
    def _fake_7z_passphrase_token(passphrase: str | None) -> str | None:
        if passphrase is None:
            return None
        token = hashlib.pbkdf2_hmac(
            "sha256",
            passphrase.encode("utf-8"),
            b"truenas-jbod-ui-test-fake-7z",
            100_000,
        )
        return token.hex()

    @staticmethod
    def _encode_fake_7z_archive(files: dict[str, bytes], passphrase: str | None) -> bytes:
        payload = {
            "encrypted": passphrase is not None,
            "passphrase_kdf": SystemBackupServiceTests._fake_7z_passphrase_token(passphrase),
            "files": {
                path: base64.b64encode(content).decode("ascii")
                for path, content in sorted(files.items())
            },
        }
        return SEVEN_ZIP_SIGNATURE + json.dumps(payload, sort_keys=True).encode("utf-8")

    def test_fake_7z_archive_does_not_store_cleartext_passphrase(self) -> None:
        archive_bytes = self._encode_fake_7z_archive({"manifest.json": b"{}"}, "topsecret")

        self.assertNotIn(b"topsecret", archive_bytes)
        payload = json.loads(archive_bytes[len(SEVEN_ZIP_SIGNATURE) :].decode("utf-8"))
        self.assertNotIn("passphrase", payload)
        self.assertNotIn("passphrase_sha256", payload)
        self.assertEqual(
            payload["passphrase_kdf"],
            self._fake_7z_passphrase_token("topsecret"),
        )

    def test_native_encrypted_scheduled_backup_restores_selected_state_without_7z_arguments(
        self,
    ) -> None:
        original_mapping = self.mapping_path.read_bytes()
        original_profile = self.profile_path.read_bytes()
        original_slot_detail = self.slot_detail_path.read_bytes()
        passphrase = "scheduled backup test passphrase"

        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False),
            patch.object(
                self.backup_service,
                "_run_7z_command",
                side_effect=AssertionError("scheduled encryption must not invoke 7z"),
            ),
        ):
            get_settings.cache_clear()
            artifact = self.backup_service.export_scheduled_bundle_to_file(
                passphrase=passphrase,
                included_paths=[MAPPING_FILE_KEY, PROFILE_FILE_KEY, SLOT_DETAIL_FILE_KEY],
            )
            try:
                encrypted = artifact.path.read_bytes()
                self.assertTrue(encrypted.startswith(ENCRYPTED_BACKUP_MAGIC))
                self.assertNotIn(passphrase.encode("utf-8"), encrypted)

                self.mapping_path.write_text('{"version": 1, "slot_mappings": {}}', encoding="utf-8")
                write_yaml(self.profile_path, {"profiles": []})
                self.slot_detail_path.write_text(
                    '{"version": 1, "slot_details": {}}',
                    encoding="utf-8",
                )

                result = self.backup_service.import_bundle(encrypted, passphrase=passphrase)
            finally:
                artifact.cleanup()

        self.assertEqual(self.mapping_path.read_bytes(), original_mapping)
        self.assertEqual(self.profile_path.read_bytes(), original_profile)
        self.assertEqual(self.slot_detail_path.read_bytes(), original_slot_detail)
        self.assertEqual(
            set(result["included_groups"]),
            {MAPPING_FILE_KEY, PROFILE_FILE_KEY, SLOT_DETAIL_FILE_KEY},
        )

    def test_native_encrypted_scheduled_backup_rejects_wrong_passphrase_before_activation(
        self,
    ) -> None:
        original_mapping = self.mapping_path.read_bytes()
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            artifact = self.backup_service.export_scheduled_bundle_to_file(
                passphrase="correct passphrase",
                included_paths=[MAPPING_FILE_KEY],
            )
            try:
                with self.assertRaisesRegex(ValueError, "could not be decrypted"):
                    self.backup_service.import_bundle(
                        artifact.path.read_bytes(),
                        passphrase="wrong passphrase",
                    )
            finally:
                artifact.cleanup()

        self.assertEqual(self.mapping_path.read_bytes(), original_mapping)

    def test_native_scheduled_encryption_randomizes_and_authenticates_the_envelope(self) -> None:
        passphrase = "scheduled envelope authentication passphrase"
        selected_groups = [MAPPING_FILE_KEY]
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            first = self.backup_service.export_scheduled_bundle_to_file(
                passphrase=passphrase,
                included_paths=selected_groups,
            )
            second = self.backup_service.export_scheduled_bundle_to_file(
                passphrase=passphrase,
                included_paths=selected_groups,
            )
            try:
                first_bytes = first.path.read_bytes()
                second_bytes = second.path.read_bytes()
                random_start = len(ENCRYPTED_BACKUP_MAGIC)
                random_end = random_start + ENCRYPTED_BACKUP_SALT_BYTES + ENCRYPTED_BACKUP_NONCE_BYTES
                self.assertNotEqual(first_bytes, second_bytes)
                self.assertNotEqual(first_bytes[random_start:random_end], second_bytes[random_start:random_end])

                for index in (0, len(first_bytes) - 1):
                    tampered = bytearray(first_bytes)
                    tampered[index] ^= 1
                    tampered_path = self.temp_dir / f"tampered-scheduled-{index}.enc"
                    tampered_path.write_bytes(tampered)
                    with self.assertRaises(ValueError):
                        self.backup_service.preflight_scheduled_bundle_file(
                            tampered_path,
                            passphrase=passphrase,
                            expected_groups=selected_groups,
                        )
            finally:
                first.cleanup()
                second.cleanup()

    def test_native_encrypted_schedule_can_include_locked_secret_groups_without_7z(
        self,
    ) -> None:
        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False),
            patch.object(
                self.backup_service,
                "_run_7z_command",
                side_effect=AssertionError("scheduled encryption must not invoke 7z"),
            ),
        ):
            get_settings.cache_clear()
            artifact = self.backup_service.export_scheduled_bundle_to_file(
                passphrase="scheduled secret group passphrase",
                included_paths=[SSH_KEYS_KEY, TLS_TRUST_KEY, KNOWN_HOSTS_KEY],
            )
            try:
                group_entries = {
                    entry["key"]: entry for entry in artifact.manifest.get("groups", [])
                }
                self.assertTrue(group_entries[SSH_KEYS_KEY]["selected"])
                self.assertTrue(group_entries[TLS_TRUST_KEY]["selected"])
                self.assertTrue(group_entries[KNOWN_HOSTS_KEY]["selected"])
            finally:
                artifact.cleanup()

    def test_public_file_export_has_no_plaintext_outer_envelope_bypass(self) -> None:
        artifact = None
        try:
            with self.assertRaises(TypeError):
                artifact = self.backup_service.export_bundle_to_file(
                    encrypt=False,
                    packaging="tar.zst",
                    included_paths=[SSH_KEYS_KEY],
                    _encrypted_outer_envelope=True,
                )
        finally:
            if artifact is not None:
                artifact.cleanup()

    def test_scheduled_backup_public_preflight_validates_copy_and_exact_group_contract(
        self,
    ) -> None:
        passphrase = "scheduled public preflight passphrase"
        selected_groups = [HISTORY_DB_KEY]
        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False),
            patch("history_service.system_backup.MAX_BACKUP_ARCHIVE_BYTES", 64),
            patch.object(
                self.backup_service,
                "_run_7z_command",
                side_effect=self._fake_7z_command,
            ),
        ):
            get_settings.cache_clear()
            artifact = self.backup_service.export_scheduled_bundle_to_file(
                passphrase=passphrase,
                included_paths=selected_groups,
            )
            self.assertGreater(artifact.path.stat().st_size, 64)
            copied = self.temp_dir / "copied-scheduled-backup.7z"
            copied.write_bytes(artifact.path.read_bytes())
            try:
                result = self.backup_service.preflight_scheduled_bundle_file(
                    copied,
                    passphrase=passphrase,
                    expected_groups=selected_groups,
                )
                self.assertEqual(set(result["selected_groups"]), set(selected_groups))
                self.assertEqual(result["absent_groups"], [])

                with self.assertRaisesRegex(ValueError, "do not match"):
                    self.backup_service.preflight_scheduled_bundle_file(
                        copied,
                        passphrase=passphrase,
                        expected_groups=[MAPPING_FILE_KEY],
                    )

                tampered = bytearray(copied.read_bytes())
                tampered[len(tampered) // 2] ^= 1
                copied.write_bytes(tampered)
                with self.assertRaises(ValueError):
                    self.backup_service.preflight_scheduled_bundle_file(
                        copied,
                        passphrase=passphrase,
                        expected_groups=selected_groups,
                    )
            finally:
                artifact.cleanup()

    # -- #397: fast encrypted FULL backups (tar.zst in the chunked TJBENC02 envelope) --

    def _export_stream_full(self, passphrase: str) -> Any:
        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False),
            patch.object(
                self.backup_service,
                "_run_7z_command",
                side_effect=AssertionError("the fast FULL format must not invoke 7z"),
            ),
        ):
            get_settings.cache_clear()
            return self.backup_service.export_scheduled_bundle_to_file(
                passphrase=passphrase,
                included_paths=[HISTORY_DB_KEY, MAPPING_FILE_KEY],
                archive_format="tar.zst",
            )

    def test_stream_encrypted_export_ratio_matches_real_reader_at_boundary(self) -> None:
        from history_service.backup_archive import stream_envelope

        passphrase = "synthetic ratio boundary passphrase"
        with sqlite3.connect(self.history_db_path) as connection:
            connection.execute("CREATE TABLE synthetic_filler (value BLOB)")
            connection.execute("INSERT INTO synthetic_filler VALUES (zeroblob(0))")
        accepted = refused = 0
        low, high = 0, 512
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}):
            while low <= high:
                pages = (low + high) // 2
                with sqlite3.connect(self.history_db_path) as connection:
                    connection.execute(
                        "UPDATE synthetic_filler SET value=zeroblob(?)", (pages * 4096,)
                    )
                    connection.commit()
                    connection.execute("VACUUM")
                try:
                    artifact = self.backup_service.export_bundle_to_file(
                        encrypt=True, passphrase=passphrase, included_paths=[HISTORY_DB_KEY]
                    )
                except ValueError as exc:
                    self.assertIn("compression ratio", str(exc))
                    refused += 1
                    high = pages - 1
                    continue
                accepted += 1
                low = pages + 1
                try:
                    plain = self.temp_dir / "ratio-plain.zst"
                    plain.unlink(missing_ok=True)
                    stream_envelope.decrypt_file(
                        artifact.path, plain, passphrase, max_output_bytes=4 * 1024 * 1024
                    )
                    expanded = system_backup_module.zstd.frame_content_size(plain.read_bytes())
                    with self.subTest(pages=pages, check="plaintext ratio"):
                        self.assertLessEqual(
                            expanded,
                            plain.stat().st_size * system_backup_module.MAX_ARCHIVE_COMPRESSION_RATIO,
                        )
                    for name in (
                        "inspect_bundle_file", "preflight_import_bundle_file", "import_bundle_from_file"
                    ):
                        with self.subTest(pages=pages, operation=name):
                            getattr(self.backup_service, name)(artifact.path, passphrase=passphrase)
                finally:
                    artifact.cleanup()
            self.assertGreater(accepted, 0)
            self.assertGreater(refused, 0)

    def test_segmented_import_busy_lock_cleans_all_temporary_roots(self) -> None:
        service, catalog_path, segment_path = self._build_segmented_debug_service()
        artifact = service.export_bundle_to_file(packaging="zip", included_paths=[HISTORY_DB_KEY])
        paths = (service.store.file_path, catalog_path, segment_path)
        before = {path: path.read_bytes() for path in paths}
        roots = []
        real_mkdtemp = tempfile.mkdtemp

        def track_root(*args, **kwargs):
            root = real_mkdtemp(*args, **kwargs)
            roots.append(Path(root))
            return root

        try:
            with (
                history_write_lock(service.store.file_path, blocking=False),
                patch("history_service.system_backup.tempfile.mkdtemp", side_effect=track_root),
            ):
                with self.assertRaisesRegex(sqlite3.OperationalError, "lock is held"):
                    service.import_bundle_from_file(artifact.path)
            self.assertTrue(roots)
            self.assertEqual([root for root in roots if root.exists()], [])
            self.assertEqual({path: path.read_bytes() for path in paths}, before)
            self.assertFalse(system_backup_module.activation_pending_path(service.store.file_path).exists())
            self.assertTrue(service.import_bundle_from_file(artifact.path)["restored_history_database"])
        finally:
            artifact.cleanup()
            for root in roots:
                shutil.rmtree(root, ignore_errors=True)

    def test_segmented_import_staging_creation_failure_cleans_roots_and_releases_lock(self) -> None:
        service, catalog_path, segment_path = self._build_segmented_debug_service()
        artifact = service.export_bundle_to_file(packaging="zip", included_paths=[HISTORY_DB_KEY])
        paths = (service.store.file_path, catalog_path, segment_path)
        before = {path: path.read_bytes() for path in paths}
        roots = []
        real_mkdtemp, real_mkdir = tempfile.mkdtemp, Path.mkdir

        def track_root(*args, **kwargs):
            root = real_mkdtemp(*args, **kwargs)
            roots.append(Path(root))
            return root

        def fail_staging(path, *args, **kwargs):
            if path.name == "staged" and path.parent.name.startswith("truenas-jbod-ui-import-"):
                raise OSError("synthetic staging mkdir failure")
            return real_mkdir(path, *args, **kwargs)

        try:
            with (
                patch("history_service.system_backup.tempfile.mkdtemp", side_effect=track_root),
                patch.object(Path, "mkdir", fail_staging),
            ):
                with self.assertRaisesRegex(OSError, "synthetic staging mkdir failure"):
                    service.import_bundle_from_file(artifact.path)
            self.assertEqual([root for root in roots if root.exists()], [])
            self.assertEqual({path: path.read_bytes() for path in paths}, before)
            with history_write_lock(service.store.file_path, blocking=False):
                pass
            self.assertFalse(system_backup_module.activation_pending_path(service.store.file_path).exists())
        finally:
            artifact.cleanup()
            for root in roots:
                shutil.rmtree(root, ignore_errors=True)

    def _assert_readonly_restore_refusal(self, path: Path, message: str) -> None:
        for name in ("inspect_bundle_file", "preflight_import_bundle_file"):
            receipts = []
            with self.subTest(operation=name), patch.object(
                self.backup_service, "_activate_import_bundle",
                side_effect=AssertionError("read-only admission activated content"),
            ):
                with self.assertRaisesRegex(ValueError, message):
                    getattr(self.backup_service, name)(
                        path, identity_callback=lambda *identity: receipts.append(identity)
                    )
                self.assertEqual(receipts, [])

    def _assert_public_history_collision_refusal(
        self, service: SystemBackupService, archive: Path, message: str = "history database",
        *, passphrase: str | None = None,
    ) -> None:
        history_before = service.store.file_path.read_bytes()
        archive_before = archive.read_bytes()
        workspaces: list[Path] = []
        real_mkdtemp = tempfile.mkdtemp

        def record_workspace(*args, **kwargs):
            path = Path(real_mkdtemp(*args, **kwargs))
            workspaces.append(path)
            return str(path)

        files_before = {
            path: path.read_bytes() for path in self.temp_dir.rglob("*")
            if path.is_file() and not path.is_symlink()
        }
        paths_before = set(self.temp_dir.rglob("*"))
        for name in (
            "inspect_bundle_file", "preflight_import_bundle_file", "import_bundle_from_file",
        ):
            callbacks = []
            kwargs = {} if name == "import_bundle_from_file" else {
                "identity_callback": lambda *args: callbacks.append(args),
            }
            with self.subTest(operation=name):
                try:
                    with (
                        patch("history_service.system_backup.tempfile.mkdtemp", side_effect=record_workspace),
                        self.assertRaisesRegex(ValueError, message),
                    ):
                        getattr(service, name)(archive, passphrase=passphrase, **kwargs)
                finally:
                    self.assertEqual(service.store.file_path.read_bytes(), history_before)
                    self.assertEqual(archive.read_bytes(), archive_before)
                    self.assertEqual([path for path in workspaces if path.exists()], [])
                    self.assertEqual(set(self.temp_dir.rglob("*")), paths_before)
                    self.assertEqual({path: path.read_bytes() for path in files_before}, files_before)
                    self.assertEqual(callbacks, [], "refused admission issued an identity")

    def test_public_mapping_only_admission_protects_unselected_history_aliases(self) -> None:
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=True):
            artifact = self.backup_service.export_bundle_to_file(
                packaging="zip", included_paths=[MAPPING_FILE_KEY],
            )
            config_before = self.config_path.read_bytes()
            mapping_before = self.mapping_path.read_bytes()
            history_before = self.history_db_path.read_bytes()
            try:
                # A valid mapping-only archive remains supported by all three APIs.
                self.assertTrue(self.backup_service.inspect_bundle_file(artifact.path)["ok"])
                self.assertIsInstance(
                    self.backup_service.preflight_import_bundle_file(artifact.path), str,
                )
                self.assertTrue(self.backup_service.import_bundle_from_file(artifact.path)["ok"])
                leaf_alias = self.temp_dir / "history-alias.db"
                leaf_alias.symlink_to(self.history_db_path)
                parent_alias = self.temp_dir / "history-parent-alias"
                parent_alias.symlink_to(self.temp_dir, target_is_directory=True)
                aliases = {
                    "exact": self.history_db_path,
                    "normalized": self.ssh_dir / ".." / self.history_db_path.name,
                    "relative": Path(os.path.relpath(self.history_db_path)),
                    "leaf-symlink": leaf_alias,
                    "parent-symlink": parent_alias / self.history_db_path.name,
                    "descendant": self.history_db_path / "mapping.json",
                }
                for label, target in aliases.items():
                    with self.subTest(alias=label):
                        config = yaml.safe_load(config_before)
                        config["paths"]["mapping_file"] = str(target)
                        write_yaml(self.config_path, config)
                        self._assert_public_history_collision_refusal(
                            self.backup_service, artifact.path,
                            "history database|symlink|hierarchy",
                        )
                # A shared string prefix is not a path overlap. Exercise real activation.
                sibling = self.history_db_path.with_name("history.db.mapping.json")
                config = yaml.safe_load(config_before)
                config["paths"]["mapping_file"] = str(sibling)
                write_yaml(self.config_path, config)
                self.assertTrue(self.backup_service.inspect_bundle_file(artifact.path)["ok"])
                self.assertIsInstance(
                    self.backup_service.preflight_import_bundle_file(artifact.path), str,
                )
                self.assertTrue(self.backup_service.import_bundle_from_file(artifact.path)["ok"])
                self.assertEqual(sibling.read_bytes(), mapping_before)
                self.assertEqual(self.history_db_path.read_bytes(), history_before)
            finally:
                self.config_path.write_bytes(config_before)
                artifact.cleanup()

    def test_non_history_admission_protects_all_live_history_artifacts(self) -> None:
        segment_root = self.temp_dir / "history-segments"
        segment_root.mkdir()
        catalog_path = segment_root / "catalog.json"
        store = HistoryStore(
            str(self.history_db_path),
            recover_unreadable_database=False,
            segment_catalog_path=catalog_path,
        )
        service = SystemBackupService(
            HistorySettings(
                sqlite_path=str(self.history_db_path),
                segment_catalog_path=str(catalog_path),
                backup_dir=str(self.history_backup_dir),
                startup_grace_seconds=0,
            ),
            store,
        )
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=True):
            artifact = self.backup_service.export_bundle_to_file(
                packaging="zip", included_paths=[MAPPING_FILE_KEY],
            )
            config_before = self.config_path.read_bytes()
            try:
                targets = (
                    Path(f"{self.history_db_path}-wal"),
                    Path(f"{self.history_db_path}-shm"),
                    Path(f"{self.history_db_path}-journal"),
                    system_backup_module.activation_pending_path(self.history_db_path),
                    catalog_path,
                    segment_root / "segment-0001.sqlite3",
                )
                for target in targets:
                    with self.subTest(target=target):
                        config = yaml.safe_load(config_before)
                        config["paths"]["mapping_file"] = str(target)
                        write_yaml(self.config_path, config)
                        self._assert_public_history_collision_refusal(service, artifact.path)
                with _ImportActivationTransaction({}, history_store=store) as transaction:
                    for target in targets:
                        with self.subTest(runtime_target=target):
                            with self.assertRaisesRegex(ValueError, "history database"):
                                transaction._record_target(target, expected_kind="file")
                    transaction._record_target(
                        self.history_db_path,
                        expected_kind="file",
                        allow_history=True,
                    )
                    transaction._record_target(
                        segment_root,
                        expected_kind="directory",
                        allow_history=True,
                    )
            finally:
                self.config_path.write_bytes(config_before)
                artifact.cleanup()

    def test_directory_admission_protects_segment_root(self) -> None:
        passphrase = "synthetic segment-root collision regression"
        catalog_path = self.ssh_dir / "catalog.json"
        store = HistoryStore(
            str(self.history_db_path),
            recover_unreadable_database=False,
            segment_catalog_path=catalog_path,
        )
        service = SystemBackupService(
            HistorySettings(
                sqlite_path=str(self.history_db_path),
                segment_catalog_path=str(catalog_path),
                backup_dir=str(self.history_backup_dir),
                startup_grace_seconds=0,
            ),
            store,
        )
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=True):
            artifact = self.backup_service.export_scheduled_bundle_to_file(
                included_paths=[SSH_KEYS_KEY], passphrase=passphrase,
            )
            try:
                self._assert_public_history_collision_refusal(
                    service,
                    artifact.path,
                    passphrase=passphrase,
                )
            finally:
                artifact.cleanup()

    def test_public_non_mapping_admission_protects_unselected_history(self) -> None:
        alias_path = self.temp_dir / "sas-aliases.json"
        alias_path.write_text('{"sas_fabric_aliases": {}}\n', encoding="utf-8")
        config = yaml.safe_load(self.config_path.read_bytes())
        config["paths"]["sas_fabric_alias_file"] = str(alias_path)
        write_yaml(self.config_path, config)
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=True):
            for group, field in (
                (SAS_FABRIC_ALIAS_FILE_KEY, "sas_fabric_alias_file"),
                (SLOT_DETAIL_FILE_KEY, "slot_detail_cache_file"),
            ):
                with self.subTest(group=group):
                    config_before = self.config_path.read_bytes()
                    artifact = self.backup_service.export_bundle_to_file(
                        packaging="zip", included_paths=[group],
                    )
                    try:
                        self.assertTrue(self.backup_service.inspect_bundle_file(artifact.path)["ok"])
                        self.assertIsInstance(
                            self.backup_service.preflight_import_bundle_file(artifact.path), str,
                        )
                        self.assertTrue(self.backup_service.import_bundle_from_file(artifact.path)["ok"])
                        config = yaml.safe_load(config_before)
                        config["paths"][field] = str(self.history_db_path)
                        write_yaml(self.config_path, config)
                        self._assert_public_history_collision_refusal(self.backup_service, artifact.path)
                    finally:
                        self.config_path.write_bytes(config_before)
                        artifact.cleanup()

    def test_public_directory_admission_protects_unselected_nested_history(self) -> None:
        passphrase = "synthetic history collision regression"
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=True):
            for group, target in ((SSH_KEYS_KEY, self.ssh_dir), (TLS_TRUST_KEY, self.tls_dir)):
                with self.subTest(group=group):
                    artifact = self.backup_service.export_scheduled_bundle_to_file(
                        included_paths=[group], passphrase=passphrase,
                    )
                    try:
                        self.assertTrue(self.backup_service.inspect_bundle_file(artifact.path, passphrase=passphrase)["ok"])
                        self.assertIsInstance(
                            self.backup_service.preflight_import_bundle_file(artifact.path, passphrase=passphrase), str,
                        )
                        self.assertTrue(self.backup_service.import_bundle_from_file(artifact.path, passphrase=passphrase)["ok"])
                        nested_history = target / "retained-history.db"
                        shutil.copyfile(self.history_db_path, nested_history)
                        store = HistoryStore(str(nested_history))
                        service = SystemBackupService(
                            HistorySettings(
                                sqlite_path=str(nested_history),
                                backup_dir=str(self.history_backup_dir),
                                startup_grace_seconds=0,
                            ),
                            store,
                        )
                        self._assert_public_history_collision_refusal(
                            service, artifact.path, passphrase=passphrase,
                        )
                    finally:
                        artifact.cleanup()

    def test_inspection_restore_admission_rejects_redirected_paths_without_receipt(self) -> None:
        config = yaml.safe_load(self.config_path.read_bytes())
        config["paths"]["mapping_file"] = str(self.temp_dir / "redirected.json")
        archive = self.temp_dir / "redirected.zip"
        archive.write_bytes(self._build_selected_group_bundle({
            CONFIG_FILE_KEY: yaml.safe_dump(config).encode(),
            MAPPING_FILE_KEY: b'{"version": 1, "slot_mappings": {}}',
        }))
        before = self.config_path.read_bytes(), self.mapping_path.read_bytes()
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}):
            self._assert_readonly_restore_refusal(archive, "restore path|redirect")
        self.assertEqual((self.config_path.read_bytes(), self.mapping_path.read_bytes()), before)
        self.assertFalse((self.temp_dir / "redirected.json").exists())

    def test_inspection_restore_admission_rejects_target_type_without_receipt(self) -> None:
        self.mapping_path.unlink()
        self.mapping_path.mkdir()
        sentinel = self.mapping_path / "sentinel"
        sentinel.write_bytes(b"synthetic sentinel")
        archive = self.temp_dir / "target-type.zip"
        archive.write_bytes(self._build_selected_group_bundle({
            MAPPING_FILE_KEY: b'{"version": 1, "slot_mappings": {}}',
        }))
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}):
            self._assert_readonly_restore_refusal(archive, "regular file")
        self.assertEqual(sentinel.read_bytes(), b"synthetic sentinel")

    def test_inspection_restore_admission_checks_segment_sqlite_integrity(self) -> None:
        service, catalog_path, segment_path = self._build_segmented_debug_service()
        artifact = service.export_bundle_to_file(packaging="zip", included_paths=[HISTORY_DB_KEY])
        paths = (service.store.file_path, catalog_path, segment_path)
        before = {path: path.read_bytes() for path in paths}
        try:
            with zipfile.ZipFile(artifact.path) as archive:
                members = {name: archive.read(name) for name in archive.namelist()}
            manifest = json.loads(members.pop("manifest.json"))
            entry = manifest["history_catalog"]["segments"][0]
            incomplete = self.temp_dir / "incomplete-segment.sqlite3"
            shutil.copyfile(segment_path, incomplete)
            with sqlite3.connect(incomplete) as connection:
                connection.execute("DROP TABLE slot_state_current")
            corrupt = incomplete.read_bytes()
            members[entry["archive_path"]] = corrupt
            for metadata in (entry, next(
                row for row in manifest["files"] if row["key"] == entry["member_key"]
            )):
                metadata["size_bytes"] = len(corrupt)
                metadata["sha256"] = hashlib.sha256(corrupt).hexdigest()
            malformed = self.temp_dir / "invalid-segment.zip"
            malformed.write_bytes(self._build_zip_bundle(manifest, members))
            self.backup_service = service
            self._assert_readonly_restore_refusal(malformed, "History database is missing table")
            self.assertEqual({path: path.read_bytes() for path in paths}, before)
        finally:
            artifact.cleanup()

    def test_settings_bootstrap_yaml_admission_covers_every_public_operation(self) -> None:
        # The mapping-only bundle forces admission of *unselected* settings too.
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=True):
            artifact = self.backup_service.export_bundle_to_file(
                packaging="zip", included_paths=[MAPPING_FILE_KEY]
            )
        self.addCleanup(artifact.cleanup)
        write_yaml(self.runtime_overrides_path, {"app": {"refresh_interval_seconds": 42}})
        paths = (self.config_path, self.runtime_overrides_path, self.profile_path)
        originals = {path: path.read_bytes() for path in paths}
        limit = max(map(len, originals.values()))
        real_open, real_read = Path.open, os.read
        for source in paths:
            for operation in ("export", "debug", "inspect", "preflight", "import"):
                with self.subTest(source=source.name, operation=operation):
                    source.write_bytes(originals[source] + b"\n#" + b"x" * limit)
                    identity = (source.stat().st_dev, source.stat().st_ino)
                    body_reads = []

                    def guarded_open(path, *args, **kwargs):
                        if path == source:
                            body_reads.append("Path.open")
                        return real_open(path, *args, **kwargs)

                    def guarded_read(fd, size):
                        metadata = os.fstat(fd)
                        if (metadata.st_dev, metadata.st_ino) == identity:
                            body_reads.append("os.read")
                        return real_read(fd, size)

                    try:
                        with (
                            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=True),
                            patch.object(system_backup_module, "MAX_STRUCTURED_YAML_MEMBER_BYTES", limit),
                            patch.object(Path, "open", guarded_open),
                            patch.object(os, "read", guarded_read),
                            patch.object(self.backup_service, "_activate_import_bundle",
                                         side_effect=AssertionError("unexpected activation")),
                        ):
                            try:
                                if operation == "export":
                                    result = self.backup_service.export_bundle_to_file(
                                        packaging="zip", included_paths=[MAPPING_FILE_KEY]
                                    )
                                    result.cleanup()
                                elif operation == "debug":
                                    result = self.backup_service.export_debug_bundle_to_file(
                                        packaging="zip", included_paths=[MAPPING_FILE_KEY]
                                    )
                                    result.cleanup()
                                else:
                                    method = {
                                        "inspect": self.backup_service.inspect_bundle_file,
                                        "preflight": self.backup_service.preflight_import_bundle_file,
                                        "import": self.backup_service.import_bundle_from_file,
                                    }[operation]
                                    method(artifact.path)
                            except ValueError as exc:
                                self.assertIn("Structured YAML member", str(exc))
                            else:
                                self.fail("oversized bootstrap settings were accepted")
                    finally:
                        source.write_bytes(originals[source])
                    self.assertEqual(body_reads, [], "settings body read before size admission")

    def test_settings_bootstrap_exact_limits_and_cache_are_independent_of_archive_selection(self) -> None:
        # A non-YAML suffix must not evade YAML admission during bootstrap.
        profile = self.temp_dir / "profiles.txt"
        profile.write_bytes(self.profile_path.read_bytes())
        config = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
        config["paths"]["profile_file"] = str(profile)
        write_yaml(self.config_path, config)
        write_yaml(self.runtime_overrides_path, {"app": {"refresh_interval_seconds": 42}})
        paths = (self.config_path, self.runtime_overrides_path, profile)
        sizes = {p: p.stat().st_size for p in paths}
        total = sum(sizes.values())
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=True):
            cached = get_settings()
            write_yaml(self.runtime_overrides_path, {"app": {"refresh_interval_seconds": 43}})
            with (
                patch.object(system_backup_module, "MAX_STRUCTURED_YAML_MEMBER_BYTES", max(sizes.values())),
                patch.object(system_backup_module, "MAX_ARCHIVE_EXPANDED_BYTES", total),
            ):
                artifact = self.backup_service.export_bundle_to_file(
                    packaging="zip", included_paths=[MAPPING_FILE_KEY]
                )
                self.addCleanup(artifact.cleanup)
                callbacks = []
                self.assertTrue(self.backup_service.inspect_bundle_file(
                    artifact.path, identity_callback=lambda *args: callbacks.append(args)
                )["ok"])
                self.assertIsInstance(self.backup_service.preflight_import_bundle_file(artifact.path), str)
                self.assertEqual(len(callbacks), 1)
                self.assertIs(get_settings(), cached)
                self.assertEqual(cached.app.refresh_interval_seconds, 42)
                self.assertTrue(self.backup_service.import_bundle_from_file(artifact.path)["ok"])
                self.assertEqual(get_settings().app.refresh_interval_seconds, 43)
            real_read = os.read
            identity = (profile.stat().st_dev, profile.stat().st_ino)

            def forbid_profile_read(fd, size):
                metadata = os.fstat(fd)
                self.assertNotEqual((metadata.st_dev, metadata.st_ino), identity)
                return real_read(fd, size)

            with (
                patch.object(system_backup_module, "MAX_ARCHIVE_EXPANDED_BYTES", total - 1),
                patch.object(os, "read", forbid_profile_read),
                self.assertRaisesRegex(ValueError, "expanded byte limit"),
            ):
                self.backup_service.inspect_bundle_file(artifact.path)
            with (
                patch.object(system_backup_module, "MAX_STRUCTURED_YAML_MEMBER_BYTES", sizes[profile] - 1),
                patch.dict(os.environ, {"PATH_PROFILE_FILE": str(profile)}),
                patch.object(os, "read", forbid_profile_read),
                self.assertRaisesRegex(ValueError, "Structured YAML member"),
            ):
                # Use a small config so the intended profile, not config, refuses.
                write_yaml(self.config_path, {})
                self.backup_service.inspect_bundle_file(artifact.path)

    def test_settings_bootstrap_growth_has_bounded_reads_and_no_workspace(self) -> None:
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=True):
            artifact = self.backup_service.export_bundle_to_file(
                packaging="zip", included_paths=[MAPPING_FILE_KEY]
            )
        self.addCleanup(artifact.cleanup)
        write_yaml(self.runtime_overrides_path, {"app": {"refresh_interval_seconds": 42}})
        for path in (self.config_path, self.runtime_overrides_path, self.profile_path):
            with self.subTest(source=path.name):
                original = path.read_bytes()
                identity = (path.stat().st_dev, path.stat().st_ino)
                reads = []
                real_read = os.read
                before = set(Path(tempfile.gettempdir()).iterdir())

                def grow_source(fd, size):
                    metadata = os.fstat(fd)
                    if (metadata.st_dev, metadata.st_ino) == identity:
                        if not reads:
                            with path.open("ab") as output:
                                output.write(b"\n#" + b"x" * 4096)
                        reads.append(size)
                    return real_read(fd, size)

                callbacks = []
                try:
                    with (
                        patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=True),
                        patch.object(os, "read", grow_source),
                        patch.object(self.backup_service, "_activate_import_bundle",
                                     side_effect=AssertionError("unexpected activation")),
                        self.assertRaisesRegex(ValueError, "source changed"),
                    ):
                        self.backup_service.inspect_bundle_file(
                            artifact.path, identity_callback=lambda *args: callbacks.append(args)
                        )
                    self.assertEqual(sum(reads), len(original) + 1)
                    self.assertEqual(callbacks, [])
                    self.assertEqual(set(Path(tempfile.gettempdir()).iterdir()), before)
                finally:
                    path.write_bytes(original)

    def test_settings_bootstrap_preserves_secret_file_read_budget(self) -> None:
        from app.config import FILE_SECRET_ENV_OVERRIDES
        from app.secret_files import MAX_SECRET_FILE_BYTES

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=True):
            artifact = self.backup_service.export_bundle_to_file(
                packaging="zip", included_paths=[MAPPING_FILE_KEY]
            )
        self.addCleanup(artifact.cleanup)
        secret = self.temp_dir / "synthetic-secret.txt"
        secret.write_bytes(b"x" * (MAX_SECRET_FILE_BYTES + 128))
        secret.chmod(0o600)
        real_fdopen = os.fdopen
        identity = (secret.stat().st_dev, secret.stat().st_ino)
        reads = []

        class BoundedSecretRead:
            def __init__(reader, handle):
                reader.handle = handle
            def read(reader, size=-1):
                self.assertEqual(size, MAX_SECRET_FILE_BYTES + 1)
                content = reader.handle.read(size)
                reads.append(len(content))
                return content
            def close(reader):
                reader.handle.close()

        def observed_fdopen(fd, *args, **kwargs):
            metadata = os.fstat(fd)
            handle = real_fdopen(fd, *args, **kwargs)
            return BoundedSecretRead(handle) if (metadata.st_dev, metadata.st_ino) == identity else handle

        for name in sorted(FILE_SECRET_ENV_OVERRIDES):
            for operation in ("export", "inspect", "preflight"):
                with self.subTest(name=name, operation=operation):
                    reads.clear()
                    with (
                        patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path),
                                               name + "_FILE": str(secret)}, clear=True),
                        patch.object(os, "fdopen", observed_fdopen),
                        self.assertRaisesRegex(ValueError, "must not exceed"),
                    ):
                        if operation == "export":
                            self.backup_service.export_bundle_to_file(
                                packaging="zip", included_paths=[MAPPING_FILE_KEY]
                            )
                        elif operation == "inspect":
                            self.backup_service.inspect_bundle_file(artifact.path)
                        else:
                            self.backup_service.preflight_import_bundle_file(artifact.path)
                    self.assertEqual(reads, [MAX_SECRET_FILE_BYTES + 1])

    def test_settings_bootstrap_success_does_not_create_configured_parents(self) -> None:
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=True):
            artifact = self.backup_service.export_bundle_to_file(
                packaging="zip", included_paths=[MAPPING_FILE_KEY]
            )
        self.addCleanup(artifact.cleanup)
        config = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
        missing = self.temp_dir / "must-stay-absent"
        for field, name in (
            ("mapping_file", "mapping.json"), ("sas_fabric_alias_file", "aliases.json"),
            ("log_file", "app.log"), ("profile_file", "profiles.yaml"),
            ("slot_detail_cache_file", "details.json"),
        ):
            config["paths"][field] = str(missing / field / name)
        write_yaml(self.config_path, config)
        before = {p: p.read_bytes() for p in (self.config_path, self.mapping_path, self.profile_path)}
        for operation in ("export", "debug", "inspect", "preflight"):
            with (
                self.subTest(operation=operation),
                patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=True),
                patch.object(self.backup_service, "_activate_import_bundle",
                             side_effect=AssertionError("unexpected activation")),
            ):
                if operation in {"export", "debug"}:
                    method = (self.backup_service.export_bundle_to_file if operation == "export"
                              else self.backup_service.export_debug_bundle_to_file)
                    result = method(packaging="zip", included_paths=[MAPPING_FILE_KEY])
                    result.cleanup()
                elif operation == "inspect":
                    self.assertTrue(self.backup_service.inspect_bundle_file(artifact.path)["ok"])
                else:
                    self.assertIsInstance(self.backup_service.preflight_import_bundle_file(artifact.path), str)
                self.assertEqual({p: p.read_bytes() for p in before}, before)
                created = missing.exists()
                if created:
                    shutil.rmtree(missing)
                self.assertFalse(created, "read-only bootstrap created configured parent directories")

    def test_non_history_export_yaml_limit_precedes_body_read(self) -> None:
        write_yaml(self.config_path, {})
        with self.profile_path.open("ab") as output:
            output.write(b"\n#" + b"x" * 1024)
        real_read = Path.read_bytes
        real_descriptor_read = os.read
        source_identity = (self.profile_path.stat().st_dev, self.profile_path.stat().st_ino)

        def forbid_descriptor_read(descriptor, size):
            info = os.fstat(descriptor)
            self.assertNotEqual((info.st_dev, info.st_ino), source_identity,
                                "unadmitted source descriptor was read")
            return real_descriptor_read(descriptor, size)


        def forbid_source_read(path):
            if path == self.profile_path:
                self.fail("stat-known oversized YAML source was read")
            return real_read(path)

        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}),
            patch.object(system_backup_module, "MAX_STRUCTURED_YAML_MEMBER_BYTES", 1024),
            patch.object(system_backup_module.os, "read", forbid_descriptor_read),
            patch.object(Path, "read_bytes", forbid_source_read),
        ):
            with self.assertRaisesRegex(ValueError, "Structured YAML member"):
                self.backup_service.export_bundle_to_file(
                    packaging="zip", included_paths=[PROFILE_FILE_KEY]
                )

    def test_non_history_export_refuses_known_oversize_before_body_read(self) -> None:
        write_yaml(self.config_path, {})
        self.mapping_path.write_bytes(b"x" * 4129)
        real_read = Path.read_bytes
        real_descriptor_read = os.read
        source_identity = (self.mapping_path.stat().st_dev, self.mapping_path.stat().st_ino)

        def forbid_descriptor_read(descriptor, size):
            info = os.fstat(descriptor)
            self.assertNotEqual((info.st_dev, info.st_ino), source_identity,
                                "unadmitted source descriptor was read")
            return real_descriptor_read(descriptor, size)


        def forbid_source_read(path):
            if path == self.mapping_path:
                self.fail("stat-known oversized source was read")
            return real_read(path)

        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}),
            patch.object(system_backup_module, "MAX_ARCHIVE_MEMBER_BYTES", 1024),
            patch.object(system_backup_module.os, "read", forbid_descriptor_read),
            patch.object(Path, "read_bytes", forbid_source_read),
        ):
            with self.assertRaisesRegex(ValueError, "expanded byte limit"):
                self.backup_service.export_bundle_to_file(
                    packaging="zip", included_paths=[MAPPING_FILE_KEY]
                )

    def test_non_history_directory_export_stops_discovery_at_member_budget(self) -> None:
        shutil.rmtree(self.ssh_dir)
        self.ssh_dir.mkdir()
        for index in range(12):
            (self.ssh_dir / f"synthetic-{index}").write_bytes(b"x")
        seen = []
        real_scandir = os.scandir

        class Scan:
            def __init__(scan, path):
                scan.inner = real_scandir(path)
                scan.tracked = not isinstance(path, int) and Path(path) == self.ssh_dir
            def __enter__(scan):
                return scan
            def __exit__(scan, *args):
                scan.inner.close()
            def __iter__(scan):
                return scan
            def __next__(scan):
                entry = next(scan.inner)
                if scan.tracked:
                    seen.append(entry.name)
                    self.assertLessEqual(len(seen), 4, "directory materialized before admission")
                return entry

        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}),
            patch.object(system_backup_module, "MAX_ARCHIVE_MEMBER_COUNT", 4),
            patch.object(system_backup_module.os, "scandir", Scan),
        ):
            with self.assertRaisesRegex(ValueError, "too many members"):
                self.backup_service.export_scheduled_bundle_to_file(
                    passphrase="synthetic directory passphrase", included_paths=[SSH_KEYS_KEY]
                )
        self.assertEqual(len(seen), 4)

    def test_non_history_export_aggregate_admission_precedes_next_body_read(self) -> None:
        write_yaml(self.config_path, {})
        self.mapping_path.write_bytes(b"m" * 700)
        self.slot_detail_path.write_bytes(b"s" * 700)
        real_read = Path.read_bytes
        real_descriptor_read = os.read
        source_identity = (self.slot_detail_path.stat().st_dev, self.slot_detail_path.stat().st_ino)

        def forbid_descriptor_read(descriptor, size):
            info = os.fstat(descriptor)
            self.assertNotEqual((info.st_dev, info.st_ino), source_identity,
                                "unadmitted source descriptor was read")
            return real_descriptor_read(descriptor, size)


        def forbid_excess_read(path):
            if path == self.slot_detail_path:
                self.fail("aggregate overflow source was read")
            return real_read(path)

        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}),
            patch.object(system_backup_module, "MAX_ARCHIVE_EXPANDED_BYTES", 1024),
            patch.object(system_backup_module.os, "read", forbid_descriptor_read),
            patch.object(Path, "read_bytes", forbid_excess_read),
        ):
            with self.assertRaisesRegex(ValueError, "expanded byte limit"):
                self.backup_service.export_bundle_to_file(
                    packaging="zip", included_paths=[MAPPING_FILE_KEY, SLOT_DETAIL_FILE_KEY]
                )

    def test_non_history_directory_aggregate_stops_before_excess_source_read(self) -> None:
        # Keep bootstrap inputs within the scaled limit so this still reaches
        # directory-copy aggregate admission rather than settings admission.
        write_yaml(self.config_path, {})
        shutil.rmtree(self.ssh_dir)
        self.ssh_dir.mkdir()
        for index in range(8):
            (self.ssh_dir / f"synthetic-{index}").write_bytes(b"x" * 700)
        identities = {(path.stat().st_dev, path.stat().st_ino) for path in self.ssh_dir.iterdir()}
        real_read, real_bytes = os.read, Path.read_bytes
        observed = []

        def record_read(descriptor, size):
            info = os.fstat(descriptor)
            if (info.st_dev, info.st_ino) in identities:
                observed.append(size)
                self.assertLessEqual(sum(observed), 701)
            return real_read(descriptor, size)

        def record_bytes(path):
            if path.parent == self.ssh_dir:
                observed.append(path.stat().st_size)
                self.assertLessEqual(sum(observed), 701, "aggregate overflow body was read")
            return real_bytes(path)

        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}),
            patch.object(system_backup_module, "MAX_ARCHIVE_EXPANDED_BYTES", 1024),
            patch.object(system_backup_module.os, "read", record_read),
            patch.object(Path, "read_bytes", record_bytes),
        ):
            with self.assertRaisesRegex(ValueError, "expanded byte limit"):
                self.backup_service.export_scheduled_bundle_to_file(
                    passphrase="synthetic aggregate passphrase", included_paths=[SSH_KEYS_KEY]
                )
        self.assertEqual(observed, [700, 1])

    def test_non_history_export_growth_is_bounded_and_cleans_workspace(self) -> None:
        self.mapping_path.write_bytes(b"x" * 1024)
        info = self.mapping_path.stat()
        source_identity = (info.st_dev, info.st_ino)
        real_read, real_bytes, real_mkdtemp = os.read, Path.read_bytes, tempfile.mkdtemp
        roots, observed = [], []
        grew = False

        def grow():
            nonlocal grew
            if not grew:
                with self.mapping_path.open("ab") as output:
                    output.write(b"y" * 4096)
                grew = True

        def grow_on_read(descriptor, size):
            metadata = os.fstat(descriptor)
            if (metadata.st_dev, metadata.st_ino) == source_identity:
                grow()
                observed.append(size)
                self.assertLessEqual(sum(observed), 1025)
            return real_read(descriptor, size)

        def grow_on_bytes(path):
            if path == self.mapping_path:
                grow()
                self.fail("source body read without descriptor admission")
            return real_bytes(path)

        def track_root(*args, **kwargs):
            root = real_mkdtemp(*args, **kwargs)
            roots.append(Path(root))
            return root

        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}),
            patch.object(system_backup_module.os, "read", grow_on_read),
            patch.object(Path, "read_bytes", grow_on_bytes),
            patch("history_service.system_backup.tempfile.mkdtemp", side_effect=track_root),
        ):
            with self.assertRaisesRegex(ValueError, "changed during snapshot"):
                self.backup_service.export_bundle_to_file(
                    packaging="zip", included_paths=[MAPPING_FILE_KEY]
                )
        self.assertEqual(observed, [1024, 1])
        self.assertTrue(roots)
        self.assertEqual([root for root in roots if root.exists()], [])

    def test_non_history_export_snapshots_are_private_and_file_backed(self) -> None:
        original = self.mapping_path.read_bytes()
        builder = self.backup_service._build_archive_to_path

        def check_snapshot(members, *args, **kwargs):
            member = next(member for member in members if member.group_key == MAPPING_FILE_KEY)
            self.assertIsNone(member.content)
            self.assertIsNotNone(member.file_path)
            self.assertNotEqual(member.file_path, self.mapping_path)
            self.assertEqual(stat.S_IMODE(member.file_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(member.file_path.parent.stat().st_mode), 0o700)
            self.mapping_path.write_bytes(b'{"version":1,"slot_mappings":{}}')
            self.assertEqual(member.file_path.read_bytes(), original)
            return builder(members, *args, **kwargs)

        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}),
            patch.object(self.backup_service, "_build_archive_to_path", side_effect=check_snapshot),
        ):
            artifact = self.backup_service.export_bundle_to_file(
                packaging="zip", included_paths=[MAPPING_FILE_KEY]
            )
            try:
                self.assertTrue(self.backup_service.inspect_bundle_file(artifact.path)["ok"])
                self.backup_service.import_bundle_from_file(artifact.path)
                self.assertEqual(self.mapping_path.read_bytes(), original)
            finally:
                artifact.cleanup()

    def test_inspection_restore_admission_rejects_destination_collision(self) -> None:
        archive = self.temp_dir / "collision.zip"
        archive.write_bytes(self._build_selected_group_bundle({
            MAPPING_FILE_KEY: self.mapping_path.read_bytes(),
            SLOT_DETAIL_FILE_KEY: self.slot_detail_path.read_bytes(),
        }))
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}):
            settings = self.backup_service._load_app_settings()
        settings.paths.slot_detail_cache_file = str(self.mapping_path)
        before = self.mapping_path.read_bytes(), self.slot_detail_path.read_bytes()
        with patch.object(self.backup_service, "_load_app_settings", return_value=settings):
            self._assert_readonly_restore_refusal(archive, "overlap|same|collision")
        self.assertEqual((self.mapping_path.read_bytes(), self.slot_detail_path.read_bytes()), before)

    def test_non_history_export_heap_is_flat_from_one_to_eight_mib(self) -> None:
        peaks = []
        for size in (1024 * 1024, 8 * 1024 * 1024):
            prefix = b'{"version":1,"slot_mappings":{},"synthetic_padding":"'
            with self.mapping_path.open("wb") as output:
                output.write(prefix)
                remaining = size - len(prefix) - 2
                while remaining:
                    chunk = os.urandom(32768).hex().encode()[:remaining]
                    output.write(chunk)
                    remaining -= len(chunk)
                output.write(b'"}')
            with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}):
                heap_probe.start()
                try:
                    artifact = self.backup_service.export_bundle_to_file(
                        packaging="zip", included_paths=[MAPPING_FILE_KEY]
                    )
                    peaks.append(heap_probe.get_traced_memory()[1])
                finally:
                    heap_probe.stop()
            try:
                self.assertEqual(artifact.manifest["files"][0]["size_bytes"], size)
            finally:
                artifact.cleanup()
        self.assertLess(peaks[1] - peaks[0], 2 * 1024 * 1024, peaks)
        self.assertLess(peaks[1], 8 * 1024 * 1024, peaks)

    def test_stream_encrypted_full_backup_round_trips_through_file_backed_paths(self) -> None:
        from history_service.backup_archive import stream_envelope

        passphrase = "fast full backup passphrase"
        original_mapping = self.mapping_path.read_bytes()
        artifact = self._export_stream_full(passphrase)
        try:
            self.assertTrue(artifact.filename.endswith(".tar.zst.enc"))
            raw = artifact.path.read_bytes()
            self.assertTrue(raw.startswith(stream_envelope.MAGIC))
            self.assertNotIn(passphrase.encode(), raw)
            self.assertNotIn(b"SQLite format 3", raw)
            self.assertEqual(stat.S_IMODE(artifact.path.stat().st_mode), 0o600)
            self.assertEqual(artifact.manifest["packaging"], "tar.zst")

            inspection = self.backup_service.inspect_bundle_file(
                artifact.path, passphrase=passphrase, expected_encrypted=True
            )
            self.assertTrue(inspection["ok"])
            self.assertIn(HISTORY_DB_KEY, inspection["present_groups"])
            with self.assertRaisesRegex(ValueError, "expected plaintext"):
                self.backup_service.inspect_bundle_file(
                    artifact.path, passphrase=passphrase, expected_encrypted=False
                )
            # The multi-GiB path must not map the whole archive into memory.
            with patch.object(system_backup_module.mmap, "mmap", side_effect=AssertionError("mmap used")):
                self.backup_service.preflight_import_bundle_file(
                    artifact.path, passphrase=passphrase, expected_encrypted=True
                )
            self.mapping_path.write_text('{"version": 1, "slot_mappings": {}}', encoding="utf-8")
            with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
                get_settings.cache_clear()
                result = self.backup_service.import_bundle_from_file(
                    artifact.path,
                    passphrase=passphrase,
                    expected_encrypted=True,
                )
            self.assertIn(HISTORY_DB_KEY, result["included_groups"])
            self.assertEqual(self.mapping_path.read_bytes(), original_mapping)
        finally:
            artifact.cleanup()

    def test_encrypted_clean_target_restores_after_source_tree_is_removed(self) -> None:
        # Real current exporter/envelope/importer and supported writers. This
        # offline source control is not the predecessor-image Docker scenario.
        import importlib.util
        import contextlib
        from app.services.mapping_store import MappingStore
        from history_service.backup_archive import stream_envelope

        repository = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location("clean_host_smoke", repository / "scripts/run_image_upgrade_smoke.py")
        smoke = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(smoke)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            target = root / "target"
            config_bytes = (repository / "tests/fixtures/ci-smoke-config.yaml").read_bytes()
            passphrase = "synthetic independent recovery input"
            archive = root / "only-archive.tar.zst.enc"

            def identity(installation):
                result = {}
                for template in (smoke.READ_CLEAN_FILES, smoke.READ_CLEAN_HISTORY):
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        exec(template.replace("/app/", str(installation) + "/"), {})
                    result.update(json.loads(output.getvalue()))
                return result

            def initialize(installation, *, fresh=False):
                config = installation / "config/config.yaml"
                config.parent.mkdir(parents=True)
                config.write_bytes(config_bytes.replace(b"WARNING", b"ERROR") if fresh else config_bytes)
                history = HistorySettings(sqlite_path=str(installation / "history/history.db"),
                                          backup_dir=str(installation / "history/backups"), startup_grace_seconds=0)
                store = HistoryStore(history.sqlite_path, recover_unreadable_database=False)
                return config, history, store, SystemBackupService(history, store)

            config, history, store, service = initialize(source)
            with patch.dict(os.environ, {"APP_CONFIG_PATH": str(config)}):
                get_settings.cache_clear()
                settings = get_settings()
                mappings = MappingStore(settings.paths.mapping_file)
                mappings.save_mapping(ManualMapping(system_id=smoke.SMOKE_SYSTEM, enclosure_id="shelf-a",
                                                    slot=1, serial="SANITIZED-0001", notes="synthetic restore"))
                mapping_bytes = Path(settings.paths.mapping_file).read_bytes()
                with patch("history_service.config.get_history_settings", return_value=history):
                    with contextlib.redirect_stdout(io.StringIO()):
                        exec(smoke.seed_script(smoke.SEED_HISTORY, (1,), metrics_per_slot=2), {})
                counts = store.counts()
                before_identity = identity(source)
                artifact = service.export_bundle_to_file(encrypt=True, passphrase=passphrase, packaging="tar.zst",
                                                         included_paths=list(smoke.CLEAN_HOST_GROUPS))
                try:
                    shutil.copyfile(artifact.path, archive)
                finally:
                    artifact.cleanup()
            raw = archive.read_bytes()
            self.assertTrue(raw.startswith(stream_envelope.MAGIC))
            self.assertNotIn(passphrase.encode(), raw)
            del store, service, settings, mappings, history
            get_settings.cache_clear()
            shutil.rmtree(source)
            self.assertFalse(source.exists())
            self.assertFalse(target.exists())
            config, history, store, service = initialize(target, fresh=True)
            self.assertNotEqual(config.read_bytes(), config_bytes)
            with patch.dict(os.environ, {"APP_CONFIG_PATH": str(config)}):
                get_settings.cache_clear()
                target_mapping = Path(get_settings().paths.mapping_file)
                for wrong_key in (None, "wrong synthetic input"):
                    with self.subTest(wrong_key=wrong_key), self.assertRaises(ValueError):
                        service.inspect_bundle_file(archive, passphrase=wrong_key, expected_encrypted=True)
                    self.assertFalse(target_mapping.exists())
                damaged = root / "damaged.tar.zst.enc"
                damaged.write_bytes(raw[:-20])
                with self.assertRaises(ValueError):
                    service.import_bundle_from_file(damaged, passphrase=passphrase, expected_encrypted=True)
                self.assertFalse(target_mapping.exists())
                inspection = service.inspect_bundle_file(archive, passphrase=passphrase, expected_encrypted=True)
                self.assertEqual(set(inspection["present_groups"]), set(smoke.CLEAN_HOST_GROUPS))
                result = service.import_bundle_from_file(archive, passphrase=passphrase, expected_encrypted=True)
                self.assertEqual(set(result["included_groups"]), set(smoke.CLEAN_HOST_GROUPS))
                self.assertEqual(config.read_bytes(), config_bytes)
                self.assertEqual(target_mapping.read_bytes(), mapping_bytes)
                self.assertEqual(HistoryStore(history.sqlite_path).counts(), counts)
                smoke.check_clean_host_identity(before_identity, identity(target))
                with contextlib.closing(sqlite3.connect(history.sqlite_path)) as connection:
                    self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    self.assertEqual(connection.execute("SELECT serial FROM metric_samples ORDER BY rowid").fetchall(),
                                     [("SYNTH-0001",), ("SYNTH-0001",)])
            self.assertFalse(source.exists())
            self.assertEqual(archive.read_bytes(), raw)

    def _exercise_file_backed_size_policy(self, packaging: str) -> None:
        service, _, segment = self._build_segmented_debug_service()
        # These obsolete thresholds exist only in this test. Use real codecs and a
        # real hot + sealed SQLite generation, not a mocked stat or fake archive.
        with ExitStack() as stack:
            for name in ("MAX_FILE_BACKED_ARCHIVE_MEMBER_BYTES", "MAX_FILE_BACKED_ARCHIVE_EXPANDED_BYTES",
                         "MAX_FILE_BACKED_BACKUP_ARCHIVE_BYTES"):
                stack.enter_context(patch.object(system_backup_module, name, 512, create=True))
            stack.enter_context(patch("history_service.segment_catalog.MAX_HISTORY_SEGMENT_BYTES", 8192))
            stack.enter_context(patch.object(system_backup_module, "MAX_ARCHIVE_MEMBER_BYTES", 8192))
            stack.enter_context(patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}))
            data = os.urandom(16 * 1024)
            config_member = self.tls_dir / "synthetic.bin"
            config_member.write_bytes(data)
            artifact = service.export_scheduled_bundle_to_file(
                passphrase="synthetic", included_paths=[HISTORY_DB_KEY, TLS_TRUST_KEY], archive_format=packaging,
            )
            stack.callback(artifact.cleanup)
            self.assertGreater(artifact.path.stat().st_size, 512)
            entries = {e["key"]: e for e in artifact.manifest["files"]}
            self.assertGreater(entries[HISTORY_DB_KEY]["size_bytes"], 8192)
            sealed = entries["history-segment:segment-0001"]
            self.assertGreater(sealed["size_bytes"], 8192)
            self.assertTrue(service.inspect_bundle_file(artifact.path, passphrase="synthetic")["ok"])
            with (patch.dict(os.environ, {"BACKUP_MAX_BYTES": str(artifact.path.stat().st_size - 1)}),
                  patch.object(tempfile, "mkdtemp", side_effect=AssertionError("staged over-ceiling archive")),
                  self.assertRaisesRegex(ValueError, "BACKUP_MAX_BYTES")):
                service.inspect_bundle_file(artifact.path, passphrase="synthetic")
            with patch.dict(os.environ, {"BACKUP_MAX_BYTES": str(artifact.path.stat().st_size)}):
                with self.assertRaisesRegex(ValueError, "BACKUP_MAX_BYTES"):
                    service.inspect_bundle_file(artifact.path, passphrase="synthetic")
                with self.assertRaisesRegex(ValueError, "BACKUP_MAX_BYTES"):
                    service.export_scheduled_bundle_to_file(
                        passphrase="synthetic", included_paths=[HISTORY_DB_KEY, TLS_TRUST_KEY], archive_format=packaging,
                    )
            if packaging == "7z":
                tight = shutil.disk_usage(self.temp_dir)._replace(free=artifact.path.stat().st_size * 2)
                with (patch.object(shutil, "disk_usage", return_value=tight),
                      patch.object(service, "_run_7z_command", wraps=service._run_7z_command) as native,
                      self.assertRaisesRegex(ValueError, "Restore needs.*available")):
                    service.inspect_bundle_file(artifact.path, passphrase="synthetic")
                extracts = [c.args[0] for c in native.call_args_list if c.args[0][0] == "x"]
                self.assertEqual([cmd[-1] for cmd in extracts], ["manifest.json"])
            with patch.object(system_backup_module, "MAX_ARCHIVE_COMPRESSION_RATIO", 1):
                with self.assertRaisesRegex(ValueError, "compression ratio"):
                    service.inspect_bundle_file(artifact.path, passphrase="synthetic")
            config_member.unlink()
            self.assertTrue(service.import_bundle_from_file(artifact.path, passphrase="synthetic")["ok"])
            self.assertEqual(config_member.read_bytes(), data)
            self.assertEqual(hashlib.sha256(segment.read_bytes()).hexdigest(), sealed["sha256"])
            self.assertEqual([e["id"] for e in service.store.list_slot_events(
                "synthetic-system", "synthetic-enclosure", 1)], [2, 1])

    def test_file_backed_full_zstd_size_policy(self) -> None:
        self._exercise_file_backed_size_policy("tar.zst")

    @unittest.skipUnless(shutil.which("7z"), "real 7z executable unavailable")
    def test_file_backed_full_7z_size_policy(self) -> None:
        self._exercise_file_backed_size_policy("7z")

    def test_file_backed_tar_accepts_standard_large_member_size_without_reading_body(self) -> None:
        path = self.temp_dir / "large.tar"
        self.addCleanup(path.unlink, missing_ok=True)
        info = tarfile.TarInfo("history/history.sqlite3")
        info.size = 8 * 1024**3 + 512
        with path.open("wb") as output:
            output.write(info.tobuf(format=tarfile.PAX_FORMAT))
            output.seek(info.size, os.SEEK_CUR)
            output.write(b"\0" * 1024)
        self.backup_service._validate_export_tar_physical_members(path)
        with path.open("rb") as source:
            physical = self.backup_service._preflight_tar_archive(
                system_backup_module._PreadView(source.fileno()), member_limit=path.stat().st_size,
                expanded_limit=path.stat().st_size, allow_large_pax=True,
            )
        with tarfile.open(path) as archive:
            self.assertEqual([(m.name, m.size) for m in archive], [(info.name, info.size)])
        self.assertEqual(physical, [info.name])

    def test_file_backed_restore_checks_space_before_tar_expansion(self) -> None:
        artifact = self._export_stream_full("synthetic")
        self.addCleanup(artifact.cleanup)
        usage = shutil.disk_usage(self.temp_dir)
        stage = self.temp_dir / "staging"
        stage.mkdir(mode=0o700)
        with (patch.object(tempfile, "tempdir", str(stage)),
              patch.object(shutil, "disk_usage", return_value=usage._replace(free=artifact.path.stat().st_size * 2)),
              patch.object(self.backup_service, "_decompress_tar_archive_to_file", side_effect=AssertionError("expanded before preflight")),
              self.assertRaisesRegex(ValueError, "Restore needs.*available")):
            self.backup_service.inspect_bundle_file(artifact.path, passphrase="synthetic")
        self.assertEqual(list(stage.iterdir()), [])

    def test_file_backed_manifest_requires_sizes_and_hashes(self) -> None:
        artifact = self._export_stream_full("synthetic")
        self.addCleanup(artifact.cleanup)
        manifest, extracted, _, metadata = self.backup_service._read_archive_file(artifact.path, passphrase="synthetic")
        self.addCleanup(shutil.rmtree, metadata["_cleanup_root"])
        members = [BundleMember(key=e["key"], group_key=e["group_key"], archive_path=e["archive_path"],
                                source_path=None, present=True, content=None, file_path=Path(str(extracted[e["key"]])))
                   for e in manifest["files"]]
        for packaging in ("tar.zst", "7z"):
            if packaging == "7z" and not shutil.which("7z"):
                continue
            for field, replacement in (("sha256", None), ("size_bytes", None), ("sha256", "0" * 64), ("size_bytes", 1)):
                with self.subTest(packaging=packaging, field=field, replacement=replacement):
                    altered = dict(manifest, packaging=packaging, files=[dict(e) for e in manifest["files"]])
                    if replacement is None:
                        del altered["files"][0][field]
                    else:
                        altered["files"][0][field] = replacement
                    payload = json.dumps(altered).encode()
                    target = self.temp_dir / f"mutated-{field}-{replacement}.{packaging}"
                    if packaging == "7z":
                        self.backup_service._build_7z_archive_to_path(members, payload, target, passphrase="synthetic")
                    else:
                        tar_path = self.temp_dir / "altered.tar"
                        with tarfile.open(tar_path, "w") as archive:
                            self.backup_service._write_tar_bundle(archive, members, payload)
                        self.backup_service._write_stream_encrypted_zstd(tar_path, tar_path.stat().st_size, target, "synthetic")
                    with self.assertRaisesRegex(ValueError, "size|SHA-256"):
                        self.backup_service.import_bundle_from_file(target, passphrase="synthetic")

    def test_stream_encrypted_full_backup_refuses_wrong_passphrase_and_damage(self) -> None:
        passphrase = "fast full damage passphrase"
        artifact = self._export_stream_full(passphrase)
        original_mapping = self.mapping_path.read_bytes()
        try:
            # Crash-recovery tests can leave import workspaces in the run's
            # shared temp directory. Count only work owned by this test, before
            # TemporaryDirectory's cleanup could hide an importer leak.
            with (
                tempfile.TemporaryDirectory(dir=self.temp_dir) as import_root,
                patch.object(tempfile, "tempdir", import_root),
            ):
                digest = self.backup_service.preflight_import_bundle_file(
                    artifact.path, passphrase=passphrase, expected_encrypted=True
                )
                self.assertEqual(digest, hashlib.sha256(artifact.path.read_bytes()).hexdigest())
                self.assertEqual(list(Path(import_root).iterdir()), [])
                with self.assertRaisesRegex(ValueError, "Check the passphrase"):
                    self.backup_service.preflight_import_bundle_file(
                        artifact.path, passphrase="not the passphrase", expected_encrypted=True
                    )
                self.assertEqual(list(Path(import_root).iterdir()), [])
                with self.assertRaisesRegex(ValueError, "passphrase is required"):
                    self.backup_service.preflight_import_bundle_file(artifact.path, passphrase=None)
                self.assertEqual(list(Path(import_root).iterdir()), [])
                raw = artifact.path.read_bytes()
                damaged = self.temp_dir / "damaged.tar.zst.enc"
                for label, mutated in (
                    ("flipped", raw[:-40] + bytes([raw[-40] ^ 1]) + raw[-39:]),
                    ("truncated", raw[: len(raw) - 20]),
                    ("appended", raw + b"\0" * 64),
                    ("header", raw[:9] + bytes([raw[9] ^ 1]) + raw[10:]),
                ):
                    with self.subTest(label=label):
                        damaged.unlink(missing_ok=True)
                        damaged.write_bytes(mutated)
                        with self.assertRaises(ValueError):
                            self.backup_service.import_bundle_from_file(
                                damaged, passphrase=passphrase, expected_encrypted=True
                            )
                        self.assertEqual(list(Path(import_root).iterdir()), [])
                self.assertEqual(self.mapping_path.read_bytes(), original_mapping)
        finally:
            artifact.cleanup()

    def test_stream_envelope_cannot_smuggle_a_plain_small_archive_limit_bypass(self) -> None:
        # A plaintext tar.zst keeps the small-archive limits; only the
        # authenticated envelope admits multi-GiB history members.
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            plain = self.backup_service.export_bundle_to_file(
                packaging="tar.zst", included_paths=[MAPPING_FILE_KEY]
            )
        seen: list[dict[str, Any]] = []
        real = SystemBackupService._decompress_tar_archive_to_file.__func__

        def spy(cls, *args: Any, **kwargs: Any) -> None:
            seen.append(kwargs)
            return real(cls, *args, **kwargs)

        try:
            with patch.object(SystemBackupService, "_decompress_tar_archive_to_file", classmethod(spy)):
                self.backup_service.inspect_bundle_file(plain.path)
        finally:
            plain.cleanup()
        self.assertEqual(seen, [{}], "a plaintext tar.zst must keep the default small expanded limit")
        with self.assertRaisesRegex(ValueError, "not supported"):
            self.backup_service._read_plain_archive_file(
                self._write_zip_placeholder(), workspace=self.temp_dir, passphrase=None, file_backed_history=True
            )

    def _write_zip_placeholder(self) -> Path:
        path = self.temp_dir / "placeholder.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("manifest.json", "{}")
        return path

    def test_stream_full_export_reserves_snapshot_tar_and_output_space(self) -> None:
        calls: list[tuple[str, bool]] = []
        real = SystemBackupService._require_export_free_space

        def spy(
            service: Any,
            groups: Any,
            *,
            app_settings: Settings,
            packaging: str,
            scrub_history: bool = False,
        ) -> None:
            calls.append((packaging, scrub_history))
            real(
                service,
                groups,
                app_settings=app_settings,
                packaging=packaging,
                scrub_history=scrub_history,
            )

        with patch.object(SystemBackupService, "_require_export_free_space", spy):
            self._export_stream_full("space passphrase").cleanup()
        self.assertEqual(calls, [("tar.zst", False)])

    def test_stream_full_backup_is_the_default_and_rejects_unknown_format(self) -> None:
        # #397: new FULL backups default to tar.zst in the TJBENC02 envelope.
        from history_service.backup_archive import stream_envelope

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with self.assertRaisesRegex(ValueError, "must be 7z or tar.zst"):
                self.backup_service.export_scheduled_bundle_to_file(
                    passphrase="x", included_paths=[HISTORY_DB_KEY], archive_format="zip"
                )
            with patch.object(
                self.backup_service,
                "_run_7z_command",
                side_effect=AssertionError("the default FULL format must not invoke 7z"),
            ):
                artifact = self.backup_service.export_scheduled_bundle_to_file(
                    passphrase="default format passphrase", included_paths=[HISTORY_DB_KEY]
                )
        try:
            self.assertTrue(artifact.filename.endswith(".tar.zst.enc"))
            self.assertTrue(artifact.path.read_bytes().startswith(stream_envelope.MAGIC))
            self.assertEqual(artifact.manifest["packaging"], "tar.zst")
        finally:
            artifact.cleanup()

    def test_explicit_7z_full_backup_still_exports_and_restores(self) -> None:
        # #397: 7z stays available for older app versions and plain 7-Zip, and
        # 7z FULL backups keep restoring through the file-backed import path.
        passphrase = "portable 7z full passphrase"
        original_mapping = self.mapping_path.read_bytes()
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with patch.object(self.backup_service, "_run_7z_command", side_effect=self._fake_7z_command):
                artifact = self.backup_service.export_scheduled_bundle_to_file(
                    passphrase=passphrase,
                    included_paths=[HISTORY_DB_KEY, MAPPING_FILE_KEY],
                    archive_format="7z",
                )
                try:
                    self.assertTrue(artifact.filename.endswith(".7z"))
                    self.assertTrue(artifact.path.read_bytes().startswith(SEVEN_ZIP_SIGNATURE))
                    self.assertEqual(artifact.manifest["packaging"], "7z")
                    inspection = self.backup_service.inspect_bundle_file(
                        artifact.path, passphrase=passphrase, expected_encrypted=True
                    )
                    self.assertTrue(inspection["ok"])
                    self.assertEqual(inspection["packaging"], "7z")
                    self.mapping_path.write_text('{"version": 1, "slot_mappings": {}}', encoding="utf-8")
                    result = self.backup_service.import_bundle_from_file(
                        artifact.path, passphrase=passphrase, expected_encrypted=True
                    )
                finally:
                    artifact.cleanup()
        self.assertEqual(result["packaging"], "7z")
        self.assertIn(HISTORY_DB_KEY, result["included_groups"])
        self.assertEqual(self.mapping_path.read_bytes(), original_mapping)

    def test_admin_encrypted_full_export_defaults_to_stream_and_keeps_7z_choice(self) -> None:
        # #397: the admin export (packaging defaults to tar.zst) seals an
        # encrypted FULL backup in TJBENC02; packaging="7z" keeps 7z, and an
        # encrypted export without history stays 7z.
        from history_service.backup_archive import stream_envelope

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with patch.object(
                self.backup_service,
                "_run_7z_command",
                side_effect=AssertionError("the default admin FULL export must not invoke 7z"),
            ):
                fast = self.backup_service.export_bundle_to_file(
                    encrypt=True,
                    passphrase="admin fast passphrase",
                    included_paths=[HISTORY_DB_KEY, MAPPING_FILE_KEY],
                )
            try:
                self.assertTrue(fast.filename.endswith(".tar.zst.enc"))
                self.assertEqual(fast.media_type, "application/octet-stream")
                self.assertTrue(fast.path.read_bytes().startswith(stream_envelope.MAGIC))
                self.assertEqual(fast.manifest["packaging"], "tar.zst")
                self.assertTrue(
                    self.backup_service.inspect_bundle_file(
                        fast.path, passphrase="admin fast passphrase", expected_encrypted=True
                    )["ok"]
                )
            finally:
                fast.cleanup()
            with patch.object(self.backup_service, "_run_7z_command", side_effect=self._fake_7z_command):
                for groups, packaging in (
                    ([HISTORY_DB_KEY, MAPPING_FILE_KEY], "7z"),
                    ([MAPPING_FILE_KEY], "tar.zst"),
                ):
                    with self.subTest(groups=groups, packaging=packaging):
                        portable = self.backup_service.export_bundle_to_file(
                            encrypt=True,
                            passphrase="admin portable passphrase",
                            packaging=packaging,
                            included_paths=groups,
                        )
                        try:
                            self.assertTrue(portable.filename.endswith(".7z"))
                            self.assertEqual(portable.manifest["packaging"], "7z")
                        finally:
                            portable.cleanup()

    def test_one_shot_runner_publishes_restore_grade_mapping_profile_and_calibration_backup(
        self,
    ) -> None:
        original_mapping = self.mapping_path.read_bytes()
        original_profile = self.profile_path.read_bytes()
        original_slot_detail = self.slot_detail_path.read_bytes()
        destination = self.temp_dir / "scheduled-destination"
        status_dir = self.temp_dir / "scheduled-status"
        status_dir.mkdir(mode=0o2750)
        status_dir.chmod(0o2750)
        status_file = status_dir / "status.json"
        passphrase_file = self.temp_dir / "scheduled-passphrase"
        passphrase_file.write_text("end to end scheduled passphrase\n", encoding="utf-8")
        passphrase_file.chmod(0o600)
        selected_groups = [MAPPING_FILE_KEY, PROFILE_FILE_KEY, SLOT_DETAIL_FILE_KEY]
        runner = ScheduledBackupRunner(
            self.backup_service,
            destination_dir=destination,
            status_file=status_file,
            passphrase_file=passphrase_file,
            included_groups=selected_groups,
            retention_count=3,
            app_gid=status_dir.stat().st_gid,
        )

        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False),
            patch.object(
                self.backup_service,
                "_run_7z_command",
                side_effect=AssertionError("state-only scheduled backup must not invoke 7z"),
            ),
        ):
            get_settings.cache_clear()
            status = runner.run_once()
            archives = list(destination.glob("jbod-scheduled-backup-*.tar.zst.enc"))
            self.assertEqual(len(archives), 1)
            self.assertEqual(status["success_count"], 1)
            self.assertEqual(status["last_absent_groups"], [])

            self.mapping_path.write_text('{"version": 1, "slot_mappings": {}}', encoding="utf-8")
            write_yaml(self.profile_path, {"profiles": []})
            self.slot_detail_path.write_text(
                '{"version": 1, "slot_details": {}}',
                encoding="utf-8",
            )
            self.backup_service.import_bundle(
                archives[0].read_bytes(),
                passphrase="end to end scheduled passphrase",
            )

        self.assertEqual(self.mapping_path.read_bytes(), original_mapping)
        self.assertEqual(self.profile_path.read_bytes(), original_profile)
        self.assertEqual(self.slot_detail_path.read_bytes(), original_slot_detail)

    @staticmethod
    def _build_zip_bundle(manifest: dict[str, object], files: dict[str, bytes] | None = None) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", json.dumps(manifest, sort_keys=True).encode("utf-8"))
            for archive_path, content in (files or {}).items():
                archive.writestr(archive_path, content)
        return buffer.getvalue()

    @staticmethod
    def _build_selected_group_bundle(members: dict[str, bytes]) -> bytes:
        groups = []
        files = []
        archive_members = {}
        for group_key, content in members.items():
            metadata = BACKUP_GROUP_METADATA[group_key]
            archive_path = str(metadata["archive_root"])
            groups.append(
                {
                    "key": group_key,
                    "archive_root": archive_path,
                    "selected": True,
                    "present": True,
                    "restore_mode": metadata["restore_mode"],
                }
            )
            files.append(
                {
                    "key": group_key,
                    "group_key": group_key,
                    "archive_path": archive_path,
                    "size_bytes": len(content),
                }
            )
            archive_members[archive_path] = content
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "packaging": "zip",
            "groups": groups,
            "files": files,
        }
        return SystemBackupServiceTests._build_zip_bundle(manifest, archive_members)

    def test_inspect_and_import_refuse_a_backup_from_a_newer_app_version_before_extraction(self) -> None:
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "app_version": "99.1.0",
            "packaging": "zip",
            "groups": [],
            "files": [],
        }
        archive_path = self.temp_dir / "newer.zip"
        archive_path.write_bytes(self._build_zip_bundle(manifest))
        expected = "This backup was made by v99.1.0; this deployment is v"

        with patch.object(
            self.backup_service,
            "_extract_manifest_zip_members_to_directory",
            side_effect=AssertionError("payload extraction must not start"),
        ):
            with self.assertRaises(ValueError) as inspected:
                self.backup_service.inspect_bundle_file(archive_path)
            with self.assertRaises(ValueError) as imported:
                self.backup_service.import_bundle_from_file(archive_path)

        for raised in (inspected.exception, imported.exception):
            self.assertIn(expected, str(raised))
            self.assertIn("Upgrade before restoring.", str(raised))

    def test_inspect_notes_an_older_app_version_and_accepts_unknown_ones(self) -> None:
        cases = (
            ("0.1.0", "This backup was made by v0.1.0; settings and history will be"),
            ("0.0.0-test", "This backup was made by v0.0.0; settings and history will be"),
            (system_backup_module.__version__, None),
            ("not-a-version", None),
            (None, None),
        )
        for app_version, expected_note in cases:
            with self.subTest(app_version=app_version):
                manifest: dict[str, Any] = {
                    "schema_version": BUNDLE_SCHEMA_VERSION,
                    "format": BUNDLE_FORMAT,
                    "packaging": "zip",
                    "groups": [],
                    "files": [],
                }
                if app_version is not None:
                    manifest["app_version"] = app_version
                archive_path = self.temp_dir / "older.zip"
                archive_path.write_bytes(self._build_zip_bundle(manifest))

                result = self.backup_service.inspect_bundle_file(archive_path)

                self.assertTrue(result["ok"])
                if expected_note is None:
                    self.assertIsNone(result["app_version_note"])
                else:
                    self.assertIn(expected_note, result["app_version_note"])

    def test_newer_schema_version_says_to_upgrade_first(self) -> None:
        for schema_version, expected in (
            (3, "This backup was made by a newer version of the app (schema version 3). Upgrade first, then restore."),
            ("2", "This backup file is not in a format this app can restore (schema version '2')."),
        ):
            with self.subTest(schema_version=schema_version):
                archive_path = self.temp_dir / "schema.zip"
                archive_path.write_bytes(
                    self._build_zip_bundle(
                        {
                            "schema_version": schema_version,
                            "format": BUNDLE_FORMAT,
                            "groups": [],
                            "files": [],
                        }
                    )
                )
                with self.assertRaises(ValueError) as raised:
                    self.backup_service.inspect_bundle_file(archive_path)
                self.assertEqual(str(raised.exception), expected)

    def test_restore_refuses_when_free_space_is_short_before_touching_live_files(self) -> None:
        self.store.insert_metric_samples([])
        artifact = self.backup_service.export_bundle_to_file(
            packaging="zip",
            included_paths=[HISTORY_DB_KEY],
        )
        try:
            live_before = self.history_db_path.read_bytes()
            usage = shutil.disk_usage(self.temp_dir)
            short = type(usage)(usage.total, usage.used, 1)
            with (
                patch("history_service.system_backup.shutil.disk_usage", return_value=short),
                self.assertRaises(ValueError) as raised,
            ):
                self.backup_service.import_bundle_from_file(artifact.path)
            message = str(raised.exception)
            self.assertIn("Restore needs about", message)
            self.assertIn("free in", message)
            self.assertIn("1 bytes is available.", message)
            self.assertEqual(self.history_db_path.read_bytes(), live_before)

            with (
                patch("history_service.system_backup.shutil.disk_usage", return_value=short),
                self.assertRaisesRegex(ValueError, "Restore needs about"),
            ):
                self.backup_service.inspect_bundle_file(artifact.path)

            result = self.backup_service.inspect_bundle_file(artifact.path)
            self.assertTrue(result["ok"])
        finally:
            artifact.cleanup()

    def test_restore_free_space_sums_staging_copies_on_one_filesystem(self) -> None:
        from types import SimpleNamespace

        member_bytes = 400
        live_bytes = self.history_db_path.stat().st_size
        manifest = {
            "schema_version": 1,
            "files": [{"key": "history", "group_key": HISTORY_DB_KEY}],
        }
        group_entries = {HISTORY_DB_KEY: {"selected": True, "present": True}}
        extracted = {"history": b"h" * member_bytes}
        temp_folder = Path(tempfile.gettempdir())
        history_folder = self.history_db_path.parent
        real_stat = os.stat

        def stat_with_devices(devices: dict[str, int]):
            def fake_stat(path, *args, **kwargs):
                device_id = devices.get(os.path.normcase(str(path)))
                if device_id is None:
                    return real_stat(path, *args, **kwargs)
                return SimpleNamespace(st_dev=device_id)

            return fake_stat

        shared_devices = {
            os.path.normcase(str(temp_folder)): 11,
            os.path.normcase(str(history_folder)): 11,
        }
        separate_devices = {
            os.path.normcase(str(temp_folder)): 11,
            os.path.normcase(str(history_folder)): 22,
        }
        # Enough for each folder on its own, short of both staged copies at once.
        tight_free = member_bytes + live_bytes
        tight_usage = SimpleNamespace(total=tight_free * 4, used=tight_free * 3, free=tight_free)
        with (
            patch("history_service.system_backup.shutil.disk_usage", return_value=tight_usage),
            patch("history_service.system_backup.os.stat", side_effect=stat_with_devices(shared_devices)),
            self.assertRaises(ValueError) as raised,
        ):
            self.backup_service._require_restore_free_space(manifest, group_entries, extracted)
        message = str(raised.exception)
        self.assertIn("Restore needs about", message)
        self.assertIn(f"free in {temp_folder}", message)
        self.assertIn(self.backup_service._format_size(2 * member_bytes + live_bytes), message)

        with (
            patch("history_service.system_backup.shutil.disk_usage", return_value=tight_usage),
            patch(
                "history_service.system_backup.os.stat",
                side_effect=stat_with_devices(separate_devices),
            ),
        ):
            self.backup_service._require_restore_free_space(manifest, group_entries, extracted)

        roomy_free = 2 * member_bytes + live_bytes
        roomy_usage = SimpleNamespace(total=roomy_free * 4, used=roomy_free * 3, free=roomy_free)
        with (
            patch("history_service.system_backup.shutil.disk_usage", return_value=roomy_usage),
            patch("history_service.system_backup.os.stat", side_effect=stat_with_devices(shared_devices)),
        ):
            self.backup_service._require_restore_free_space(manifest, group_entries, extracted)

    def test_debug_export_with_history_checks_free_space_before_writing(self) -> None:
        usage = shutil.disk_usage(self.temp_dir)
        short = type(usage)(usage.total, usage.used, 1)
        with (
            patch("history_service.system_backup.shutil.disk_usage", return_value=short),
            patch("history_service.system_backup.tempfile.mkdtemp") as mkdtemp,
            self.assertRaisesRegex(ValueError, "Export needs about"),
        ):
            self.backup_service.export_debug_bundle_to_file(
                packaging="zip",
                included_paths=[HISTORY_DB_KEY],
            )
        mkdtemp.assert_not_called()
        source_bytes = self.backup_service._history_source_bytes()
        with (
            patch.object(self.backup_service, "_history_source_bytes", return_value=source_bytes),
            patch.object(self.backup_service, "_non_history_source_bytes", return_value=0),
        ):
            roomy = type(usage)(usage.total, usage.used, 3 * source_bytes)
            with patch("history_service.system_backup.shutil.disk_usage", return_value=roomy):
                self.backup_service._require_export_free_space(
                    [HISTORY_DB_KEY], app_settings=Settings(), packaging="zip", scrub_history=True,
                )
            tight = type(usage)(usage.total, usage.used, 3 * source_bytes - 1)
            with patch("history_service.system_backup.shutil.disk_usage", return_value=tight):
                with self.assertRaisesRegex(ValueError, "Export needs about"):
                    self.backup_service._require_export_free_space(
                        [HISTORY_DB_KEY], app_settings=Settings(), packaging="zip", scrub_history=True,
                    )

    def test_export_refuses_when_temp_folder_cannot_hold_the_history_snapshot(self) -> None:
        usage = shutil.disk_usage(self.temp_dir)
        short = type(usage)(usage.total, usage.used, 1)
        with (
            patch("history_service.system_backup.shutil.disk_usage", return_value=short),
            patch("history_service.system_backup.tempfile.mkdtemp") as mkdtemp,
            self.assertRaises(ValueError) as raised,
        ):
            self.backup_service.export_bundle_to_file(
                packaging="zip",
                included_paths=[HISTORY_DB_KEY],
            )
        self.assertIn("Export needs about", str(raised.exception))
        self.assertIn("1 bytes is available.", str(raised.exception))
        mkdtemp.assert_not_called()

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with (
                patch("history_service.system_backup.shutil.disk_usage", return_value=short),
                patch("history_service.system_backup.tempfile.mkdtemp") as mkdtemp,
                self.assertRaisesRegex(ValueError, "Export needs about"),
            ):
                self.backup_service.export_bundle_to_file(
                    packaging="zip", included_paths=[CONFIG_FILE_KEY],
                )
        mkdtemp.assert_not_called()

    def test_non_history_export_space_budget_includes_files_directories_and_packaging(self) -> None:
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            app_settings = get_settings()
        selected = [CONFIG_FILE_KEY, SSH_KEYS_KEY]
        payload_bytes = self.backup_service._non_history_source_bytes(app_settings, selected)
        self.assertGreater(payload_bytes, self.config_path.stat().st_size)
        usage = shutil.disk_usage(self.temp_dir)
        for packaging, copies in (("zip", 2), ("tar.gz", 2), ("tar.zst", 2), ("7z", 3)):
            with self.subTest(packaging=packaging):
                roomy = type(usage)(usage.total, usage.used, copies * payload_bytes)
                with patch("history_service.system_backup.shutil.disk_usage", return_value=roomy):
                    self.backup_service._require_export_free_space(
                        selected,
                        app_settings=app_settings,
                        packaging=packaging,
                    )
                tight = type(usage)(usage.total, usage.used, copies * payload_bytes - 1)
                with patch("history_service.system_backup.shutil.disk_usage", return_value=tight):
                    with self.assertRaisesRegex(ValueError, "Export needs about"):
                        self.backup_service._require_export_free_space(
                            selected,
                            app_settings=app_settings,
                            packaging=packaging,
                        )

    def test_non_history_space_budget_uses_captured_bytes_without_touching_live_path(self) -> None:
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            app_settings = get_settings()
        for content, expected in ((b"app: {refresh_interval_seconds: 47}\n", 36), (None, 0)):
            with self.subTest(content=content):
                service = self.backup_service.with_captured_config_files(
                    {self.config_path.absolute(): content}
                )
                with patch.object(Path, "stat", side_effect=AssertionError("late live stat")):
                    self.assertEqual(
                        service._non_history_source_bytes(app_settings, [CONFIG_FILE_KEY]),
                        expected,
                    )

    def test_import_skips_second_quick_check_only_for_the_preflighted_digest(self) -> None:
        artifact = self.backup_service.export_bundle_to_file(
            packaging="zip",
            included_paths=[HISTORY_DB_KEY],
        )
        try:
            real_connect = sqlite3.connect
            pragmas: list[str] = []

            class CountingConnection:
                def __init__(self, connection: sqlite3.Connection) -> None:
                    self._connection = connection

                def execute(self, sql: str, *args: Any):
                    if "quick_check" in sql:
                        pragmas.append(sql)
                    return self._connection.execute(sql, *args)

                def __getattr__(self, name: str) -> Any:
                    return getattr(self._connection, name)

            def counting_connect(database: Any, *args: Any, **kwargs: Any) -> Any:
                connection = real_connect(database, *args, **kwargs)
                if isinstance(database, str) and "mode=ro" in database:
                    return CountingConnection(connection)
                return connection

            digest = self.backup_service.preflight_import_bundle_file(artifact.path)
            self.assertRegex(digest or "", r"^[0-9a-f]{64}$")

            with patch("history_service.system_backup.sqlite3.connect", side_effect=counting_connect):
                self.backup_service.import_bundle_from_file(
                    artifact.path,
                    preflighted_archive_sha256=digest,
                )
            # Both readers are now read-only. Activation always checks its own
            # private copy; only the archive's preflight check may be skipped.
            self.assertEqual(len(pragmas), 1, "only the private copy needs quick_check")
            pragmas.clear()

            with patch("history_service.system_backup.sqlite3.connect", side_effect=counting_connect):
                self.backup_service.import_bundle_from_file(
                    artifact.path,
                    preflighted_archive_sha256="0" * 64,
                )
            self.assertEqual(len(pragmas), 2, "a different digest must check both copies")
        finally:
            artifact.cleanup()

    def test_v1_history_backup_is_refused_on_a_segmented_deployment_before_any_write(self) -> None:
        artifact = self.backup_service.export_bundle_to_file(
            packaging="zip",
            included_paths=[HISTORY_DB_KEY],
        )
        try:
            self.assertNotEqual(artifact.manifest.get("schema_version"), 2)
            live_before = self.history_db_path.read_bytes()
            self.store.segment_catalog_path = self.temp_dir / "segments" / "catalog.json"
            try:
                for operation in (
                    self.backup_service.inspect_bundle_file,
                    self.backup_service.preflight_import_bundle_file,
                    self.backup_service.import_bundle_from_file,
                ):
                    with self.subTest(operation=operation.__name__):
                        receipts = []
                        kwargs = (
                            {"identity_callback": lambda *identity: receipts.append(identity)}
                            if operation.__name__ != "import_bundle_from_file" else {}
                        )
                        with self.assertRaisesRegex(ValueError, "old single-file format"):
                            operation(artifact.path, **kwargs)
                        self.assertEqual(receipts, [])
            finally:
                self.store.segment_catalog_path = None
            self.assertEqual(self.history_db_path.read_bytes(), live_before)
        finally:
            artifact.cleanup()

    def test_7z_failure_keeps_raw_tool_output_out_of_the_error(self) -> None:
        result = subprocess.CompletedProcess(
            ["7z"],
            2,
            stdout="member config/secret-name.yaml\n",
            stderr="ERROR: synthetic tool detail",
        )
        with (
            self.assertLogs("history_service.system_backup", level="WARNING") as logs,
            self.assertRaises(ValueError) as raised,
        ):
            SystemBackupService._raise_for_7z_failure(
                result,
                "The backup could not be written.",
                passphrase="synthetic passphrase",
            )
        message = str(raised.exception)
        self.assertEqual(message, "The backup could not be written. The 7-Zip step failed (exit 2).")
        self.assertNotIn("secret-name", message)
        self.assertIn("synthetic tool detail", "\n".join(logs.output))

    def test_passphrase_messages_are_one_sentence_each(self) -> None:
        self.assertEqual(
            system_backup_module.PASSPHRASE_REQUIRED_MESSAGE,
            "This backup is encrypted. Enter its passphrase to continue.",
        )
        with self.assertRaisesRegex(ValueError, "^Enter a passphrase to encrypt this backup.$"):
            self.backup_service.export_bundle_to_file(encrypt=True, passphrase=None)

    def test_in_memory_import_chain_is_gone(self) -> None:
        for name in (
            "_read_archive",
            "_build_archive",
            "_decrypt_scheduled_archive",
            "_decompress_tar_archive",
            "_decompress_single_gzip_member",
            "_decompress_single_zstd_frame",
            "_extract_manifest_zip_members",
            "_extract_manifest_tar_members",
            "_read_tar_member",
        ):
            with self.subTest(name=name):
                self.assertFalse(hasattr(SystemBackupService, name))

    def test_format_size_reads_like_a_person_wrote_it(self) -> None:
        format_size = SystemBackupService._format_size
        self.assertEqual(format_size(6 * 1024 ** 3 + 200 * 1024 ** 2), "6.2 GiB")
        self.assertEqual(format_size(3 * 1024 ** 2), "3.0 MiB")
        self.assertEqual(format_size(1536), "1.5 KiB")
        self.assertEqual(format_size(12), "12 bytes")

    def test_import_rejects_oversized_archive_before_format_processing(self) -> None:
        with patch("history_service.system_backup.MAX_BACKUP_ARCHIVE_BYTES", 4):
            with self.assertRaisesRegex(ValueError, "archive exceeds"):
                self.backup_service.import_bundle(b"PK123")

    def test_encrypted_file_import_can_exceed_in_memory_archive_limit(self) -> None:
        passphrase = "file backed archive passphrase"
        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False),
            patch("history_service.system_backup.MAX_BACKUP_ARCHIVE_BYTES", 64),
            patch.object(
                self.backup_service,
                "_run_7z_command",
                side_effect=self._fake_7z_command,
            ),
        ):
            get_settings.cache_clear()
            artifact = self.backup_service.export_bundle_to_file(
                encrypt=True,
                passphrase=passphrase,
                included_paths=[MAPPING_FILE_KEY],
            )
            try:
                self.assertGreater(artifact.path.stat().st_size, 64)
                with self.assertRaisesRegex(ValueError, "file-backed export"):
                    self.backup_service.export_bundle(
                        encrypt=True,
                        passphrase=passphrase,
                        included_paths=[MAPPING_FILE_KEY],
                    )
                with self.assertRaisesRegex(ValueError, "archive exceeds"):
                    self.backup_service.import_bundle(
                        artifact.path.read_bytes(),
                        passphrase=passphrase,
                    )

                result = self.backup_service.import_bundle_from_file(
                    artifact.path,
                    passphrase=passphrase,
                )

                self.assertEqual(result["schema_version"], 1)
                self.assertTrue(result["encrypted"])
                self.assertIn(MAPPING_FILE_KEY, result["included_groups"])
                self.assertTrue(result["restored_paths"])
            finally:
                artifact.cleanup()

    def test_zip_member_limit_rejects_before_zipfile_construction(self) -> None:
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "groups": [],
            "files": [],
        }
        bundle = self._build_zip_bundle(
            manifest,
            {f"ignored-{index}.txt": b"" for index in range(3)},
        )

        with (
            patch("history_service.system_backup.MAX_ARCHIVE_MEMBER_COUNT", 3),
            patch(
                "history_service.system_backup.zipfile.ZipFile",
                side_effect=AssertionError("ZipFile must not run before member-count rejection"),
            ),
        ):
            with self.assertRaisesRegex(ValueError, "too many members"):
                self.backup_service.import_bundle(bundle)

    def test_zip_member_limit_counts_directory_records_instead_of_trusting_footer(self) -> None:
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "groups": [],
            "files": [],
        }
        bundle = bytearray(
            self._build_zip_bundle(
                manifest,
                {f"ignored-{index}.txt": b"" for index in range(3)},
            )
        )
        footer_offset = bundle.rfind(b"PK\x05\x06")
        self.assertGreaterEqual(footer_offset, 0)
        struct.pack_into("<HH", bundle, footer_offset + 8, 1, 1)

        with (
            patch("history_service.system_backup.MAX_ARCHIVE_MEMBER_COUNT", 3),
            patch(
                "history_service.system_backup.zipfile.ZipFile",
                side_effect=AssertionError("ZipFile must not run before member-count rejection"),
            ),
        ):
            with self.assertRaisesRegex(ValueError, "too many members"):
                self.backup_service.import_bundle(bytes(bundle))

    def test_zip_rejects_later_eocd_signature_hidden_in_footer_comment(self) -> None:
        bundle = bytearray(
            self._build_zip_bundle(
                {
                    "schema_version": BUNDLE_SCHEMA_VERSION,
                    "format": BUNDLE_FORMAT,
                    "groups": [],
                    "files": [],
                }
            )
        )
        footer_offset = bundle.rfind(b"PK\x05\x06")
        self.assertGreaterEqual(footer_offset, 0)
        hidden_footer = struct.pack(
            "<4s4H2IH",
            b"PK\x05\x06",
            0,
            0,
            1,
            1,
            0,
            0,
            0,
        )
        comment = b"prefix" + hidden_footer + b"trailing"
        bundle.extend(comment)
        struct.pack_into("<H", bundle, footer_offset + 20, len(comment))

        with patch(
            "history_service.system_backup.zipfile.ZipFile",
            side_effect=AssertionError("ZipFile must not resolve a different EOCD footer"),
        ):
            with self.assertRaisesRegex(ValueError, "invalid or ambiguous directory footer"):
                self.backup_service.import_bundle(bytes(bundle))

    def test_zip_compression_ratio_counts_ignored_members(self) -> None:
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "groups": [],
            "files": [],
        }
        bundle = self._build_zip_bundle(manifest, {"ignored-bomb.bin": b"0" * 4096})

        with patch("history_service.system_backup.MAX_ARCHIVE_COMPRESSION_RATIO", 2):
            with self.assertRaisesRegex(ValueError, "compression ratio"):
                self.backup_service.import_bundle(bundle)

    def test_zip_rejects_unsupported_compression_before_zipfile_construction(self) -> None:
        bundle = bytearray(
            self._build_zip_bundle(
                {
                    "schema_version": BUNDLE_SCHEMA_VERSION,
                    "format": BUNDLE_FORMAT,
                    "groups": [],
                    "files": [],
                }
            )
        )
        local_offset = bundle.find(b"PK\x03\x04")
        central_offset = bundle.find(b"PK\x01\x02")
        self.assertGreaterEqual(local_offset, 0)
        self.assertGreaterEqual(central_offset, 0)
        struct.pack_into("<H", bundle, local_offset + 8, 99)
        struct.pack_into("<H", bundle, central_offset + 10, 99)

        with patch(
            "history_service.system_backup.zipfile.ZipFile",
            side_effect=AssertionError("ZipFile must not run for unsupported compression"),
        ):
            with self.assertRaisesRegex(ValueError, "compression method"):
                self.backup_service.import_bundle(bytes(bundle))

    def test_zip_rejects_encryption_flags_before_zipfile_construction(self) -> None:
        bundle = bytearray(
            self._build_zip_bundle(
                {
                    "schema_version": BUNDLE_SCHEMA_VERSION,
                    "format": BUNDLE_FORMAT,
                    "groups": [],
                    "files": [],
                }
            )
        )
        local_offset = bundle.find(b"PK\x03\x04")
        central_offset = bundle.find(b"PK\x01\x02")
        self.assertGreaterEqual(local_offset, 0)
        self.assertGreaterEqual(central_offset, 0)
        struct.pack_into("<H", bundle, local_offset + 6, 1)
        struct.pack_into("<H", bundle, central_offset + 8, 1)

        with patch(
            "history_service.system_backup.zipfile.ZipFile",
            side_effect=AssertionError("ZipFile must not run for encrypted ZIP input"),
        ):
            with self.assertRaisesRegex(ValueError, "encryption"):
                self.backup_service.import_bundle(bytes(bundle))

    def test_zip_rejects_local_zip64_size_sentinels_before_zipfile_construction(self) -> None:
        bundle = bytearray(
            self._build_zip_bundle(
                {
                    "schema_version": BUNDLE_SCHEMA_VERSION,
                    "format": BUNDLE_FORMAT,
                    "groups": [],
                    "files": [],
                }
            )
        )
        local_offset = bundle.find(b"PK\x03\x04")
        self.assertGreaterEqual(local_offset, 0)
        struct.pack_into("<II", bundle, local_offset + 18, 0xFFFFFFFF, 0xFFFFFFFF)

        with patch(
            "history_service.system_backup.zipfile.ZipFile",
            side_effect=AssertionError("ZipFile must not run for local ZIP64 metadata"),
        ):
            with self.assertRaisesRegex(ValueError, "ZIP64"):
                self.backup_service.import_bundle(bytes(bundle))

    def test_zip_rejects_local_crc_mismatch_before_zipfile_construction(self) -> None:
        bundle = bytearray(
            self._build_zip_bundle(
                {
                    "schema_version": BUNDLE_SCHEMA_VERSION,
                    "format": BUNDLE_FORMAT,
                    "groups": [],
                    "files": [],
                }
            )
        )
        local_offset = bundle.find(b"PK\x03\x04")
        self.assertGreaterEqual(local_offset, 0)
        original_crc = struct.unpack_from("<I", bundle, local_offset + 14)[0]
        struct.pack_into("<I", bundle, local_offset + 14, original_crc ^ 0xFFFFFFFF)

        with patch(
            "history_service.system_backup.zipfile.ZipFile",
            side_effect=AssertionError("ZipFile must not run for inconsistent local metadata"),
        ):
            with self.assertRaisesRegex(ValueError, "local header is inconsistent"):
                self.backup_service.import_bundle(bytes(bundle))

    def test_zip_rejects_local_zip64_extra_before_zipfile_construction(self) -> None:
        bundle = bytearray(
            self._build_zip_bundle(
                {
                    "schema_version": BUNDLE_SCHEMA_VERSION,
                    "format": BUNDLE_FORMAT,
                    "groups": [],
                    "files": [],
                }
            )
        )
        local_offset = bundle.find(b"PK\x03\x04")
        central_offset = bundle.find(b"PK\x01\x02")
        self.assertGreaterEqual(local_offset, 0)
        self.assertGreaterEqual(central_offset, 0)
        local_filename_size = struct.unpack_from("<H", bundle, local_offset + 26)[0]
        local_extra_size = struct.unpack_from("<H", bundle, local_offset + 28)[0]
        zip64_extra = struct.pack("<HHQ", 0x0001, 8, 0)
        insert_offset = local_offset + 30 + local_filename_size + local_extra_size
        bundle[insert_offset:insert_offset] = zip64_extra
        struct.pack_into(
            "<H",
            bundle,
            local_offset + 28,
            local_extra_size + len(zip64_extra),
        )
        footer_offset = bundle.rfind(b"PK\x05\x06")
        self.assertGreaterEqual(footer_offset, 0)
        struct.pack_into("<I", bundle, footer_offset + 16, central_offset + len(zip64_extra))

        with patch(
            "history_service.system_backup.zipfile.ZipFile",
            side_effect=AssertionError("ZipFile must not run for local ZIP64 extra metadata"),
        ):
            with self.assertRaisesRegex(ValueError, "ZIP64"):
                self.backup_service.import_bundle(bytes(bundle))

    def test_manifest_schema_version_rejects_json_boolean(self) -> None:
        bundle = self._build_zip_bundle(
            {
                "schema_version": True,
                "format": BUNDLE_FORMAT,
                "groups": [],
                "files": [],
            }
        )

        with self.assertRaisesRegex(ValueError, "schema version"):
            self.backup_service.import_bundle(bundle)

    def test_manifest_rejects_duplicate_json_keys_before_materialization(self) -> None:
        manifest_bytes = (
            b'{"schema_version":2,"schema_version":1,"format":"'
            + BUNDLE_FORMAT.encode("ascii")
            + b'","groups":[],"files":[]}'
        )
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", manifest_bytes)

        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            self.backup_service.import_bundle(buffer.getvalue())

    def test_manifest_rejects_duplicate_member_reference_before_payload_extraction(self) -> None:
        content = b"payload"
        entry = {
            "key": "duplicate",
            "group_key": SSH_KEYS_KEY,
            "archive_path": "config/ssh/duplicate",
            "size_bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        }
        bundle = self._build_zip_bundle(
            {
                "schema_version": BUNDLE_SCHEMA_VERSION,
                "format": BUNDLE_FORMAT,
                "groups": [],
                "files": [entry, dict(entry)],
            },
            {entry["archive_path"]: content},
        )

        with patch.object(
            self.backup_service,
            "_extract_manifest_zip_members_to_directory",
            side_effect=AssertionError("payload extraction must not start"),
        ):
            with self.assertRaisesRegex(ValueError, "duplicate member key"):
                self.backup_service.import_bundle(bundle)

    def test_manifest_rejects_non_list_group_and_file_collections(self) -> None:
        for field_name in ("groups", "files"):
            with self.subTest(field_name=field_name):
                manifest = {
                    "schema_version": BUNDLE_SCHEMA_VERSION,
                    "format": BUNDLE_FORMAT,
                    "groups": [],
                    "files": [],
                    field_name: {},
                }
                bundle = self._build_zip_bundle(manifest)

                with self.assertRaisesRegex(ValueError, f"{field_name} must be a list"):
                    self.backup_service.import_bundle(bundle)

    def test_tar_expanded_byte_limit_rejects_before_member_reads(self) -> None:
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "groups": [],
            "files": [],
        }
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            manifest_bytes = json.dumps(manifest).encode("utf-8")
            manifest_info = tarfile.TarInfo("manifest.json")
            manifest_info.size = len(manifest_bytes)
            archive.addfile(manifest_info, io.BytesIO(manifest_bytes))
            ignored = b"x" * 2048
            ignored_info = tarfile.TarInfo("ignored.bin")
            ignored_info.size = len(ignored)
            archive.addfile(ignored_info, io.BytesIO(ignored))

        with patch("history_service.system_backup.MAX_ARCHIVE_EXPANDED_BYTES", 1024):
            with self.assertRaisesRegex(ValueError, "expanded data exceeds"):
                self.backup_service.import_bundle(buffer.getvalue())

    def test_tar_member_limit_counts_ignored_members(self) -> None:
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "groups": [],
            "files": [],
        }
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            manifest_bytes = json.dumps(manifest).encode("utf-8")
            manifest_info = tarfile.TarInfo("manifest.json")
            manifest_info.size = len(manifest_bytes)
            archive.addfile(manifest_info, io.BytesIO(manifest_bytes))
            for index in range(3):
                info = tarfile.TarInfo(f"ignored-{index}.txt")
                info.size = 0
                archive.addfile(info, io.BytesIO())

        with patch("history_service.system_backup.MAX_ARCHIVE_MEMBER_COUNT", 3):
            with self.assertRaisesRegex(ValueError, "too many members"):
                self.backup_service.import_bundle(buffer.getvalue())

    def test_tar_rejects_unsupported_pax_metadata_before_logical_member_parsing(self) -> None:
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "groups": [],
            "files": [],
        }
        tar_buffer = io.BytesIO()
        with tarfile.open(fileobj=tar_buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
            manifest_bytes = json.dumps(manifest).encode("utf-8")
            manifest_info = tarfile.TarInfo("manifest.json")
            manifest_info.size = len(manifest_bytes)
            manifest_info.pax_headers = {"comment": "x" * 2048}
            archive.addfile(manifest_info, io.BytesIO(manifest_bytes))
        compressed = gzip.compress(tar_buffer.getvalue())

        with self.assertRaisesRegex(ValueError, "PAX metadata key"):
            self.backup_service.import_bundle(compressed)

    def test_tar_rejects_oversized_pax_path_before_logical_member_parsing(self) -> None:
        tar_buffer = io.BytesIO()
        with tarfile.open(fileobj=tar_buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
            member_info = tarfile.TarInfo(f"config/ssh/{'a' * 2048}")
            member_info.size = 0
            archive.addfile(member_info, io.BytesIO())
        compressed = gzip.compress(tar_buffer.getvalue())

        with patch("history_service.system_backup.MAX_ARCHIVE_MEMBER_BYTES", 256):
            with self.assertRaisesRegex(ValueError, "member exceeds"):
                self.backup_service.import_bundle(compressed)

    def test_tar_member_limit_counts_physical_pax_headers(self) -> None:
        tar_buffer = io.BytesIO()
        with tarfile.open(fileobj=tar_buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
            for suffix in ("a", "b"):
                member_info = tarfile.TarInfo(f"config/ssh/{suffix * 120}")
                member_info.size = 0
                archive.addfile(member_info, io.BytesIO())

        with patch("history_service.system_backup.MAX_ARCHIVE_MEMBER_COUNT", 3):
            with self.assertRaisesRegex(ValueError, "too many members"):
                self.backup_service._preflight_tar_archive(tar_buffer.getvalue())

    def test_tar_gzip_export_round_trip_preserves_long_member_path(self) -> None:
        content = b"long-path-content"
        archive_path = f"config/ssh/{'a' * 120}"
        member = BundleMember(
            key="ssh-long-path",
            group_key=SSH_KEYS_KEY,
            archive_path=archive_path,
            source_path=None,
            present=True,
            content=content,
        )
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "packaging": "tar.gz",
            "groups": [],
            "files": [
                {
                    "key": member.key,
                    "group_key": member.group_key,
                    "archive_path": archive_path,
                    "size_bytes": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
            ],
        }

        bundle_path = self.temp_dir / "long-member.tar.gz"
        self.backup_service._build_archive_to_path([member], manifest, "tar.gz", bundle_path)
        restored_manifest, extracted, packaging, archive_meta = self.backup_service._read_archive_file(
            bundle_path
        )
        try:
            self.assertEqual(packaging, "tar.gz")
            self.assertEqual(restored_manifest, manifest)
            self.assertEqual(
                {key: Path(value).read_bytes() for key, value in extracted.items()},
                {member.key: content},
            )
        finally:
            self.backup_service._cleanup_extracted_archive(archive_meta.get("_cleanup_root"))

    def test_tar_gzip_rejects_concatenated_member_before_archive_parse(self) -> None:
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "groups": [],
            "files": [],
        }
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            manifest_bytes = json.dumps(manifest).encode("utf-8")
            manifest_info = tarfile.TarInfo("manifest.json")
            manifest_info.size = len(manifest_bytes)
            archive.addfile(manifest_info, io.BytesIO(manifest_bytes))
        concatenated = buffer.getvalue() + gzip.compress(b"\0" * 1024)

        with self.assertRaisesRegex(ValueError, "concatenated gzip"):
            self.backup_service.import_bundle(concatenated)
        archive_path = self.temp_dir / "concatenated.tar.gz"
        archive_path.write_bytes(concatenated)
        with self.assertRaisesRegex(ValueError, "concatenated gzip"):
            self.backup_service.import_bundle_from_file(archive_path)

    def test_tar_gzip_applies_ratio_cap_during_decompression(self) -> None:
        archive_path = self.temp_dir / "ratio.tar.gz"
        archive_path.write_bytes(gzip.compress(b"\0" * (64 * 1024)))
        output_path = self.temp_dir / "ratio.tar"
        with (
            patch("history_service.system_backup.MAX_ARCHIVE_COMPRESSION_RATIO", 2),
            patch("history_service.system_backup.MAX_ARCHIVE_EXPANDED_BYTES", 10_000_000),
        ):
            with self.assertRaisesRegex(ValueError, "compression ratio exceeds"):
                self.backup_service._decompress_tar_archive_to_file(
                    archive_path,
                    output_path,
                    "tar.gz",
                )

    def test_tar_zstd_rejects_concatenated_frame_before_archive_parse(self) -> None:
        if system_backup_module.zstd is None:
            self.skipTest("zstandard is not installed")
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "groups": [],
            "files": [],
        }
        tar_buffer = io.BytesIO()
        with tarfile.open(fileobj=tar_buffer, mode="w") as archive:
            manifest_bytes = json.dumps(manifest).encode("utf-8")
            manifest_info = tarfile.TarInfo("manifest.json")
            manifest_info.size = len(manifest_bytes)
            archive.addfile(manifest_info, io.BytesIO(manifest_bytes))
        compressor = system_backup_module.zstd.ZstdCompressor()
        concatenated = compressor.compress(tar_buffer.getvalue()) + compressor.compress(b"\0" * 1024)

        with self.assertRaisesRegex(ValueError, "concatenated zstd"):
            self.backup_service.import_bundle(concatenated)
        archive_path = self.temp_dir / "concatenated.tar.zst"
        archive_path.write_bytes(concatenated)
        with self.assertRaisesRegex(ValueError, "concatenated zstd"):
            self.backup_service.import_bundle_from_file(archive_path)

    def test_file_backed_zstd_ratio_rejection_stays_below_eight_mib_python_heap(self) -> None:
        if system_backup_module.zstd is None:
            self.skipTest("zstandard is not installed")
        archive_path = self.temp_dir / "high-ratio.tar.zst"
        output_path = self.temp_dir / "high-ratio.tar"
        archive_path.write_bytes(
            system_backup_module.zstd.ZstdCompressor(level=19).compress(
                b"0" * (32 * 1024 * 1024)
            )
        )

        heap_probe.start()
        try:
            with self.assertRaisesRegex(ValueError, "compression ratio"):
                self.backup_service._decompress_tar_archive_to_file(
                    archive_path,
                    output_path,
                    "tar.zst",
                )
            _, peak_bytes = heap_probe.get_traced_memory()
        finally:
            heap_probe.stop()
            output_path.unlink(missing_ok=True)

        self.assertLess(peak_bytes, 8 * 1024 * 1024)

    def test_7z_listing_rejects_duplicate_member_metadata_keys(self) -> None:
        output = "\n".join(
            [
                "Path = bundle.7z",
                "Type = 7z",
                "",
                "Path = manifest.json",
                "Size = 10",
                "Encrypted = +",
                "Encrypted = -",
            ]
        )

        with self.assertRaisesRegex(ValueError, "duplicate metadata"):
            self.backup_service._seven_zip_listed_entries(
                output,
                Path("bundle.7z"),
            )

    def test_7z_encryption_provenance_requires_every_regular_member(self) -> None:
        entries = [
            {"Path": "manifest.json", "Size": "10", "Encrypted": "+"},
            {"Path": "config/config.yaml", "Size": "20"},
        ]

        with self.assertRaisesRegex(ValueError, "encryption metadata is missing"):
            self.backup_service._seven_zip_encryption_mode(entries)

    def test_7z_encryption_provenance_rejects_malformed_member_metadata(self) -> None:
        entries = [
            {"Path": "manifest.json", "Size": "10", "Encrypted": "yes"},
        ]

        with self.assertRaisesRegex(ValueError, "encryption metadata is malformed"):
            self.backup_service._seven_zip_encryption_mode(entries)

    def test_7z_encryption_provenance_rejects_mixed_regular_members(self) -> None:
        entries = [
            {"Path": "manifest.json", "Size": "10", "Encrypted": "+"},
            {"Path": "config/config.yaml", "Size": "20", "Encrypted": "-"},
        ]

        with self.assertRaisesRegex(ValueError, "mixes encrypted and plaintext"):
            self.backup_service._seven_zip_encryption_mode(entries)

    def test_7z_encryption_provenance_reports_uniform_regular_members(self) -> None:
        encrypted = [
            {"Path": "config", "Folder": "+", "Attributes": "D"},
            {"Path": "manifest.json", "Size": "10", "Encrypted": "+"},
            {"Path": "config/config.yaml", "Size": "20", "Encrypted": "+"},
        ]
        plaintext = [
            {"Path": "manifest.json", "Size": "10", "Encrypted": "-"},
        ]

        self.assertTrue(self.backup_service._seven_zip_encryption_mode(encrypted))
        self.assertFalse(self.backup_service._seven_zip_encryption_mode(plaintext))

    def test_7z_limits_count_and_ratio_from_listing_before_extraction(self) -> None:
        entries = [
            {"Path": "manifest.json", "Size": "100", "Packed Size": "10"},
            {"Path": "ignored.bin", "Size": "100", "Packed Size": "1"},
        ]
        with patch("history_service.system_backup.MAX_ARCHIVE_MEMBER_COUNT", 1):
            with self.assertRaisesRegex(ValueError, "too many members"):
                self.backup_service._validate_7z_listed_entries(entries, archive_size=100)
        with patch("history_service.system_backup.MAX_ARCHIVE_COMPRESSION_RATIO", 1):
            with self.assertRaisesRegex(ValueError, "compression ratio"):
                self.backup_service._validate_7z_listed_entries(entries, archive_size=100)

    def test_7z_listing_enforces_available_per_member_packed_sizes(self) -> None:
        entries = [
            {"Path": "manifest.json", "Size": "100", "Packed Size": "1"},
            {"Path": "padding.bin", "Size": "100", "Packed Size": "199"},
        ]

        with patch("history_service.system_backup.MAX_ARCHIVE_COMPRESSION_RATIO", 10):
            with self.assertRaisesRegex(ValueError, "member compression ratio"):
                self.backup_service._validate_7z_listed_entries(entries, archive_size=1000)

    def test_7z_member_limit_counts_directory_entries(self) -> None:
        output = "\n\n".join(
            [
                "Path = bundle.7z\nType = 7z",
                "Path = config\nFolder = +\nAttributes = D....\nSize = 0",
                "Path = config/ssh\nFolder = +\nAttributes = D....\nSize = 0",
                "Path = data\nFolder = +\nAttributes = D....\nSize = 0",
                "Path = manifest.json\nFolder = -\nSize = 100\nPacked Size = 100",
            ]
        )
        entries = self.backup_service._seven_zip_listed_entries(
            output,
            Path("bundle.7z"),
        )

        with patch("history_service.system_backup.MAX_ARCHIVE_MEMBER_COUNT", 1):
            with self.assertRaisesRegex(ValueError, "too many members"):
                self.backup_service._validate_7z_listed_entries(entries, archive_size=1000)

    def test_7z_listing_does_not_hide_member_matching_archive_basename(self) -> None:
        output = "\n\n".join(
            [
                "Path = /tmp/bundle.7z\nType = 7z",
                "Path = bundle.7z\nFolder = -\nSize = 100\nPacked Size = 100",
            ]
        )

        entries = self.backup_service._seven_zip_listed_entries(
            output,
            Path("/tmp/bundle.7z"),
        )

        self.assertEqual([entry["Path"] for entry in entries], ["bundle.7z"])

    def test_7z_member_limit_counts_implicit_extraction_directories(self) -> None:
        entries = [
            {
                "Path": "one/two/manifest.json",
                "Folder": "-",
                "Size": "100",
                "Packed Size": "100",
            }
        ]

        with patch("history_service.system_backup.MAX_ARCHIVE_MEMBER_COUNT", 2):
            with self.assertRaisesRegex(ValueError, "too many members"):
                self.backup_service._validate_7z_listed_entries(entries, archive_size=1000)

    def test_7z_listing_rejects_symbolic_links_before_extraction(self) -> None:
        entries = [
            {
                "Path": "config/ssh/escape",
                "Size": "0",
                "Packed Size": "0",
                "Symbolic Link": "../../outside",
            }
        ]

        with self.assertRaisesRegex(ValueError, "link"):
            self.backup_service._validate_7z_listed_entries(entries, archive_size=100)

    def test_7z_command_output_is_killed_when_runtime_cap_is_crossed(self) -> None:
        class FakeProcess:
            def __init__(self) -> None:
                self.stdout = io.BytesIO(b"12345")
                self.stderr = io.BytesIO()
                self.returncode: int | None = None
                self.killed = False

            def wait(self, timeout: int | None = None) -> int:
                self.returncode = -9 if self.killed else 0
                return self.returncode

            def kill(self) -> None:
                self.killed = True
                self.returncode = -9

        process = FakeProcess()

        with (
            patch("history_service.system_backup.MAX_7Z_COMMAND_OUTPUT_BYTES", 4),
            patch("history_service.system_backup.subprocess.Popen", return_value=process),
        ):
            with self.assertRaisesRegex(ValueError, "command output exceeded"):
                self.backup_service._run_7z_command(["l", "bundle.7z"], timeout_seconds=10)
        self.assertTrue(process.killed)

    def test_7z_timeout_allows_restore_grade_full_history_archives(self) -> None:
        self.assertGreaterEqual(SEVEN_ZIP_TIMEOUT_SECONDS, 600)

    def test_7z_create_deadline_keeps_base_for_small_input(self) -> None:
        floor = SEVEN_ZIP_CREATE_MIN_BYTES_PER_SECOND
        for input_bytes in (0, 1, 64 * 1024 * 1024, SEVEN_ZIP_TIMEOUT_SECONDS * floor):
            with self.subTest(input_bytes=input_bytes):
                self.assertEqual(seven_zip_create_timeout_seconds(input_bytes), SEVEN_ZIP_TIMEOUT_SECONDS)

    def test_7z_create_deadline_scales_with_large_input(self) -> None:
        floor = SEVEN_ZIP_CREATE_MIN_BYTES_PER_SECOND
        base_bytes = SEVEN_ZIP_TIMEOUT_SECONDS * floor
        self.assertEqual(seven_zip_create_timeout_seconds(base_bytes + 1), SEVEN_ZIP_TIMEOUT_SECONDS + 1)
        self.assertEqual(
            seven_zip_create_timeout_seconds(2 * 1024 * 1024 * 1024),
            -(-2 * 1024 * 1024 * 1024 // floor),
        )
        self.assertGreater(seven_zip_create_timeout_seconds(2 * 1024 * 1024 * 1024), SEVEN_ZIP_TIMEOUT_SECONDS)

    def test_7z_create_deadline_ceiling_holds(self) -> None:
        """The ceiling on run time scales with the work, even beyond four hours."""
        floor = SEVEN_ZIP_CREATE_MIN_BYTES_PER_SECOND
        old_ceiling = 4 * 60 * 60
        for size in (old_ceiling * floor, old_ceiling * floor + 1, 1024**4):
            with self.subTest(size=size):
                self.assertEqual(seven_zip_create_timeout_seconds(size), -(-size // floor))
        for invalid in (-1, 1.5, True, None):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    seven_zip_create_timeout_seconds(invalid)  # type: ignore[arg-type]

    def _staged_7z_build(self, *, passphrase: str | None = None, payload_bytes: int = 5000):
        archive_path = self.temp_dir / "scaled.7z"
        member_path = self.temp_dir / "synthetic-history.db"
        member_path.write_bytes(b"s" * payload_bytes)
        member = BundleMember(
            key=HISTORY_DB_KEY,
            group_key=HISTORY_DB_KEY,
            archive_path="history/history.db",
            source_path=None,
            present=True,
            content=None,
            file_path=member_path,
        )
        manifest_bytes = b'{"synthetic": true}'
        return archive_path, member, manifest_bytes, payload_bytes + len(manifest_bytes)

    def test_7z_create_passes_size_scaled_deadline_and_records_it(self) -> None:
        archive_path, member, manifest_bytes, input_bytes = self._staged_7z_build()
        success = subprocess.CompletedProcess(args=["7z"], returncode=0, stdout="Everything is Ok", stderr="")
        with (
            patch("history_service.system_backup.SEVEN_ZIP_TIMEOUT_SECONDS", 1),
            patch("history_service.system_backup.SEVEN_ZIP_CREATE_MIN_BYTES_PER_SECOND", 1024),
            patch.dict("os.environ", {"METRICS_ENABLED": "true"}, clear=False),
            patch.object(self.backup_service, "_run_7z_command", return_value=success) as run_7z,
            self.assertLogs("history_service.system_backup", level="INFO") as captured,
        ):
            self.backup_service._build_7z_archive_to_path([member], manifest_bytes, archive_path)

        expected = -(-input_bytes // 1024)
        self.assertEqual(run_7z.call_args.kwargs["timeout_seconds"], expected)
        self.assertEqual(
            REGISTRY.get_sample_value(
                "truenas_jbod_ui_backup_7z_deadline_seconds", {"operation": "create"}
            ),
            expected,
        )
        self.assertEqual(
            REGISTRY.get_sample_value(
                "truenas_jbod_ui_backup_7z_input_bytes", {"operation": "create"}
            ),
            input_bytes,
        )
        joined = "\n".join(captured.output)
        self.assertIn(f"deadline_seconds={expected}", joined)
        self.assertIn(f"input_bytes={input_bytes}", joined)
        self.assertNotIn(str(self.temp_dir), joined)

    def test_7z_create_timeout_past_scaled_deadline_raises_same_error(self) -> None:
        archive_path, member, manifest_bytes, input_bytes = self._staged_7z_build()
        waits: list[float | None] = []

        class SlowProcess:
            def __init__(self, *args, **kwargs) -> None:
                self.stdout = io.BytesIO()
                self.stderr = io.BytesIO()
                self.returncode: int | None = None
                self.killed = False

            def wait(self, timeout: float | None = None) -> int:
                waits.append(timeout)
                if not self.killed:
                    raise subprocess.TimeoutExpired("7z", timeout)
                self.returncode = -9
                return -9

            def kill(self) -> None:
                self.killed = True

        processes: list[SlowProcess] = []

        def popen(*args, **kwargs):
            process = SlowProcess()
            processes.append(process)
            return process

        with (
            patch("history_service.system_backup.SEVEN_ZIP_TIMEOUT_SECONDS", 1),
            patch("history_service.system_backup.SEVEN_ZIP_CREATE_MIN_BYTES_PER_SECOND", 1024),
            patch("history_service.system_backup.subprocess.Popen", side_effect=popen),
        ):
            with self.assertRaisesRegex(ValueError, r"^Portable 7z backup operation timed out\.$"):
                self.backup_service._build_7z_archive_to_path([member], manifest_bytes, archive_path)

        self.assertEqual(waits[0], -(-input_bytes // 1024))
        self.assertTrue(processes and all(process.killed for process in processes))

    def test_7z_prompt_command_honors_explicit_deadline(self) -> None:
        program = "import os, time\nos.write(1, b'working')\ntime.sleep(30)\n"
        started = time.monotonic()
        with patch("history_service.system_backup.SEVEN_ZIP_TIMEOUT_SECONDS", 30):
            with self.assertRaises(subprocess.TimeoutExpired) as raised:
                self.backup_service._run_7z_prompt_command(
                    [sys.executable, "-c", program],
                    cwd=None,
                    passphrase="synthetic-only",
                    timeout_seconds=0.3,
                )
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(raised.exception.timeout, 0.3)

    def test_7z_encrypted_create_keeps_passphrase_out_of_args_with_scaled_deadline(self) -> None:
        secret = "synthetic scaled-deadline secret"
        archive_path, member, manifest_bytes, input_bytes = self._staged_7z_build(passphrase=secret)
        calls: list[dict[str, Any]] = []

        def prompt(command, *, cwd, passphrase, timeout_seconds=None):
            calls.append({"command": list(command), "timeout_seconds": timeout_seconds})
            return subprocess.CompletedProcess(command, 0, stdout="Everything is Ok", stderr="")

        with (
            patch("history_service.system_backup.SEVEN_ZIP_TIMEOUT_SECONDS", 1),
            patch("history_service.system_backup.SEVEN_ZIP_CREATE_MIN_BYTES_PER_SECOND", 1024),
            patch.object(SystemBackupService, "_run_7z_prompt_command", side_effect=prompt),
            self.assertLogs("history_service.system_backup", level="INFO") as captured,
        ):
            self.backup_service._build_7z_archive_to_path(
                [member], manifest_bytes, archive_path, passphrase=secret
            )

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["timeout_seconds"], -(-input_bytes // 1024))
        self.assertIn("-p", calls[0]["command"])
        self.assertIn("-mmt=1", calls[0]["command"])
        self.assertNotIn(secret, json.dumps(calls[0]["command"]))
        self.assertNotIn(secret, "\n".join(captured.output))

    def test_7z_export_uses_memory_bounded_compression_profile(self) -> None:
        archive_path = self.temp_dir / "bounded.7z"
        success = subprocess.CompletedProcess(
            args=["7z"],
            returncode=0,
            stdout="Everything is Ok",
            stderr="",
        )

        with patch.object(self.backup_service, "_run_7z_command", return_value=success) as run_7z:
            self.backup_service._build_7z_archive_to_path(
                [],
                b"{}",
                archive_path,
            )

        command = run_7z.call_args.args[0]
        self.assertIn("-mx=5", command)
        self.assertIn("-mmt=1", command)
        self.assertNotIn("-mx=9", command)

    def test_7z_prompt_waits_for_delayed_flushing_terminal_transition(self) -> None:
        import pty
        import select
        import termios

        # The child cannot flush until the poll AFTER the parent consumed the
        # prompt. The old wrapper deterministically writes into that flush.
        control_read, control_write = os.pipe()
        master_fds: list[int] = []
        processes: list[subprocess.Popen] = []
        writes: list[tuple[bytes, bool]] = []
        prompt_read = False
        released = False
        original_read, original_write = os.read, os.write
        original_popen, original_openpty = subprocess.Popen, pty.openpty
        original_poll = select.poll
        secret = "  synthetic Unicode 雪 secret   "
        program = """
import os, select, sys, termios
control = int(sys.argv[1])
os.write(1, b'Enter password (will not be echoed):')
os.read(control, 1)
attributes = termios.tcgetattr(0)
attributes[3] &= ~termios.ECHO
termios.tcsetattr(0, termios.TCSAFLUSH, attributes)
line = bytearray()
while not line.endswith(b'\\n'):
    line.extend(os.read(0, 1))
# Return only a digest, never the passphrase or raw input.
import hashlib
os.write(1, b'\\n' + hashlib.sha256(line).hexdigest().encode() + b'\\n')
"""

        def openpty():
            master, slave = original_openpty()
            master_fds.append(master)
            return master, slave

        def popen(*args, **kwargs):
            kwargs["pass_fds"] = (control_read,)
            process = original_popen(*args, **kwargs)
            processes.append(process)
            return process

        def read(fd, count):
            nonlocal prompt_read
            chunk = original_read(fd, count)
            if fd in master_fds and b"Enter password" in chunk:
                prompt_read = True
            return chunk

        def write(fd, content):
            if fd in master_fds:
                writes.append((content, bool(termios.tcgetattr(fd)[3] & termios.ECHO)))
            return original_write(fd, content)

        class Poll:
            def __init__(self):
                self.poller = original_poll()

            def register(self, *args):
                self.poller.register(*args)

            def poll(self, timeout):
                nonlocal released
                if prompt_read and not released:
                    original_write(control_write, b"r")
                    released = True
                return self.poller.poll(timeout)

        try:
            with (
                patch("pty.openpty", side_effect=openpty),
                patch("history_service.system_backup.subprocess.Popen", side_effect=popen),
                patch("history_service.system_backup.os.read", side_effect=read),
                patch("history_service.system_backup.os.write", side_effect=write),
                patch("history_service.system_backup.select.poll", Poll),
                patch("history_service.system_backup.SEVEN_ZIP_TIMEOUT_SECONDS", 2),
            ):
                result = self.backup_service._run_7z_prompt_command(
                    [sys.executable, "-c", program, str(control_read)],
                    cwd=None,
                    passphrase=secret,
                )
            self.assertEqual(result.returncode, 0)
            self.assertIn(hashlib.sha256(secret.encode() + b"\n").hexdigest(), result.stdout)
            self.assertNotIn(secret, result.stdout)
            self.assertEqual(writes, [(secret.encode() + b"\n", False)])
        finally:
            os.close(control_read)
            os.close(control_write)
            self.assertTrue(processes)
            self.assertTrue(all(process.returncode is not None for process in processes))
            for fd in master_fds:
                with self.assertRaises(OSError):
                    os.fstat(fd)

    def _run_observed_7z_prompt_helper(self, program: str, *, initial_echo=True):
        import pty
        import termios

        original_openpty, original_popen = pty.openpty, subprocess.Popen
        original_write = os.write
        descriptors = []
        processes = []
        writes = []

        def openpty():
            master, slave = original_openpty()
            descriptors.extend((master, slave))
            if not initial_echo:
                attributes = termios.tcgetattr(slave)
                attributes[3] &= ~termios.ECHO
                termios.tcsetattr(slave, termios.TCSANOW, attributes)
            return master, slave

        def popen(*args, **kwargs):
            process = original_popen(*args, **kwargs)
            processes.append(process)
            return process

        def write(fd, content):
            if fd == descriptors[0]:
                writes.append((content, bool(termios.tcgetattr(fd)[3] & termios.ECHO)))
            return original_write(fd, content)

        try:
            with (
                patch("pty.openpty", side_effect=openpty),
                patch("history_service.system_backup.subprocess.Popen", side_effect=popen),
                patch("history_service.system_backup.os.write", side_effect=write),
                patch("history_service.system_backup.SEVEN_ZIP_TIMEOUT_SECONDS", 0.5),
            ):
                result = self.backup_service._run_7z_prompt_command(
                    [sys.executable, "-c", program], cwd=None, passphrase="synthetic-only",
                )
            return result, writes
        finally:
            self.assertTrue(all(process.returncode is not None for process in processes))
            for fd in descriptors:
                with self.assertRaises(OSError):
                    os.fstat(fd)
            self.assertTrue(all(not echo for _, echo in writes), "password written with echo on")

    def test_7z_prompt_fragmentation_and_single_delivery(self) -> None:
        result, writes = self._run_observed_7z_prompt_helper("""
import os, termios, time
attributes = termios.tcgetattr(0)
attributes[3] &= ~termios.ECHO
termios.tcsetattr(0, termios.TCSAFLUSH, attributes)
os.write(1, b'Enter pass')
time.sleep(0.03)
os.write(1, b'word (will not be echoed):')
line = os.read(0, 1024)
raise SystemExit(0 if line == b'synthetic-only\\n' else 4)
""")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(writes, [(b"synthetic-only\n", False)])
        self.assertNotIn("synthetic-only", result.stdout)

    def test_7z_prompt_never_ready_times_out_and_reaps_without_delivery(self) -> None:
        with self.assertRaises(subprocess.TimeoutExpired):
            self._run_observed_7z_prompt_helper("""
import os, time
os.write(1, b'Enter password (will not be echoed):')
time.sleep(30)
""")

    def test_7z_prompt_early_exit_does_not_deliver_password(self) -> None:
        for program in (
            "raise SystemExit(2)",
            "import os; os.write(1, b'Enter password:'); raise SystemExit(2)",
        ):
            with self.subTest(program=program):
                result, writes = self._run_observed_7z_prompt_helper(program)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(writes, [])
        with self.assertRaisesRegex(ValueError, "readiness was not established"):
            self._run_observed_7z_prompt_helper("import os; os.write(1, b'Enter password:')")

    def test_7z_prompt_rejects_unknown_initial_terminal_state(self) -> None:
        with self.assertRaisesRegex(ValueError, "readiness is unsupported"):
            self._run_observed_7z_prompt_helper("raise SystemExit(0)", initial_echo=False)

    def test_7z_prompt_output_cap_reaps_without_delivery(self) -> None:
        with patch("history_service.system_backup.MAX_7Z_COMMAND_OUTPUT_BYTES", 64):
            with self.assertRaisesRegex(ValueError, "command output exceeded"):
                self._run_observed_7z_prompt_helper("""
import os, time
os.write(1, b'Enter password:' + b'x' * 100)
time.sleep(30)
""")

    @unittest.skipUnless(shutil.which("7z"), "real 7z executable unavailable")
    def test_7z_native_password_readiness_create_list_test_extract(self) -> None:
        import pty
        import termios

        # Runs the installed codec, including the version supplied by CI and
        # the image's Debian 7zip package. No fake codec or binary substitution.
        original_openpty, original_popen, original_write = pty.openpty, subprocess.Popen, os.write
        descriptors = []
        processes = []
        deliveries = []
        secret = "  synthetic native 雪 secret   "
        archive = self.temp_dir / "native-readiness.7z"
        source = self.temp_dir / "synthetic.txt"
        source.write_bytes(b"synthetic public payload\n")
        extracted = self.temp_dir / "native-extracted"

        def openpty():
            master, slave = original_openpty()
            self.assertTrue(termios.tcgetattr(slave)[3] & termios.ECHO)
            descriptors.extend((master, slave))
            return master, slave

        def popen(argv, **kwargs):
            self.assertNotIn(secret, json.dumps(argv))
            self.assertNotIn(secret, json.dumps(kwargs.get("env", {})))
            process = original_popen(argv, **kwargs)
            processes.append(process)
            return process

        def write(fd, content):
            deliveries.append((content, bool(termios.tcgetattr(fd)[3] & termios.ECHO)))
            return original_write(fd, content)

        commands = (
            ["a", "-t7z", "-p", "-mhe=on", "-y", "-bd", "-mmt=1", str(archive), source.name],
            ["l", "-slt", str(archive)],
            ["t", "-bd", str(archive)],
            ["x", "-y", "-bd", str(archive), f"-o{extracted}"],
        )
        try:
            with (
                patch("pty.openpty", side_effect=openpty),
                patch("history_service.system_backup.subprocess.Popen", side_effect=popen),
                patch("history_service.system_backup.os.write", side_effect=write),
                patch("history_service.system_backup.SEVEN_ZIP_TIMEOUT_SECONDS", 10),
            ):
                for command in commands:
                    # This direct native `t` control knows the real fixture size;
                    # production verifies payloads through manifest-bound extraction.
                    size = max(source.stat().st_size, archive.stat().st_size if archive.exists() else 0)
                    result = self.backup_service._run_7z_command(
                        command, cwd=self.temp_dir, passphrase=secret,
                        timeout_seconds=system_backup_module.seven_zip_timeout_seconds(size),
                    )
                    self.assertEqual(result.returncode, 0, result.stdout)
                    self.assertNotIn(secret, result.stdout)
                    self.assertNotIn(secret, result.stderr)
            self.assertEqual(deliveries, [(secret.encode() + b"\n", False)] * 4)
            self.assertEqual((extracted / source.name).read_bytes(), source.read_bytes())
        finally:
            self.assertEqual(len(processes), 4)
            self.assertTrue(all(process.returncode is not None for process in processes))
            for fd in descriptors:
                with self.assertRaises(OSError):
                    os.fstat(fd)

    def test_7z_prompt_channel_keeps_passphrase_out_of_process_argv(self) -> None:
        fake_7z = self.temp_dir / "fake-7z-prompt.py"
        fake_7z.write_text(
            f"""#!{sys.executable}
import os
import sys
import termios

if not os.isatty(0):
    raise SystemExit(3)
attributes = termios.tcgetattr(0)
attributes[3] &= ~termios.ECHO
termios.tcsetattr(0, termios.TCSANOW, attributes)
sys.stdout.write("Enter password (will not be echoed):")
sys.stdout.flush()
if not sys.stdin.readline().endswith("\\n"):
    raise SystemExit(4)
sys.stdout.write("\\nEverything is Ok\\n")
sys.stdout.flush()
""",
            encoding="utf-8",
        )
        fake_7z.chmod(0o700)
        passphrase = "synthetic prompt secret   "

        with patch("history_service.system_backup.SEVEN_ZIP_BINARY", str(fake_7z)):
            result = self.backup_service._run_7z_command(
                ["l", "bundle.7z"],
                passphrase=passphrase, timeout_seconds=10,
            )

        self.assertEqual(result.returncode, 0)
        self.assertNotIn(passphrase, result.args)
        self.assertNotIn(passphrase, result.stdout)
        self.assertNotIn(passphrase, result.stderr)
        self.assertIn("Everything is Ok", result.stdout)

    def test_7z_prompt_channel_supports_a_master_fd_above_select_limit(self) -> None:
        try:
            import pty  # noqa: F401 - preload before intentionally occupying descriptors
            import resource
        except ImportError:
            self.skipTest("high-descriptor PTY coverage requires POSIX resource APIs")
        soft_limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft_limit != resource.RLIM_INFINITY and soft_limit <= 1040:
            self.skipTest("the process descriptor limit leaves no room above the select boundary")

        holders: list[int] = []
        try:
            while not holders or holders[-1] < 1023:
                holders.append(os.open(os.devnull, os.O_RDONLY))
        except OSError:
            for fd in holders:
                os.close(fd)
            self.skipTest("the process descriptor limit is below the select boundary")

        prompt_program = """
import os
import sys
import termios

if not os.isatty(0):
    raise SystemExit(3)
attributes = termios.tcgetattr(0)
attributes[3] &= ~termios.ECHO
termios.tcsetattr(0, termios.TCSANOW, attributes)
sys.stdout.write("Enter password (will not be echoed):")
sys.stdout.flush()
if not sys.stdin.readline().endswith("\\n"):
    raise SystemExit(4)
sys.stdout.write("\\nEverything is Ok\\n")
sys.stdout.flush()
"""
        try:
            result = self.backup_service._run_7z_prompt_command(
                [sys.executable, "-c", prompt_program],
                cwd=None,
                passphrase="synthetic prompt secret",
            )
        finally:
            for fd in holders:
                os.close(fd)

        self.assertEqual(result.returncode, 0)
        self.assertIn("Everything is Ok", result.stdout)

    def test_7z_prompt_channel_rejects_line_breaks_before_process_start(self) -> None:
        with patch("history_service.system_backup.subprocess.Popen") as popen:
            with self.assertRaisesRegex(ValueError, "line breaks"):
                self.backup_service._run_7z_command(
                    ["l", "bundle.7z"],
                    passphrase="synthetic\nsecret", timeout_seconds=10,
                )

        popen.assert_not_called()

    def test_directory_member_paths_reject_absolute_and_traversal_entries(self) -> None:
        invalid_paths = [
            "/tmp/outside.key",
            "C:/tmp/outside.key",
            r"C:\\tmp\\outside.key",
            r"\\\\backup-host\\share\\outside.key",
            "config/ssh/../outside.key",
            r"config\\ssh\\..\\outside.key",
            "config/ssh/subdir/../../outside.key",
            "config/ssh//outside.key",
            "config/ssh/./outside.key",
            "./outside.key",
            "config/ssh/C:/outside.key",
            "config/ssh/C:outside.key",
            "config/ssh/id_truenas:ads",
        ]

        for archive_path in invalid_paths:
            with self.subTest(archive_path=archive_path):
                with self.assertRaisesRegex(ValueError, "directory member path is invalid"):
                    SystemBackupService._directory_member_relative_path(SSH_KEYS_KEY, archive_path)

    def test_import_rejects_unsafe_manifest_archive_path_before_member_read(self) -> None:
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "packaging": "zip",
            "groups": [
                {
                    "key": SSH_KEYS_KEY,
                    "label": "SSH Keys",
                    "archive_root": "config/ssh",
                    "selected": True,
                    "present": True,
                    "sensitive": True,
                    "restore_mode": "directory",
                }
            ],
            "files": [
                {
                    "key": "ssh-escape",
                    "group_key": SSH_KEYS_KEY,
                    "archive_path": "/tmp/outside.key",
                    "size_bytes": 3,
                }
            ],
        }
        bundle = self._build_zip_bundle(manifest, {"/tmp/outside.key": b"pwn"})

        with self.assertRaisesRegex(ValueError, "archive member path is invalid"):
            self.backup_service.import_bundle(bundle)

    def test_archive_reader_rejects_dot_and_duplicate_separator_manifest_paths(self) -> None:
        for archive_path in (
            "config/ssh//outside.key",
            "config/ssh/./outside.key",
            "./outside.key",
            "config/ssh/C:/outside.key",
            "config/ssh/C:outside.key",
            "config/ssh/id_truenas:ads",
        ):
            with self.subTest(archive_path=archive_path):
                manifest = {
                    "schema_version": BUNDLE_SCHEMA_VERSION,
                    "format": BUNDLE_FORMAT,
                    "packaging": "zip",
                    "files": [
                        {
                            "key": "config_file",
                            "group_key": "config_file",
                            "archive_path": archive_path,
                            "size_bytes": 3,
                        }
                    ],
                }
                bundle = self._build_zip_bundle(manifest, {archive_path: b"pwn"})

                with self.assertRaisesRegex(ValueError, "archive member path is invalid"):
                    self.backup_service.import_bundle(bundle)

    def test_directory_restore_validates_missing_members_before_replacing_existing_dir(self) -> None:
        target_dir = self.temp_dir / "existing-ssh"
        target_dir.mkdir(parents=True, exist_ok=True)
        sentinel = target_dir / "id_existing"
        sentinel.write_text("keep\n", encoding="utf-8")
        manifest = {
            "files": [
                {
                    "key": "missing-ssh-key",
                    "group_key": SSH_KEYS_KEY,
                    "archive_path": "config/ssh/missing.key",
                }
            ]
        }
        group_entries = {SSH_KEYS_KEY: {"selected": True, "present": True}}
        restored_paths: list[str] = []

        # Production always restores inside an import transaction; the member
        # check must refuse before the directory is handed to it.
        with self.assertRaisesRegex(ValueError, "missing the selected ssh_keys member"):
            with _ImportActivationTransaction({}, history_store=self.store) as transaction:
                with patch.object(
                    transaction, "activate_directory", wraps=transaction.activate_directory,
                ) as activate_directory:
                    self.backup_service._restore_directory_group(
                        SSH_KEYS_KEY,
                        manifest,
                        group_entries,
                        {},
                        target_dir,
                        restored_paths,
                        transaction,
                    )

        activate_directory.assert_not_called()
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep\n")
        self.assertEqual(restored_paths, [])

    def test_import_preserves_live_targets_for_selected_absent_groups(self) -> None:
        def tree_bytes(root: Path) -> dict[str, bytes]:
            return {
                str(path.relative_to(root)): path.read_bytes()
                for path in root.rglob("*")
                if path.is_file()
            }

        original_mapping = self.mapping_path.read_bytes()
        original_ssh = tree_bytes(self.ssh_dir)
        original_history_counts = self.store.counts()
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "packaging": "zip",
            "groups": [
                {
                    "key": MAPPING_FILE_KEY,
                    "selected": True,
                    "present": False,
                    "restore_mode": "file",
                },
                {
                    "key": SSH_KEYS_KEY,
                    "selected": True,
                    "present": False,
                    "restore_mode": "directory",
                },
                {
                    "key": HISTORY_DB_KEY,
                    "selected": True,
                    "present": False,
                    "restore_mode": "history_db",
                },
            ],
            "files": [],
        }

        result = self.backup_service.import_bundle(self._build_zip_bundle(manifest))

        self.assertEqual(self.mapping_path.read_bytes(), original_mapping)
        self.assertEqual(tree_bytes(self.ssh_dir), original_ssh)
        self.assertEqual(self.store.counts(), original_history_counts)
        self.assertEqual(result["restored_paths"], [])
        self.assertEqual(
            result["preserved_absent_groups"],
            [MAPPING_FILE_KEY, HISTORY_DB_KEY, SSH_KEYS_KEY],
        )

    def test_import_rejects_missing_manifest_member_before_replacing_existing_dir(self) -> None:
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "packaging": "zip",
            "groups": [
                {
                    "key": SSH_KEYS_KEY,
                    "label": "SSH Keys",
                    "archive_root": "config/ssh",
                    "selected": True,
                    "present": True,
                    "sensitive": True,
                    "restore_mode": "directory",
                }
            ],
            "files": [
                {
                    "key": "missing-ssh-key",
                    "group_key": SSH_KEYS_KEY,
                    "archive_path": "config/ssh/missing.key",
                    "size_bytes": 3,
                }
            ],
        }
        bundle = self._build_zip_bundle(manifest)
        existing_key = self.ssh_dir / "id_truenas"

        with self.assertRaisesRegex(ValueError, "missing config/ssh/missing.key"):
            self.backup_service.import_bundle(bundle)

        self.assertEqual(existing_key.read_text(encoding="utf-8"), "PRIVATE-KEY\n")

    def test_import_preflights_late_file_and_directory_groups_before_config_write(self) -> None:
        original_config = self.config_path.read_bytes()
        changed_config = yaml.safe_load(original_config)
        changed_config.setdefault("app", {})["refresh_interval_seconds"] = 777
        changed_config_bytes = yaml.safe_dump(changed_config, sort_keys=False).encode("utf-8")
        config_archive_path = str(BACKUP_GROUP_METADATA[CONFIG_FILE_KEY]["archive_root"])

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            for group_key in (KNOWN_HOSTS_KEY, SSH_KEYS_KEY, TLS_TRUST_KEY):
                with self.subTest(group_key=group_key):
                    manifest = {
                        "schema_version": BUNDLE_SCHEMA_VERSION,
                        "format": BUNDLE_FORMAT,
                        "packaging": "zip",
                        "groups": [
                            {
                                "key": CONFIG_FILE_KEY,
                                "selected": True,
                                "present": True,
                                "restore_mode": "file",
                            },
                            {
                                "key": group_key,
                                "selected": True,
                                "present": True,
                                "restore_mode": BACKUP_GROUP_METADATA[group_key]["restore_mode"],
                            },
                        ],
                        "files": [
                            {
                                "key": CONFIG_FILE_KEY,
                                "group_key": CONFIG_FILE_KEY,
                                "archive_path": config_archive_path,
                                "size_bytes": len(changed_config_bytes),
                                "sha256": hashlib.sha256(changed_config_bytes).hexdigest(),
                            }
                        ],
                    }
                    bundle = self._build_zip_bundle(
                        manifest,
                        {config_archive_path: changed_config_bytes},
                    )
                    get_settings.cache_clear()
                    try:
                        with self.assertRaisesRegex(ValueError, f"selected {group_key}"):
                            self.backup_service.import_bundle(bundle)
                        self.assertEqual(self.config_path.read_bytes(), original_config)
                    finally:
                        self.config_path.write_bytes(original_config)
                        get_settings.cache_clear()

    def test_import_accepts_supported_top_level_profile_list(self) -> None:
        original_profile = self.profile_path.read_bytes()
        profile_content = yaml.safe_dump(
            [
                {
                    "id": "legacy-list-profile",
                    "label": "Legacy List Profile",
                    "rows": 1,
                    "columns": 1,
                    "slot_layout": [[0]],
                }
            ],
            sort_keys=False,
        ).encode("utf-8")
        bundle = self._build_selected_group_bundle(
            {PROFILE_FILE_KEY: profile_content}
        )

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            try:
                result = self.backup_service.import_bundle(bundle)
                self.assertTrue(result["ok"])
                self.assertEqual(self.profile_path.read_bytes(), profile_content)
            finally:
                self.profile_path.write_bytes(original_profile)
                get_settings.cache_clear()

    def test_import_rejects_schema_less_sqlite_history_member(self) -> None:
        unrelated_path = self.temp_dir / "unrelated.sqlite3"
        with sqlite3.connect(unrelated_path) as connection:
            connection.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
            connection.commit()
        bundle = self._build_selected_group_bundle(
            {HISTORY_DB_KEY: unrelated_path.read_bytes()}
        )
        restore_dir = self.temp_dir / "history-restore"
        original_backup = self.store.create_backup(restore_dir)
        self.assertIsNotNone(original_backup)

        try:
            with self.assertRaisesRegex(ValueError, "selected history_db member is invalid"):
                self.backup_service.import_bundle(bundle)
        finally:
            assert original_backup is not None
            self.store.restore_backup(original_backup)

    def test_history_member_validation_closes_sqlite_connection(self) -> None:
        real_connect = sqlite3.connect
        opened_connections: list[sqlite3.Connection] = []

        def tracking_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            connection = real_connect(*args, **kwargs)
            opened_connections.append(connection)
            return connection

        with patch(
            "history_service.system_backup.sqlite3.connect",
            side_effect=tracking_connect,
        ):
            SystemBackupService._validate_history_member(self.history_db_path.read_bytes())

        self.assertEqual(len(opened_connections), 1)
        try:
            with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed database"):
                opened_connections[0].execute("SELECT 1")
        finally:
            opened_connections[0].close()

    def test_restore_limits_cover_production_sized_history_database(self) -> None:
        size = LEGACY_EXPANDED_LIMIT + 1
        self.backup_service._validate_7z_listed_entries(
            [{"Path": "history/history.sqlite3", "Size": str(size), "Packed Size": str(size)}],
            archive_size=size, member_limit=None, expanded_limit=None,
        )

    def test_export_construction_counts_manifest_at_non_history_limit_boundary(self) -> None:
        manifest = {
            "format": BUNDLE_FORMAT,
            "groups": [],
            "files": [
                {
                    "key": CONFIG_FILE_KEY,
                    "group_key": CONFIG_FILE_KEY,
                    "archive_path": "config/config.yaml",
                    "size_bytes": 7,
                }
            ],
        }

        self.backup_service._validate_export_manifest_non_history_aggregate(
            manifest,
            manifest_size=3,
            limit=10,
        )
        with self.assertRaisesRegex(ValueError, "non-history members exceed"):
            self.backup_service._validate_export_manifest_non_history_aggregate(
                manifest,
                manifest_size=4,
                limit=10,
            )

    def test_export_construction_applies_non_history_aggregate_limit_to_7z(self) -> None:
        members = [
            BundleMember(
                key=HISTORY_DB_KEY,
                group_key=HISTORY_DB_KEY,
                archive_path="history/history.sqlite3",
                source_path=None,
                present=True,
                content=b"h" * 50,
            ),
            BundleMember(
                key=CONFIG_FILE_KEY,
                group_key=CONFIG_FILE_KEY,
                archive_path="config/config.yaml",
                source_path=None,
                present=True,
                content=b"c" * 6,
            ),
        ]

        with self.assertRaisesRegex(ValueError, "non-history members exceed"):
            self.backup_service._collect_file_specs(
                members,
                member_limit=100,
                expanded_limit=100,
                large_member_group_keys=frozenset({HISTORY_DB_KEY}),
                non_history_expanded_limit=5,
            )

    def test_7z_export_verification_applies_manifest_aware_non_history_limit(self) -> None:
        archive_path = self.temp_dir / "aggregate-parity.7z"
        archive_path.write_bytes(SEVEN_ZIP_SIGNATURE + b"synthetic")
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "groups": [],
            "files": [
                {
                    "key": CONFIG_FILE_KEY,
                    "group_key": CONFIG_FILE_KEY,
                    "archive_path": "config/config.yaml",
                    "size_bytes": 6,
                    "sha256": "a" * 64,
                }
            ],
        }
        listing = subprocess.CompletedProcess(
            ["7z", "l"],
            0,
            stdout="\n".join(
                [
                    f"Path = {archive_path.name}",
                    "Type = 7z",
                    "",
                    "Path = manifest.json",
                    "Size = 1",
                    "Packed Size = 1",
                    "Encrypted = -",
                    "",
                    "Path = config/config.yaml",
                    "Size = 6",
                    "Packed Size = 6",
                    "Encrypted = -",
                ]
            ),
            stderr="",
        )

        with (
            patch.object(self.backup_service, "_run_7z_command", return_value=listing),
            patch("history_service.system_backup.MAX_ARCHIVE_EXPANDED_BYTES", 5),
            self.assertRaisesRegex(ValueError, "non-history members exceed"),
        ):
            self.backup_service._validate_export_archive(
                archive_path,
                "7z",
                expanded_archive_size=None,
                passphrase=None,
                manifest=manifest,
            )

    def test_file_backed_limit_is_only_available_to_history_manifest_member(self) -> None:
        member = {
            "key": "oversized",
            "group_key": CONFIG_FILE_KEY,
            "archive_path": "config/config.yaml",
            "size_bytes": LEGACY_EXPANDED_LIMIT + 1,
            "sha256": "a" * 64,
        }
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "groups": [],
            "files": [member],
        }

        with self.assertRaisesRegex(ValueError, "expanded byte limit"):
            self.backup_service._validate_manifest_before_extraction(
                manifest,
                file_backed=True,
            )

        history_metadata = BACKUP_GROUP_METADATA[HISTORY_DB_KEY]
        member.update(
            {
                "key": HISTORY_DB_KEY,
                "group_key": HISTORY_DB_KEY,
                "archive_path": str(history_metadata["archive_root"]),
            }
        )
        manifest["groups"] = [
            {
                "key": HISTORY_DB_KEY,
                "archive_root": history_metadata["archive_root"],
                "selected": True,
                "present": True,
                "restore_mode": history_metadata["restore_mode"],
            }
        ]
        self.backup_service._validate_manifest_before_extraction(
            manifest,
            file_backed=True,
        )

    def _assert_7z_oversized_manifest_member_rejected_before_payload_extraction(
        self,
        *,
        manifest: dict[str, object],
        archive_path: str,
        expected_error: str,
    ) -> None:
        oversized_size = 3_240_521_728
        manifest_bytes = json.dumps(manifest).encode("utf-8")
        payload_extraction_started = False

        def fake_7z_preflight(
            args: list[str],
            *,
            cwd: Path | None = None,
            passphrase: str | None = None,
            timeout_seconds: float | None = None,
        ) -> subprocess.CompletedProcess[str]:
            del cwd, passphrase, timeout_seconds
            nonlocal payload_extraction_started
            if args[0] == "l":
                return subprocess.CompletedProcess(
                    ["7z", *args],
                    0,
                    stdout="\n".join(
                        [
                            f"Path = {Path(args[2]).name}",
                            "Type = 7z",
                            "Method = LZMA2:12",
                            "",
                            "Path = manifest.json",
                            f"Size = {len(manifest_bytes)}",
                            f"Packed Size = {len(manifest_bytes)}",
                            "Encrypted = -",
                            "",
                            f"Path = {archive_path}",
                            f"Size = {oversized_size}",
                            f"Packed Size = {oversized_size}",
                            "Encrypted = -",
                        ]
                    ),
                    stderr="",
                )
            if args[0] == "x":
                selected_members = [
                    argument
                    for argument in args[2:]
                    if not argument.startswith("-")
                ]
                if selected_members != ["manifest.json"]:
                    payload_extraction_started = True
                    raise AssertionError(
                        "7z payload extraction started before manifest policy validation"
                    )
                output_dir = next(
                    Path(argument[2:])
                    for argument in args
                    if argument.startswith("-o")
                )
                output_dir.mkdir(parents=True, exist_ok=True)
                (output_dir / "manifest.json").write_bytes(manifest_bytes)
                return subprocess.CompletedProcess(
                    ["7z", *args],
                    0,
                    stdout="Everything is Ok\n",
                    stderr="",
                )
            raise AssertionError(f"Unexpected fake 7z command: {args}")

        with (
            patch.object(
                self.backup_service,
                "_run_7z_command",
                side_effect=fake_7z_preflight,
            ),
            patch(
                "history_service.system_backup.MAX_ARCHIVE_COMPRESSION_RATIO",
                oversized_size,
            ),
        ):
            with self.assertRaisesRegex(ValueError, expected_error):
                signature_path = self.temp_dir / "signature-only.7z"
                signature_path.write_bytes(SEVEN_ZIP_SIGNATURE)
                self.backup_service._read_7z_archive(archive_path=signature_path)

        self.assertFalse(payload_extraction_started)

    def test_7z_rejects_oversized_non_history_member_before_payload_extraction(self) -> None:
        archive_path = "config/config.yaml"
        self._assert_7z_oversized_manifest_member_rejected_before_payload_extraction(
            manifest={
                "schema_version": BUNDLE_SCHEMA_VERSION,
                "format": BUNDLE_FORMAT,
                "packaging": "7z",
                "groups": [],
                "files": [
                    {
                        "key": CONFIG_FILE_KEY,
                        "group_key": CONFIG_FILE_KEY,
                        "archive_path": archive_path,
                        "size_bytes": 1,
                        "sha256": "a" * 64,
                    }
                ],
            },
            archive_path=archive_path,
            expected_error="expanded byte limit",
        )

    def test_7z_rejects_forged_history_group_before_payload_extraction(self) -> None:
        archive_path = "config/not-history.yaml"
        self._assert_7z_oversized_manifest_member_rejected_before_payload_extraction(
            manifest={
                "schema_version": BUNDLE_SCHEMA_VERSION,
                "format": BUNDLE_FORMAT,
                "packaging": "7z",
                "groups": [],
                "files": [
                    {
                        "key": "forged-history",
                        "group_key": HISTORY_DB_KEY,
                        "archive_path": archive_path,
                        "size_bytes": 3_240_521_728,
                        "sha256": "a" * 64,
                    }
                ],
            },
            archive_path=archive_path,
            expected_error="declared backup group",
        )

    def test_7z_rejects_noncanonical_history_member_before_payload_extraction(self) -> None:
        archive_path = "config/not-history.yaml"
        history_metadata = BACKUP_GROUP_METADATA[HISTORY_DB_KEY]
        self._assert_7z_oversized_manifest_member_rejected_before_payload_extraction(
            manifest={
                "schema_version": BUNDLE_SCHEMA_VERSION,
                "format": BUNDLE_FORMAT,
                "packaging": "7z",
                "groups": [
                    {
                        "key": HISTORY_DB_KEY,
                        "archive_root": history_metadata["archive_root"],
                        "selected": True,
                        "present": True,
                        "restore_mode": history_metadata["restore_mode"],
                    }
                ],
                "files": [
                    {
                        "key": "forged-history",
                        "group_key": HISTORY_DB_KEY,
                        "archive_path": archive_path,
                        "size_bytes": 3_240_521_728,
                        "sha256": "a" * 64,
                    }
                ],
            },
            archive_path=archive_path,
            expected_error="declared backup group",
        )

    def test_7z_listing_allows_production_sized_history_member(self) -> None:
        history_size = 3_240_521_728 + 4096
        history_metadata = BACKUP_GROUP_METADATA[HISTORY_DB_KEY]
        manifest = {
            "groups": [
                {
                    "key": HISTORY_DB_KEY,
                    "archive_root": history_metadata["archive_root"],
                    "selected": True,
                    "present": True,
                    "restore_mode": history_metadata["restore_mode"],
                }
            ],
            "files": [
                {
                    "key": HISTORY_DB_KEY,
                    "group_key": HISTORY_DB_KEY,
                    "archive_path": "history/history.sqlite3",
                    "size_bytes": history_size,
                }
            ]
        }
        listed_entries = [
            {"Path": "manifest.json", "Size": "1", "Packed Size": "1"},
            {
                "Path": "history/history.sqlite3",
                "Size": str(history_size),
                "Packed Size": str(history_size),
            },
        ]

        self.backup_service._validate_7z_listing_against_manifest(
            listed_entries,
            manifest,
        )

    def test_7z_listing_keeps_legacy_non_history_expanded_limit(self) -> None:
        member_size = system_backup_module.MAX_ARCHIVE_EXPANDED_BYTES // 2 + 1
        manifest = {
            "files": [
                {
                    "key": "config-a",
                    "group_key": CONFIG_FILE_KEY,
                    "archive_path": "config/a.yaml",
                    "size_bytes": member_size,
                },
                {
                    "key": "config-b",
                    "group_key": CONFIG_FILE_KEY,
                    "archive_path": "config/b.yaml",
                    "size_bytes": member_size,
                },
            ]
        }
        listed_entries = [
            {"Path": "manifest.json", "Size": "1", "Packed Size": "1"},
            {
                "Path": "config/a.yaml",
                "Size": str(member_size),
                "Packed Size": str(member_size),
            },
            {
                "Path": "config/b.yaml",
                "Size": str(member_size),
                "Packed Size": str(member_size),
            },
        ]

        with self.assertRaisesRegex(ValueError, "non-history members"):
            self.backup_service._validate_7z_listing_against_manifest(
                listed_entries,
                manifest,
            )

    def test_file_backed_export_limit_is_only_available_to_history_member(self) -> None:
        member = BundleMember(
            key="oversized",
            group_key=CONFIG_FILE_KEY,
            archive_path="config/config.yaml",
            source_path="synthetic",
            present=True,
            content=b"",
        )
        production_history_bytes = LEGACY_EXPANDED_LIMIT + 1

        with patch.object(
            SystemBackupService,
            "_bundle_member_size_and_digest",
            return_value=(production_history_bytes, "a" * 64),
        ):
            with self.assertRaisesRegex(ValueError, "Structured YAML"):
                self.backup_service._collect_file_specs(
                    [member],
                    file_backed_full=True,
                )

            member.group_key = HISTORY_DB_KEY
            files = self.backup_service._collect_file_specs(
                [member],
                file_backed_full=True,
            )

        self.assertEqual(files[0]["size_bytes"], production_history_bytes)

    def test_history_member_validation_accepts_file_backed_large_database(self) -> None:
        candidate_path = self.temp_dir / "large-history.sqlite3"
        shutil.copyfile(self.history_db_path, candidate_path)
        candidate_path.write_bytes(candidate_path.read_bytes())
        production_history_bytes = 3_240_521_728
        candidate_size = ((production_history_bytes // 4096) + 1) * 4096
        with candidate_path.open("r+b") as candidate:
            candidate.truncate(candidate_size)

        self.assertGreater(candidate_path.stat().st_size, production_history_bytes)

        with patch.object(
            Path,
            "read_bytes",
            side_effect=AssertionError("large history member must stay file-backed"),
        ):
            SystemBackupService._validate_history_member(candidate_path)

    def test_manifest_metadata_hashes_file_backed_member_without_read_bytes(self) -> None:
        member_path = self.temp_dir / "file-backed-hash.bin"
        member_path.write_bytes(b"file-backed-hash")
        manifest = {
            "files": [
                {
                    "key": "member",
                    "group_key": HISTORY_DB_KEY,
                    "archive_path": "history/history.sqlite3",
                    "size_bytes": member_path.stat().st_size,
                    "sha256": hashlib.sha256(b"file-backed-hash").hexdigest(),
                }
            ]
        }

        with patch.object(
            Path,
            "read_bytes",
            side_effect=AssertionError("file-backed digest must stream"),
        ):
            self.backup_service._validate_manifest_member_metadata(
                manifest,
                {"member": member_path},
            )

    def _write_padded_mapping_member(self, member_path: Path, payload_bytes: int, mapping_entries: int) -> None:
        """A `payload_bytes` JSON member: one padding string, then `mapping_entries` mappings."""
        entry_value = b'{"slot":0}'
        fixed_bytes = (
            len(b'{"padding":"')
            + len(b'","slot_mappings":{')
            + len(b'}}')
            + sum(
                len(f'"{index:06d}":'.encode("ascii"))
                + len(entry_value)
                + (1 if index else 0)
                for index in range(mapping_entries)
            )
        )
        padding_bytes = payload_bytes - fixed_bytes
        self.assertGreaterEqual(padding_bytes, 0)
        with member_path.open("wb") as output:
            output.write(b'{"padding":"')
            remaining = padding_bytes
            chunk = b"x" * (1024 * 1024)
            while remaining:
                written = min(remaining, len(chunk))
                output.write(chunk[:written])
                remaining -= written
            output.write(b'","slot_mappings":{')
            for index in range(mapping_entries):
                if index:
                    output.write(b",")
                output.write(f'"{index:06d}":'.encode("ascii"))
                output.write(entry_value)
            output.write(b'}}')
        self.assertEqual(member_path.stat().st_size, payload_bytes)

    def test_file_backed_large_mapping_preflight_heap_is_flat_from_one_to_four_mib(self) -> None:
        # The preflight streams the member: the padding string is skipped
        # without being held, and each mapping is validated and dropped. A
        # reader that materialized either would grow with the member, so the
        # peak must stay under the 8 MiB budget at both sizes *and* move by
        # less than 1 MiB while the member grows by 3 MiB and the mapping
        # count quadruples. (Sixteen MiB with 107k entries proved the same
        # bound but spent most of the suite's time tracing the padding skip.)
        peaks: list[int] = []
        for payload_bytes, mapping_entries in ((1 * 1024 * 1024 + 776, 6_700), (4 * 1024 * 1024 + 200, 26_700)):
            member_path = self.temp_dir / f"large-valid-mapping-{payload_bytes}.json"
            self._write_padded_mapping_member(member_path, payload_bytes, mapping_entries)

            heap_probe.start()
            try:
                accepted_entries = self.backup_service._validate_streaming_json_member(
                    member_path,
                    "slot_mappings",
                    ManualMapping,
                )
                _, peak_bytes = heap_probe.get_traced_memory()
            finally:
                heap_probe.stop()

            self.assertEqual(accepted_entries, mapping_entries)
            self.assertLess(peak_bytes, 8 * 1024 * 1024)
            peaks.append(peak_bytes)

        self.assertLess(abs(peaks[1] - peaks[0]), 1024 * 1024)

    def test_file_backed_json_rejects_duplicate_mapping_key_across_read_chunks(self) -> None:
        member_path = self.temp_dir / "cross-chunk-duplicate-mapping.json"
        with member_path.open("w", encoding="utf-8") as output:
            output.write('{"slot_mappings":{"same":{"slot":0}')
            for index in range(4_000):
                output.write(f',"distinct-{index:04d}":{{"slot":0}}')
            output.write(',"same":{"slot":1}}}')

        with self.assertRaisesRegex(ValueError, "duplicate object key"):
            self.backup_service._validate_streaming_json_member(
                member_path,
                "slot_mappings",
                ManualMapping,
            )

    def test_file_backed_json_rejects_duplicate_key_inside_mapping_entry(self) -> None:
        member_path = self.temp_dir / "nested-duplicate-mapping.json"
        member_path.write_text(
            '{"slot_mappings":{"first":{"slot":0,"slot":1}}}',
            encoding="utf-8",
        )

        with self.assertRaisesRegex(ValueError, "duplicate object key"):
            self.backup_service._validate_streaming_json_member(
                member_path,
                "slot_mappings",
                ManualMapping,
            )

    def test_file_backed_json_duplicate_tracker_cleans_workspace_after_rejection(self) -> None:
        member_path = self.temp_dir / "cleanup-duplicate-mapping.json"
        member_path.write_text(
            '{"slot_mappings":{"same":{"slot":0},"same":{"slot":1}}}',
            encoding="utf-8",
        )
        real_mkdtemp = tempfile.mkdtemp
        tracker_roots: list[Path] = []

        def allocate_tracker_workspace(
            suffix: str | None = None,
            prefix: str | None = None,
            dir: str | os.PathLike[str] | None = None,
        ) -> str:
            self.assertIsNone(dir)
            path = Path(real_mkdtemp(suffix=suffix, prefix=prefix, dir=self.temp_dir))
            tracker_roots.append(path)
            return str(path)

        with patch.object(
            system_backup_module.tempfile,
            "mkdtemp",
            side_effect=allocate_tracker_workspace,
        ):
            with self.assertRaisesRegex(ValueError, "duplicate object key"):
                self.backup_service._validate_streaming_json_member(
                    member_path,
                    "slot_mappings",
                    ManualMapping,
                )

        self.assertEqual(len(tracker_roots), 1)
        self.assertFalse(tracker_roots[0].exists())

    def test_file_backed_json_duplicate_tracker_uses_private_files_and_cleans_success(self) -> None:
        member_path = self.temp_dir / "valid-mapping.json"
        member_path.write_text(
            '{"slot_mappings":{"first":{"slot":0},"second":{"slot":1}}}',
            encoding="utf-8",
        )
        real_mkdtemp = tempfile.mkdtemp
        tracker_roots: list[Path] = []

        def allocate_tracker_workspace(
            suffix: str | None = None,
            prefix: str | None = None,
            dir: str | os.PathLike[str] | None = None,
        ) -> str:
            self.assertIsNone(dir)
            path = Path(real_mkdtemp(suffix=suffix, prefix=prefix, dir=self.temp_dir))
            tracker_roots.append(path)
            return str(path)

        class InspectingManualMapping:
            @classmethod
            def model_validate(cls, value: object) -> object:
                tracker_root = tracker_roots[0]
                self.assertEqual(tracker_root.stat().st_mode & 0o777, 0o700)
                database_path = tracker_root / "keys.sqlite3"
                self.assertEqual(database_path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(
                    sorted(path.name for path in tracker_root.iterdir()),
                    ["keys.sqlite3"],
                )
                return ManualMapping.model_validate(value)

        with patch.object(
            system_backup_module.tempfile,
            "mkdtemp",
            side_effect=allocate_tracker_workspace,
        ):
            accepted_entries = self.backup_service._validate_streaming_json_member(
                member_path,
                "slot_mappings",
                InspectingManualMapping,
            )

        self.assertEqual(accepted_entries, 2)
        self.assertEqual(len(tracker_roots), 1)
        self.assertFalse(tracker_roots[0].exists())

    def test_file_backed_json_duplicate_tracker_cleans_initialization_cancellation(
        self,
    ) -> None:
        real_mkdtemp = tempfile.mkdtemp
        tracker_roots: list[Path] = []

        def allocate_tracker_workspace(
            suffix: str | None = None,
            prefix: str | None = None,
            dir: str | os.PathLike[str] | None = None,
        ) -> str:
            self.assertIsNone(dir)
            path = Path(real_mkdtemp(suffix=suffix, prefix=prefix, dir=self.temp_dir))
            tracker_roots.append(path)
            return str(path)

        tracker = system_backup_module._DiskBackedDuplicateKeyTracker()
        with (
            patch.object(
                system_backup_module.tempfile,
                "mkdtemp",
                side_effect=allocate_tracker_workspace,
            ),
            patch.object(
                system_backup_module.sqlite3,
                "connect",
                side_effect=KeyboardInterrupt("synthetic initialization cancellation"),
            ),
            self.assertRaisesRegex(
                KeyboardInterrupt,
                "synthetic initialization cancellation",
            ),
        ):
            tracker.__enter__()

        self.assertEqual(len(tracker_roots), 1)
        self.assertFalse(tracker_roots[0].exists())

    def test_file_backed_json_duplicate_tracker_preserves_initialization_cancellation_when_cleanup_fails(
        self,
    ) -> None:
        real_mkdtemp = tempfile.mkdtemp
        tracker_roots: list[Path] = []

        def allocate_tracker_workspace(
            suffix: str | None = None,
            prefix: str | None = None,
            dir: str | os.PathLike[str] | None = None,
        ) -> str:
            self.assertIsNone(dir)
            path = Path(real_mkdtemp(suffix=suffix, prefix=prefix, dir=self.temp_dir))
            tracker_roots.append(path)
            return str(path)

        tracker = system_backup_module._DiskBackedDuplicateKeyTracker()
        with (
            patch.object(
                system_backup_module.tempfile,
                "mkdtemp",
                side_effect=allocate_tracker_workspace,
            ),
            patch.object(
                system_backup_module.sqlite3,
                "connect",
                side_effect=KeyboardInterrupt("synthetic initialization cancellation"),
            ),
            patch.object(
                system_backup_module.shutil,
                "rmtree",
                side_effect=OSError("synthetic cleanup failure"),
            ),
            self.assertRaisesRegex(
                KeyboardInterrupt,
                "synthetic initialization cancellation",
            ) as raised,
        ):
            tracker.__enter__()

        self.assertEqual(len(tracker_roots), 1)
        self.assertTrue(tracker_roots[0].exists())
        self.assertIn(
            "JSON duplicate-key tracker cleanup failed.",
            getattr(raised.exception, "__notes__", ()),
        )

    def test_file_backed_json_duplicate_tracker_cleans_workspace_after_cancellation(self) -> None:
        member_path = self.temp_dir / "cancelled-mapping.json"
        member_path.write_text(
            '{"slot_mappings":{"first":{"slot":0}}}',
            encoding="utf-8",
        )
        real_mkdtemp = tempfile.mkdtemp
        tracker_roots: list[Path] = []

        def allocate_tracker_workspace(
            suffix: str | None = None,
            prefix: str | None = None,
            dir: str | os.PathLike[str] | None = None,
        ) -> str:
            self.assertIsNone(dir)
            path = Path(real_mkdtemp(suffix=suffix, prefix=prefix, dir=self.temp_dir))
            tracker_roots.append(path)
            return str(path)

        class CancelledMapping:
            @classmethod
            def model_validate(cls, value: object) -> object:
                raise KeyboardInterrupt("synthetic cancellation")

        with patch.object(
            system_backup_module.tempfile,
            "mkdtemp",
            side_effect=allocate_tracker_workspace,
        ):
            with self.assertRaises(KeyboardInterrupt):
                self.backup_service._validate_streaming_json_member(
                    member_path,
                    "slot_mappings",
                    CancelledMapping,
                )

        self.assertEqual(len(tracker_roots), 1)
        self.assertFalse(tracker_roots[0].exists())

    def test_file_backed_json_allows_equal_field_names_in_separate_objects(self) -> None:
        member_path = self.temp_dir / "object-scoped-keys.json"
        member_path.write_text(
            '{"slot_mappings":{"first":{"slot":0},"second":{"slot":1}}}',
            encoding="utf-8",
        )

        self.assertEqual(
            self.backup_service._validate_streaming_json_member(
                member_path,
                "slot_mappings",
                ManualMapping,
            ),
            2,
        )

    def test_file_backed_json_preflight_rejects_duplicate_mapping_keys(self) -> None:
        member_path = self.temp_dir / "duplicate-mapping.json"
        mapping = {
            "system_id": "synthetic",
            "enclosure_id": "enclosure",
            "slot": 0,
            "serial": "SERIAL-A",
            "updated_at": "2030-01-02T03:04:05+00:00",
            "source": "manual",
        }
        encoded = json.dumps(mapping, separators=(",", ":"))
        member_path.write_text(
            f'{{"slot_mappings":{{"same":{encoded},"same":{encoded}}}}}',
            encoding="utf-8",
        )
        manifest = {
            "groups": [
                {
                    "key": MAPPING_FILE_KEY,
                    "selected": True,
                    "present": True,
                    "restore_mode": "file",
                }
            ],
            "files": [
                {
                    "key": MAPPING_FILE_KEY,
                    "group_key": MAPPING_FILE_KEY,
                    "archive_path": str(
                        BACKUP_GROUP_METADATA[MAPPING_FILE_KEY]["archive_root"]
                    ),
                }
            ],
        }

        with self.assertRaisesRegex(ValueError, "selected mapping_file member is invalid"):
            self.backup_service._preflight_import_members(
                manifest,
                self.backup_service._manifest_group_entries(manifest),
                {MAPPING_FILE_KEY: member_path},
            )

    def test_structured_yaml_member_bound_is_export_import_symmetric(self) -> None:
        content = b" " * (2 * 1024 * 1024) + b"{}"
        member = BundleMember(
            key=CONFIG_FILE_KEY,
            group_key=CONFIG_FILE_KEY,
            archive_path=str(BACKUP_GROUP_METADATA[CONFIG_FILE_KEY]["archive_root"]),
            source_path="synthetic",
            present=True,
            content=content,
        )
        with self.assertRaisesRegex(ValueError, "Structured YAML member"):
            self.backup_service._collect_file_specs([member])

        member_path = self.temp_dir / "large-config.yaml"
        member_path.write_bytes(content)
        manifest = {
            "groups": [
                {
                    "key": CONFIG_FILE_KEY,
                    "selected": True,
                    "present": True,
                    "restore_mode": "file",
                }
            ],
            "files": [
                {
                    "key": CONFIG_FILE_KEY,
                    "group_key": CONFIG_FILE_KEY,
                    "archive_path": str(
                        BACKUP_GROUP_METADATA[CONFIG_FILE_KEY]["archive_root"]
                    ),
                }
            ],
        }
        with self.assertRaisesRegex(ValueError, "selected config_file member is invalid"):
            self.backup_service._preflight_import_members(
                manifest,
                self.backup_service._manifest_group_entries(manifest),
                {CONFIG_FILE_KEY: member_path},
            )

    def test_primary_parse_error_survives_outer_workspace_cleanup_failure(self) -> None:
        archive_path = self.temp_dir / "invalid.archive"
        archive_path.write_bytes(b"not an archive")
        real_rmtree = shutil.rmtree

        def fail_import_workspace_cleanup(path: object, *args: object, **kwargs: object) -> None:
            if "truenas-jbod-ui-file-import-" in str(path):
                raise OSError("synthetic cleanup failure")
            real_rmtree(path, *args, **kwargs)

        with (
            patch(
                "history_service.system_backup.shutil.rmtree",
                side_effect=fail_import_workspace_cleanup,
            ),
            self.assertRaises(RuntimeError) as raised,
        ):
            self.backup_service.import_bundle_from_file(archive_path)

        self.assertIn("format is not supported", str(raised.exception))
        self.assertIn("cleanup", str(raised.exception).lower())
        self.assertNotIn(str(archive_path), str(raised.exception))

    def test_primary_preflight_error_survives_extracted_workspace_cleanup_failure(self) -> None:
        cleanup_root = self.temp_dir / "synthetic-extracted-workspace"
        cleanup_root.mkdir()
        parsed = (
            {},
            {},
            "zip",
            {"encrypted": False, "_cleanup_root": cleanup_root},
        )

        with (
            patch.object(
                self.backup_service,
                "_cleanup_extracted_archive",
                side_effect=RuntimeError("Backup bundle extraction workspace cleanup failed."),
            ),
            self.assertRaises(RuntimeError) as raised,
        ):
            self.backup_service._import_parsed_bundle(
                parsed,
                expected_encrypted=True,
            )

        self.assertIn("expected encrypted content", str(raised.exception))
        self.assertIn("cleanup", str(raised.exception).lower())
        self.assertNotIn(str(cleanup_root), str(raised.exception))

    def test_inspection_siblings_preserve_primary_when_extracted_cleanup_fails(self) -> None:
        cleanup_root = self.temp_dir / "synthetic-inspection-workspace"
        cleanup_root.mkdir()
        cases = (
            (
                lambda: self.backup_service.inspect_bundle_file(
                    Path("synthetic.archive"),
                    expected_encrypted=True,
                ),
                "expected encrypted content",
            ),
            (
                lambda: self.backup_service.preflight_scheduled_bundle_file(
                    Path("synthetic.archive"),
                    passphrase="synthetic",
                    expected_groups=[],
                ),
                "encryption could not be verified",
            ),
        )

        for operation, primary_message in cases:
            with self.subTest(primary_message=primary_message), patch.object(
                self.backup_service,
                "_read_archive_file",
                side_effect=lambda *_args, **_kwargs: (
                    {},
                    {},
                    "zip",
                    {"encrypted": False, "_cleanup_root": cleanup_root},
                ),
            ), patch.object(
                self.backup_service,
                "_cleanup_extracted_archive",
                side_effect=RuntimeError("Backup bundle extraction workspace cleanup failed."),
            ), self.assertRaises(RuntimeError) as raised:
                operation()
            self.assertIn(primary_message, str(raised.exception))
            self.assertIn("cleanup", str(raised.exception).lower())
            self.assertNotIn(str(cleanup_root), str(raised.exception))

    def test_activation_stages_file_backed_member_without_byte_materialization(self) -> None:
        source_path = self.temp_dir / "file-backed-member.bin"
        source_path.write_bytes(b"file-backed")

        with patch.object(
            _ImportActivationTransaction,
            "_write_staged_bytes",
            side_effect=AssertionError("file-backed member must use file copy"),
        ):
            transaction = _ImportActivationTransaction({"member": source_path})

        try:
            self.assertEqual(transaction._staged_member("member").read_bytes(), b"file-backed")
        finally:
            transaction._cleanup_root()

    def test_import_rejects_duplicate_physical_zip_member_paths(self) -> None:
        content = b'{"slot_mappings": {}}'
        archive_path = str(BACKUP_GROUP_METADATA[MAPPING_FILE_KEY]["archive_root"])
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "packaging": "zip",
            "groups": [
                {
                    "key": MAPPING_FILE_KEY,
                    "selected": True,
                    "present": True,
                    "restore_mode": "file",
                }
            ],
            "files": [
                {
                    "key": MAPPING_FILE_KEY,
                    "group_key": MAPPING_FILE_KEY,
                    "archive_path": archive_path,
                    "size_bytes": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
            ],
        }
        buffer = io.BytesIO()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("manifest.json", json.dumps(manifest, sort_keys=True))
                archive.writestr(archive_path, content)
                archive.writestr(archive_path, content)

        with self.assertRaisesRegex(ValueError, "duplicate physical archive member"):
            self.backup_service.import_bundle(buffer.getvalue())

    def test_import_rejects_invalid_config_before_replacing_live_config(self) -> None:
        original_config = self.config_path.read_bytes()
        bundle = self._build_selected_group_bundle(
            {CONFIG_FILE_KEY: b"systems: [\n"}
        )

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            try:
                with self.assertRaisesRegex(ValueError, "selected config_file member is invalid"):
                    self.backup_service.import_bundle(bundle)
                self.assertEqual(self.config_path.read_bytes(), original_config)
            finally:
                self.config_path.write_bytes(original_config)
                get_settings.cache_clear()

    def test_import_rejects_member_size_and_digest_mismatch_before_live_write(self) -> None:
        expected_content = b'{"slot_mappings": {}}'
        tampered_content = b'{"slot_mappings": []}'
        self.assertEqual(len(expected_content), len(tampered_content))
        archive_path = str(BACKUP_GROUP_METADATA[MAPPING_FILE_KEY]["archive_root"])
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "packaging": "zip",
            "groups": [
                {
                    "key": MAPPING_FILE_KEY,
                    "selected": True,
                    "present": True,
                    "restore_mode": "file",
                }
            ],
            "files": [
                {
                    "key": MAPPING_FILE_KEY,
                    "group_key": MAPPING_FILE_KEY,
                    "archive_path": archive_path,
                    "size_bytes": len(expected_content),
                    "sha256": hashlib.sha256(expected_content).hexdigest(),
                }
            ],
        }
        bundle = self._build_zip_bundle(manifest, {archive_path: tampered_content})
        original_mapping = self.mapping_path.read_bytes()

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with self.assertRaisesRegex(ValueError, "SHA-256 does not match"):
                self.backup_service.import_bundle(bundle)

        self.assertEqual(self.mapping_path.read_bytes(), original_mapping)

    def test_import_preflights_every_structured_member_before_first_live_write(self) -> None:
        original_config = self.config_path.read_bytes()
        changed_config = yaml.safe_load(original_config)
        changed_config.setdefault("app", {})["refresh_interval_seconds"] = 777
        changed_config_bytes = yaml.safe_dump(changed_config, sort_keys=False).encode("utf-8")
        invalid_members = {
            RUNTIME_OVERRIDES_FILE_KEY: b"app: [\n",
            PROFILE_FILE_KEY: b"profiles: [\n",
            MAPPING_FILE_KEY: b'{"slot_mappings":',
            SAS_FABRIC_ALIAS_FILE_KEY: b'{"aliases":',
            SLOT_DETAIL_FILE_KEY: b'{"slot_details":',
            HISTORY_DB_KEY: b"not a sqlite database",
        }
        target_paths = {
            RUNTIME_OVERRIDES_FILE_KEY: self.runtime_overrides_path,
            PROFILE_FILE_KEY: self.profile_path,
            MAPPING_FILE_KEY: self.mapping_path,
            SAS_FABRIC_ALIAS_FILE_KEY: self.temp_dir / "sas_fabric_aliases.json",
            SLOT_DETAIL_FILE_KEY: self.slot_detail_path,
            HISTORY_DB_KEY: self.history_db_path,
        }

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            for group_key, invalid_content in invalid_members.items():
                with self.subTest(group_key=group_key):
                    target_path = target_paths[group_key]
                    original_target = target_path.read_bytes() if target_path.exists() else None
                    bundle = self._build_selected_group_bundle(
                        {
                            CONFIG_FILE_KEY: changed_config_bytes,
                            group_key: invalid_content,
                        }
                    )
                    get_settings.cache_clear()
                    try:
                        with self.assertRaisesRegex(
                            ValueError,
                            f"selected {group_key} member is invalid",
                        ):
                            self.backup_service.import_bundle(bundle)
                        self.assertEqual(self.config_path.read_bytes(), original_config)
                    finally:
                        self.config_path.write_bytes(original_config)
                        if original_target is None:
                            target_path.unlink(missing_ok=True)
                        else:
                            target_path.write_bytes(original_target)
                        get_settings.cache_clear()

    @staticmethod
    def _decode_fake_7z_archive(archive_path: Path) -> dict[str, object]:
        raw_bytes = archive_path.read_bytes()
        if not raw_bytes.startswith(SEVEN_ZIP_SIGNATURE):
            raise AssertionError("Expected fake 7z archive bytes.")
        return json.loads(raw_bytes[len(SEVEN_ZIP_SIGNATURE) :].decode("utf-8"))

    @staticmethod
    def _resolve_fake_7z_path(raw_path: str, cwd: Path | None) -> Path:
        path = Path(raw_path)
        if path.is_absolute() or cwd is None:
            return path
        return cwd / path

    def _fake_7z_command(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        passphrase: str | None = None,
        timeout_seconds: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        del timeout_seconds
        command = args[0]
        argv_passphrase = None
        output_dir: Path | None = None
        archive_path: Path | None = None
        members: list[str] = []

        for raw_arg in args[1:]:
            if raw_arg.startswith("-p"):
                argv_passphrase = raw_arg[2:]
                continue
            if raw_arg.startswith("-o"):
                output_dir = self._resolve_fake_7z_path(raw_arg[2:], cwd)
                continue
            if raw_arg.startswith("-"):
                continue
            if archive_path is None:
                archive_path = self._resolve_fake_7z_path(raw_arg, cwd)
            else:
                members.append(raw_arg)

        effective_passphrase = passphrase if passphrase is not None else argv_passphrase

        if archive_path is None:
            raise AssertionError(f"Missing archive path for fake 7z command: {args}")

        if command == "a":
            files: dict[str, bytes] = {}
            for member_name in members:
                member_path = self._resolve_fake_7z_path(member_name, cwd)
                if member_path.is_dir():
                    for file_path in sorted(path for path in member_path.rglob("*") if path.is_file()):
                        relative_path = file_path.relative_to(cwd or member_path.parent)
                        files[str(relative_path).replace("\\", "/")] = file_path.read_bytes()
                elif member_path.is_file():
                    relative_path = member_path.relative_to(cwd or member_path.parent)
                    files[str(relative_path).replace("\\", "/")] = member_path.read_bytes()
            archive_path.write_bytes(self._encode_fake_7z_archive(files, effective_passphrase))
            return subprocess.CompletedProcess(
                ["7z", *args],
                0,
                stdout="Everything is Ok\n",
                stderr="",
            )

        payload = self._decode_fake_7z_archive(archive_path)
        expected_passphrase_token = payload.get("passphrase_kdf")
        archive_encrypted = bool(payload.get("encrypted"))
        supplied_passphrase_token = self._fake_7z_passphrase_token(effective_passphrase)
        if archive_encrypted and supplied_passphrase_token != expected_passphrase_token:
            return subprocess.CompletedProcess(
                ["7z", *args],
                2,
                stdout=(
                    "ERROR: enc.7z\n"
                    "Cannot open encrypted archive. Wrong password?\n\n"
                    "ERRORS:\nHeaders Error\n"
                ),
                stderr="",
            )

        stored_files = {
            path: base64.b64decode(encoded)
            for path, encoded in dict(payload.get("files") or {}).items()
        }
        if command == "l":
            file_lines: list[str] = []
            for relative_path in sorted(stored_files):
                file_lines.extend(
                    [
                        "",
                        f"Path = {relative_path}",
                        f"Size = {len(stored_files[relative_path])}",
                        f"Packed Size = {len(stored_files[relative_path])}",
                        f"Encrypted = {'+' if archive_encrypted else '-'}",
                    ]
                )
            return subprocess.CompletedProcess(
                ["7z", *args],
                0,
                stdout="\n".join(
                    [
                        f"Path = {archive_path.name}",
                        "Type = 7z",
                        f"Method = LZMA2:12{' 7zAES' if archive_encrypted else ''}",
                        *file_lines,
                    ]
                ),
                stderr="",
            )
        if command == "x":
            if output_dir is None:
                raise AssertionError(f"Missing extract directory for fake 7z command: {args}")
            output_dir.mkdir(parents=True, exist_ok=True)
            selected_members = set(members)
            for relative_path, content in stored_files.items():
                if selected_members and relative_path not in selected_members:
                    continue
                target_path = output_dir / Path(relative_path)
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_bytes(content)
            return subprocess.CompletedProcess(
                ["7z", *args],
                0,
                stdout="Everything is Ok\n",
                stderr="",
            )

        raise AssertionError(f"Unsupported fake 7z command: {args}")

    def test_plain_backup_round_trip_restores_config_data_and_history(self) -> None:
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with patch.object(self.backup_service, "_run_7z_command", side_effect=self._fake_7z_command):
                for packaging, suffix, signature in (
                    ("tar.zst", ".tar.zst", b"\x28\xb5\x2f\xfd"),
                    ("zip", ".zip", b"PK"),
                    ("tar.gz", ".tar.gz", b"\x1f\x8b"),
                    ("7z", ".7z", SEVEN_ZIP_SIGNATURE),
                ):
                    with self.subTest(packaging=packaging):
                        artifact = self.backup_service.export_bundle(packaging=packaging)

                        self.assertTrue(artifact.filename.endswith(suffix))
                        self.assertTrue(artifact.content.startswith(signature))
                        self.assertEqual(artifact.manifest["packaging"], packaging)
                        group_entries = {entry["key"]: entry for entry in artifact.manifest.get("groups", [])}
                        self.assertTrue(group_entries[RUNTIME_OVERRIDES_FILE_KEY]["selected"])

                        write_yaml(self.config_path, {"default_system_id": "broken", "systems": []})
                        self.runtime_overrides_path.unlink(missing_ok=True)
                        self.profile_path.unlink(missing_ok=True)
                        self.mapping_path.write_text("{}", encoding="utf-8")
                        self.slot_detail_path.write_text("{}", encoding="utf-8")
                        replacement_store = HistoryStore(str(self.history_db_path))
                        replacement_store.insert_metric_samples([])

                        result = self.backup_service.import_bundle(artifact.content)

                        restored_settings = get_settings()
                        restored_mapping = json.loads(self.mapping_path.read_text(encoding="utf-8"))
                        restored_slot_detail = json.loads(self.slot_detail_path.read_text(encoding="utf-8"))
                        counts = self.store.counts()

                        self.assertTrue(result["ok"])
                        self.assertEqual(result["packaging"], packaging)
                        self.assertEqual(restored_settings.default_system_id, "archive-core")
                        self.assertEqual(restored_settings.app.source_bundle_cache_ttl_seconds, 123)
                        self.assertEqual(len(restored_settings.systems), 1)
                        restored_overrides = yaml.safe_load(
                            self.runtime_overrides_path.read_text(encoding="utf-8")
                        )
                        self.assertEqual(restored_overrides["app"]["source_bundle_cache_ttl_seconds"], 123)
                        self.assertIn("archive-core:enc-a:0", restored_mapping["slot_mappings"])
                        self.assertIn("archive-core:enc-a:0", restored_slot_detail["slot_details"])
                        self.assertEqual(counts["tracked_slots"], 1)
                        self.assertEqual(counts["metric_sample_count"], 1)

    def test_expected_encryption_contract_rejects_plaintext_substitution(self) -> None:
        artifact = self.backup_service.export_bundle_to_file(
            packaging="zip",
            included_paths=[MAPPING_FILE_KEY],
        )
        try:
            with self.assertRaisesRegex(ValueError, "expected encrypted"):
                self.backup_service.inspect_bundle_file(
                    artifact.path,
                    expected_encrypted=True,
                )
            with self.assertRaisesRegex(ValueError, "expected encrypted"):
                self.backup_service.import_bundle_from_file(
                    artifact.path,
                    expected_encrypted=True,
                )
        finally:
            artifact.cleanup()

    def test_expected_encryption_contract_rejects_encrypted_substitution(self) -> None:
        with patch.object(
            self.backup_service,
            "_run_7z_command",
            side_effect=self._fake_7z_command,
        ):
            artifact = self.backup_service.export_bundle_to_file(
                encrypt=True,
                passphrase="synthetic expected mode passphrase",
                included_paths=[MAPPING_FILE_KEY],
            )
            try:
                with self.assertRaisesRegex(ValueError, "expected plaintext"):
                    self.backup_service.inspect_bundle_file(
                        artifact.path,
                        passphrase="synthetic expected mode passphrase",
                        expected_encrypted=False,
                    )
            finally:
                artifact.cleanup()

    def test_file_inspection_validates_without_activation_and_returns_aggregate_only(self) -> None:
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            artifact = self.backup_service.export_bundle_to_file(
                packaging="zip",
                included_paths=[CONFIG_FILE_KEY, MAPPING_FILE_KEY, HISTORY_DB_KEY],
            )
            original_config = self.config_path.read_bytes()
            original_mapping = self.mapping_path.read_bytes()
            original_counts = self.store.counts()
            try:
                result = self.backup_service.inspect_bundle_file(artifact.path)
            finally:
                artifact.cleanup()

        self.assertEqual(
            set(result),
            {
                "ok",
                "schema_version",
                "app_version",
                "app_version_note",
                "exported_at",
                "encrypted",
                "packaging",
                "selected_groups",
                "present_groups",
                "absent_groups",
                "member_count",
                "total_uncompressed_bytes",
                "aggregate_counts",
            },
        )
        self.assertTrue(result["ok"])
        self.assertEqual(
            set(result["selected_groups"]),
            {CONFIG_FILE_KEY, MAPPING_FILE_KEY, HISTORY_DB_KEY},
        )
        self.assertEqual(result["absent_groups"], [])
        self.assertGreater(result["member_count"], 0)
        self.assertGreater(result["total_uncompressed_bytes"], 0)
        self.assertEqual(
            result["aggregate_counts"],
            {
                "systems": 1,
                "profiles": None,
                "storage_views": 1,
                "mappings": 1,
                "sas_fabric_aliases": None,
                "slot_details": None,
                "ssh_keys": None,
                "tls_files": None,
                "known_hosts": None,
                "history": {
                    "tracked_slots": 1,
                    "event_count": 0,
                    "metric_sample_count": 1,
                    "metric_rollup_count": 0,
                },
            },
        )
        self.assertEqual(self.config_path.read_bytes(), original_config)
        self.assertEqual(self.mapping_path.read_bytes(), original_mapping)
        self.assertEqual(self.store.counts(), original_counts)

    def test_file_inspection_counts_inferred_runtime_storage_views(self) -> None:
        write_yaml(
            self.config_path,
            {
                "default_system_id": "archive-core",
                "systems": [
                    {
                        "id": "archive-core",
                        "label": "Archive CORE",
                        "truenas": {"platform": "core"},
                        "storage_views": [],
                    }
                ],
            },
        )
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            artifact = self.backup_service.export_bundle_to_file(
                packaging="zip",
                included_paths=[CONFIG_FILE_KEY],
            )
            try:
                result = self.backup_service.inspect_bundle_file(artifact.path)
            finally:
                artifact.cleanup()

        self.assertEqual(result["aggregate_counts"]["systems"], 1)
        self.assertEqual(result["aggregate_counts"]["storage_views"], 1)

    def test_encrypted_7z_import_keeps_history_file_backed_and_cleans_extraction_root(self) -> None:
        passphrase = "file-backed import passphrase"
        validated_paths: list[Path] = []
        real_validate_history = SystemBackupService._validate_history_member

        def record_history_path(content: bytes | Path, **kwargs: Any) -> None:
            self.assertIsInstance(content, Path)
            assert isinstance(content, Path)
            validated_paths.append(content)
            real_validate_history(content, **kwargs)

        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False),
            patch.object(
                self.backup_service,
                "_run_7z_command",
                side_effect=self._fake_7z_command,
            ),
            patch.object(
                self.backup_service,
                "_validate_history_member",
                side_effect=record_history_path,
            ),
        ):
            get_settings.cache_clear()
            artifact = self.backup_service.export_bundle(
                encrypt=True,
                passphrase=passphrase,
                packaging="7z",
                included_paths=[HISTORY_DB_KEY],
            )
            result = self.backup_service.import_bundle(
                artifact.content,
                passphrase=passphrase,
            )

        self.assertTrue(result["restored_history_database"])
        self.assertEqual(len(validated_paths), 1)
        extraction_root = next(
            parent
            for parent in validated_paths[0].parents
            if parent.name.startswith(("truenas-jbod-ui-7z-import-", "truenas-jbod-ui-file-import-"))
        )
        self.assertFalse(extraction_root.exists())

    def test_7z_read_failure_fails_closed_when_workspace_cleanup_fails(self) -> None:
        archive = self._encode_fake_7z_archive(
            {"manifest.json": b"{}"},
            "correct passphrase",
        )
        workspace = self.temp_dir / "seven-zip-cleanup-failure"

        try:
            with (
                patch(
                    "history_service.system_backup.tempfile.mkdtemp",
                    return_value=str(workspace),
                ),
                patch.object(
                    self.backup_service,
                    "_run_7z_command",
                    side_effect=self._fake_7z_command,
                ),
                patch(
                    "history_service.system_backup.shutil.rmtree",
                    side_effect=OSError("synthetic cleanup failure"),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "workspace cleanup failed"):
                    self.backup_service.import_bundle(
                        archive,
                        passphrase="wrong passphrase",
                    )
        finally:
            shutil.rmtree(workspace, ignore_errors=True)

    def test_7z_import_workspace_cleanup_failure_precedes_activation(self) -> None:
        passphrase = "cleanup ordering passphrase"
        workspace = self.temp_dir / "seven-zip-import-cleanup-failure"
        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False),
            patch.object(
                self.backup_service,
                "_run_7z_command",
                side_effect=self._fake_7z_command,
            ),
        ):
            get_settings.cache_clear()
            artifact = self.backup_service.export_bundle(
                encrypt=True,
                passphrase=passphrase,
                packaging="7z",
                included_paths=[HISTORY_DB_KEY],
            )
            try:
                with (
                    patch(
                        "history_service.system_backup.tempfile.mkdtemp",
                        return_value=str(workspace),
                    ),
                    patch.object(
                        self.backup_service,
                        "_cleanup_extracted_archive",
                        side_effect=RuntimeError(
                            "Backup bundle extraction workspace cleanup failed."
                        ),
                    ),
                    patch.object(self.backup_service, "_activate_import_bundle") as activate,
                ):
                    with self.assertRaisesRegex(RuntimeError, "workspace cleanup failed"):
                        self.backup_service.import_bundle(
                            artifact.content,
                            passphrase=passphrase,
                        )
            finally:
                shutil.rmtree(workspace, ignore_errors=True)

        activate.assert_not_called()

    def test_export_without_history_does_not_create_history_snapshot(self) -> None:
        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False),
            patch.object(
                self.store,
                "create_backup",
                side_effect=AssertionError("history snapshot must not be created"),
            ),
        ):
            get_settings.cache_clear()
            artifact = self.backup_service.export_bundle(
                packaging="zip",
                included_paths=[CONFIG_FILE_KEY],
            )

        self.assertTrue(artifact.content.startswith(b"PK"))
        self.assertNotIn(HISTORY_DB_KEY, [entry["group_key"] for entry in artifact.manifest["files"]])

    def test_file_export_keeps_history_snapshot_path_backed_during_packaging(self) -> None:
        observed_history_path: Path | None = None

        def build_archive(
            members: list[BundleMember],
            manifest: dict[str, Any],
            packaging: str,
            output_path: Path,
            *,
            passphrase: str | None = None,
        ) -> None:
            nonlocal observed_history_path
            history_member = next(member for member in members if member.group_key == HISTORY_DB_KEY)
            self.assertIsNone(history_member.content)
            self.assertIsNotNone(history_member.file_path)
            assert history_member.file_path is not None
            self.assertTrue(history_member.file_path.is_file())
            observed_history_path = history_member.file_path
            with zipfile.ZipFile(
                output_path,
                mode="w",
                compression=zipfile.ZIP_DEFLATED,
            ) as archive:
                archive.writestr("manifest.json", json.dumps(manifest))
                archive.write(history_member.file_path, history_member.archive_path)

        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False),
            patch.object(self.backup_service, "_build_archive_to_path", side_effect=build_archive),
        ):
            get_settings.cache_clear()
            artifact = self.backup_service.export_bundle_to_file(
                packaging="zip",
                included_paths=[HISTORY_DB_KEY],
            )

        try:
            self.assertTrue(artifact.path.read_bytes().startswith(b"PK"))
            self.assertIsNotNone(observed_history_path)
            assert observed_history_path is not None
            self.assertTrue(observed_history_path.exists())
            history_entry = next(
                entry for entry in artifact.manifest["files"] if entry["group_key"] == HISTORY_DB_KEY
            )
            self.assertEqual(history_entry["size_bytes"], observed_history_path.stat().st_size)
            self.assertEqual(
                history_entry["sha256"],
                hashlib.sha256(observed_history_path.read_bytes()).hexdigest(),
            )
        finally:
            artifact.cleanup()

        self.assertFalse(observed_history_path.exists())

    def test_file_export_round_trips_each_supported_packaging_format(self) -> None:
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with patch.object(self.backup_service, "_run_7z_command", side_effect=self._fake_7z_command):
                for packaging in ("tar.zst", "zip", "tar.gz", "7z"):
                    with self.subTest(packaging=packaging):
                        artifact = self.backup_service.export_bundle_to_file(packaging=packaging)
                        workspace = artifact.cleanup_root
                        try:
                            self.assertTrue(artifact.path.is_file())
                            result = self.backup_service.import_bundle(artifact.path.read_bytes())
                            self.assertTrue(result["ok"])
                            self.assertEqual(result["packaging"], packaging)
                        finally:
                            artifact.cleanup()
                        self.assertFalse(workspace.exists())

    @contextmanager
    def _debug_selection_fixture_unchanged(self):
        before = {
            path: path.read_bytes()
            for path in self.temp_dir.rglob("*")
            if path.is_file()
        }
        workspaces = []
        real_mkdtemp = tempfile.mkdtemp

        def record_workspace(*args, **kwargs):
            result = real_mkdtemp(*args, **kwargs)
            workspaces.append(Path(result))
            return result

        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False),
            patch("history_service.system_backup.tempfile.mkdtemp", side_effect=record_workspace),
        ):
            try:
                yield
            finally:
                self.assertEqual(
                    {path: path.read_bytes() for path in self.temp_dir.rglob("*") if path.is_file()},
                    before,
                )
                self.assertEqual([path for path in workspaces if path.exists()], [])

    def _assert_config_only_debug_archive(self, artifact, *, scrub):
        source_paths = {
            CONFIG_FILE_KEY: str(self.config_path),
            RUNTIME_OVERRIDES_FILE_KEY: str(self.runtime_overrides_path),
            PROFILE_FILE_KEY: str(self.profile_path),
            MAPPING_FILE_KEY: str(self.mapping_path),
            SAS_FABRIC_ALIAS_FILE_KEY: str(self.temp_dir / "sas_fabric_aliases.json"),
            SLOT_DETAIL_FILE_KEY: str(self.slot_detail_path),
            HISTORY_DB_KEY: str(self.history_db_path),
            SSH_KEYS_KEY: str(self.ssh_dir),
            TLS_TRUST_KEY: str(self.tls_dir),
            KNOWN_HOSTS_KEY: str(self.known_hosts_path),
            system_backup_module.DEBUG_STATE_KEY: None,
            DEBUG_README_KEY: None,
        }
        with zipfile.ZipFile(artifact.path) as archive:
            self.assertEqual(sorted(archive.namelist()), ["config/config.yaml", "manifest.json"])
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest, artifact.manifest)
            content = archive.read("config/config.yaml")
        expected_config = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
        if scrub:
            expected_config = DebugScrubber().scrub_payload(expected_config)
        self.assertEqual(yaml.safe_load(content), expected_config)
        self.assertEqual(manifest["format"], DEBUG_BUNDLE_FORMAT)
        self.assertEqual(manifest["packaging"], "zip")
        for flag in ("scrub_sensitive", "scrub_secrets", "scrub_disk_identifiers"):
            self.assertEqual(manifest[flag], scrub)
        self.assertEqual(manifest["groups"], [
            {
                "key": key,
                "label": metadata["label"],
                "archive_root": metadata["archive_root"],
                "source_path": source_paths[key],
                "selected": key == CONFIG_FILE_KEY,
                "present": key == CONFIG_FILE_KEY,
                "sensitive": bool(metadata["sensitive"]),
                "restore_mode": metadata["restore_mode"],
            }
            for key, metadata in BACKUP_GROUP_METADATA.items()
            if "debug" in metadata["bundle_types"]
        ])
        self.assertEqual(manifest["files"], [{
            "key": CONFIG_FILE_KEY,
            "group_key": CONFIG_FILE_KEY,
            "archive_path": "config/config.yaml",
            "source_path": str(self.config_path),
            "size_bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        }])

    def test_debug_config_only_ignores_excluded_malformed_json(self) -> None:
        paths = (self.mapping_path, self.temp_dir / "sas_fabric_aliases.json", self.slot_detail_path)
        for path in paths:
            original = path.read_bytes() if path.exists() else None
            try:
                path.write_bytes(b'{"unfinished":')
                for scrub in (True, False):
                    with self.subTest(source=path.name, scrub=scrub), self._debug_selection_fixture_unchanged():
                        artifact = self.backup_service.export_debug_bundle_to_file(
                            packaging="zip", included_paths=[CONFIG_FILE_KEY],
                            scrub_secrets=scrub, scrub_disk_identifiers=scrub,
                        )
                        try:
                            self._assert_config_only_debug_archive(artifact, scrub=scrub)
                        finally:
                            artifact.cleanup()
            finally:
                if original is None:
                    path.unlink()
                else:
                    path.write_bytes(original)

    def test_debug_config_only_skips_excluded_materialization(self) -> None:
        excluded = {self.mapping_path, self.temp_dir / "sas_fabric_aliases.json", self.slot_detail_path}
        for path in excluded:
            path.write_bytes(b'{"unfinished":')
        real_open = Path.open
        opened = []

        def record_open(path, *args, **kwargs):
            opened.append(path)
            return real_open(path, *args, **kwargs)

        for scrub in (True, False):
            with self.subTest(scrub=scrub), self._debug_selection_fixture_unchanged(), ExitStack() as stack:
                spies = [stack.enter_context(patch.object(self.backup_service, name, wraps=getattr(self.backup_service, name)))
                         for name in (
                             "_read_scrubbed_json_file", "_build_debug_state_bytes", "_build_debug_readme_bytes",
                             "_build_history_snapshot_to_directory", "_build_segmented_history_snapshot_to_directory",
                             "_build_scrubbed_history_snapshot_file",
                         )]
                counts = stack.enter_context(patch.object(self.store, "counts", wraps=self.store.counts))
                yaml_reader = stack.enter_context(patch.object(
                    self.backup_service, "_read_scrubbed_yaml_file", wraps=self.backup_service._read_scrubbed_yaml_file,
                ))
                with patch.object(Path, "open", record_open):
                    artifact = self.backup_service.export_debug_bundle_to_file(
                        packaging="zip", included_paths=[CONFIG_FILE_KEY],
                        scrub_secrets=scrub, scrub_disk_identifiers=scrub,
                    )
                try:
                    for spy in [*spies, counts]:
                        spy.assert_not_called()
                    self.assertEqual(len(yaml_reader.call_args_list), 1)
                    snapshot_path = yaml_reader.call_args_list[0].args[0]
                    self.assertNotEqual(snapshot_path, self.config_path)
                    self.assertTrue(snapshot_path in opened)
                    self.assertFalse(excluded.intersection(opened))
                    self._assert_config_only_debug_archive(artifact, scrub=scrub)
                finally:
                    artifact.cleanup()

    def test_debug_readme_only_skips_yaml_materialization(self) -> None:
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            self.backup_service.app_settings = get_settings()
        originals = {
            path: path.read_bytes()
            for path in (self.config_path, self.runtime_overrides_path, self.profile_path)
        }
        try:
            for path in originals:
                path.write_bytes(b"not: [valid")
            with self._debug_selection_fixture_unchanged(), patch.object(
                self.backup_service, "_read_scrubbed_yaml_file", wraps=self.backup_service._read_scrubbed_yaml_file,
            ) as reader:
                artifact = self.backup_service.export_debug_bundle_to_file(
                    packaging="zip", included_paths=[DEBUG_README_KEY],
                )
                try:
                    reader.assert_not_called()
                    with zipfile.ZipFile(artifact.path) as archive:
                        self.assertEqual(sorted(archive.namelist()), ["debug/README.txt", "manifest.json"])
                        self.assertIn(b"debug bundle", archive.read("debug/README.txt"))
                finally:
                    artifact.cleanup()
        finally:
            for path, content in originals.items():
                path.write_bytes(content)

    def test_debug_selected_malformed_json_still_rejected(self) -> None:
        for key, path in (
            (MAPPING_FILE_KEY, self.mapping_path),
            (SAS_FABRIC_ALIAS_FILE_KEY, self.temp_dir / "sas_fabric_aliases.json"),
            (SLOT_DETAIL_FILE_KEY, self.slot_detail_path),
        ):
            original = path.read_bytes() if path.exists() else None
            try:
                path.write_bytes(b'{"unfinished":')
                for scrub in (True, False):
                    with self.subTest(key=key, scrub=scrub), self._debug_selection_fixture_unchanged():
                        with self.assertRaises(json.JSONDecodeError):
                            self.backup_service.export_debug_bundle_to_file(
                                packaging="zip", included_paths=[key],
                                scrub_secrets=scrub, scrub_disk_identifiers=scrub,
                            )
            finally:
                if original is None:
                    path.unlink()
                else:
                    path.write_bytes(original)

    def test_debug_selected_json_is_read_and_archived(self) -> None:
        for key, path in (
            (MAPPING_FILE_KEY, self.mapping_path),
            (SAS_FABRIC_ALIAS_FILE_KEY, self.temp_dir / "sas_fabric_aliases.json"),
            (SLOT_DETAIL_FILE_KEY, self.slot_detail_path),
        ):
            path.write_bytes(b'{"version": 1}')
            for scrub in (True, False):
                with self.subTest(key=key, scrub=scrub), self._debug_selection_fixture_unchanged(), patch.object(
                    self.backup_service, "_read_scrubbed_json_file", wraps=self.backup_service._read_scrubbed_json_file,
                ) as reader:
                    artifact = self.backup_service.export_debug_bundle_to_file(
                        packaging="zip", included_paths=[key],
                        scrub_secrets=scrub, scrub_disk_identifiers=scrub,
                    )
                    try:
                        self.assertEqual(len(reader.call_args_list), 1)
                        snapshot_path = reader.call_args_list[0].args[0]
                        self.assertNotEqual(snapshot_path, path)
                        self.assertEqual(snapshot_path.read_bytes(), path.read_bytes())
                        member = BACKUP_GROUP_METADATA[key]["archive_root"]
                        with zipfile.ZipFile(artifact.path) as archive:
                            self.assertEqual(sorted(archive.namelist()), sorted([member, "manifest.json"]))
                            self.assertEqual(json.loads(archive.read(member)), {"version": 1})
                    finally:
                        artifact.cleanup()

    def test_debug_config_only_failure_cleanup_preserves_sources(self) -> None:
        cases: tuple[tuple[Any, str, dict[str, Any], str], ...] = (
            (system_backup_module, "MAX_ARCHIVE_MEMBER_COUNT", {"new": 1}, "too many members"),
            (system_backup_module, "MAX_STRUCTURED_YAML_MEMBER_BYTES", {"new": 1}, "size limit"),
            (system_backup_module, "MAX_ARCHIVE_MEMBER_BYTES", {"new": 1}, "expanded byte limit"),
            (system_backup_module, "MAX_ARCHIVE_EXPANDED_BYTES", {"new": 1}, "expanded byte limit"),
            (self.backup_service, "_build_archive_to_path", {"side_effect": ValueError("synthetic build failure")}, "synthetic build failure"),
            (self.backup_service, "_validate_export_archive", {"side_effect": ValueError("synthetic validation failure")}, "synthetic validation failure"),
        )
        for target, name, replacement, message in cases:
            for scrub in (True, False):
                with self.subTest(boundary=name, scrub=scrub), self._debug_selection_fixture_unchanged():
                    with patch.object(target, name, **replacement), self.assertRaisesRegex(ValueError, message):
                        self.backup_service.export_debug_bundle_to_file(
                            packaging="zip", included_paths=[CONFIG_FILE_KEY],
                            scrub_secrets=scrub, scrub_disk_identifiers=scrub,
                        )

    def test_debug_export_without_history_does_not_create_history_snapshot(self) -> None:
        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False),
            patch.object(
                self.store,
                "create_backup",
                side_effect=AssertionError("history snapshot must not be created"),
            ),
        ):
            get_settings.cache_clear()
            artifact = self.backup_service.export_debug_bundle_to_file(
                packaging="zip",
                included_paths=[CONFIG_FILE_KEY],
            )

        try:
            self.assertTrue(artifact.path.is_file())
        finally:
            artifact.cleanup()

    def test_file_import_stages_zip_and_tar_members_as_files(self) -> None:
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            for packaging in ("zip", "tar.gz", "tar.zst"):
                with self.subTest(packaging=packaging):
                    artifact = self.backup_service.export_bundle_to_file(
                        packaging=packaging,
                        included_paths=[MAPPING_FILE_KEY],
                    )
                    cleanup_root = None
                    try:
                        _manifest, extracted, _packaging, metadata = (
                            self.backup_service._read_archive_file(artifact.path)
                        )
                        cleanup_root = metadata.get("_cleanup_root")
                        self.assertTrue(extracted)
                        self.assertTrue(all(isinstance(value, Path) for value in extracted.values()))
                    finally:
                        self.backup_service._cleanup_extracted_archive(cleanup_root)
                        artifact.cleanup()

    def test_sixteen_mib_file_import_stays_below_eight_mib_python_heap(self) -> None:
        with sqlite3.connect(self.history_db_path) as connection:
            connection.execute("CREATE TABLE qa_synthetic_filler (payload BLOB NOT NULL)")
            connection.execute(
                "INSERT INTO qa_synthetic_filler(payload) VALUES (randomblob(?))",
                (16 * 1024 * 1024,),
            )
            connection.commit()
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            artifact = self.backup_service.export_bundle_to_file(
                packaging="zip",
                included_paths=[HISTORY_DB_KEY],
            )
            try:
                heap_probe.start()
                result = self.backup_service.import_bundle_from_file(artifact.path)
                _, peak_bytes = heap_probe.get_traced_memory()
                heap_probe.stop()
            finally:
                artifact.cleanup()

        self.assertTrue(result["restored_history_database"])
        self.assertLess(peak_bytes, 8 * 1024 * 1024)

    def test_outer_file_import_workspace_cleanup_failure_is_surfaced(self) -> None:
        archive_path = self.temp_dir / "synthetic.7z"
        archive_path.write_bytes(SEVEN_ZIP_SIGNATURE)
        workspace = self.temp_dir / "outer-import-workspace"

        with (
            patch("history_service.system_backup.tempfile.mkdtemp", return_value=str(workspace)),
            patch.object(
                self.backup_service,
                "_read_7z_archive",
                side_effect=ValueError("synthetic parse failure"),
            ),
            patch(
                "history_service.system_backup.shutil.rmtree",
                side_effect=OSError("synthetic cleanup failure"),
            ),
            self.assertRaisesRegex(RuntimeError, "workspace cleanup failed"),
        ):
            self.backup_service._read_archive_file(archive_path)

    def test_file_import_rejection_cleans_file_backed_workspace(self) -> None:
        workspace = self.temp_dir / "file-import-workspace"
        unrelated_workspace = Path(
            tempfile.mkdtemp(prefix="truenas-jbod-ui-file-import-")
        )
        archive_path = self.temp_dir / "corrupted.zip"
        archive_path.write_bytes(b"PK-corrupted")

        try:
            with (
                patch(
                    "history_service.system_backup.tempfile.mkdtemp",
                    return_value=str(workspace),
                ) as allocate_workspace,
                self.assertRaisesRegex(ValueError, "ZIP archive"),
            ):
                self.backup_service.import_bundle_from_file(archive_path)

            allocate_workspace.assert_called_once_with(
                prefix="truenas-jbod-ui-file-import-"
            )
            self.assertFalse(workspace.exists())
            self.assertTrue(unrelated_workspace.exists())
        finally:
            shutil.rmtree(unrelated_workspace)

    def test_file_backed_aes_decryption_heap_is_flat_from_two_to_thirty_two_mib(self) -> None:
        peaks: list[int] = []
        for size_mib in (2, 32):
            source_path = self.temp_dir / f"aes-source-{size_mib}.bin"
            encrypted_path = self.temp_dir / f"aes-encrypted-{size_mib}.bin"
            decrypted_path = self.temp_dir / f"aes-decrypted-{size_mib}.bin"
            with source_path.open("wb") as output:
                remaining = size_mib * 1024 * 1024
                while remaining:
                    chunk = os.urandom(min(1024 * 1024, remaining))
                    output.write(chunk)
                    remaining -= len(chunk)
            self.backup_service._encrypt_scheduled_archive(
                source_path,
                encrypted_path,
                "synthetic flat allocation passphrase",
            )

            heap_probe.start()
            self.backup_service._decrypt_scheduled_archive_to_file(
                encrypted_path,
                decrypted_path,
                "synthetic flat allocation passphrase",
            )
            _, peak_bytes = heap_probe.get_traced_memory()
            heap_probe.stop()
            peaks.append(peak_bytes)
            self.assertEqual(
                self.backup_service._extracted_member_sha256(source_path),
                self.backup_service._extracted_member_sha256(decrypted_path),
            )

        self.assertLess(max(peaks), 4 * 1024 * 1024)
        self.assertLess(abs(peaks[1] - peaks[0]), 1024 * 1024)

    def test_file_export_peak_python_memory_is_not_archive_sized(self) -> None:
        large_snapshot = self.temp_dir / "large-history.sqlite3"
        with large_snapshot.open("wb") as output:
            for _ in range(32):
                output.write(os.urandom(1024 * 1024))

        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False),
            patch.object(
                self.backup_service,
                "_build_history_snapshot_to_directory",
                return_value=large_snapshot,
            ),
        ):
            get_settings.cache_clear()
            heap_probe.start()
            artifact = self.backup_service.export_bundle_to_file(
                packaging="zip",
                included_paths=[HISTORY_DB_KEY],
            )
            _, peak_bytes = heap_probe.get_traced_memory()
            heap_probe.stop()

        try:
            self.assertTrue(artifact.path.is_file())
            self.assertLess(peak_bytes, 8 * 1024 * 1024)
        finally:
            artifact.cleanup()

    def test_file_export_cleans_workspace_when_packaging_fails(self) -> None:
        workspace = self.temp_dir / "failed-file-export"
        workspace.mkdir()

        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False),
            patch("history_service.system_backup.tempfile.mkdtemp", return_value=str(workspace)),
            patch.object(
                self.backup_service,
                "_build_archive_to_path",
                side_effect=ValueError("packaging failed"),
            ),
        ):
            get_settings.cache_clear()
            with self.assertRaisesRegex(ValueError, "packaging failed"):
                self.backup_service.export_bundle_to_file(
                    packaging="zip",
                    included_paths=[CONFIG_FILE_KEY],
                )

        self.assertFalse(workspace.exists())

    def test_file_export_rejects_oversized_output_and_cleans_workspace(self) -> None:
        workspace = self.temp_dir / "oversized-file-export"
        workspace.mkdir()

        def build_oversized_archive(
            members: list[BundleMember],
            manifest: dict[str, Any],
            packaging: str,
            output_path: Path,
            *,
            passphrase: str | None = None,
        ) -> None:
            with output_path.open("wb") as output:
                output.truncate(MAX_BACKUP_ARCHIVE_BYTES + 1)

        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False),
            patch("history_service.system_backup.tempfile.mkdtemp", return_value=str(workspace)),
            patch.object(
                self.backup_service,
                "_build_archive_to_path",
                side_effect=build_oversized_archive,
            ),
        ):
            get_settings.cache_clear()
            with self.assertRaisesRegex(ValueError, "archive exceeds"):
                self.backup_service.export_bundle_to_file(
                    packaging="zip",
                    included_paths=[CONFIG_FILE_KEY],
                )

        self.assertFalse(workspace.exists())

    def test_file_export_reserves_member_limit_for_manifest(self) -> None:
        members = [
            BundleMember(
                key=f"member-{index}",
                group_key=CONFIG_FILE_KEY,
                archive_path=f"config/member-{index}",
                source_path=None,
                present=True,
                content=b"",
            )
            for index in range(MAX_ARCHIVE_MEMBER_COUNT)
        ]

        with self.assertRaisesRegex(ValueError, "too many members"):
            self.backup_service._collect_file_specs(members)

    def test_file_export_accepts_restore_grade_history_database_size(self) -> None:
        history_size = 1_200 * 1024 * 1024
        companion_state_size = 64 * 1024 * 1024
        members = [
            BundleMember(
                key="history-db",
                group_key=HISTORY_DB_KEY,
                archive_path="history/history.sqlite3",
                source_path=str(self.temp_dir / "history.sqlite3"),
                present=True,
                content=None,
            ),
            BundleMember(
                key="companion-state",
                group_key=CONFIG_FILE_KEY,
                archive_path="config/state.bin",
                source_path=str(self.temp_dir / "state.bin"),
                present=True,
                content=None,
            ),
        ]

        with patch.object(
            type(self.backup_service),
            "_bundle_member_size_and_digest",
            side_effect=[
                (history_size, "a" * 64),
                (companion_state_size, "b" * 64),
            ],
        ):
            files = self.backup_service._collect_file_specs(members)

        self.assertEqual(
            [item["size_bytes"] for item in files],
            [history_size, companion_state_size],
        )

    def test_tar_file_export_counts_physical_pax_headers(self) -> None:
        members = [
            BundleMember(
                key=f"member-{index}",
                group_key=CONFIG_FILE_KEY,
                archive_path=f"config/{index:04d}-{'x' * 110}",
                source_path=None,
                present=True,
                content=b"",
            )
            for index in range(MAX_ARCHIVE_MEMBER_COUNT - 1)
        ]
        manifest = {"files": self.backup_service._collect_file_specs(members)}
        archive_path = self.temp_dir / "physical-member-boundary.tar.gz"

        with self.assertRaisesRegex(ValueError, "too many members"):
            self.backup_service._build_archive_to_path(
                members,
                manifest,
                "tar.gz",
                archive_path,
            )

    def test_file_export_rejects_incompatible_compression_ratio(self) -> None:
        compressible_snapshot = self.temp_dir / "compressible-history.sqlite3"
        with compressible_snapshot.open("wb") as output:
            output.truncate(4 * 1024 * 1024)

        with (
            patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False),
            patch.object(
                self.backup_service,
                "_build_history_snapshot_to_directory",
                return_value=compressible_snapshot,
            ),
        ):
            get_settings.cache_clear()
            with self.assertRaisesRegex(ValueError, "compression ratio"):
                self.backup_service.export_bundle_to_file(
                    packaging="zip",
                    included_paths=[HISTORY_DB_KEY],
                )

    def test_encrypted_backup_requires_correct_passphrase(self) -> None:
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with patch.object(self.backup_service, "_run_7z_command", side_effect=self._fake_7z_command):
                artifact = self.backup_service.export_bundle(
                    encrypt=True,
                    passphrase="topsecret",
                    packaging="7z",
                )

                self.assertTrue(artifact.filename.endswith(".7z"))
                self.assertTrue(artifact.content.startswith(SEVEN_ZIP_SIGNATURE))
                self.assertEqual(artifact.manifest["packaging"], "7z")

                with self.assertRaisesRegex(ValueError, "Check the passphrase"):
                    self.backup_service.import_bundle(artifact.content, passphrase="wrong-secret")
                with self.assertRaisesRegex(ValueError, "Enter its passphrase"):
                    self.backup_service.import_bundle(artifact.content)

                result = self.backup_service.import_bundle(artifact.content, passphrase="topsecret")

                self.assertTrue(result["encrypted"])
                self.assertEqual(result["packaging"], "7z")
                self.assertEqual(result["system_count"], 1)

    def test_encrypted_backup_keeps_passphrase_out_of_every_7z_argument(self) -> None:
        expected_passphrase = "synthetic portable passphrase   "
        observed_commands: list[tuple[list[str], str | None]] = []

        def fake_7z_command(
            args: list[str],
            *,
            cwd: Path | None = None,
            passphrase: str | None = None,
            timeout_seconds: float | None = None,
        ) -> subprocess.CompletedProcess[str]:
            del timeout_seconds
            self.assertFalse(any(expected_passphrase in arg for arg in args))
            observed_commands.append((list(args), passphrase))
            return self._fake_7z_command(
                args,
                cwd=cwd,
                passphrase=passphrase,
            )

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with patch.object(
                self.backup_service,
                "_run_7z_command",
                side_effect=fake_7z_command,
            ):
                artifact = self.backup_service.export_bundle(
                    encrypt=True,
                    passphrase=expected_passphrase,
                    packaging="7z",
                )
                result = self.backup_service.import_bundle(
                    artifact.content,
                    passphrase=expected_passphrase,
                )

        self.assertEqual(
            [args[0] for args, _ in observed_commands],
            ["a", "l", "l", "x", "x"],
        )
        extract_commands = [args for args, _ in observed_commands if args[0] == "x"]
        self.assertIn("manifest.json", extract_commands[0])
        self.assertNotIn("manifest.json", extract_commands[1])
        self.assertTrue(
            all(prompt_passphrase == expected_passphrase for _, prompt_passphrase in observed_commands)
        )
        self.assertTrue(result["encrypted"])

    def test_encrypted_backup_preserves_passphrase_whitespace_exactly(self) -> None:
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            padded_passphrase = "top secret   "
            with patch.object(self.backup_service, "_run_7z_command", side_effect=self._fake_7z_command):
                artifact = self.backup_service.export_bundle(
                    encrypt=True,
                    passphrase=padded_passphrase,
                    packaging="7z",
                )

                with self.assertRaisesRegex(ValueError, "Check the passphrase"):
                    self.backup_service.import_bundle(artifact.content, passphrase="top secret")

                result = self.backup_service.import_bundle(artifact.content, passphrase=padded_passphrase)

                self.assertTrue(result["encrypted"])
                self.assertEqual(result["packaging"], "7z")

    def test_locked_secret_paths_require_encryption(self) -> None:
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with self.assertRaisesRegex(ValueError, "Encrypted export is required"):
                self.backup_service.export_bundle(
                    included_paths=[
                        "config_file",
                        "profile_file",
                        "mapping_file",
                        "slot_detail_file",
                        "history_db",
                        SSH_KEYS_KEY,
                    ],
                )

    def test_encrypted_backup_round_trip_restores_locked_secret_paths(self) -> None:
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with patch.object(self.backup_service, "_run_7z_command", side_effect=self._fake_7z_command):
                artifact = self.backup_service.export_bundle(
                    encrypt=True,
                    passphrase="topsecret",
                    packaging="tar.zst",
                    included_paths=[
                        "config_file",
                        "profile_file",
                        "mapping_file",
                        "slot_detail_file",
                        "history_db",
                        SSH_KEYS_KEY,
                        TLS_TRUST_KEY,
                        KNOWN_HOSTS_KEY,
                    ],
                )

                group_entries = {entry["key"]: entry for entry in artifact.manifest.get("groups", [])}
                self.assertTrue(group_entries[SSH_KEYS_KEY]["selected"])
                self.assertTrue(group_entries[TLS_TRUST_KEY]["selected"])
                self.assertTrue(group_entries[KNOWN_HOSTS_KEY]["selected"])

                for file_path in self.ssh_dir.rglob("*"):
                    if file_path.is_file():
                        file_path.unlink()
                self.ssh_dir.rmdir()
                for file_path in self.tls_dir.rglob("*"):
                    if file_path.is_file():
                        file_path.unlink()
                self.tls_dir.rmdir()
                self.known_hosts_path.unlink()

                self.backup_service.import_bundle(artifact.content, passphrase="topsecret")

                self.assertEqual((self.ssh_dir / "id_truenas").read_text(encoding="utf-8"), "PRIVATE-KEY\n")
                self.assertEqual(
                    (self.tls_dir / "archive-core.pem").read_text(encoding="utf-8"),
                    "-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----\n",
                )
                self.assertEqual(
                    self.known_hosts_path.read_text(encoding="utf-8"),
                    "archive-core.local ssh-ed25519 AAAATEST\n",
                )

    def test_import_rejects_config_path_redirection_before_any_activation(self) -> None:
        original_config = self.config_path.read_bytes()
        original_mapping = self.mapping_path.read_bytes()
        redirected_mapping = self.temp_dir / "redirected" / "slot_mappings.json"
        imported_config = yaml.safe_load(original_config)
        imported_config["paths"]["mapping_file"] = str(redirected_mapping)
        bundle = self._build_selected_group_bundle(
            {
                CONFIG_FILE_KEY: yaml.safe_dump(imported_config, sort_keys=False).encode("utf-8"),
                MAPPING_FILE_KEY: b'{"version": 1, "slot_mappings": {}}',
            }
        )

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with patch("history_service.system_backup.os.replace", wraps=os.replace) as replace:
                with self.assertRaisesRegex(ValueError, "restore path|redirect"):
                    self.backup_service.import_bundle(bundle)

        replace.assert_not_called()
        self.assertEqual(self.config_path.read_bytes(), original_config)
        self.assertEqual(self.mapping_path.read_bytes(), original_mapping)
        self.assertFalse(redirected_mapping.exists())

    def test_import_rejects_runtime_override_path_redirection_before_any_activation(self) -> None:
        original_overrides = self.runtime_overrides_path.read_bytes()
        original_mapping = self.mapping_path.read_bytes()
        redirected_mapping = self.temp_dir / "redirected-overrides" / "slot_mappings.json"
        imported_overrides = yaml.safe_dump(
            {
                "app": {"source_bundle_cache_ttl_seconds": 321},
                "paths": {"mapping_file": str(redirected_mapping)},
            },
            sort_keys=False,
        ).encode("utf-8")
        bundle = self._build_selected_group_bundle(
            {
                RUNTIME_OVERRIDES_FILE_KEY: imported_overrides,
                MAPPING_FILE_KEY: b'{"version": 1, "slot_mappings": {}}',
            }
        )

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with patch("history_service.system_backup.os.replace", wraps=os.replace) as replace:
                with self.assertRaisesRegex(ValueError, "restore path|redirect"):
                    self.backup_service.import_bundle(bundle)

        replace.assert_not_called()
        self.assertEqual(self.runtime_overrides_path.read_bytes(), original_overrides)
        self.assertEqual(self.mapping_path.read_bytes(), original_mapping)
        self.assertFalse(redirected_mapping.exists())

    def test_import_rejects_directory_substitution_for_file_target_without_deleting_it(self) -> None:
        self.mapping_path.unlink()
        self.mapping_path.mkdir()
        sentinel = self.mapping_path / "preserve.txt"
        sentinel.write_bytes(b"PRESERVE")
        bundle = self._build_selected_group_bundle(
            {MAPPING_FILE_KEY: b'{"version": 1, "slot_mappings": {}}'}
        )

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with self.assertRaisesRegex(ValueError, "regular file"):
                self.backup_service.import_bundle(bundle)

        self.assertTrue(self.mapping_path.is_dir())
        self.assertEqual(sentinel.read_bytes(), b"PRESERVE")

    def test_import_rejects_file_substitution_for_directory_target_without_deleting_it(self) -> None:
        shutil.rmtree(self.ssh_dir)
        self.ssh_dir.write_bytes(b"PRESERVE")
        member = b"IMPORTED-KEY"
        archive_path = "config/ssh/id_imported"
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "packaging": "zip",
            "groups": [
                {
                    "key": SSH_KEYS_KEY,
                    "selected": True,
                    "present": True,
                    "restore_mode": "directory",
                }
            ],
            "files": [
                {
                    "key": "ssh-key",
                    "group_key": SSH_KEYS_KEY,
                    "archive_path": archive_path,
                    "size_bytes": len(member),
                    "sha256": hashlib.sha256(member).hexdigest(),
                }
            ],
        }
        bundle = self._build_zip_bundle(manifest, {archive_path: member})

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with self.assertRaisesRegex(ValueError, "directory"):
                self.backup_service.import_bundle(bundle)

        self.assertTrue(self.ssh_dir.is_file())
        self.assertEqual(self.ssh_dir.read_bytes(), b"PRESERVE")

    def test_import_rejects_symlinked_file_target_without_replacing_it(self) -> None:
        original_mapping = self.mapping_path.read_bytes()
        real_mapping = self.temp_dir / "real-slot-mappings.json"
        real_mapping.write_bytes(original_mapping)
        self.mapping_path.unlink()
        self.mapping_path.symlink_to(real_mapping)
        bundle = self._build_selected_group_bundle(
            {MAPPING_FILE_KEY: b'{"version": 1, "slot_mappings": {}}'}
        )

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with self.assertRaisesRegex(ValueError, "symlink"):
                self.backup_service.import_bundle(bundle)

        self.assertTrue(self.mapping_path.is_symlink())
        self.assertEqual(real_mapping.read_bytes(), original_mapping)

    def test_import_rejects_symlinked_directory_target_without_replacing_it(self) -> None:
        real_ssh_dir = self.temp_dir / "real-ssh"
        self.ssh_dir.rename(real_ssh_dir)
        self.ssh_dir.symlink_to(real_ssh_dir, target_is_directory=True)
        member = b"IMPORTED-KEY"
        archive_path = "config/ssh/id_imported"
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": BUNDLE_FORMAT,
            "packaging": "zip",
            "groups": [
                {
                    "key": SSH_KEYS_KEY,
                    "selected": True,
                    "present": True,
                    "restore_mode": "directory",
                }
            ],
            "files": [
                {
                    "key": "ssh-key",
                    "group_key": SSH_KEYS_KEY,
                    "archive_path": archive_path,
                    "size_bytes": len(member),
                    "sha256": hashlib.sha256(member).hexdigest(),
                }
            ],
        }
        bundle = self._build_zip_bundle(manifest, {archive_path: member})

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with self.assertRaisesRegex(ValueError, "symlink"):
                self.backup_service.import_bundle(bundle)

        self.assertTrue(self.ssh_dir.is_symlink())
        self.assertEqual((real_ssh_dir / "id_truenas").read_text(encoding="utf-8"), "PRIVATE-KEY\n")

    def test_import_rolls_back_all_live_state_when_final_validation_fails(self) -> None:
        def tree_bytes(root: Path) -> dict[str, bytes]:
            if not root.exists():
                return {}
            return {
                str(path.relative_to(root)): path.read_bytes()
                for path in sorted(root.rglob("*"))
                if path.is_file()
            }

        included_paths = [
            CONFIG_FILE_KEY,
            RUNTIME_OVERRIDES_FILE_KEY,
            PROFILE_FILE_KEY,
            MAPPING_FILE_KEY,
            SAS_FABRIC_ALIAS_FILE_KEY,
            SLOT_DETAIL_FILE_KEY,
            HISTORY_DB_KEY,
            SSH_KEYS_KEY,
            TLS_TRUST_KEY,
            KNOWN_HOSTS_KEY,
        ]
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with patch.object(self.backup_service, "_run_7z_command", side_effect=self._fake_7z_command):
                artifact = self.backup_service.export_bundle(
                    encrypt=True,
                    passphrase="topsecret",
                    packaging="7z",
                    included_paths=included_paths,
                )

                live_config = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
                live_config.setdefault("app", {})["refresh_interval_seconds"] = 999
                write_yaml(self.config_path, live_config)
                write_yaml(
                    self.runtime_overrides_path,
                    {"app": {"source_bundle_cache_ttl_seconds": 456}},
                )
                live_profiles = yaml.safe_load(self.profile_path.read_text(encoding="utf-8"))
                if not isinstance(live_profiles, dict):
                    raise AssertionError("Expected mapping-form profile fixture.")
                live_profile_entries = live_profiles.setdefault("profiles", [])
                live_profile_entries.append(
                    {
                        "id": "live-only-profile",
                        "label": "Live Only Profile",
                        "rows": 1,
                        "columns": 1,
                        "slot_layout": [[0]],
                    }
                )
                write_yaml(self.profile_path, live_profiles)
                sas_alias_path = self.temp_dir / "sas_fabric_aliases.json"
                self.mapping_path.write_text('{"slot_mappings": {}}\n', encoding="utf-8")
                sas_alias_path.write_text('{"sas_fabric_aliases": {}}\n', encoding="utf-8")
                self.slot_detail_path.write_text('{"slot_details": {}}\n', encoding="utf-8")
                (self.ssh_dir / "id_truenas").write_text("LIVE-PRIVATE-KEY\n", encoding="utf-8")
                (self.ssh_dir / "live-extra.pub").write_text("LIVE-PUBLIC-KEY\n", encoding="utf-8")
                (self.tls_dir / "archive-core.pem").write_text("LIVE-CERTIFICATE\n", encoding="utf-8")
                self.known_hosts_path.write_text("live-host ssh-ed25519 LIVEKEY\n", encoding="utf-8")
                self.store.insert_metric_samples(
                    [
                        MetricSample(
                            observed_at="2026-04-18T10:05:00+00:00",
                            system_id="archive-core",
                            system_label="Archive CORE",
                            enclosure_key="enc-a",
                            enclosure_id="enc-a",
                            enclosure_label="Front Shelf",
                            slot=0,
                            slot_label="00",
                            metric_name="temperature_c",
                            value_integer=37,
                            value_real=None,
                            device_name="da0",
                            serial="SERIAL-0",
                            model="Drive 0",
                            state="healthy",
                        )
                    ]
                )

                expected_files = {
                    self.config_path: self.config_path.read_bytes(),
                    self.runtime_overrides_path: self.runtime_overrides_path.read_bytes(),
                    self.profile_path: self.profile_path.read_bytes(),
                    self.mapping_path: self.mapping_path.read_bytes(),
                    sas_alias_path: sas_alias_path.read_bytes(),
                    self.slot_detail_path: self.slot_detail_path.read_bytes(),
                    self.known_hosts_path: self.known_hosts_path.read_bytes(),
                }
                expected_ssh = tree_bytes(self.ssh_dir)
                expected_tls = tree_bytes(self.tls_dir)
                expected_counts = self.store.counts()
                real_load_settings = self.backup_service._load_app_settings
                load_calls = 0

                def fail_after_history_activation():
                    nonlocal load_calls
                    load_calls += 1
                    if load_calls == 2:
                        raise RuntimeError("injected final validation failure")
                    return real_load_settings()

                with patch.object(
                    self.backup_service,
                    "_load_app_settings",
                    side_effect=fail_after_history_activation,
                ):
                    with self.assertRaisesRegex(RuntimeError, "injected final validation failure"):
                        self.backup_service.import_bundle(
                            artifact.content,
                            passphrase="topsecret",
                        )

                self.assertEqual(load_calls, 2)
                for path, expected_content in expected_files.items():
                    with self.subTest(path=path):
                        self.assertEqual(path.read_bytes(), expected_content)
                self.assertEqual(tree_bytes(self.ssh_dir), expected_ssh)
                self.assertEqual(tree_bytes(self.tls_dir), expected_tls)
                self.assertEqual(self.store.counts(), expected_counts)

    def test_directory_activation_failure_keeps_original_tree_intact(self) -> None:
        target_dir = self.temp_dir / "transaction-directory"
        target_dir.mkdir(parents=True, exist_ok=True)
        (target_dir / "original.key").write_bytes(b"ORIGINAL")
        transaction = _ImportActivationTransaction(
            {"first": b"FIRST", "second": b"SECOND"}
        )
        real_copy_file_exclusive = transaction._copy_file_exclusive

        def fail_second_copy(source, destination, *, owner, mode):
            if Path(destination).name == "second.key":
                raise OSError("injected staging write failure")
            return real_copy_file_exclusive(
                source,
                destination,
                owner=owner,
                mode=mode,
            )

        with self.assertRaisesRegex(OSError, "injected staging write failure"):
            with transaction:
                with patch.object(
                    transaction,
                    "_copy_file_exclusive",
                    side_effect=fail_second_copy,
                ):
                    transaction.activate_directory(
                        target_dir,
                        [("first", Path("first.key")), ("second", Path("second.key"))],
                    )

        self.assertEqual(
            {
                str(path.relative_to(target_dir)): path.read_bytes()
                for path in target_dir.rglob("*")
                if path.is_file()
            },
            {"original.key": b"ORIGINAL"},
        )

    def test_rollback_continues_after_failure_and_preserves_recovery_material(self) -> None:
        first_path = self.temp_dir / "first-live.txt"
        second_path = self.temp_dir / "second-live.txt"
        third_path = self.temp_dir / "third-live.txt"
        first_path.write_bytes(b"FIRST-ORIGINAL")
        second_path.write_bytes(b"SECOND-ORIGINAL")
        third_path.write_bytes(b"THIRD-ORIGINAL")
        transaction = _ImportActivationTransaction(
            {
                "first": b"FIRST-IMPORTED",
                "second": b"SECOND-IMPORTED",
                "third": b"THIRD-IMPORTED",
            }
        )
        transaction_root = transaction.root
        real_restore_target = transaction._restore_target
        attempted_paths: list[Path] = []

        def fail_two_restores(entry):
            attempted_paths.append(entry.target_path)
            if entry.target_path == third_path:
                raise OSError("injected third rollback failure")
            if entry.target_path == second_path:
                raise OSError("injected second rollback failure")
            return real_restore_target(entry)

        try:
            with self.assertRaisesRegex(RuntimeError, "rollback.*incomplete") as raised:
                with patch.object(
                    transaction,
                    "_restore_target",
                    side_effect=fail_two_restores,
                ):
                    with transaction:
                        transaction.activate_file(first_path, "first")
                        transaction.activate_file(second_path, "second")
                        transaction.activate_file(third_path, "third")
                        raise ValueError("original import failure")

            self.assertEqual(attempted_paths, [third_path, second_path, first_path])
            self.assertEqual(first_path.read_bytes(), b"FIRST-ORIGINAL")
            self.assertEqual(second_path.read_bytes(), b"SECOND-IMPORTED")
            self.assertEqual(third_path.read_bytes(), b"THIRD-IMPORTED")
            self.assertIsInstance(raised.exception.__cause__, ValueError)
            self.assertRegex(str(raised.exception.__cause__), "original import failure")
            self.assertIn("injected second rollback failure", str(raised.exception))
            self.assertIn("injected third rollback failure", str(raised.exception))
            self.assertTrue(transaction_root.exists())
        finally:
            shutil.rmtree(transaction_root, ignore_errors=True)

    def test_activation_rejects_file_then_parent_directory_target_collision(self) -> None:
        target_dir = self.temp_dir / "overlapping-target"
        target_dir.mkdir()
        nested_file = target_dir / "mapping.json"
        nested_file.write_bytes(b"ORIGINAL")
        transaction = _ImportActivationTransaction(
            {"file-member": b"IMPORTED-FILE", "directory-member": b"IMPORTED-DIRECTORY"}
        )

        with self.assertRaisesRegex(ValueError, "collides with another restore target"):
            with transaction:
                transaction.activate_file(nested_file, "file-member")
                transaction.activate_directory(
                    target_dir,
                    [("directory-member", Path("key.pem"))],
                )

        self.assertEqual(nested_file.read_bytes(), b"ORIGINAL")
        self.assertEqual(sorted(path.name for path in target_dir.iterdir()), ["mapping.json"])

    def test_activation_rejects_directory_then_nested_file_target_collision(self) -> None:
        target_dir = self.temp_dir / "overlapping-target"
        target_dir.mkdir()
        original_file = target_dir / "original.key"
        original_file.write_bytes(b"ORIGINAL")
        transaction = _ImportActivationTransaction(
            {"directory-member": b"IMPORTED-DIRECTORY", "file-member": b"IMPORTED-FILE"}
        )

        with self.assertRaisesRegex(ValueError, "collides with another restore target"):
            with transaction:
                transaction.activate_directory(
                    target_dir,
                    [("directory-member", Path("key.pem"))],
                )
                transaction.activate_file(target_dir / "mapping.json", "file-member")

        self.assertEqual(original_file.read_bytes(), b"ORIGINAL")
        self.assertEqual(sorted(path.name for path in target_dir.iterdir()), ["original.key"])

    def test_config_path_redirection_to_history_is_rejected_before_history_activation(self) -> None:
        rollback_dir = self.temp_dir / "collision-history-snapshot"
        history_snapshot = self.store.create_backup(rollback_dir, retention_count=1)
        self.assertIsNotNone(history_snapshot)
        assert history_snapshot is not None
        imported_config = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
        imported_config["paths"]["mapping_file"] = str(self.history_db_path)
        bundle = self._build_selected_group_bundle(
            {
                CONFIG_FILE_KEY: yaml.safe_dump(imported_config, sort_keys=False).encode("utf-8"),
                MAPPING_FILE_KEY: b'{"version": 1, "slot_mappings": {}}',
                HISTORY_DB_KEY: history_snapshot.read_bytes(),
            }
        )

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with patch.object(
                self.store,
                "restore_validated_member",
                wraps=self.store.restore_validated_member,
            ) as restore:
                with self.assertRaisesRegex(ValueError, "redirected"):
                    self.backup_service.import_bundle(bundle)

        restore.assert_not_called()

    def test_config_path_redirection_to_unselected_history_is_rejected(self) -> None:
        imported_config = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
        imported_config["paths"]["mapping_file"] = str(self.history_db_path)
        bundle = self._build_selected_group_bundle(
            {
                CONFIG_FILE_KEY: yaml.safe_dump(imported_config, sort_keys=False).encode("utf-8"),
                MAPPING_FILE_KEY: b'{"version": 1, "slot_mappings": {}}',
            }
        )
        expected_counts = self.store.counts()

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            with self.assertRaisesRegex(ValueError, "redirected"):
                self.backup_service.import_bundle(bundle)

        self.assertEqual(self.store.counts(), expected_counts)

    def test_symlinked_history_target_is_rejected_before_snapshot_or_activation(self) -> None:
        source_dir = self.temp_dir / "symlink-history-source"
        source_path = self.store.create_backup(source_dir, retention_count=1)
        self.assertIsNotNone(source_path)
        assert source_path is not None
        real_path = self.temp_dir / "real-history.sqlite3"
        shutil.copyfile(source_path, real_path)
        symlink_path = self.temp_dir / "symlink-history.sqlite3"
        symlink_path.symlink_to(real_path)
        with self.assertRaisesRegex(ValueError, "symlink"):
            HistoryStore(str(symlink_path))
        self.assertTrue(symlink_path.is_symlink())

    def test_missing_file_under_symlinked_parent_is_rejected(self) -> None:
        real_parent = self.temp_dir / "real-parent"
        real_parent.mkdir()
        symlinked_parent = self.temp_dir / "symlinked-parent"
        symlinked_parent.symlink_to(real_parent, target_is_directory=True)
        transaction = _ImportActivationTransaction({"member": b"IMPORTED"})

        with self.assertRaisesRegex(ValueError, "symlink"):
            with transaction:
                transaction.activate_file(symlinked_parent / "missing.txt", "member")

        self.assertEqual(list(real_parent.iterdir()), [])

    def test_missing_file_activation_keeps_descriptor_through_owner_mode_and_fsync(self) -> None:
        target_path = self.temp_dir / "missing-target.txt"
        transaction = _ImportActivationTransaction({"member": b"IMPORTED"})
        real_fchown = os.fchown
        real_fchmod = os.fchmod
        real_fsync = os.fsync
        events: list[tuple[str, int]] = []

        def record_fchown(descriptor: int, uid: int, gid: int) -> None:
            events.append(("fchown", descriptor))
            real_fchown(descriptor, uid, gid)

        def record_fchmod(descriptor: int, mode: int) -> None:
            events.append(("fchmod", descriptor))
            real_fchmod(descriptor, mode)

        def record_fsync(descriptor: int) -> None:
            if [name for name, _event_descriptor in events] == ["fchown", "fchmod"]:
                events.append(("fsync", descriptor))
            real_fsync(descriptor)

        with transaction:
            with (
                patch("history_service.system_backup.os.fchown", side_effect=record_fchown),
                patch("history_service.system_backup.os.fchmod", side_effect=record_fchmod),
                patch("history_service.system_backup.os.fsync", side_effect=record_fsync),
                patch.object(
                    transaction,
                    "_fsync_file",
                    side_effect=PermissionError("synthetic path access lost after chown"),
                ),
            ):
                transaction.activate_file(target_path, "member")
            transaction.commit()

        self.assertEqual(target_path.read_bytes(), b"IMPORTED")
        self.assertEqual(target_path.stat().st_mode & 0o777, 0o660)
        self.assertEqual([name for name, _descriptor in events], ["fchown", "fchmod", "fsync"])
        self.assertEqual(len({descriptor for _name, descriptor in events}), 1)
        self.assertEqual(list(self.temp_dir.glob(".missing-target.txt.restore-*")), [])

    def test_directory_activation_does_not_reopen_owned_member_files(self) -> None:
        target_dir = self.temp_dir / "missing-directory-target"
        transaction = _ImportActivationTransaction({"member": b"IMPORTED"})

        with transaction:
            with patch.object(
                transaction,
                "_fsync_file",
                side_effect=PermissionError("synthetic path access lost after chown"),
            ) as fsync_file:
                transaction.activate_directory(
                    target_dir,
                    [("member", Path("private/key"))],
                )
            transaction.commit()

        restored = target_dir / "private/key"
        self.assertEqual(restored.read_bytes(), b"IMPORTED")
        self.assertEqual(restored.stat().st_mode & 0o777, 0o660)
        fsync_file.assert_not_called()

    def test_segmented_hot_staging_keeps_descriptor_through_metadata_and_fsync(self) -> None:
        target_path = self.temp_dir / "missing-hot.sqlite3"
        staged_path = self.temp_dir / ".missing-hot.sqlite3.restore-synthetic"
        transaction = _ImportActivationTransaction({"hot": b"HOT"})
        entry = transaction._record_target(target_path, expected_kind="file")

        try:
            with patch.object(
                transaction,
                "_fsync_file",
                side_effect=PermissionError("synthetic path access lost after chown"),
            ) as fsync_file:
                transaction._stage_segmented_hot(
                    staged_path,
                    source_path=transaction._staged_member("hot"),
                    target_path=target_path,
                    entry=entry,
                )

            self.assertEqual(staged_path.read_bytes(), b"HOT")
            self.assertEqual(staged_path.stat().st_mode & 0o777, 0o660)
            fsync_file.assert_not_called()
        finally:
            transaction._cleanup_sibling_artifacts()
            transaction._cleanup_root()

    def test_segmented_hot_staging_does_not_claim_an_exclusive_open_race_loser(self) -> None:
        target_path = self.temp_dir / "missing-hot.sqlite3"
        staged_path = self.temp_dir / ".missing-hot.sqlite3.restore-synthetic"
        transaction = _ImportActivationTransaction({"hot": b"HOT"})
        entry = transaction._record_target(target_path, expected_kind="file")
        real_copy_file_exclusive = transaction._copy_file_exclusive

        def create_contender_before_exclusive_open(source, destination, *, owner, mode):
            Path(destination).write_bytes(b"UNOWNED-RACER")
            return real_copy_file_exclusive(
                source,
                destination,
                owner=owner,
                mode=mode,
            )

        try:
            with patch.object(
                transaction,
                "_copy_file_exclusive",
                side_effect=create_contender_before_exclusive_open,
            ):
                with self.assertRaises(FileExistsError):
                    transaction._stage_segmented_hot(
                        staged_path,
                        source_path=transaction._staged_member("hot"),
                        target_path=target_path,
                        entry=entry,
                    )

            self.assertEqual(transaction._cleanup_sibling_artifacts(), [])
            self.assertEqual(staged_path.read_bytes(), b"UNOWNED-RACER")
        finally:
            transaction._cleanup_root()

    def test_segmented_hot_staging_failure_before_registration_removes_its_own_file(self) -> None:
        target_path = self.temp_dir / "existing-hot.sqlite3"
        target_path.write_bytes(b"LIVE-HOT")
        real_fsync = os.fsync

        def partial_copy(source_handle, target_handle, *args, **kwargs):
            target_handle.write(b"PART")
            target_handle.flush()
            raise OSError("synthetic partial copy failure")

        def fail_file_fsync(descriptor):
            if stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise OSError("synthetic file fsync failure")
            return real_fsync(descriptor)

        cases = {
            "missing-source": (None, FileNotFoundError),
            "partial-copy": (
                lambda: patch.object(
                    system_backup_module.shutil,
                    "copyfileobj",
                    side_effect=partial_copy,
                ),
                OSError,
            ),
            "chmod": (
                lambda: patch.object(
                    system_backup_module.os,
                    "fchmod",
                    side_effect=PermissionError("synthetic chmod failure"),
                ),
                PermissionError,
            ),
            "file-fsync": (
                lambda: patch.object(
                    system_backup_module.os,
                    "fsync",
                    side_effect=fail_file_fsync,
                ),
                OSError,
            ),
        }
        for name, (make_patch, expected_error) in cases.items():
            with self.subTest(failure=name):
                staged_path = self.temp_dir / f".existing-hot.sqlite3.restore-{name}"
                transaction = _ImportActivationTransaction({"hot": b"HOT"})
                try:
                    entry = transaction._record_target(target_path, expected_kind="file")
                    source_path = transaction._staged_member("hot")
                    if make_patch is None:
                        source_path.unlink()
                    with make_patch() if make_patch is not None else ExitStack():
                        with self.assertRaises(expected_error):
                            transaction._stage_segmented_hot(
                                staged_path,
                                source_path=source_path,
                                target_path=target_path,
                                entry=entry,
                            )

                    self.assertFalse(os.path.lexists(staged_path))
                    self.assertEqual(transaction._sibling_artifacts, {})
                    self.assertEqual(transaction._cleanup_sibling_artifacts(), [])
                    self.assertEqual(target_path.read_bytes(), b"LIVE-HOT")
                    if make_patch is not None:
                        self.assertEqual(source_path.read_bytes(), b"HOT")
                finally:
                    if os.path.lexists(staged_path):
                        staged_path.unlink()
                    transaction._cleanup_root()

    def test_segmented_hot_staging_failure_keeps_a_replaced_staging_path(self) -> None:
        target_path = self.temp_dir / "missing-hot.sqlite3"
        staged_path = self.temp_dir / ".missing-hot.sqlite3.restore-synthetic"
        transaction = _ImportActivationTransaction({"hot": b"HOT"})
        entry = transaction._record_target(target_path, expected_kind="file")

        def replace_then_fail(source_handle, target_handle, *args, **kwargs):
            staged_path.unlink()
            staged_path.write_bytes(b"UNOWNED-REPLACEMENT")
            raise OSError("synthetic copy failure after replacement")

        try:
            with patch.object(
                system_backup_module.shutil,
                "copyfileobj",
                side_effect=replace_then_fail,
            ):
                with self.assertRaisesRegex(OSError, "after replacement"):
                    transaction._stage_segmented_hot(
                        staged_path,
                        source_path=transaction._staged_member("hot"),
                        target_path=target_path,
                        entry=entry,
                    )

            self.assertEqual(staged_path.read_bytes(), b"UNOWNED-REPLACEMENT")
            self.assertEqual(transaction._sibling_artifacts, {})
            self.assertEqual(transaction._cleanup_sibling_artifacts(), [])
            self.assertEqual(staged_path.read_bytes(), b"UNOWNED-REPLACEMENT")
            self.assertFalse(os.path.lexists(target_path))
        finally:
            if os.path.lexists(staged_path):
                staged_path.unlink()
            transaction._cleanup_root()

    def test_segmented_hot_staging_failure_after_registration_uses_registered_cleanup(self) -> None:
        target_path = self.temp_dir / "missing-hot.sqlite3"
        staged_path = self.temp_dir / ".missing-hot.sqlite3.restore-synthetic"
        transaction = _ImportActivationTransaction({"hot": b"HOT"})
        entry = transaction._record_target(target_path, expected_kind="file")

        try:
            with patch.object(
                transaction,
                "_fsync_directory",
                side_effect=OSError("synthetic directory fsync failure"),
            ):
                with self.assertRaisesRegex(OSError, "directory fsync"):
                    transaction._stage_segmented_hot(
                        staged_path,
                        source_path=transaction._staged_member("hot"),
                        target_path=target_path,
                        entry=entry,
                    )

            self.assertEqual(staged_path.read_bytes(), b"HOT")
            self.assertEqual(transaction._sibling_artifacts, {staged_path: "file"})
            self.assertEqual(transaction._cleanup_sibling_artifacts(), [])
            self.assertFalse(os.path.lexists(staged_path))
            self.assertFalse(os.path.lexists(target_path))
        finally:
            if os.path.lexists(staged_path):
                staged_path.unlink()
            transaction._cleanup_root()

    def test_segmented_directory_staging_does_not_reopen_owned_member_files(self) -> None:
        target_dir = self.temp_dir / "missing-segments"
        staged_dir = self.temp_dir / ".missing-segments.restore-synthetic"
        transaction = _ImportActivationTransaction({"segment": b"SEGMENT"})
        entry = transaction._record_target(target_dir, expected_kind="directory")

        try:
            with patch.object(
                transaction,
                "_fsync_file",
                side_effect=PermissionError("synthetic path access lost after chown"),
            ) as fsync_file:
                transaction._stage_segmented_directory(
                    staged_dir,
                    target_dir=target_dir,
                    entry=entry,
                    members=[("segment", Path("segment.sqlite3"))],
                )

            restored = staged_dir / "segment.sqlite3"
            self.assertEqual(restored.read_bytes(), b"SEGMENT")
            self.assertEqual(restored.stat().st_mode & 0o777, SEGMENT_FILE_MODE)
            fsync_file.assert_not_called()
        finally:
            transaction._cleanup_sibling_artifacts()
            transaction._cleanup_root()

    def test_history_rollback_uses_store_snapshot_and_clears_sidecars(self) -> None:
        imported_source_dir = self.temp_dir / "imported-history-source"
        imported_source = self.store.create_backup(imported_source_dir, retention_count=1)
        self.assertIsNotNone(imported_source)
        assert imported_source is not None
        expected_counts = self.store.counts()
        transaction = _ImportActivationTransaction({"history": imported_source.read_bytes()})

        # The rollback snapshot is written by the store's private snapshot
        # writer, which counts its over-long timestamps before publication.
        with patch.object(
            self.store,
            "_create_rollback_snapshot",
            wraps=self.store._create_rollback_snapshot,
        ) as snapshot:
            with patch.object(
                self.store,
                "restore_validated_member",
                wraps=self.store.restore_validated_member,
            ) as restore:
                with patch.object(
                    self.store,
                    "_restore_rollback_snapshot",
                    wraps=self.store._restore_rollback_snapshot,
                ) as rollback_restore:
                    with self.assertRaisesRegex(RuntimeError, "late failure"):
                        with transaction:
                            transaction.activate_history(self.store, "history")
                            Path(f"{self.history_db_path}-wal").write_bytes(b"stale-wal")
                            Path(f"{self.history_db_path}-shm").write_bytes(b"stale-shm")
                            raise RuntimeError("late failure")

        self.assertEqual(snapshot.call_count, 1)
        # The incoming member goes through the validated-member restore
        # (#1422); the rollback restores the store's own snapshot through the
        # private path (#1292).
        self.assertEqual(restore.call_count, 1)
        self.assertEqual(rollback_restore.call_count, 1)
        self.assertEqual(self.store.counts(), expected_counts)
        self.assertFalse(Path(f"{self.history_db_path}-wal").exists())
        self.assertFalse(Path(f"{self.history_db_path}-shm").exists())

    def test_history_snapshot_fsyncs_rollback_directory_hierarchy(self) -> None:
        imported_source_dir = self.temp_dir / "durable-history-source"
        imported_source = self.store.create_backup(imported_source_dir, retention_count=1)
        self.assertIsNotNone(imported_source)
        assert imported_source is not None
        transaction = _ImportActivationTransaction({"history": imported_source.read_bytes()})
        real_fsync_directory = transaction._fsync_directory
        fsynced_paths: list[Path] = []

        def record_directory_fsync(path: Path) -> None:
            fsynced_paths.append(path)
            real_fsync_directory(path)

        with patch.object(transaction, "_fsync_directory", side_effect=record_directory_fsync):
            with transaction:
                transaction.activate_history(self.store, "history")
                transaction.commit()

        self.assertIn(transaction.rollback_root, fsynced_paths)

    def test_directory_open_fsync_failure_fails_activation_and_restores_original(self) -> None:
        target_path = self.temp_dir / "fsync-live.txt"
        target_path.write_bytes(b"ORIGINAL")
        transaction = _ImportActivationTransaction({"member": b"IMPORTED"})
        real_open = os.open
        failed = False

        def fail_first_target_directory_open(path, flags, *args, **kwargs):
            nonlocal failed
            if Path(path) == target_path.parent and not failed:
                failed = True
                raise OSError("injected directory open failure")
            return real_open(path, flags, *args, **kwargs)

        with patch("history_service.system_backup.os.open", side_effect=fail_first_target_directory_open):
            with self.assertRaisesRegex(OSError, "injected directory open failure"):
                with transaction:
                    transaction.activate_file(target_path, "member")

        self.assertTrue(failed)
        self.assertEqual(target_path.read_bytes(), b"ORIGINAL")

    def test_directory_staging_fsyncs_nested_hierarchy_before_publication(self) -> None:
        target_dir = self.temp_dir / "durable-directory"
        transaction = _ImportActivationTransaction({"member": b"KEY"})
        real_fsync_directory = transaction._fsync_directory
        fsynced_names: list[str] = []

        def record_directory_fsync(path: Path) -> None:
            fsynced_names.append(path.name)
            real_fsync_directory(path)

        with patch.object(transaction, "_fsync_directory", side_effect=record_directory_fsync):
            with transaction:
                transaction.activate_directory(
                    target_dir,
                    [("member", Path("nested/deeper/id_key"))],
                )
                transaction.commit()

        self.assertIn("deeper", fsynced_names)
        self.assertIn("nested", fsynced_names)
        self.assertTrue(any(name.startswith(f".{target_dir.name}.restore-") for name in fsynced_names))

    def test_rollback_removes_created_parent_hierarchy_and_sibling_artifacts(self) -> None:
        hierarchy_root = self.temp_dir / "new-parent"
        target_path = hierarchy_root / "nested" / "live.txt"
        transaction = _ImportActivationTransaction({"member": b"IMPORTED"})

        with self.assertRaisesRegex(RuntimeError, "late activation failure"):
            with transaction:
                transaction.activate_file(target_path, "member")
                raise RuntimeError("late activation failure")

        self.assertFalse(hierarchy_root.exists())
        self.assertEqual(list(self.temp_dir.rglob("*.restore-*")), [])
        self.assertEqual(list(self.temp_dir.rglob("*.previous-*")), [])

    def test_parent_ownership_failure_removes_created_parent_hierarchy(self) -> None:
        hierarchy_root = self.temp_dir / "ownership-failure-parent"
        target_path = hierarchy_root / "nested" / "live.txt"
        transaction = _ImportActivationTransaction({"member": b"IMPORTED"})

        with (
            patch(
                "history_service.system_backup.os.chown",
                side_effect=PermissionError("injected ownership failure"),
            ),
            self.assertRaisesRegex(PermissionError, "injected ownership failure"),
        ):
            with transaction:
                transaction.activate_file(target_path, "member")

        self.assertFalse(hierarchy_root.exists())

    def test_file_staging_descriptor_failure_removes_sibling_artifact(self) -> None:
        target_path = self.temp_dir / "descriptor-live.txt"
        target_path.write_bytes(b"ORIGINAL")
        transaction = _ImportActivationTransaction({"member": b"IMPORTED"})
        real_close = os.close
        failed = False

        def fail_first_close(descriptor: int) -> None:
            nonlocal failed
            real_close(descriptor)
            if not failed:
                failed = True
                raise OSError("injected descriptor close failure")

        with patch("history_service.system_backup.os.close", side_effect=fail_first_close):
            with self.assertRaisesRegex(OSError, "injected descriptor close failure"):
                with transaction:
                    transaction.activate_file(target_path, "member")

        self.assertTrue(failed)
        self.assertEqual(target_path.read_bytes(), b"ORIGINAL")
        self.assertEqual(list(self.temp_dir.glob(".descriptor-live.txt.restore-*")), [])

    def test_activation_preserves_modes_for_existing_file_and_directory_entries(self) -> None:
        file_target = self.temp_dir / "mode-file.txt"
        file_target.write_bytes(b"ORIGINAL")
        file_target.chmod(0o640)
        directory_target = self.temp_dir / "mode-directory"
        nested_target = directory_target / "nested"
        nested_target.mkdir(parents=True)
        directory_target.chmod(0o750)
        nested_target.chmod(0o710)
        existing_key = nested_target / "id_key"
        existing_key.write_bytes(b"ORIGINAL-KEY")
        existing_key.chmod(0o600)
        transaction = _ImportActivationTransaction(
            {"file": b"IMPORTED", "key": b"IMPORTED-KEY"}
        )

        with transaction:
            transaction.activate_file(file_target, "file")
            transaction.activate_directory(
                directory_target,
                [("key", Path("nested/id_key"))],
            )
            transaction.commit()

        self.assertEqual(file_target.stat().st_mode & 0o777, 0o640)
        self.assertEqual(directory_target.stat().st_mode & 0o777, 0o750)
        self.assertEqual(nested_target.stat().st_mode & 0o777, 0o710)
        self.assertEqual(existing_key.stat().st_mode & 0o777, 0o600)

    def test_activation_reapplies_existing_file_and_directory_ownership(self) -> None:
        file_target = self.temp_dir / "owner-file.txt"
        file_target.write_bytes(b"ORIGINAL")
        directory_target = self.temp_dir / "owner-directory"
        nested_target = directory_target / "nested"
        nested_target.mkdir(parents=True)
        existing_key = nested_target / "id_key"
        existing_key.write_bytes(b"ORIGINAL-KEY")
        expected_owner = (file_target.stat().st_uid, file_target.stat().st_gid)
        transaction = _ImportActivationTransaction(
            {"file": b"IMPORTED", "key": b"IMPORTED-KEY"}
        )

        with (
            patch("history_service.system_backup.os.chown") as chown,
            patch("history_service.system_backup.os.fchown") as fchown,
        ):
            with transaction:
                transaction.activate_file(file_target, "file")
                transaction.activate_directory(
                    directory_target,
                    [("key", Path("nested/id_key"))],
                )
                transaction.commit()

        self.assertEqual(len(chown.call_args_list), 2)
        self.assertEqual(len(fchown.call_args_list), 2)
        self.assertTrue(
            all(call.args[1:] == expected_owner for call in fchown.call_args_list)
        )
        self.assertTrue(
            all(
                call.args[1:] == expected_owner
                and call.kwargs == {"follow_symlinks": False}
                for call in chown.call_args_list
            )
        )

    def test_activation_applies_shared_group_modes_to_missing_targets(self) -> None:
        file_target = self.temp_dir / "missing-file.txt"
        directory_target = self.temp_dir / "missing-directory"
        transaction = _ImportActivationTransaction(
            {"file": b"IMPORTED", "key": b"IMPORTED-KEY"}
        )

        with transaction:
            transaction.activate_file(file_target, "file")
            transaction.activate_directory(
                directory_target,
                [("key", Path("nested/id_key"))],
            )
            transaction.commit()

        self.assertEqual(file_target.stat().st_mode & 0o777, 0o660)
        self.assertEqual(directory_target.stat().st_mode & 0o777, 0o770)
        self.assertEqual((directory_target / "nested").stat().st_mode & 0o777, 0o770)
        self.assertEqual((directory_target / "nested/id_key").stat().st_mode & 0o777, 0o660)

    def test_activation_inherits_parent_ownership_for_missing_targets(self) -> None:
        file_target = self.temp_dir / "missing-owner-file.txt"
        directory_target = self.temp_dir / "missing-owner-directory"
        expected_owner = (self.temp_dir.stat().st_uid, self.temp_dir.stat().st_gid)
        transaction = _ImportActivationTransaction(
            {"file": b"IMPORTED", "key": b"IMPORTED-KEY"}
        )

        with (
            patch("history_service.system_backup.os.chown") as chown,
            patch("history_service.system_backup.os.fchown") as fchown,
        ):
            with transaction:
                transaction.activate_file(file_target, "file")
                transaction.activate_directory(
                    directory_target,
                    [("key", Path("nested/id_key"))],
                )
                transaction.commit()

        self.assertEqual(len(chown.call_args_list), 2)
        self.assertEqual(len(fchown.call_args_list), 2)
        self.assertTrue(
            all(call.args[1:] == expected_owner for call in fchown.call_args_list)
        )
        self.assertTrue(
            all(
                call.args[1:] == expected_owner
                and call.kwargs == {"follow_symlinks": False}
                for call in chown.call_args_list
            )
        )

    def test_activation_inherits_existing_root_owner_for_new_nested_entries(self) -> None:
        directory_target = self.temp_dir / "partial-owner-directory"
        directory_target.mkdir()
        expected_owner = (directory_target.stat().st_uid, directory_target.stat().st_gid)
        transaction = _ImportActivationTransaction({"key": b"IMPORTED-KEY"})

        with (
            patch("history_service.system_backup.os.chown") as chown,
            patch("history_service.system_backup.os.fchown") as fchown,
        ):
            with transaction:
                transaction.activate_directory(
                    directory_target,
                    [("key", Path("new/id_key"))],
                )
                transaction.commit()

        self.assertEqual(len(chown.call_args_list), 2)
        fchown.assert_called_once()
        self.assertEqual(fchown.call_args.args[1:], expected_owner)
        self.assertTrue(
            all(
                call.args[1:] == expected_owner
                and call.kwargs == {"follow_symlinks": False}
                for call in chown.call_args_list
            )
        )

    def test_activation_inherits_owner_for_created_parent_hierarchy(self) -> None:
        file_target = self.temp_dir / "new" / "nested" / "owner-file.txt"
        expected_owner = (self.temp_dir.stat().st_uid, self.temp_dir.stat().st_gid)
        transaction = _ImportActivationTransaction({"file": b"IMPORTED"})

        with (
            patch("history_service.system_backup.os.chown") as chown,
            patch("history_service.system_backup.os.fchown") as fchown,
        ):
            with transaction:
                transaction.activate_file(file_target, "file")
                transaction.commit()

        self.assertEqual(len(chown.call_args_list), 2)
        fchown.assert_called_once()
        self.assertEqual(fchown.call_args.args[1:], expected_owner)
        self.assertTrue(
            all(
                call.args[1:] == expected_owner
                and call.kwargs == {"follow_symlinks": False}
                for call in chown.call_args_list
            )
        )

    def test_debug_bundle_scrubs_config_and_identifier_fields(self) -> None:
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            artifact = self.backup_service.export_debug_bundle(
                packaging="zip",
                scrub_secrets=True,
                scrub_disk_identifiers=True,
            )

            self.assertEqual(artifact.manifest["format"], DEBUG_BUNDLE_FORMAT)
            self.assertTrue(artifact.filename.endswith(".zip"))

            with zipfile.ZipFile(io.BytesIO(artifact.content), mode="r") as archive:
                scrubbed_config = archive.read("config/config.yaml").decode("utf-8")
                scrubbed_mapping = archive.read("data/slot_mappings.json").decode("utf-8")
                debug_state = archive.read("debug/state.json").decode("utf-8")

            self.assertNotIn("API-KEY-1", scrubbed_config)
            self.assertNotIn("archive-core.local", scrubbed_config)
            self.assertNotIn("SERIAL-0", scrubbed_mapping)
            self.assertIn("REDACTED-API_KEY", scrubbed_config)
            self.assertIn("redacted-host-01.invalid", scrubbed_config)
            self.assertIn("selected_groups", debug_state)

    def test_debug_history_scrubbing_includes_metric_rollups(self) -> None:
        connection = sqlite3.connect(self.history_db_path)
        try:
            connection.execute(
                """
                INSERT INTO metric_rollups (
                    bucket_start, bucket_seconds, system_id, system_label,
                    enclosure_key, enclosure_id, enclosure_label, slot, slot_label,
                    metric_name, sample_count, value_sum, value_min, value_max,
                    last_value, last_observed_at,
                    device_name, serial, model, state, gptid,
                    persistent_id_label, disk_identity_key
                ) VALUES (
                    '2026-01-01T10:00:00+00:00', 3600,
                    'archive-core', 'Archive CORE', 'enc-a', 'enc-a',
                    'Front Shelf', 5, '05', 'temperature_c', 2, 60, 29, 31,
                    31, '2026-01-01T10:55:00+00:00',
                    'da5', 'ROLLUP-SERIAL-5', 'Drive', 'healthy', 'gptid/rollup-5',
                    'GPTID', 'serial:ROLLUP-SERIAL-5'
                )
                """
            )
            connection.commit()
        finally:
            connection.close()
        snapshot_path = self.store.create_backup(self.temp_dir / "scrub-source", retention_count=1)
        self.assertIsNotNone(snapshot_path)
        assert snapshot_path is not None
        target_path = self.temp_dir / "scrubbed-history.sqlite3"

        self.backup_service._build_scrubbed_history_snapshot_file(
            snapshot_path,
            system_backup_module.DebugScrubber(scrub_secrets=False, scrub_disk_identifiers=True),
            target_path,
        )

        scrubbed = sqlite3.connect(target_path)
        try:
            row = scrubbed.execute(
                "SELECT device_name, serial, gptid, disk_identity_key FROM metric_rollups"
            ).fetchone()
        finally:
            scrubbed.close()
        self.assertIsNotNone(row)
        assert row is not None
        self.assertNotIn("ROLLUP-SERIAL-5", row)
        self.assertNotEqual(row[0], "da5")

    def test_debug_bundle_can_scrub_only_secrets(self) -> None:
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            artifact = self.backup_service.export_debug_bundle(
                packaging="zip",
                scrub_secrets=True,
                scrub_disk_identifiers=False,
            )

            with zipfile.ZipFile(io.BytesIO(artifact.content), mode="r") as archive:
                scrubbed_config = archive.read("config/config.yaml").decode("utf-8")
                scrubbed_mapping = archive.read("data/slot_mappings.json").decode("utf-8")

            self.assertNotIn("API-KEY-1", scrubbed_config)
            self.assertIn("REDACTED-API_KEY", scrubbed_config)
            self.assertIn("SERIAL-0", scrubbed_mapping)

    def test_debug_bundle_can_scrub_only_disk_identifiers(self) -> None:
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
            get_settings.cache_clear()
            artifact = self.backup_service.export_debug_bundle(
                packaging="zip",
                scrub_secrets=False,
                scrub_disk_identifiers=True,
            )

            with zipfile.ZipFile(io.BytesIO(artifact.content), mode="r") as archive:
                scrubbed_config = archive.read("config/config.yaml").decode("utf-8")
                scrubbed_mapping = archive.read("data/slot_mappings.json").decode("utf-8")

            self.assertIn("API-KEY-1", scrubbed_config)
            self.assertNotIn("SERIAL-0", scrubbed_mapping)
            self.assertIn("serial-", scrubbed_mapping)

    def test_streaming_tar_zstd_and_gzip_export_are_deterministic_without_tar_tmp(self) -> None:
        from history_service import backup_tar
        from history_service.backup_archive import stream_envelope

        if system_backup_module.zstd is None:
            self.skipTest("zstandard is not installed")
        members = [
            BundleMember("z-member", MAPPING_FILE_KEY, "data/slot_mappings.json", None, True, b'{"z": 1}\n'),
            BundleMember("a-member", CONFIG_FILE_KEY, "config/config.yaml", None, True, b"systems: []\n"),
        ]
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION, "format": BUNDLE_FORMAT, "packaging": "tar.zst",
            "groups": [], "files": self.backup_service._collect_file_specs(members),
        }
        manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
        reference_tar = io.BytesIO()
        with tarfile.open(fileobj=reference_tar, mode="w") as archive:
            self.backup_service._write_tar_bundle(archive, members, manifest_bytes)
        expected_tar = reference_tar.getvalue()

        for packaging in ("tar.zst", "tar.gz"):
            out_a, out_b = self.temp_dir / f"det-a.{packaging}", self.temp_dir / f"det-b.{packaging}"
            saw_tar_tmp = False
            real_stream = backup_tar.stream_planned_tar

            def spy_stream(*args: Any, **kwargs: Any) -> int:
                nonlocal saw_tar_tmp
                saw_tar_tmp = saw_tar_tmp or any(p.name.endswith(".tar.tmp") for p in self.temp_dir.iterdir())
                return real_stream(*args, **kwargs)

            with patch.object(backup_tar, "stream_planned_tar", side_effect=spy_stream):
                size_a = self.backup_service._build_archive_to_path(members, manifest, packaging, out_a)
                size_b = self.backup_service._build_archive_to_path(list(reversed(members)), manifest, packaging, out_b)
            self.assertFalse(saw_tar_tmp)
            self.assertEqual((size_a, size_b), (len(expected_tar), len(expected_tar)))
            self.assertEqual(out_a.read_bytes(), out_b.read_bytes())
            raw_tar = (
                gzip.decompress(out_a.read_bytes())
                if packaging == "tar.gz"
                else system_backup_module.zstd.ZstdDecompressor().decompress(out_a.read_bytes())
            )
            self.assertEqual(raw_tar, expected_tar)
            with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as archive:
                tar_members = archive.getmembers()
                self.assertEqual([m.name for m in tar_members], ["manifest.json", "config/config.yaml", "data/slot_mappings.json"])
                for tar_member in tar_members:
                    self.assertEqual((tar_member.mtime, tar_member.uid, tar_member.gid, tar_member.uname, tar_member.gname, tar_member.mode), (0, 0, 0, "", "", 0o644))

        with tempfile.TemporaryDirectory(dir=self.temp_dir) as stage:
            seen_tar_tmp = False
            real_stream = backup_tar.stream_planned_tar

            def check_no_tar_tmp(*args: Any, **kwargs: Any) -> int:
                nonlocal seen_tar_tmp
                seen_tar_tmp = seen_tar_tmp or any(p.name.endswith(".tar.tmp") for p in Path(stage).rglob("*"))
                return real_stream(*args, **kwargs)

            with patch.object(tempfile, "tempdir", stage), patch.object(backup_tar, "stream_planned_tar", side_effect=check_no_tar_tmp):
                artifact = self._export_stream_full("synthetic-det-passphrase")
            try:
                self.assertFalse(seen_tar_tmp)
                plain_zst = self.temp_dir / "det-stream-plain.tar.zst"
                stream_envelope.decrypt_file(artifact.path, plain_zst, "synthetic-det-passphrase", max_output_bytes=64 * 1024 * 1024)
                frame_size = system_backup_module.zstd.frame_content_size(plain_zst.read_bytes()[:18])
                self.assertEqual(len(system_backup_module.zstd.ZstdDecompressor().decompress(plain_zst.read_bytes())), frame_size)
                self.assertTrue(self.backup_service.import_bundle_from_file(artifact.path, passphrase="synthetic-det-passphrase", expected_encrypted=True)["ok"])
            finally:
                artifact.cleanup()

    def test_streaming_tar_export_cleans_partial_compressed_file_on_failure(self) -> None:
        from history_service import backup_tar

        if system_backup_module.zstd is None:
            self.skipTest("zstandard is not installed")
        member = BundleMember(MAPPING_FILE_KEY, MAPPING_FILE_KEY, "data/slot_mappings.json", None, True, b'{"ok": true}\n')
        manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION, "format": BUNDLE_FORMAT, "packaging": "tar.zst",
            "groups": [], "files": self.backup_service._collect_file_specs([member]),
        }

        def fail_mid_stream(plan: Any, destination: Any, *, chunk_size: int) -> int:
            destination.write(plan.entries[0].header)
            raise OSError("synthetic stream write failure")

        for label, kwargs in (
            ("plain", {"packaging": "tar.zst"}),
            ("encrypted", {"packaging": "tar.zst", "passphrase": "synthetic-pw", "stream_encrypted": True}),
        ):
            with self.subTest(label=label):
                out_dir = self.temp_dir / f"fail-{label}"
                out_dir.mkdir(mode=0o700)
                target = out_dir / "bundle.tar.zst"
                with (
                    patch.object(backup_tar, "stream_planned_tar", side_effect=fail_mid_stream),
                    self.assertRaisesRegex(OSError, "synthetic stream write failure"),
                ):
                    self.backup_service._build_archive_to_path([member], manifest, output_path=target, **kwargs)
                self.assertFalse(target.exists())
                self.assertEqual(list(out_dir.iterdir()), [])

    def test_segmented_export_verifies_and_hashes_sealed_segments_off_lock_in_single_pass(self) -> None:
        service, _catalog_path, segment_path = self._build_segmented_debug_service()
        real_verify_cov = system_backup_module.SegmentedHistoryReader.verify_segment_coverage
        coverage_checked_off_lock = False

        def spy_verify_cov(target: Path, **kwargs: Any) -> dict[str, int]:
            nonlocal coverage_checked_off_lock
            with history_write_lock(service.store.file_path, blocking=False):
                coverage_checked_off_lock = True
            return real_verify_cov(target, **kwargs)

        with (
            patch.object(system_backup_module.SegmentedHistoryReader, "from_catalog", side_effect=AssertionError("export must not hash sealed segments via from_catalog on lock")),
            patch.object(system_backup_module.SegmentedHistoryReader, "verify_segment_coverage", side_effect=spy_verify_cov),
            patch.object(SystemBackupService, "_extracted_member_sha256", side_effect=AssertionError("export must not re-hash copied sealed segment")),
        ):
            artifact = service.export_bundle_to_file(
                encrypt=True, passphrase="synthetic-seg-passphrase", packaging="tar.zst", included_paths=[HISTORY_DB_KEY],
            )
        try:
            self.assertTrue(coverage_checked_off_lock)
            entries = {entry["key"]: entry for entry in artifact.manifest["files"]}
            self.assertEqual(entries["history-segment:segment-0001"]["sha256"], hashlib.sha256(segment_path.read_bytes()).hexdigest())
        finally:
            artifact.cleanup()

        corrupted = bytearray(segment_path.read_bytes())
        corrupted[-1] ^= 0xFF
        segment_path.write_bytes(bytes(corrupted))
        with self.assertRaisesRegex(ValueError, "integrity check failed"):
            service._build_segmented_history_snapshot_to_directory(self.temp_dir / "corrupted-seg-snap")

    def test_file_backed_tar_zst_restore_streams_without_bundle_tar_and_preserves_security_guards(self) -> None:
        from history_service.backup_archive import stream_envelope

        if system_backup_module.zstd is None:
            self.skipTest("zstandard is not installed")
        passphrase = "synthetic-stream-restore-pw"
        artifact = self._export_stream_full(passphrase)
        try:
            with (
                tempfile.TemporaryDirectory(dir=self.temp_dir) as stage,
                patch.object(tempfile, "tempdir", stage),
                patch.object(self.backup_service, "_decompress_tar_archive_to_file", side_effect=AssertionError("manifest-first tar.zst must stream without bundle.tar")),
            ):
                self.assertTrue(self.backup_service.inspect_bundle_file(artifact.path, passphrase=passphrase, expected_encrypted=True)["ok"])
                self.assertEqual(list(Path(stage).iterdir()), [])
                self.assertTrue(self.backup_service.import_bundle_from_file(artifact.path, passphrase=passphrase, expected_encrypted=True)["ok"])
                self.assertEqual(list(Path(stage).iterdir()), [])
        finally:
            artifact.cleanup()

        def seal_raw_tar(raw_tar: bytes, *, extra_zstd_frame: bool = False) -> Path:
            comp = system_backup_module.zstd.ZstdCompressor(level=3, write_content_size=True).compress(raw_tar)
            if extra_zstd_frame:
                comp += system_backup_module.zstd.ZstdCompressor(level=3).compress(b"\0" * 1024)
            zst_file = self.temp_dir / f"craft-{len(comp)}.tar.zst"
            enc_file = self.temp_dir / f"craft-{len(comp)}.tar.zst.enc"
            zst_file.write_bytes(comp)
            enc_file.unlink(missing_ok=True)
            stream_envelope.encrypt_file(zst_file, enc_file, passphrase)
            return enc_file

        manifest_bytes = json.dumps({"schema_version": BUNDLE_SCHEMA_VERSION, "format": BUNDLE_FORMAT, "packaging": "tar.zst", "groups": [], "files": []}).encode("utf-8")
        # 1. Symlink, 2. Path traversal, 3. Undeclared member, 4. Concatenated zstd frame, 5. Non-zero trailing bytes
        bad_cases: list[tuple[str, bytes, bool, str]] = []
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as archive:
            self.backup_service._add_tar_member(archive, "manifest.json", manifest_bytes)
            link = tarfile.TarInfo("data/evil-link")
            link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
            archive.addfile(link)
        bad_cases.append(("symlink", buf.getvalue(), False, "unsupported member type"))

        for label, bad_name, expected_err in (("traversal", "../escape.txt", "invalid"), ("undeclared", "data/undeclared.json", "not declared")):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as archive:
                self.backup_service._add_tar_member(archive, "manifest.json", manifest_bytes)
                self.backup_service._add_tar_member(archive, bad_name, b"{}")
            bad_cases.append((label, buf.getvalue(), False, expected_err))

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as archive:
            self.backup_service._add_tar_member(archive, "manifest.json", manifest_bytes)
        bad_cases.append(("concat-zstd", buf.getvalue(), True, "concatenated zstd"))
        tampered_tar = bytearray(buf.getvalue())
        tampered_tar[-1] = 1
        bad_cases.append(("trailing", bytes(tampered_tar), False, "non-zero trailing"))

        for label, raw_tar, extra_frame, pattern in bad_cases:
            with self.subTest(case=label), self.assertRaisesRegex(ValueError, pattern):
                self.backup_service.inspect_bundle_file(seal_raw_tar(raw_tar, extra_zstd_frame=extra_frame), passphrase=passphrase)

        # 6. Non-manifest-first TJBENC02 archive still works via fallback and unlinks bundle.tar
        payload_bytes = b'{"fallback": true}\n'
        fb_manifest = {
            "schema_version": BUNDLE_SCHEMA_VERSION, "format": BUNDLE_FORMAT, "packaging": "tar.zst", "groups": [],
            "files": [{"key": MAPPING_FILE_KEY, "group_key": MAPPING_FILE_KEY, "archive_path": "data/slot_mappings.json", "size_bytes": len(payload_bytes), "sha256": hashlib.sha256(payload_bytes).hexdigest()}],
        }
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as archive:
            self.backup_service._add_tar_member(archive, "data/slot_mappings.json", payload_bytes)
            self.backup_service._add_tar_member(archive, "manifest.json", json.dumps(fb_manifest).encode("utf-8"))
        restored_manifest, extracted, _, meta = self.backup_service._read_archive_file(seal_raw_tar(buf.getvalue()), passphrase=passphrase)
        try:
            self.assertEqual(restored_manifest["files"][0]["key"], MAPPING_FILE_KEY)
            self.assertEqual(Path(str(extracted[MAPPING_FILE_KEY])).read_bytes(), payload_bytes)
            self.assertFalse((Path(meta["_cleanup_root"]) / "bundle.tar").exists())
        finally:
            self.backup_service._cleanup_extracted_archive(meta.get("_cleanup_root"))

    def test_plain_tar_restore_unlinks_bundle_tar_before_returning(self) -> None:
        for packaging in ("tar.gz", "tar.zst"):
            if packaging == "tar.zst" and system_backup_module.zstd is None:
                continue
            with self.subTest(packaging=packaging):
                with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config_path)}, clear=False):
                    get_settings.cache_clear()
                    artifact = self.backup_service.export_bundle_to_file(packaging=packaging, included_paths=[MAPPING_FILE_KEY])
                try:
                    _, _, _, meta = self.backup_service._read_archive_file(artifact.path)
                    try:
                        self.assertFalse((Path(meta["_cleanup_root"]) / "bundle.tar").exists())
                    finally:
                        self.backup_service._cleanup_extracted_archive(meta.get("_cleanup_root"))
                finally:
                    artifact.cleanup()

class SchemaDebugExportTests(unittest.TestCase):
    def setUp(self) -> None:
        from typing import get_args
        from pydantic import BaseModel, SecretStr

        self.scratch = tempfile.TemporaryDirectory(prefix="schema-debug-")
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        self.credentials = {}

        def fixture(model, prefix=()):
            payload = {}
            for name, field in model.model_fields.items():
                annotation = field.annotation
                args = get_args(annotation)
                path = (*prefix, name)
                if (annotation is SecretStr or SecretStr in args or name == "api_key"
                        or name == "password" or name.endswith(("_password", "_token"))):
                    value = "synthetic-credential-" + "-".join(path)
                    self.credentials[path] = value
                    payload[name] = value
                elif isinstance(annotation, type) and issubclass(annotation, BaseModel):
                    child = fixture(annotation, path)
                    if child:
                        payload[name] = child
                elif name == "systems":
                    payload[name] = [{"id": "synthetic", **fixture(args[0], (*path, "0"))}]
            return payload

        self.payload = fixture(Settings)
        # Independent inventory: an added credential needs an explicit coverage review.
        self.assertEqual(set(self.credentials), {
            ("truenas", "api_key"), ("truenas", "api_password"),
            ("ssh", "password"), ("ssh", "sudo_password"), ("history", "refresh_token"),
            ("systems", "0", "truenas", "api_key"), ("systems", "0", "truenas", "api_password"),
            ("systems", "0", "ssh", "password"), ("systems", "0", "ssh", "sudo_password"),
            ("systems", "0", "bmc", "password"),
        })
        self.config = self.root / "config.yaml"
        environment = patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config), "TMPDIR": str(self.root)}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        get_settings.cache_clear()
        self.addCleanup(get_settings.cache_clear)
        self.payload["config_file"] = str(self.config)
        self.payload["paths"] = {
            key: str(self.root / filename) for key, filename in {
                "runtime_overrides_file": "runtime-overrides.yaml", "profile_file": "profiles.yaml",
                "mapping_file": "mapping.json", "sas_fabric_alias_file": "aliases.json",
                "slot_detail_cache_file": "slot-details.json", "log_file": "synthetic.log",
            }.items()
        }
        self.settings = Settings.model_validate(self.payload)
        write_yaml(self.config, self.payload)
        write_yaml(Path(self.payload["paths"]["runtime_overrides_file"]), self.payload)
        write_yaml(Path(self.payload["paths"]["profile_file"]), {"profiles": [], "debug": self.payload})
        for key in ("mapping_file", "sas_fabric_alias_file", "slot_detail_cache_file"):
            Path(self.payload["paths"][key]).write_text(json.dumps(self.payload), encoding="utf-8")
        self.store = HistoryStore(str(self.root / "history.sqlite3"))
        from history_service.domain import SlotEvent

        self.store.insert_events([SlotEvent(
            observed_at="2026-01-01T00:00:00+00:00", system_id="synthetic", system_label="Synthetic",
            enclosure_key="synthetic", enclosure_id=None, enclosure_label=None, slot=0, slot_label="00",
            event_type="synthetic", previous_value=None, current_value=None, device_name=None, serial=None,
            details_json=json.dumps(self.payload),
        )])
        self.service = SystemBackupService(
            HistorySettings(sqlite_path=str(self.store.file_path), backup_dir=str(self.root / "backups")),
            self.store, app_settings=self.settings,
        )

    def test_complete_debug_archive_scrubs_every_schema_credential(self) -> None:
        for packaging in ("zip", "tar.zst"):
            for scrub_identifiers in (False, True):
                with self.subTest(packaging=packaging, scrub_identifiers=scrub_identifiers):
                    artifact = self.service.export_debug_bundle_to_file(
                        packaging=packaging, scrub_secrets=True, scrub_disk_identifiers=scrub_identifiers,
                        runtime_payload=self.payload, maintenance_payload=self.payload,
                    )
                    try:
                        with ExitStack() as stack:
                            source = stack.enter_context(artifact.path.open("rb"))
                            if packaging == "zip":
                                archive = stack.enter_context(zipfile.ZipFile(source))
                                members = {name: archive.read(name) for name in archive.namelist()}
                            else:
                                reader = stack.enter_context(system_backup_module.zstd.ZstdDecompressor().stream_reader(source))
                                archive = stack.enter_context(tarfile.open(fileobj=reader, mode="r|"))
                                members = {entry.name: archive.extractfile(entry).read() for entry in archive if entry.isfile()}
                        self.assertIn("config/config.yaml", members)
                        self.assertIn("debug/state.json", members)
                        self.assertIn("history/history.sqlite3", members)
                        for name, content in members.items():
                            for path, value in self.credentials.items():
                                with self.subTest(member=name, field=".".join(path)):
                                    self.assertNotIn(value.encode(), content)
                    finally:
                        artifact.cleanup()

    def test_unscrubbed_encrypted_export_restores_exact_config(self) -> None:
        original = self.config.read_bytes()
        passphrase = "synthetic schema fidelity passphrase"
        artifact = self.service.export_scheduled_bundle_to_file(
            passphrase=passphrase, included_paths=[CONFIG_FILE_KEY],
        )
        try:
            self.assertTrue(artifact.path.read_bytes().startswith(ENCRYPTED_BACKUP_MAGIC))
            for value in self.credentials.values():
                self.assertNotIn(value.encode(), artifact.path.read_bytes())
            write_yaml(self.config, {**self.payload, "history": {"refresh_token": "synthetic-replacement"}})
            result = self.service.import_bundle_from_file(artifact.path, passphrase=passphrase, expected_encrypted=True)
            self.assertTrue(result["encrypted"])
            self.assertEqual(self.config.read_bytes(), original)
        finally:
            artifact.cleanup()

    def test_excluded_schema_secret_files_are_never_opened(self) -> None:
        from dataclasses import fields
        from history_service.backup_archive.settings import ArchiveTargetSettings

        excluded = set()
        references = {}
        for field in fields(ArchiveTargetSettings):
            if field.name.endswith("_file"):
                path = self.root / (field.name + ".txt")
                path.write_text("synthetic-excluded-" + field.name, encoding="utf-8")
                excluded.add(path)
                references[field.name] = str(path)
        self.assertEqual(set(references), {
            "password_file", "private_key_file", "private_key_passphrase_file",
            "access_key_id_file", "secret_access_key_file",
        })
        write_yaml(self.config, {**self.payload, "backups": {"targets": [references]}})
        for directory, filename in (("ssh", "id_synthetic"), ("tls", "synthetic.pem")):
            parent = self.root / directory
            parent.mkdir()
            path = parent / filename
            path.write_text("synthetic-excluded-" + directory, encoding="utf-8")
            excluded.add(path)
        known_hosts = self.root / "known_hosts"
        known_hosts.write_text("synthetic-excluded-known-hosts", encoding="utf-8")
        excluded.add(known_hosts)
        original = os.open

        def opened(path, *args, **kwargs):
            self.assertNotIn(Path(path), excluded, "excluded secret file was opened")
            return original(path, *args, **kwargs)

        with patch.object(os, "open", side_effect=opened):
            artifact = self.service.export_debug_bundle_to_file(packaging="zip", included_paths=[CONFIG_FILE_KEY])
        try:
            with zipfile.ZipFile(artifact.path) as archive:
                self.assertEqual(set(archive.namelist()), {"manifest.json", "config/config.yaml"})
                for name in archive.namelist():
                    self.assertNotIn(b"synthetic-excluded-", archive.read(name))
        finally:
            artifact.cleanup()


class SecretWhitespaceModelTests(unittest.TestCase):
    def test_backup_export_request_preserves_padded_passphrase(self) -> None:
        payload = SystemBackupExportRequest(encrypt=True, passphrase="padded secret   ")

        self.assertEqual(payload.passphrase, "padded secret   ")

    def test_backup_export_request_accepts_portable_7z_packaging(self) -> None:
        payload = SystemBackupExportRequest(packaging="7z")

        self.assertEqual(payload.packaging, "7z")

    def test_backup_export_request_preserves_included_paths(self) -> None:
        payload = SystemBackupExportRequest(included_paths=["config_file", "config_file", "history_db"])

        self.assertEqual(payload.included_paths, ["config_file", "history_db"])

    def test_debug_bundle_export_request_preserves_scrub_toggle(self) -> None:
        payload = DebugBundleExportRequest(
            scrub_secrets=False,
            scrub_disk_identifiers=True,
            included_paths=["config_file", "debug_state"],
        )

        self.assertFalse(payload.scrub_secrets)
        self.assertTrue(payload.scrub_disk_identifiers)
        self.assertEqual(payload.included_paths, ["config_file", "debug_state"])

    def test_debug_bundle_export_request_aliases_legacy_scrub_toggle(self) -> None:
        payload = DebugBundleExportRequest(scrub_sensitive=False)

        self.assertFalse(payload.scrub_secrets)
        self.assertFalse(payload.scrub_disk_identifiers)

    def test_system_setup_request_preserves_secret_whitespace(self) -> None:
        payload = SystemSetupRequest(
            label="Archive CORE",
            truenas_host="https://archive-core.local",
            api_password="api secret   ",
            ssh_enabled=True,
            ssh_user="jbodmap",
            ssh_password="ssh secret   ",
            ssh_sudo_password="sudo secret   ",
        )

        self.assertEqual(payload.api_password, "api secret   ")
        self.assertEqual(payload.ssh_password, "ssh secret   ")
        self.assertEqual(payload.ssh_sudo_password, "sudo secret   ")

    def test_system_setup_request_uses_ssh_host_for_ssh_only_platforms(self) -> None:
        esxi_payload = SystemSetupRequest(
            label="CryoStorage ESXi",
            platform="esxi",
            truenas_host="",
            ssh_enabled=True,
            ssh_host="10.88.88.20",
            ssh_user="root",
        )
        linux_payload = SystemSetupRequest(
            label="GPU Server Linux",
            platform="linux",
            truenas_host="",
            ssh_enabled=True,
            ssh_host="gpu-server.local",
            ssh_user="jbodmap",
        )

        self.assertEqual(esxi_payload.truenas_host, "10.88.88.20")
        self.assertEqual(esxi_payload.ssh_host, "10.88.88.20")
        self.assertEqual(linux_payload.truenas_host, "gpu-server.local")
        self.assertEqual(linux_payload.ssh_host, "gpu-server.local")

    def test_system_setup_request_uses_bmc_host_for_ipmi_only_platform(self) -> None:
        payload = SystemSetupRequest(
            label="FatTwin Node 1",
            platform="ipmi",
            truenas_host="",
            bmc_enabled=True,
            bmc_host="10.13.0.20",
            bmc_username="ADMIN",
            bmc_password="secret",
        )

        self.assertEqual(payload.truenas_host, "10.13.0.20")
        self.assertEqual(payload.bmc_host, "10.13.0.20")

    def test_system_setup_request_requires_explicit_bmc_host_when_enabled(self) -> None:
        with self.assertRaisesRegex(ValueError, "BMC host"):
            SystemSetupRequest(
                label="Archive CORE",
                platform="core",
                truenas_host="https://api.example.test",
                bmc_enabled=True,
                bmc_host=None,
                bmc_username="ADMIN",
                bmc_password="secret",
            )

    def test_bootstrap_request_preserves_secret_whitespace(self) -> None:
        payload = SystemSetupBootstrapRequest(
            host="archive-core.local",
            bootstrap_user="root",
            bootstrap_password="bootstrap secret   ",
            bootstrap_sudo_password="sudo secret   ",
            service_user="jbodmap",
            service_key_name="id_truenas",
        )

        self.assertEqual(payload.bootstrap_password, "bootstrap secret   ")
        self.assertEqual(payload.bootstrap_sudo_password, "sudo secret   ")


class SystemSetupServiceTests(unittest.TestCase):
    @staticmethod
    def _primary_chassis_request(**overrides: Any) -> SystemSetupRequest:
        fields: dict[str, Any] = {
            "system_id": "fresh-core",
            "label": "Fresh CORE",
            "platform": "core",
            "truenas_host": "https://core.example.test",
        }
        fields.update(overrides)
        return SystemSetupRequest(**fields)

    @staticmethod
    def _saved_system(config_path: Path) -> dict[str, Any]:
        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        return saved["systems"][0]

    def test_untouched_generated_primary_chassis_is_not_pinned_and_follows_the_layout(self) -> None:
        # #953: the editor sends no storage views while the generated Primary
        # Chassis is untouched, so config.yaml gains no pinned layout and a
        # later Chassis layout choice reaches the generated view.
        from admin_service.route_support import serialize_storage_views
        from app.config import SystemConfig
        from app.services.profile_registry import ProfileRegistry

        temp_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, temp_dir, True)
        config_path = temp_dir / "config.yaml"
        write_yaml(config_path, {})
        service = SystemSetupService(str(config_path))
        registry = ProfileRegistry(Settings())

        service.create_system(self._primary_chassis_request(storage_views=[]))
        saved = self._saved_system(config_path)
        self.assertEqual(saved.get("storage_views") or [], [])
        views = serialize_storage_views(SystemConfig.model_validate(saved), registry)
        self.assertEqual([view["id"] for view in views], ["primary-chassis"])
        self.assertIsNone(views[0]["profile_id"])
        self.assertTrue(views[0]["generated"])

        service.save_system(
            self._primary_chassis_request(
                default_profile_id="supermicro-ssg-6048r-front-24",
                storage_views=[],
                replace_existing=True,
            )
        )
        saved = self._saved_system(config_path)
        self.assertEqual(saved.get("storage_views") or [], [])
        self.assertEqual(saved["default_profile_id"], "supermicro-ssg-6048r-front-24")
        views = serialize_storage_views(SystemConfig.model_validate(saved), registry)
        self.assertIsNone(views[0]["profile_id"])

    def test_deleted_primary_chassis_stays_deleted_after_reload_and_save(self) -> None:
        from admin_service.route_support import serialize_storage_views
        from app.config import SystemConfig
        from app.services.profile_registry import ProfileRegistry

        temp_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, temp_dir, True)
        config_path = temp_dir / "config.yaml"
        write_yaml(config_path, {})
        service = SystemSetupService(str(config_path))
        registry = ProfileRegistry(Settings())

        service.create_system(self._primary_chassis_request(storage_views=[], auto_storage_views=False))
        saved = self._saved_system(config_path)
        self.assertIs(saved["auto_storage_views"], False)
        self.assertEqual(serialize_storage_views(SystemConfig.model_validate(saved), registry), [])

        # A later save that does not mention the marker keeps it.
        service.save_system(self._primary_chassis_request(storage_views=[], replace_existing=True))
        saved = self._saved_system(config_path)
        self.assertIs(saved["auto_storage_views"], False)
        self.assertEqual(serialize_storage_views(SystemConfig.model_validate(saved), registry), [])

    def test_intentionally_pinned_primary_chassis_is_kept(self) -> None:
        temp_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, temp_dir, True)
        config_path = temp_dir / "config.yaml"
        write_yaml(config_path, {})
        service = SystemSetupService(str(config_path))
        pinned_view = {
            "id": "primary-chassis",
            "label": "Primary Chassis",
            "kind": "ses_enclosure",
            "template_id": "ses-auto",
            "profile_id": "supermicro-ssg-6048r-front-24",
            "binding": {"mode": "auto"},
        }

        service.create_system(self._primary_chassis_request(storage_views=[pinned_view]))
        service.save_system(self._primary_chassis_request(replace_existing=True))

        saved = self._saved_system(config_path)
        self.assertEqual(
            [(view["id"], view["profile_id"]) for view in saved["storage_views"]],
            [("primary-chassis", "supermicro-ssg-6048r-front-24")],
        )

    def test_create_system_persists_normalized_view_order(self) -> None:
        temp_dir = Path(tempfile.mkdtemp())
        config_path = temp_dir / "config.yaml"
        write_yaml(config_path, {})

        service = SystemSetupService(str(config_path))
        created = service.create_system(
            SystemSetupRequest(
                label="Example SCALE",
                platform="scale",
                truenas_host="https://scale.example.test",
                view_order=[
                    " view:boot ",
                    "enclosure:enc-a",
                    "view:boot",
                    "retired",
                ],
            )
        )

        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        expected = ["view:boot", "enclosure:enc-a"]
        self.assertEqual(created.view_order, expected)
        self.assertEqual(saved["systems"][0]["view_order"], expected)

        updated, replaced = service.save_system(
            SystemSetupRequest(
                system_id=created.id,
                label="Example SCALE renamed",
                platform="scale",
                truenas_host="https://scale.example.test",
                replace_existing=True,
            )
        )
        saved_after_legacy_update = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        self.assertTrue(replaced)
        self.assertEqual(updated.view_order, expected)
        self.assertEqual(saved_after_legacy_update["systems"][0]["view_order"], expected)

    def test_create_system_appends_new_configured_system(self) -> None:
        temp_dir = Path(tempfile.mkdtemp())
        config_path = temp_dir / "config.yaml"
        write_yaml(
            config_path,
            {
                "paths": {
                    "mapping_file": str(temp_dir / "slot_mappings.json"),
                    "log_file": str(temp_dir / "app.log"),
                    "profile_file": str(temp_dir / "profiles.yaml"),
                    "slot_detail_cache_file": str(temp_dir / "slot_detail_cache.json"),
                }
            },
        )

        service = SystemSetupService(str(config_path))
        created = service.create_system(
            SystemSetupRequest(
                label="Offsite SCALE",
                platform="scale",
                truenas_host="https://scale.example.local",
                api_key="SCALE-KEY",
                ssh_enabled=True,
                ssh_user="jbodmap",
                make_default=True,
            )
        )

        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))

        self.assertEqual(created.id, "offsite-scale")
        self.assertEqual(saved["default_system_id"], "offsite-scale")
        self.assertEqual(saved["systems"][0]["truenas"]["platform"], "scale")
        self.assertTrue(saved["systems"][0]["ssh"]["enabled"])
        self.assertIn("/usr/bin/lsscsi -g", saved["systems"][0]["ssh"]["commands"])
        self.assertIn("/usr/bin/lsscsi -g -t", saved["systems"][0]["ssh"]["commands"])
        self.assertTrue(any("lsblk --json --bytes --output" in command for command in saved["systems"][0]["ssh"]["commands"]))
        self.assertTrue(any("nvme list-subsys -o json" in command for command in saved["systems"][0]["ssh"]["commands"]))

    def test_create_system_uses_ssh_host_as_primary_host_for_esxi(self) -> None:
        temp_dir = Path(tempfile.mkdtemp())
        config_path = temp_dir / "config.yaml"
        write_yaml(config_path, {})

        service = SystemSetupService(str(config_path))
        created = service.create_system(
            SystemSetupRequest(
                label="CryoStorage ESXi",
                platform="esxi",
                truenas_host="",
                ssh_enabled=True,
                ssh_host="10.88.88.20",
                ssh_user="root",
            )
        )

        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))

        self.assertEqual(created.truenas.host, "10.88.88.20")
        self.assertEqual(created.ssh.host, "10.88.88.20")
        self.assertEqual(saved["systems"][0]["truenas"]["host"], "10.88.88.20")
        self.assertEqual(saved["systems"][0]["ssh"]["host"], "10.88.88.20")

    def test_create_system_derives_known_hosts_path_instead_of_persisting_request_value(self) -> None:
        temp_dir = Path(tempfile.mkdtemp())
        config_path = temp_dir / "config.yaml"
        write_yaml(config_path, {})

        service = SystemSetupService(str(config_path))
        service.create_system(
            SystemSetupRequest(
                label="Example CORE",
                platform="core",
                truenas_host="https://core.example.test",
                ssh_enabled=True,
                ssh_user="jbodmap",
                ssh_known_hosts_path=str(temp_dir / "request-selected-known-hosts"),
            )
        )

        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))

        self.assertEqual(saved["systems"][0]["ssh"]["known_hosts_path"], str(temp_dir / "known_hosts"))

    def test_settings_honours_a_configured_system_known_hosts_path(self) -> None:
        # #454 owner decision: a per-system value that is not a placeholder is honoured.
        temp_dir = Path(tempfile.mkdtemp())
        config_path = temp_dir / "config.yaml"
        write_yaml(
            config_path,
            {
                "systems": [
                    {"id": "configured-core", "ssh": {"known_hosts_path": str(temp_dir / "host-trust")}},
                    {"id": "legacy-core", "ssh": {"known_hosts_path": "/app/data/known_hosts"}},
                ]
            },
        )

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(config_path)}, clear=False):
            os.environ.pop("SSH_KNOWN_HOSTS_PATH", None)
            get_settings.cache_clear()
            settings = get_settings()
            get_settings.cache_clear()

        self.assertEqual(settings.systems[0].ssh.known_hosts_path, str(temp_dir / "host-trust"))
        self.assertEqual(settings.systems[1].ssh.known_hosts_path, str(temp_dir / "known_hosts"))

    def test_resaving_a_system_keeps_its_configured_known_hosts_path(self) -> None:
        temp_dir = Path(tempfile.mkdtemp())
        config_path = temp_dir / "config.yaml"
        write_yaml(
            config_path,
            {"systems": [{"id": "example-core", "ssh": {"known_hosts_path": "/srv/host-trust/known_hosts"}}]},
        )

        service = SystemSetupService(str(config_path))
        service.create_system(
            SystemSetupRequest(
                system_id="example-core",
                label="Example CORE",
                platform="core",
                truenas_host="https://core.example.test",
                ssh_enabled=True,
                ssh_user="jbodmap",
                ssh_known_hosts_path=str(temp_dir / "request-selected-known-hosts"),
                replace_existing=True,
            )
        )

        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["systems"][0]["ssh"]["known_hosts_path"], "/srv/host-trust/known_hosts")

    def test_create_system_can_persist_password_only_ssh_without_key_path(self) -> None:
        temp_dir = Path(tempfile.mkdtemp())
        config_path = temp_dir / "config.yaml"
        write_yaml(config_path, {})

        service = SystemSetupService(str(config_path))
        created = service.create_system(
            SystemSetupRequest(
                label="FatTwin ESXi",
                platform="esxi",
                truenas_host="",
                ssh_enabled=True,
                ssh_host="10.13.37.121",
                ssh_user="root",
                ssh_key_path="",
                ssh_password="#EDC2wsx!QAZ",
            )
        )

        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))

        self.assertEqual(created.truenas.host, "10.13.37.121")
        self.assertEqual(created.ssh.key_path, "")
        self.assertEqual(created.ssh.password, "#EDC2wsx!QAZ")
        self.assertEqual(saved["systems"][0]["ssh"]["key_path"], "")
        self.assertEqual(saved["systems"][0]["ssh"]["password"], "#EDC2wsx!QAZ")

    def test_create_system_persists_bmc_config_for_ipmi_platform(self) -> None:
        temp_dir = Path(tempfile.mkdtemp())
        config_path = temp_dir / "config.yaml"
        write_yaml(config_path, {})

        service = SystemSetupService(str(config_path))
        created = service.create_system(
            SystemSetupRequest(
                label="FatTwin Node 1",
                system_id="ft-node-1",
                platform="ipmi",
                truenas_host="",
                bmc_enabled=True,
                bmc_host="10.13.0.20",
                bmc_username="ADMIN",
                bmc_password="secret",
                bmc_verify_ssl=False,
                default_profile_id="supermicro-fat-twin-front-6",
            )
        )

        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))

        self.assertEqual(created.truenas.host, "10.13.0.20")
        self.assertTrue(created.bmc.enabled)
        self.assertEqual(saved["systems"][0]["bmc"]["host"], "10.13.0.20")
        self.assertFalse(saved["systems"][0]["bmc"]["verify_ssl"])
        self.assertEqual(saved["systems"][0]["default_profile_id"], "supermicro-fat-twin-front-6")

    def test_save_system_updates_existing_entry_when_replace_existing_is_true(self) -> None:
        temp_dir = Path(tempfile.mkdtemp())
        config_path = temp_dir / "config.yaml"
        write_yaml(
            config_path,
            {
                "default_system_id": "archive-core",
                "systems": [
                    {
                        "id": "archive-core",
                        "label": "Archive CORE",
                        "default_profile_id": "lab-4x4",
                        "storage_views": [
                            {
                                "id": "front-bays",
                                "label": "Front Bays",
                                "kind": "ses_enclosure",
                                "template_id": "ses-auto",
                                "profile_id": "lab-4x4",
                                "enabled": True,
                                "order": 10,
                                "render": {
                                    "show_in_main_ui": True,
                                    "show_in_admin_ui": True,
                                    "default_collapsed": False,
                                },
                                "binding": {
                                    "mode": "auto",
                                    "enclosure_ids": ["enc-a"],
                                    "pool_names": [],
                                    "serials": [],
                                    "pcie_addresses": [],
                                    "device_names": [],
                                },
                            }
                        ],
                        "truenas": {
                            "host": "https://archive-core.local",
                            "api_key": MARKER_ALPHA,
                            "api_password": MARKER_ECHO,
                            "platform": "core",
                            "verify_ssl": True,
                            "tls_ca_bundle_path": "/app/config/tls/archive-core.pem",
                            "tls_server_name": "TrueNAS.gcs8.io",
                            "timeout_seconds": 30,
                            "enclosure_filter": "front",
                        },
                        "ssh": {
                            "enabled": True,
                            "host": "archive-core.local",
                            "extra_hosts": ["archive-core-backup.local"],
                            "port": 22,
                            "user": "jbodmap",
                            "key_path": "/run/ssh/id_truenas",
                            "password": MARKER_CHARLIE,
                            "sudo_password": MARKER_DELTA,
                            "known_hosts_path": "/app/data/known_hosts",
                            "strict_host_key_checking": True,
                            "timeout_seconds": 45,
                            "commands": ["/sbin/glabel status"],
                        },
                        "bmc": {
                            "enabled": True,
                            "host": "192.0.2.200",
                            "username": "ADMIN",
                            "password": MARKER_ECHO,
                        },
                        "enclosure_profiles": {"enc-a": "lab-4x4"},
                    }
                ],
            },
        )

        service = SystemSetupService(str(config_path))
        updated, replaced = service.save_system(
            SystemSetupRequest(
                system_id="archive-core",
                label="Archive CORE Revised",
                platform="core",
                truenas_host="https://archive-core-new.local",
                api_key=MARKER_FOXTROT,
                api_password=MARKER_INDIA,
                verify_ssl=False,
                enclosure_filter="rear",
                ssh_enabled=True,
                ssh_host="archive-core-new.local",
                ssh_user="jbodmap",
                ssh_key_path="/run/ssh/id_truenas_new",
                ssh_password=MARKER_GOLF,
                ssh_sudo_password=MARKER_HOTEL,
                ssh_known_hosts_path="/app/data/known_hosts_alt",
                ssh_strict_host_key_checking=False,
                ssh_commands=["/usr/sbin/zpool status -gP"],
                bmc_enabled=True,
                bmc_host="192.0.2.201",
                bmc_username="ADMIN",
                bmc_password=MARKER_BRAVO,
                default_profile_id="lab-2x8",
                replace_existing=True,
            )
        )

        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        saved_system = saved["systems"][0]

        self.assertTrue(replaced)
        self.assertEqual(updated.id, "archive-core")
        self.assertEqual(len(saved["systems"]), 1)
        self.assertEqual(saved_system["label"], "Archive CORE Revised")
        self.assertEqual(saved_system["truenas"]["host"], "https://archive-core-new.local")
        self.assertEqual(saved_system["truenas"]["api_key"], MARKER_FOXTROT)
        self.assertEqual(saved_system["truenas"]["api_password"], MARKER_INDIA)
        self.assertFalse(saved_system["truenas"]["verify_ssl"])
        self.assertEqual(saved_system["truenas"]["tls_ca_bundle_path"], "/app/config/tls/archive-core.pem")
        self.assertEqual(saved_system["truenas"]["tls_server_name"], "TrueNAS.gcs8.io")
        self.assertEqual(saved_system["truenas"]["timeout_seconds"], 30)
        self.assertEqual(saved_system["ssh"]["extra_hosts"], ["archive-core-backup.local"])
        self.assertEqual(saved_system["ssh"]["timeout_seconds"], 45)
        self.assertEqual(saved_system["ssh"]["key_path"], "/run/ssh/id_truenas_new")
        self.assertEqual(saved_system["ssh"]["password"], MARKER_GOLF)
        self.assertEqual(saved_system["ssh"]["sudo_password"], MARKER_HOTEL)
        self.assertEqual(saved_system["bmc"]["password"], MARKER_BRAVO)
        self.assertEqual(saved_system["enclosure_profiles"], {"enc-a": "lab-4x4"})
        self.assertEqual(saved_system["storage_views"][0]["id"], "front-bays")
        self.assertEqual(saved_system["storage_views"][0]["binding"]["enclosure_ids"], ["enc-a"])

    def test_save_system_preserves_redacted_existing_secrets(self) -> None:
        temp_dir = Path(tempfile.mkdtemp())
        config_path = temp_dir / "config.yaml"
        write_yaml(
            config_path,
            {
                "systems": [
                    {
                        "id": "archive-core",
                        "label": "Archive CORE",
                        "truenas": {
                            "host": "https://archive-core.local",
                            "api_key": MARKER_ALPHA,
                            "api_user": "root",
                            "api_password": MARKER_BRAVO,
                            "platform": "core",
                            "verify_ssl": True,
                        },
                        "ssh": {
                            "enabled": True,
                            "host": "archive-core.local",
                            "port": 22,
                            "user": "jbodmap",
                            "key_path": "/run/ssh/id_truenas",
                            "password": MARKER_CHARLIE,
                            "sudo_password": MARKER_DELTA,
                            "strict_host_key_checking": True,
                        },
                        "bmc": {
                            "enabled": True,
                            "host": "192.0.2.200",
                            "username": "ADMIN",
                            "password": MARKER_ECHO,
                        },
                    }
                ]
            },
        )

        service = SystemSetupService(str(config_path))
        service.save_system(
            SystemSetupRequest(
                system_id="archive-core",
                label="Archive CORE Revised",
                platform="core",
                truenas_host="https://archive-core.local",
                api_key=PRESERVE_SECRET_SENTINEL,
                api_user="root",
                api_password=PRESERVE_SECRET_SENTINEL,
                verify_ssl=True,
                ssh_enabled=True,
                ssh_host="archive-core.local",
                ssh_user="jbodmap",
                ssh_key_path="/run/ssh/id_truenas",
                ssh_password=PRESERVE_SECRET_SENTINEL,
                ssh_sudo_password=PRESERVE_SECRET_SENTINEL,
                bmc_enabled=True,
                bmc_host="192.0.2.200",
                bmc_username="ADMIN",
                bmc_password=PRESERVE_SECRET_SENTINEL,
                replace_existing=True,
            )
        )

        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        saved_system = saved["systems"][0]
        self.assertEqual(saved_system["truenas"]["api_key"], MARKER_ALPHA)
        self.assertEqual(saved_system["truenas"]["api_password"], MARKER_BRAVO)
        self.assertEqual(saved_system["ssh"]["password"], MARKER_CHARLIE)
        self.assertEqual(saved_system["ssh"]["sudo_password"], MARKER_DELTA)
        self.assertEqual(saved_system["bmc"]["password"], MARKER_ECHO)

    def test_save_system_rejects_preserved_api_secrets_when_authority_changes(self) -> None:
        cases = {
            "platform": {"platform": "scale"},
            "host": {"truenas_host": "https://replacement-api.example.test/Tenant"},
            "username": {"api_user": "replacement-operator"},
            "tls-verification": {"verify_ssl": False},
            "tls-ca": {"tls_ca_bundle_path": "/synthetic/replacement-ca.pem"},
            "tls-server-name": {"tls_server_name": "replacement-api.example.test"},
        }
        for label, update in cases.items():
            with self.subTest(authority_field=label), tempfile.TemporaryDirectory() as temp_dir:
                config_path = Path(temp_dir) / "config.yaml"
                original: dict[str, object] = {
                    "systems": [
                        {
                            "id": "synthetic-system",
                            "truenas": {
                                "host": "https://saved-api.example.test/Tenant",
                                "api_key": "SYNTHETIC-SAVED-API-KEY-362",
                                "api_user": "saved-operator",
                                "api_password": "SYNTHETIC-SAVED-API-PASSWORD-362",
                                "platform": "core",
                                "verify_ssl": True,
                                "tls_ca_bundle_path": "/synthetic/saved-ca.pem",
                                "tls_server_name": "saved-api.example.test",
                            },
                        }
                    ]
                }
                write_yaml(config_path, original)
                request_values = {
                    "system_id": "synthetic-system",
                    "label": "Synthetic system",
                    "platform": "core",
                    "truenas_host": "https://saved-api.example.test/Tenant",
                    "api_key": PRESERVE_SECRET_SENTINEL,
                    "api_user": "saved-operator",
                    "api_password": PRESERVE_SECRET_SENTINEL,
                    "verify_ssl": True,
                    "tls_ca_bundle_path": "/synthetic/saved-ca.pem",
                    "tls_server_name": "saved-api.example.test",
                    "replace_existing": True,
                    **update,
                }

                with self.assertRaisesRegex(ValueError, "cannot be reused"):
                    SystemSetupService(str(config_path)).save_system(SystemSetupRequest(**request_values))

                self.assertEqual(yaml.safe_load(config_path.read_text(encoding="utf-8")), original)

    def test_save_system_rejects_preserved_bmc_secret_when_authority_changes(self) -> None:
        cases = {
            "platform": {"platform": "scale"},
            "host": {"bmc_host": "replacement-bmc.example.test"},
            "username": {"bmc_username": "replacement-operator"},
            "tls-verification": {"bmc_verify_ssl": False},
        }
        for label, update in cases.items():
            with self.subTest(authority_field=label), tempfile.TemporaryDirectory() as temp_dir:
                config_path = Path(temp_dir) / "config.yaml"
                original: dict[str, object] = {
                    "systems": [
                        {
                            "id": "synthetic-system",
                            "truenas": {
                                "host": "https://saved-api.example.test",
                                "platform": "core",
                            },
                            "bmc": {
                                "enabled": True,
                                "host": "saved-bmc.example.test",
                                "username": "saved-operator",
                                "password": "SYNTHETIC-SAVED-BMC-PASSWORD-362",
                                "verify_ssl": True,
                            },
                        }
                    ]
                }
                write_yaml(config_path, original)
                original_bytes = config_path.read_bytes()
                request_values = {
                    "system_id": "synthetic-system",
                    "label": "Synthetic system",
                    "platform": "core",
                    "truenas_host": "https://saved-api.example.test",
                    "bmc_enabled": True,
                    "bmc_host": "saved-bmc.example.test",
                    "bmc_username": "saved-operator",
                    "bmc_password": PRESERVE_SECRET_SENTINEL,
                    "bmc_verify_ssl": True,
                    "replace_existing": True,
                    **update,
                }

                with self.assertRaisesRegex(ValueError, "cannot be reused"):
                    SystemSetupService(str(config_path)).save_system(SystemSetupRequest(**request_values))

                self.assertEqual(config_path.read_bytes(), original_bytes)

    def test_save_system_preserves_bmc_secret_for_unchanged_effective_authority(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "config.yaml"
            original: dict[str, object] = {
                "systems": [
                    {
                        "id": "synthetic-system",
                        "truenas": {
                            "host": "https://saved-api.example.test",
                            "platform": "core",
                        },
                        "bmc": {
                            "enabled": True,
                            "host": "saved-bmc.example.test",
                            "username": "saved-operator",
                            "password": "SYNTHETIC-SAVED-BMC-PASSWORD-362",
                            "verify_ssl": True,
                        },
                    }
                ]
            }
            write_yaml(config_path, original)

            SystemSetupService(str(config_path)).save_system(
                SystemSetupRequest(
                    system_id="synthetic-system",
                    label="Synthetic system revised",
                    platform="core",
                    truenas_host="https://saved-api.example.test",
                    bmc_enabled=True,
                    bmc_host="https://SAVED-BMC.EXAMPLE.TEST/",
                    bmc_username="saved-operator",
                    bmc_password=PRESERVE_SECRET_SENTINEL,
                    bmc_verify_ssl=True,
                    replace_existing=True,
                )
            )

            saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
            self.assertEqual(
                saved["systems"][0]["bmc"]["password"],
                "SYNTHETIC-SAVED-BMC-PASSWORD-362",
            )

    def test_save_system_rejects_preserved_ssh_secrets_when_authority_changes(self) -> None:
        cases = {
            "platform": {"platform": "scale"},
            "host": {"ssh_host": "replacement-ssh.example.test"},
            "port": {"ssh_port": 2222},
            "username": {"ssh_user": "replacement-operator"},
            "host-key-policy": {"ssh_strict_host_key_checking": False},
            "ha-destination": {
                "ha_nodes": [
                    {"system_id": "node-a", "host": "saved-node-a.example.test"},
                    {"system_id": "node-b", "host": "replacement-node-b.example.test"},
                ]
            },
        }
        for label, update in cases.items():
            with self.subTest(authority_field=label), tempfile.TemporaryDirectory() as temp_dir:
                config_path = Path(temp_dir) / "config.yaml"
                original: dict[str, object] = {
                    "systems": [
                        {
                            "id": "synthetic-system",
                            "truenas": {
                                "host": "https://saved-api.example.test",
                                "platform": "quantastor",
                            },
                            "ssh": {
                                "enabled": True,
                                "host": "saved-node-a.example.test",
                                "ha_enabled": True,
                                "ha_nodes": [
                                    {"system_id": "node-a", "host": "saved-node-a.example.test"},
                                    {"system_id": "node-b", "host": "saved-node-b.example.test"},
                                ],
                                "port": 22,
                                "user": "saved-operator",
                                "password": "SYNTHETIC-SAVED-SSH-PASSWORD-362",
                                "sudo_password": "SYNTHETIC-SAVED-SUDO-PASSWORD-362",
                                "strict_host_key_checking": True,
                            },
                        }
                    ]
                }
                write_yaml(config_path, original)
                request_values = {
                    "system_id": "synthetic-system",
                    "label": "Synthetic system",
                    "platform": "quantastor",
                    "truenas_host": "https://saved-api.example.test",
                    "ssh_enabled": True,
                    "ssh_host": "saved-node-a.example.test",
                    "ssh_port": 22,
                    "ssh_user": "saved-operator",
                    "ssh_password": PRESERVE_SECRET_SENTINEL,
                    "ssh_sudo_password": PRESERVE_SECRET_SENTINEL,
                    "ssh_strict_host_key_checking": True,
                    "ha_enabled": True,
                    "ha_nodes": [
                        {"system_id": "node-a", "host": "saved-node-a.example.test"},
                        {"system_id": "node-b", "host": "saved-node-b.example.test"},
                    ],
                    "replace_existing": True,
                    **update,
                }

                with self.assertRaisesRegex(ValueError, "cannot be reused"):
                    SystemSetupService(str(config_path)).save_system(SystemSetupRequest(**request_values))

                self.assertEqual(yaml.safe_load(config_path.read_text(encoding="utf-8")), original)

    def test_save_system_persists_explicit_storage_views(self) -> None:
        temp_dir = Path(tempfile.mkdtemp())
        config_path = temp_dir / "config.yaml"
        write_yaml(
            config_path,
            {
                "paths": {
                    "mapping_file": str(temp_dir / "slot_mappings.json"),
                    "log_file": str(temp_dir / "app.log"),
                    "profile_file": str(temp_dir / "profiles.yaml"),
                    "slot_detail_cache_file": str(temp_dir / "slot_detail_cache.json"),
                }
            },
        )

        service = SystemSetupService(str(config_path))
        created = service.create_system(
            SystemSetupRequest(
                label="Archive CORE",
                platform="core",
                truenas_host="https://archive-core.local",
                api_key="API-KEY",
                storage_views=[
                    {
                        "id": "front-24",
                        "label": "Front 24 Bay",
                        "kind": "ses_enclosure",
                        "template_id": "ses-auto",
                        "profile_id": "generic-front-24-1x24",
                        "enabled": True,
                        "order": 10,
                        "render": {
                            "show_in_main_ui": True,
                            "show_in_admin_ui": True,
                            "default_collapsed": False,
                        },
                        "binding": {
                            "mode": "auto",
                            "enclosure_ids": [],
                            "pool_names": [],
                            "serials": [],
                            "pcie_addresses": [],
                            "device_names": [],
                        },
                    },
                    {
                        "id": "hyper-m2",
                        "label": "4x NVMe Carrier Card",
                        "kind": "nvme_carrier",
                        "template_id": "nvme-carrier-4",
                        "enabled": True,
                        "order": 20,
                        "render": {
                            "show_in_main_ui": True,
                            "show_in_admin_ui": True,
                            "default_collapsed": False,
                        },
                        "binding": {
                            "mode": "hybrid",
                            "pool_names": ["fast"],
                            "serials": ["SERIAL-1"],
                            "pcie_addresses": ["0000:5e:00.0"],
                        },
                        "layout_overrides": {
                            "slot_labels": {
                                0: "M2-A",
                                1: "M2-B",
                            },
                            "slot_sizes": {
                                0: "2280",
                                1: "22110",
                            },
                        },
                    }
                ],
            )
        )

        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        saved_ses_view = saved["systems"][0]["storage_views"][0]
        saved_view = saved["systems"][0]["storage_views"][1]

        self.assertEqual(created.storage_views[0].id, "front-24")
        self.assertEqual(created.storage_views[0].profile_id, "generic-front-24-1x24")
        self.assertEqual(saved_ses_view["profile_id"], "generic-front-24-1x24")
        self.assertEqual(created.storage_views[1].id, "hyper-m2")
        self.assertEqual(saved_view["template_id"], "nvme-carrier-4")
        self.assertEqual(saved_view["binding"]["pool_names"], ["fast"])
        self.assertEqual(saved_view["binding"]["pcie_addresses"], ["0000:5e:00.0"])
        self.assertEqual(saved_view["layout_overrides"]["slot_labels"], {0: "M2-A", 1: "M2-B"})
        self.assertEqual(saved_view["layout_overrides"]["slot_sizes"], {0: "2280", 1: "22110"})

    def test_save_system_persists_quantastor_ha_nodes_and_targeted_storage_view(self) -> None:
        temp_dir = Path(tempfile.mkdtemp())
        config_path = temp_dir / "config.yaml"
        write_yaml(config_path, {})

        service = SystemSetupService(str(config_path))
        created = service.create_system(
            SystemSetupRequest(
                label="QSOSN HA",
                system_id="qsosn-ha",
                platform="quantastor",
                truenas_host="https://10.13.37.40",
                api_user="jbodmap",
                api_password="secret",
                verify_ssl=False,
                ssh_enabled=True,
                ssh_host="10.13.37.30",
                ssh_user="jbodmap",
                ha_enabled=True,
                ha_nodes=[
                    {
                        "system_id": "node-a",
                        "label": "QSOSN Left",
                        "host": "10.13.37.30",
                    },
                    {
                        "system_id": "node-b",
                        "label": "QSOSN Right",
                        "host": "10.13.37.31",
                    },
                ],
                storage_views=[
                    {
                        "id": "boot-doms-node-b",
                        "label": "Boot SATADOMs B",
                        "kind": "boot_devices",
                        "template_id": "satadom-pair-2",
                        "enabled": True,
                        "order": 30,
                        "render": {
                            "show_in_main_ui": True,
                            "show_in_admin_ui": True,
                            "default_collapsed": False,
                        },
                        "binding": {
                            "mode": "hybrid",
                            "target_system_id": "node-b",
                            "pool_names": ["QSOSN-BOOT-B"],
                            "serials": ["SATADOM-B-1", "SATADOM-B-2"],
                            "device_names": ["sda", "sdb"],
                        },
                    }
                ],
            )
        )

        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        saved_system = saved["systems"][0]
        saved_view = saved_system["storage_views"][0]

        self.assertEqual(created.id, "qsosn-ha")
        self.assertTrue(saved_system["ssh"]["ha_enabled"])
        self.assertEqual(
            saved_system["ssh"]["ha_nodes"],
            [
                {"system_id": "node-a", "label": "QSOSN Left", "host": "10.13.37.30"},
                {"system_id": "node-b", "label": "QSOSN Right", "host": "10.13.37.31"},
            ],
        )
        self.assertEqual(saved_view["binding"]["target_system_id"], "node-b")
        self.assertEqual(saved_view["binding"]["pool_names"], ["QSOSN-BOOT-B"])

    def test_save_and_reload_preserves_distinct_label_only_ha_nodes(self) -> None:
        temp_dir = Path(tempfile.mkdtemp())
        config_path = temp_dir / "config.yaml"
        write_yaml(config_path, {})
        service = SystemSetupService(str(config_path))

        created = service.create_system(
            SystemSetupRequest(
                label="QSOSN HA",
                system_id="qsosn-ha-labels",
                platform="quantastor",
                truenas_host="https://192.0.2.40",
                api_user="admin",
                api_password="secret",
                verify_ssl=False,
                ha_enabled=True,
                ha_nodes=[
                    {"label": "QSOSN Left"},
                    {"label": "QSOSN Right"},
                ],
            )
        )

        self.assertEqual([node.label for node in created.ssh.ha_nodes], ["QSOSN Left", "QSOSN Right"])
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(config_path)}, clear=False):
            get_settings.cache_clear()
            try:
                reloaded = get_settings()
            finally:
                get_settings.cache_clear()
        reloaded_system = next(system for system in reloaded.systems if system.id == "qsosn-ha-labels")
        self.assertEqual(
            [node.label for node in reloaded_system.ssh.ha_nodes],
            ["QSOSN Left", "QSOSN Right"],
        )

    def test_save_and_reload_preserves_explicit_blank_storage_view_label(self) -> None:
        temp_dir = Path(tempfile.mkdtemp())
        config_path = temp_dir / "config.yaml"
        write_yaml(config_path, {})
        service = SystemSetupService(str(config_path))

        created = service.create_system(
            SystemSetupRequest(
                label="Archive CORE",
                system_id="archive-blank-view",
                platform="core",
                truenas_host="https://192.0.2.50",
                api_key="API-KEY",
                storage_views=[
                    {
                        "id": "operator-empty-label",
                        "label": "",
                        "kind": "manual",
                        "template_id": "manual-4",
                        "enabled": True,
                        "order": 10,
                    }
                ],
            )
        )

        self.assertEqual(created.storage_views[0].label, "")
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(config_path)}, clear=False):
            get_settings.cache_clear()
            try:
                reloaded = get_settings()
            finally:
                get_settings.cache_clear()
        reloaded_system = next(system for system in reloaded.systems if system.id == "archive-blank-view")
        self.assertEqual(reloaded_system.storage_views[0].label, "")

    def test_delete_system_removes_entry_and_rehomes_default(self) -> None:
        temp_dir = Path(tempfile.mkdtemp())
        config_path = temp_dir / "config.yaml"
        write_yaml(
            config_path,
            {
                "default_system_id": "qs-cryostorage",
                "systems": [
                    {
                        "id": "qs-cryostorage",
                        "label": "QS CryoStorage",
                        "truenas": {
                            "host": "https://10.13.37.40",
                            "platform": "quantastor",
                        },
                        "ssh": {
                            "enabled": True,
                            "host": "10.13.37.30",
                            "extra_hosts": ["10.13.37.31"],
                            "port": 22,
                            "user": "jbodmap",
                            "key_path": "/run/ssh/id_truenas",
                            "known_hosts_path": "/app/data/known_hosts",
                            "strict_host_key_checking": True,
                            "timeout_seconds": 30,
                            "commands": [],
                        },
                    },
                    {
                        "id": "archive-core",
                        "label": "Archive CORE",
                        "truenas": {
                            "host": "https://archive-core.local",
                            "platform": "core",
                        },
                        "ssh": {
                            "enabled": True,
                            "host": "archive-core.local",
                            "port": 22,
                            "user": "jbodmap",
                            "key_path": "/run/ssh/id_truenas",
                            "known_hosts_path": "/app/data/known_hosts",
                            "strict_host_key_checking": True,
                            "timeout_seconds": 30,
                            "commands": [],
                        },
                    },
                ],
            },
        )

        service = SystemSetupService(str(config_path))
        deleted_label, next_default = service.delete_system("qs-cryostorage")

        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))

        self.assertEqual(deleted_label, "QS CryoStorage")
        self.assertEqual(next_default, "archive-core")
        self.assertEqual(saved["default_system_id"], "archive-core")
        self.assertEqual([system["id"] for system in saved["systems"]], ["archive-core"])


class DemoSystemFactoryTests(unittest.TestCase):
    def test_create_demo_system_adds_profile_and_sample_views(self) -> None:
        temp_dir = Path(tempfile.mkdtemp())
        config_path = temp_dir / "config.yaml"
        profile_path = temp_dir / "profiles.yaml"
        write_yaml(
            config_path,
            {
                "paths": {
                    "mapping_file": str(temp_dir / "slot_mappings.json"),
                    "log_file": str(temp_dir / "app.log"),
                    "profile_file": str(profile_path),
                    "slot_detail_cache_file": str(temp_dir / "slot_detail_cache.json"),
                }
            },
        )
        write_yaml(profile_path, {"profiles": []})

        settings = Settings(
            config_file=str(config_path),
            paths=PathConfig(
                mapping_file=str(temp_dir / "slot_mappings.json"),
                log_file=str(temp_dir / "app.log"),
                profile_file=str(profile_path),
                slot_detail_cache_file=str(temp_dir / "slot_detail_cache.json"),
            ),
            systems=[],
            profiles=[],
        )
        factory = DemoSystemFactory(str(config_path), str(profile_path))

        result = factory.create_demo_system(
            DemoSystemRequest(replace_existing=True),
            settings,
        )

        saved_config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        saved_profiles = yaml.safe_load(profile_path.read_text(encoding="utf-8"))

        self.assertEqual(result["system"].id, "demo-builder-lab")
        self.assertEqual(result["profile"].id, "demo-builder-lab-chassis")
        self.assertEqual(saved_config["systems"][0]["default_profile_id"], "demo-builder-lab-chassis")
        self.assertEqual(len(saved_config["systems"][0]["storage_views"]), 4)
        self.assertEqual(saved_profiles["profiles"][0]["id"], "demo-builder-lab-chassis")
        self.assertEqual(saved_profiles["profiles"][0]["slot_layout"][0], [2, 5, 8, 11])


class SSHKeyManagerTests(unittest.TestCase):
    def test_generate_keypair_creates_reusable_runtime_paths(self) -> None:
        temp_dir = Path(tempfile.mkdtemp())
        config_path = temp_dir / "config.yaml"
        config_path.write_text("{}", encoding="utf-8")

        manager = SSHKeyManager(str(config_path))
        generated = manager.generate_keypair("Offsite Key")
        listed = manager.list_keys()

        self.assertEqual(generated["name"], "offsite-key")
        self.assertEqual(generated["runtime_private_path"], "/run/ssh/offsite-key")
        self.assertTrue(Path(generated["private_path"]).exists())
        self.assertTrue(Path(generated["public_path"]).exists())
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["fingerprint"], generated["fingerprint"])


class PreadViewTests(unittest.TestCase):
    def test_bounded_positional_slices(self) -> None:
        with tempfile.TemporaryFile() as handle:
            handle.write(b"a" * 1024)
            handle.flush()
            view = system_backup_module._PreadView(handle.fileno())
            self.assertEqual(len(view), 1024)
            self.assertEqual(view[10:14], b"aaaa")
            self.assertEqual(view[2000:], b"")
            with patch.object(system_backup_module, "MAX_ARCHIVE_METADATA_BYTES", 16):
                with self.assertRaises(ValueError):
                    view[0:17]


class StreamEnvelopeTests(unittest.TestCase):
    """#397: TJBENC02 chunked AES-256-GCM (STREAM) envelope."""

    def setUp(self) -> None:
        from history_service.backup_archive import stream_envelope

        self.env = stream_envelope
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.fast = patch.object(stream_envelope, "DEFAULT_SCRYPT", (14, 8, 1))
        self.fast.start()
        self.addCleanup(self.fast.stop)

    def seal(self, data: bytes, chunk_log2: int = 16) -> Path:
        path = self.root / f"sealed-{len(data)}-{chunk_log2}"
        with path.open("wb") as output:
            sealer = self.env.StreamSealer(output, "pw", chunk_log2=chunk_log2, scrypt=(14, 8, 1))
            for offset in range(0, len(data), 7777):
                sealer.write(data[offset : offset + 7777])
            sealer.close()
        return path

    def open(self, path: Path, passphrase: str = "pw", limit: int = 1 << 30) -> bytes:
        out = self.root / "plain"
        out.unlink(missing_ok=True)
        self.env.decrypt_file(path, out, passphrase, max_output_bytes=limit)
        return out.read_bytes()

    def test_round_trip_at_chunk_boundaries(self) -> None:
        chunk = 1 << 16
        for size in (0, 1, chunk - 1, chunk, chunk + 1, 3 * chunk, 3 * chunk + 5):
            with self.subTest(size=size):
                data = os.urandom(size)
                self.assertEqual(self.open(self.seal(data)), data)

    def test_every_tampering_is_refused_and_leaves_no_output(self) -> None:
        chunk = 1 << 16
        data = os.urandom(3 * chunk + 100)
        sealed = self.seal(data).read_bytes()
        record = chunk + 16
        header = 48
        cases = {
            "wrong passphrase": (sealed, "nope"),
            "header byte": (sealed[:30] + bytes([sealed[30] ^ 1]) + sealed[31:], "pw"),
            "body byte": (sealed[:header + 5] + bytes([sealed[header + 5] ^ 1]) + sealed[header + 6:], "pw"),
            "drop last record": (sealed[: header + 3 * record], "pw"),
            "truncate": (sealed[:-1], "pw"),
            "append": (sealed + b"x", "pw"),
            "swap records": (
                sealed[:header] + sealed[header + record : header + 2 * record]
                + sealed[header : header + record] + sealed[header + 2 * record :],
                "pw",
            ),
            "empty body": (sealed[:header], "pw"),
            "newer version": (sealed[:8] + b"\x02" + sealed[9:], "pw"),
        }
        for label, (blob, passphrase) in cases.items():
            with self.subTest(label=label):
                path = self.root / "tampered"
                path.write_bytes(blob)
                with self.assertRaises(self.env.StreamEnvelopeError) as raised:
                    self.open(path, passphrase)
                self.assertFalse((self.root / "plain").exists())
                self.assertNotIn("pw", str(raised.exception).split())
        path = self.root / "tampered"
        path.write_bytes(sealed[:8] + b"\x02" + sealed[9:])
        with self.assertRaisesRegex(self.env.StreamEnvelopeError, "newer version"):
            self.open(path)

    def test_crafted_header_cannot_demand_huge_kdf_or_chunk(self) -> None:
        sealed = bytearray(self.seal(b"data").read_bytes())
        for offset, value in ((9, 30), (10, 64), (11, 9), (12, 30)):
            with self.subTest(offset=offset):
                blob = bytearray(sealed)
                blob[offset] = value
                path = self.root / "crafted"
                path.write_bytes(bytes(blob))
                with self.assertRaisesRegex(self.env.StreamEnvelopeError, "damaged"):
                    self.open(path)

    def test_output_limit_is_checked_before_key_derivation(self) -> None:
        path = self.seal(os.urandom(5000))
        with patch.object(self.env, "_derive_key", side_effect=AssertionError("KDF ran")):
            with self.assertRaisesRegex(self.env.StreamEnvelopeError, "larger than"):
                self.open(path, limit=4000)

    def test_memory_stays_near_one_chunk(self) -> None:
        source = self.root / "source"
        with source.open("wb") as output:
            for _ in range(24):
                output.write(os.urandom(1 << 20))
        sealed = self.root / "sealed"
        out = self.root / "plain"
        heap_probe.start()
        try:
            self.env.encrypt_file(source, sealed, "pw")
            _, encrypt_peak = heap_probe.get_traced_memory()
        finally:
            heap_probe.stop()
        heap_probe.start()
        try:
            self.env.decrypt_file(sealed, out, "pw", max_output_bytes=1 << 30)
            _, decrypt_peak = heap_probe.get_traced_memory()
        finally:
            heap_probe.stop()
        self.assertLess(encrypt_peak, 8 << 20)
        self.assertLess(decrypt_peak, 8 << 20)
        self.assertEqual(out.stat().st_size, source.stat().st_size)

    def test_read_header_and_decrypt_file_survive_short_raw_reads_over_1mib(self) -> None:
        import io

        class ShortReadRawIO(io.RawIOBase):
            """Simulates FUSE/NFS RawIOBase.read returning fewer bytes than requested."""

            def __init__(self, inner: io.FileIO, max_read: int) -> None:
                self._inner = inner
                self._max_read = max_read

            def readable(self) -> bool:
                return True

            def read(self, size: int = -1) -> bytes:
                if size is None or size < 0:
                    return self._inner.read()
                return self._inner.read(min(size, self._max_read))

            def readinto(self, buffer) -> int:
                data = self.read(len(buffer))
                buffer[: len(data)] = data
                return len(data)

            def close(self) -> None:
                try:
                    self._inner.close()
                finally:
                    super().close()

        # Default chunk_log2=20 produces 1,048,592-byte records (>1 MiB).
        payload = os.urandom((2 << 20) + 12345)
        source = self.root / "over-1mib.bin"
        source.write_bytes(payload)
        sealed = self.root / "over-1mib.tjbenc02"
        self.env.encrypt_file(source, sealed, "pw")

        # read_header() must reassemble the 48-byte header across short raw reads.
        with ShortReadRawIO(io.FileIO(sealed, "rb"), max_read=13) as raw_header_stream:
            header, chunk_size, *_rest = self.env.read_header(raw_header_stream)
        self.assertEqual(len(header), self.env.HEADER_BYTES)
        self.assertEqual(chunk_size, 1 << 20)

        # decrypt_file() must reassemble >1 MiB records across 64 KiB short raw reads.
        original_path_open = Path.open

        def short_read_open(path_obj: Path, mode: str = "r", *args, **kwargs):
            if path_obj == sealed and "rb" in mode:
                return ShortReadRawIO(io.FileIO(path_obj, "rb"), max_read=65536)
            return original_path_open(path_obj, mode, *args, **kwargs)

        out = self.root / "decrypted-over-1mib.bin"
        with patch.object(Path, "open", autospec=True, side_effect=short_read_open):
            written = self.env.decrypt_file(sealed, out, "pw", max_output_bytes=len(payload) + 1024)
        self.assertEqual(written, len(payload))
        self.assertEqual(out.read_bytes(), payload)

        # Genuine truncation must still fail authentication/integrity and leave no output.
        truncated = self.root / "truncated-over-1mib.tjbenc02"
        truncated.write_bytes(sealed.read_bytes()[:-17])
        out_truncated = self.root / "decrypted-truncated.bin"

        def short_read_truncated_open(path_obj: Path, mode: str = "r", *args, **kwargs):
            if path_obj == truncated and "rb" in mode:
                return ShortReadRawIO(io.FileIO(path_obj, "rb"), max_read=65536)
            return original_path_open(path_obj, mode, *args, **kwargs)

        with patch.object(Path, "open", autospec=True, side_effect=short_read_truncated_open):
            with self.assertRaises(self.env.StreamEnvelopeError):
                self.env.decrypt_file(truncated, out_truncated, "pw", max_output_bytes=len(payload) + 1024)
        self.assertFalse(out_truncated.exists())
