"""With "Remove disk serial numbers", no raw disk identifier leaves the app in a debug bundle (#2063)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import yaml
from prometheus_client import generate_latest

from app.config import get_settings
from history_service import main as history_main
from history_service.config import HistorySettings
from history_service.segment_migration import migrate_segmented_history
from history_service.store import HistoryStore
from history_service.system_backup import DebugScrubber, SystemBackupService
from tests.test_history_failed_disks import UNREAD, Fleet, bad, good, s1

RAW = re.compile(r"raw[a-z]+-\d", re.IGNORECASE)
PASSPHRASE = "synthetic debug bundle passphrase"


def disk(number: int) -> dict[str, object]:
    """Every identifier of a made-up disk. ``RAW`` finds each one."""
    return {
        "serial": f"RAWSERIAL-{number}", "model": "SYN-1", "gptid": f"gptid/rawgptid-{number}",
        "persistent_id_label": "GPTID", "logical_unit_id": f"rawlun-{number}", "sas_address": f"rawsas-{number}",
        "device_name": f"rawdevice-{number}",
        "multipath": {
            "name": f"rawmultipath-{number}", "device_name": f"rawmultipath-{number}", "lunid": f"rawmplun-{number}",
            "primary_path": f"rawpath-{number}", "alternate_path": f"rawother-{number}",
            "members": [{"device_name": f"rawpath-{number}", "state": "ACTIVE"},
                        {"device_name": f"rawother-{number}", "state": "FAIL"}],
        },
    }


class DebugBundleDiskIdentifierTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fleet = Fleet(self)
        self.root = self.fleet.root
        # Disk 1 is replaced by disk 2, which fails and can't be read any more. Disks 3 and 4 share a serial number.
        twin = {**disk(3), "logical_unit_id": "rawlun-4", "gptid": "gptid/rawgptid-4"}
        for bays in ((good(disk(1)), bad(disk(3)), good(twin)), (bad(disk(2)), bad(disk(3)), good(twin)),
                     (UNREAD, UNREAD, good(twin))):
            self.fleet.show(s1(*bays, view=[bays[0]]))
            self.fleet.step(restart=True)
        self.assertEqual(self.fleet.history.last_smart_failure_unread_disks, 2)
        fields = {**disk(2), "smart_device_names": ["rawdevice-2"]}
        mapping = {"serial": "RAWSERIAL-2", "gptid": "gptid/rawgptid-2", "device_name": "rawdevice-2"}
        self.write("mappings.json", {"version": 1, "slot_mappings": {
            "s:s1:0": {"system_id": "s", "slot": 0, **mapping}}})
        self.write("details.json", {"version": 1, "slot_details": {"s:s1:0": {
            "system_id": "s", "slot": 0, "identifiers": ["RAWSERIAL-2", "rawlun-2"], "slot_fields": fields,
            "smart_fields": {"logical_unit_id": "rawlun-2", "attached_sas_address": "rawattached-2"}}}})
        self.config = self.root / "config.yaml"
        self.config.write_text(yaml.safe_dump({
            "systems": [{"id": "s", "truenas": {"platform": "linux"}, "storage_views": [{
                "id": "view", "label": "View", "kind": "nvme_carrier", "template_id": "nvme-carrier-4",
                "binding": {"mode": "serial", "serials": ["RAWSERIAL-2"], "device_names": ["rawdevice-2"]},
            }]}],
            "paths": {"mapping_file": str(self.root / "mappings.json"), "log_file": str(self.root / "app.log"),
                      "slot_detail_cache_file": str(self.root / "details.json")},
        }), encoding="utf-8")
        self.addCleanup(get_settings.cache_clear)

    def write(self, name: str, payload: object) -> None:
        (self.root / name).write_text(json.dumps(payload), encoding="utf-8")

    def export(self, packaging: str, *, segments: str | None = None, scrub: bool = True) -> Path:
        """The finished bundle, unpacked with the ordinary tools."""
        settings = HistorySettings(sqlite_path=self.fleet.path, segment_catalog_path=segments,
                                   backup_dir=str(self.root / "backups"), startup_grace_seconds=0)
        service = SystemBackupService(settings, HistoryStore(self.fleet.path, segment_catalog_path=segments))
        encrypt = packaging == "7z"
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(self.config)}):
            get_settings.cache_clear()
            artifact = service.export_debug_bundle_to_file(
                packaging=packaging, encrypt=encrypt,  # type: ignore[arg-type]
                passphrase=PASSPHRASE if encrypt else None,
                scrub_secrets=False, scrub_disk_identifiers=scrub)
        self.addCleanup(artifact.cleanup)
        target = self.root / f"unpacked-{packaging}-{scrub}-{bool(segments)}"
        target.mkdir()
        if encrypt:
            subprocess.run(["7z", "x", f"-p{PASSPHRASE}", f"-o{target}", str(artifact.path)],
                           check=True, capture_output=True)
        elif packaging == "tar.zst":
            import zstandard
            tar = self.root / "bundle.tar"
            with artifact.path.open("rb") as source, tar.open("wb") as output:
                zstandard.ZstdDecompressor().copy_stream(source, output)
            shutil.unpack_archive(tar, target, "tar", filter="data")
        else:
            shutil.unpack_archive(artifact.path, target, {"zip": "zip", "tar.gz": "gztar"}[packaging],
                                  **({} if packaging == "zip" else {"filter": "data"}))
        return target

    @staticmethod
    def raw_values(root: Path) -> dict[str, list[str]]:
        found = {}
        for path in root.rglob("*"):
            if path.is_file() and (values := RAW.findall(path.read_bytes().decode("latin-1"))):
                found[str(path.relative_to(root))] = sorted(set(values))
        return found

    def test_no_raw_identifier_is_in_the_finished_bundle(self) -> None:
        for packaging in ("zip", "tar.gz", "tar.zst", "7z"):
            with self.subTest(packaging):
                if packaging == "7z" and shutil.which("7z") is None:
                    self.skipTest("7z is not installed")
                root = self.export(packaging)
                self.assertEqual(self.raw_values(root), {})
                self.assertTrue((root / "history/history.sqlite3").is_file())
        # The scan finds them all in a bundle that keeps them.
        kept = self.raw_values(self.export("zip", scrub=False))
        self.assertEqual(set(kept), {"config/config.yaml", "data/slot_mappings.json", "data/slot_detail_cache.json",
                                     "history/history.sqlite3"})

    def test_history_segments_have_no_raw_identifier(self) -> None:
        with closing(sqlite3.connect(self.fleet.path)) as connection:
            connection.execute("PRAGMA journal_mode = DELETE")
        segments = self.root / "segments"
        migrate_segmented_history(source=Path(self.fleet.path), segments_directory=segments,
                                  cutoff="2030-01-02T00:00:00+00:00", key_id="synthetic-key-1", apply=True)
        root = self.export("zip", segments=str(segments / "catalog.json"))
        self.assertTrue(list(root.glob("history/segments/*.sqlite3")))
        self.assertEqual(self.raw_values(root), {})

    def test_an_older_segment_without_the_table_is_scrubbed(self) -> None:
        with closing(sqlite3.connect(self.fleet.path)) as connection, connection:
            connection.execute("DROP TABLE history_maintenance_state")
        target = SystemBackupService._build_scrubbed_history_snapshot_file(
            SystemBackupService.__new__(SystemBackupService), Path(self.fleet.path), DebugScrubber(),
            self.root / "scrubbed.sqlite3")
        self.assertIsNone(RAW.search(target.read_bytes().decode("latin-1")))

    def test_a_failed_disk_keeps_the_aliases_of_the_other_tables(self) -> None:
        with closing(sqlite3.connect(self.export("zip") / "history/history.sqlite3")) as connection:
            names = [json.loads(name.partition(":")[2]) for (name,) in connection.execute(
                "SELECT name FROM history_maintenance_state WHERE name LIKE 'failed_disk:%'")]
            self.assertEqual(len(names), 2)
            columns = ("serial", "gptid", "logical_unit_id", "sas_address")
            for failed in names:
                system, enclosure, slot = failed["places"][0]
                row = connection.execute(
                    f"SELECT {', '.join(columns)} FROM slot_state_current "
                    "WHERE system_id = ? AND enclosure_key = ? AND slot = ?", (system, enclosure, slot)).fetchone()
                self.assertEqual(row, tuple(failed[key] for key in columns))
            # The history of a replaced disk names both by the same aliases.
            serials = {serial for (serial,) in connection.execute("SELECT serial FROM metric_samples")}
            old, new = connection.execute("SELECT previous_value, current_value FROM slot_events "
                                          "WHERE event_type = 'slot_identity_changed'").fetchone()
            self.assertLessEqual({old, new}, serials)

    def test_logs_health_metrics_and_page_name_no_failed_disk(self) -> None:
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("test").debug("start")
            self.fleet.step(restart=True)
            with patch.object(self.fleet.store, "_read_connection", side_effect=sqlite3.OperationalError("synthetic")):
                self.assertFalse(self.fleet.history._failed_disks.try_load())
        with (patch.object(history_main, "collector", self.fleet.history),
              patch.object(history_main, "store", self.fleet.store)):
            health = asyncio.run(history_main.healthz()).body.decode()
        shown = "\n".join([*logs.output, health, generate_latest().decode(),
                           json.dumps(self.fleet.history.status(), default=str),
                           history_main.failed_disks_label(self.fleet.history.status())])
        self.assertIn("failed disks have not been read again", shown)
        self.assertIsNone(RAW.search(shown))


if __name__ == "__main__":
    unittest.main()
