"""With "Remove disk serial numbers", no raw disk identifier leaves the app in a debug bundle (#2063)."""

from __future__ import annotations

import io
import json
import random
import re
import shutil
import sqlite3
import subprocess
import tempfile
import typing
import unittest
from contextlib import closing
from functools import partial
from pathlib import Path
from unittest.mock import patch

import yaml
from pydantic import BaseModel

from app.config import EnclosureProfileConfig, Settings, SSHConfig, SystemConfig
from app.models.domain import ManualMapping, MultipathView, SasFabricAlias, SlotView, SmartSummaryView
from app.services.slot_detail_store import SlotDetailCacheEntry
from history_service import debug_scrubber
from history_service.backup_archive.policy import FullClassPolicy
from history_service.backup_archive.settings import ArchiveTargetSettings
from history_service.config import HistorySettings
from history_service.domain import build_disk_identity_key
from history_service.failed_disks import FailedDisk, FailedDiskMemory
from history_service.metric_observations import prepare_observation_write
from history_service.segment_migration import migrate_segmented_history
from history_service.store import HistoryStore
from history_service.system_backup import BACKUP_GROUP_METADATA, DebugScrubber, SystemBackupService

PASSPHRASE = "synthetic debug bundle passphrase"
IDENTIFIER_FIELDS = getattr(debug_scrubber, "IDENTIFIER_FIELDS", {})

# Every model that is written to a file of the bundle, and its fields that hold no disk identifier of their own.
# A note or a label can still mention one: the search by value covers that.
# A new text field fails the test below. If it holds a serial number, WWN, LUN, UUID, SAS address, device or
# multipath name, add it to IDENTIFIER_FIELDS in history_service/debug_scrubber.py. If not, add it here.
MODELS = (Settings, EnclosureProfileConfig, ManualMapping, SasFabricAlias, SlotDetailCacheEntry, SlotView, SmartSummaryView)
FIELDS_WITHOUT_AN_IDENTIFIER = {
    "AdminSurfaceConfig": "service_url public_url",
    "AppConfig": "public_origin release_check_repo log_level",
    "BMCConfig": "host username password",
    "EnclosureProfileConfig": (
        "id label eyebrow summary panel_title edge_label face_style latch_edge bay_size slot_hints face_variant"
    ),
    "FailedDisk": "places read_at model persistent_id_label",  # JSON in the name of its row.
    "HANodeConfig": "system_id label host",
    "HistoryConfig": "service_url",
    "ManualMapping": "system_id enclosure_id notes source",
    "MultipathMember": "state mode controller_label",
    "MultipathView": "mode state provider_state bus",
    "ObservedBayPaths": "source",
    "PathConfig": (
        "runtime_overrides_file mapping_file sas_fabric_alias_file log_file profile_file slot_detail_cache_file"
    ),
    "SSHConfig": "host extra_hosts user key_id key_path password sudo_password known_hosts_path commands",
    "SasFabricAlias": "system_id enclosure_id object_id object_kind label source",
    "SasPortView": "attached_type attached_reason negotiated_link_rate",
    "SataPhyEventView": "name value",
    "Settings": "default_system_id config_file",
    "SlotDetailCacheEntry": (
        "system_id enclosure_id slot_fields smart_fields smart_updated_at unavailable_since collection_binding "
        "updated_at"
    ),
    "SlotView": (
        "slot_label enclosure_id enclosure_label enclosure_name smart_device_type model size_human "
        "persistent_id_label pool_name vdev_name vdev_class topology_label health last_smart_test_type "
        "last_smart_test_status smart_test_overview transport_protocol scsi_hctl phy_identifier target_port_protocol "
        "maximum_link_rate "
        "enclosure_identifier led_backend led_reason led_notices ssh_ses_device ssh_ses_targets mapping_source "
        "mapping_reason mapping_revision mapping_clear_revision notes search_text operator_context raw_status"
    ),
    "SmartSummaryView": (
        "unavailable_since smart_health_status smart_health_words last_test_type last_test_status form_factor "
        "firmware_version protocol_version transport_protocol negotiated_link_rate maximum_link_rate smartctl_status_flags "
        "unread_fields message"
    ),
    "StorageViewBindingConfig": "target_system_id enclosure_ids pool_names pcie_addresses",
    "StorageViewConfig": "id label template_id profile_id",
    "StorageViewLayoutOverridesConfig": "slot_labels slot_sizes",
    "SystemConfig": "id label default_profile_id enclosure_profiles view_order",
    "TrueNASConfig": (
        "host api_key api_user api_password token_id token_secret_file tls_leaf_sha256 api_version "
        "tls_ca_bundle_path tls_server_name enclosure_filter"
    ),
}
COLUMNS_WITHOUT_AN_IDENTIFIER = {
    "slot_state_current": (
        "system_id system_label enclosure_key enclosure_id enclosure_label slot_label state model "
        "persistent_id_label pool_name vdev_name health topology_label multipath_mode multipath_state "
        "multipath_active_controllers multipath_passive_controllers multipath_failed_controllers last_seen_at"
    ),
    "slot_events": (
        "observed_at system_id system_label enclosure_key enclosure_id enclosure_label slot_label event_type "
        "persistent_id_label"
    ),
    "metric_samples": (
        "observed_at system_id system_label enclosure_key enclosure_id enclosure_label slot_label metric_name "
        "model state persistent_id_label"
    ),
    "metric_rollups": (
        "bucket_start system_id system_label enclosure_key enclosure_id enclosure_label slot_label metric_name "
        "last_observed_at model state persistent_id_label"
    ),
    "history_table_counts": "table_name",
    "history_maintenance_state": "backup_at state",
}
# Read by row, because their content depends on the event or is JSON.
COLUMNS_READ_BY_ROW = {
    "slot_events": "previous_value current_value details_json", "slot_state_current": "metric_observations_json",
    "history_maintenance_state": "name",
}


# The fields of the settings that stay readable without secrets: names, numbers in words and kinds.
# A new text field fails the test for secrets below. If it can hold a password, a user, a host, a path or a command,
# add it to the lists of DebugScrubber. If not, add it here.
SETTINGS_WITHOUT_A_SECRET = {
    "AppConfig": "release_check_repo log_level",
    "ArchiveTargetSettings": "target_id provider region",
    "EnclosureProfileConfig": (
        "id label eyebrow summary panel_title edge_label face_style latch_edge bay_size slot_hints face_variant"
    ),
    "FullClassPolicy": "schedule",
    "HANodeConfig": "system_id label",
    "Settings": "default_system_id",
    "StorageViewBindingConfig": "target_system_id enclosure_ids pool_names serials pcie_addresses device_names",
    "StorageViewConfig": "id label template_id profile_id",
    "StorageViewLayoutOverridesConfig": "slot_labels slot_sizes",
    "SystemConfig": "id label default_profile_id enclosure_profiles view_order",
    "TrueNASConfig": "tls_leaf_sha256 api_version enclosure_filter",  # The fingerprint of a public certificate.
}


def models_in(annotation: typing.Any) -> list[type[BaseModel]]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    return [model for part in typing.get_args(annotation) for model in models_in(part)]


def holds_text(annotation: typing.Any) -> bool:
    if annotation in (str, typing.Any):
        return True
    if typing.get_origin(annotation) is typing.Literal:
        return False
    return any(holds_text(part) for part in typing.get_args(annotation))


def all_models() -> dict[str, type[BaseModel]]:
    found: dict[str, type[BaseModel]] = {}
    todo = list(MODELS)
    while todo:
        model = todo.pop()
        if found.setdefault(model.__name__, model) is model and model not in todo:
            todo += [
                child for field in model.model_fields.values() for child in models_in(field.annotation)
                if child.__name__ not in found
            ]
    return found


def is_identifier(model: str, field: str) -> bool:
    return field in IDENTIFIER_FIELDS or (model, field) == ("MultipathView", "name")


def history_schema(connection: sqlite3.Connection) -> dict[str, dict[str, str]]:
    return {
        table: {row[1]: row[2] for row in connection.execute(f"PRAGMA table_info({table})")}
        for (table,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite%'"
        ).fetchall()
    }


def scrubbed(scrubber: DebugScrubber, *payloads: typing.Any) -> list[typing.Any]:
    """As in an export: every source is read before the first alias is given."""
    return [scrubber.sweep(payload) for payload in [scrubber.scrub_payload(payload) for payload in payloads]]


class Planter:
    """Puts its own made-up value in every disk field, and one of those values in every other text."""

    def __init__(self) -> None:
        self.count = 0
        self.raw: list[str] = []
        self.mention = 0

    def value(self, field: str = "") -> str:
        self.count += 1
        # Serial number, WWN and UUID shapes in turn. None is written out here, so none looks real.
        # A serial number has no other spelling, so its fields get no value with separators.
        while field in {"serial", "serials"} and self.count % 3:
            self.count += 1
        text = (
            f"SYN{self.count:04d}QX{self.count:04d}",
            f"5000c5{self.count:010x}",
            f"{self.count:08x}-aaaa-4bbb-8ccc-{self.count:012x}",
        )[self.count % 3]
        self.raw.append(text)
        return text

    def text(self) -> str:
        """Another spelling of a value that a disk field holds."""
        self.mention += 1
        raw = self.raw[self.mention % len(self.raw)]
        if raw.startswith("SYN"):
            return (f"disk {raw.lower()}, checked", f"ata-MODEL_{raw}-part1", f"line\n{raw}")[self.mention % 3]
        if "-" in raw:
            return (f"gptid/{raw.upper()}", f"see {raw}.", f"part {raw.replace('-', '')}")[self.mention % 3]
        pairs = ":".join(re.findall("..", raw))
        return (f"wwn-0x{raw.upper()}", f"naa.{raw} replaced", f"scsi-3{raw}", f"at {pairs}")[self.mention % 4]

    def model(self, model: type[BaseModel]) -> dict[str, typing.Any]:
        payload = {}
        for name, field in model.model_fields.items():
            children = models_in(field.annotation)
            text = partial(self.value, name) if is_identifier(model.__name__, name) else self.text
            outer = str(field.annotation)
            if children:
                child: typing.Any = self.model(children[0])
            elif holds_text(field.annotation):
                child = text()
            else:
                continue
            if "dict[" in outer:
                child = {self.text(): child}
            elif "list[" in outer:
                child = [child]
            payload[name] = child
        return payload


class DebugBundleIdentifierTests(unittest.TestCase):
    saved_systems: list[typing.Any] = [{"id": "lab-1", "label": "Lab"}]

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="bundle-identifiers-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.database = self.root / "history.db"
        HistoryStore(str(self.database))
        with closing(sqlite3.connect(self.database)) as connection:
            prepare_observation_write(connection)
            connection.commit()

    def service(self, segments: Path | None = None) -> SystemBackupService:
        settings = HistorySettings(sqlite_path=str(self.database), backup_dir=str(self.root / "backups"),
                                   segment_catalog_path=str(segments) if segments else None, startup_grace_seconds=0)
        app_settings = Settings.model_validate({
            "systems": self.saved_systems, "default_system_id": "lab-1",
            "config_file": str(self.root / "config.yaml"),
            "paths": {key: str(self.root / name) for key, name in (
                ("runtime_overrides_file", "overrides.yaml"), ("profile_file", "profiles.yaml"),
                ("mapping_file", "mappings.json"), ("sas_fabric_alias_file", "aliases.json"),
                ("slot_detail_cache_file", "details.json"), ("log_file", "app.log"))},
        })
        service = SystemBackupService(settings, HistoryStore(str(self.database), segment_catalog_path=segments))
        service._load_app_settings = lambda: app_settings  # type: ignore[method-assign]
        return service

    def write(self, name: str, payload: object) -> None:
        dump = yaml.safe_dump if name.endswith(".yaml") else json.dumps
        (self.root / name).write_text(dump(payload), encoding="utf-8")

    def insert(self, table: str, **values: object) -> None:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                               tuple(values.values()))

    def unpack(self, artifact) -> Path:
        """The finished bundle, opened with the ordinary tools."""
        self.addCleanup(artifact.cleanup)
        target = Path(tempfile.mkdtemp(prefix="unpacked-", dir=self.root))
        name = artifact.path.name
        if name.endswith(".7z"):
            subprocess.run(["7z", "x", f"-p{PASSPHRASE}", f"-o{target}", str(artifact.path)], check=True, capture_output=True)
        elif name.endswith(".tar.zst"):
            import zstandard

            tar = io.BytesIO()
            with artifact.path.open("rb") as source:
                zstandard.ZstdDecompressor().copy_stream(source, tar)
            (target.parent / f"{target.name}.tar").write_bytes(tar.getvalue())
            shutil.unpack_archive(target.parent / f"{target.name}.tar", target, "tar", filter="data")
        elif name.endswith(".zip"):
            shutil.unpack_archive(artifact.path, target, "zip")
        else:
            shutil.unpack_archive(artifact.path, target, "gztar", filter="data")
        return target

    def export(self, packaging: str = "zip", segments: Path | None = None, **options: object) -> Path:
        encrypt = packaging == "7z"
        return self.unpack(self.service(segments).export_debug_bundle_to_file(
            packaging=packaging, encrypt=encrypt, passphrase=PASSPHRASE if encrypt else None,  # type: ignore[arg-type]
            **{"scrub_secrets": False, **options},  # type: ignore[arg-type]
        ))

    @staticmethod
    def left(root: Path, values: list[str]) -> dict[str, set[str]]:
        """Which values are still in which file, in any case and with or without separators."""
        wanted = re.compile("|".join(sorted(
            {form for value in values for form in (value.lower(), re.sub("[-:]", "", value.lower()))}, reverse=True)))
        found = {}
        for path in root.rglob("*"):
            text = str(path.relative_to(root)).lower()
            if path.is_file():
                raw = path.read_bytes().decode("latin-1").lower()
                text += "\0" + raw + "\0" + re.sub(r"(?<=[0-9a-f]{2}):(?=[0-9a-f]{2})", "", raw)
                if values := set(wanted.findall(text)):
                    found[str(path.relative_to(root))] = values
        return found

    def plant_everywhere(self) -> Planter:
        planter = Planter()
        for _ in range(12):  # Every spelling has a value before the first text needs one.
            planter.value()
        first = {"slot_fields": {"gptid": planter.raw[:12]}}
        self.write("config.yaml", planter.model(Settings))
        self.write("overrides.yaml", planter.model(Settings))
        self.write("profiles.yaml", {"profiles": [planter.model(EnclosureProfileConfig)]})
        self.write("mappings.json", {"version": 1, "slot_mappings": {planter.text(): planter.model(ManualMapping)}})
        self.write("aliases.json", {"version": 1, "sas_fabric_aliases": {planter.text(): planter.model(SasFabricAlias)}})
        self.write("details.json", {"version": 1, "slot_details": {"0": first, planter.text(): {
            **planter.model(SlotDetailCacheEntry),
            "slot_fields": planter.model(SlotView), "smart_fields": planter.model(SmartSummaryView)}}})
        with closing(sqlite3.connect(self.database)) as connection:
            schema = history_schema(connection)
        for table, columns in schema.items():
            for number, event_type in enumerate(
                ("slot_identity_changed", "slot_multipath_changed", "slot_topology_changed", "slot_new_kind")
                if table == "slot_events" else ("ready",) if table != "history_table_counts" else ()
            ):
                values: dict[str, object] = {}
                for column, declared in columns.items():
                    if column == "disk_identity_key":
                        values[column] = build_disk_identity_key(planter.value("serial"), "GPTID", planter.value())
                    elif column in IDENTIFIER_FIELDS:
                        values[column] = planter.value(column)
                    elif column.endswith("_json"):
                        values[column] = json.dumps({"serial": {"label": "Serial", "previous": planter.value("serial")},
                                                     planter.text(): planter.text()})
                    elif column.endswith(("_at", "_start")):
                        values[column] = f"2025-01-0{number + 1}T00:00:00+00:00"
                    elif declared != "TEXT":
                        values[column] = number + 1
                    else:
                        values[column] = planter.text()
                if table == "slot_events":
                    values["event_type"] = event_type
                    plant = planter.text if event_type == "slot_topology_changed" else planter.value
                    values["previous_value"] = plant()
                    values["current_value"] = "no multipath"
                    if event_type == "slot_multipath_changed":
                        values["previous_value"] = (
                            f"{plant()} / DEGRADED / active {plant()}, {plant()} / failed {values['previous_value']}")
                if table == "history_maintenance_state":
                    values["state"] = "ready"
                self.insert(table, **values)
        failed = FailedDisk(
            ((planter.text(), planter.text(), 1),), "2025-01-01T00:00:00+00:00", planter.value("serial"),
            planter.text(), planter.text(), planter.value(), planter.value(), planter.value())
        with closing(sqlite3.connect(self.database)) as connection, connection:
            FailedDiskMemory._save(connection, [failed])
        return planter

    def test_no_identifier_is_left_in_any_format(self) -> None:
        planter = self.plant_everywhere()
        state = {"runtime_payload": {"containers": [{"detail": planter.text()}]},
                 "maintenance_payload": {planter.text(): planter.text()}}
        for packaging in ("zip", "tar.gz", "tar.zst", "7z"):
            with self.subTest(packaging):
                if packaging == "7z" and shutil.which("7z") is None:
                    self.skipTest("7z is not installed")
                for secrets in (True, False):
                    root = self.export(packaging, scrub_secrets=secrets, **state)
                    self.assertEqual(self.left(root, planter.raw), {})
                with closing(sqlite3.connect(root / "history/history.sqlite3")) as connection:
                    self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        # The same search finds every value in a bundle that keeps them.
        kept = self.left(self.export(scrub_disk_identifiers=False, **state), planter.raw)
        self.assertEqual(set(kept), {
            "config/config.yaml", "config/runtime-overrides.yaml", "config/profiles.yaml", "data/slot_mappings.json",
            "data/sas_fabric_aliases.json", "data/slot_detail_cache.json", "history/history.sqlite3", "debug/state.json"})
        self.assertEqual({value.replace("-", "") for values in kept.values() for value in values},
                         {value.replace("-", "").lower() for value in planter.raw})

    def settings_with_secrets(self, model: type, secrets: list[str]) -> dict[str, typing.Any]:
        """Settings with a made-up secret of its own in every text field that isn't listed as harmless."""
        payload: dict[str, typing.Any] = {}
        harmless = SETTINGS_WITHOUT_A_SECRET.get(model.__name__, "").split()
        annotations = ({name: field.annotation for name, field in model.model_fields.items()} if issubclass(model, BaseModel)
                       else typing.get_type_hints(model))
        self.assertLessEqual(set(harmless), set(annotations), model.__name__)
        for name, annotation in annotations.items():
            if children := models_in(annotation):
                child: typing.Any = self.settings_with_secrets(children[0], secrets)
            elif not holds_text(annotation):
                continue
            elif name in harmless:
                child = "kept"
            else:
                secrets.append(secret := f"Mark{len(secrets):03d}Zq")
                child = {
                    "commands": f"sudo -n /usr/bin/qs disk-list --server=localhost,adm,{secret}",
                    "service_url": f"https://user:{secret}@{secret}.example.test:8443/{secret}?key={secret}",
                    "mount_options": f"vers=4.2,addr={secret}.example.test,ro",
                }.get(name, f"/srv/{secret}/a.{secret}")
            payload[name] = [child] if "list[" in str(annotation) else {"1": child} if "dict[" in str(annotation) else child
        return payload

    def test_no_secret_or_connection_detail_is_left(self) -> None:
        secrets: list[str] = []
        payload = self.settings_with_secrets(Settings, secrets)
        payload["backups"] = {"full": self.settings_with_secrets(FullClassPolicy, secrets),
                              "targets": [self.settings_with_secrets(ArchiveTargetSettings, secrets)]}
        ssh = payload["systems"][0]["ssh"]
        ssh["commands"] += [f"{secrets[0]} --all", f"/opt/{secrets[0]}/zpool status", f"echo {secrets[1]}\nid", "sudo -n"]
        hidden = ["REDACTED-COMMAND (qs)", "REDACTED-COMMAND", "REDACTED-COMMAND (zpool)", "REDACTED-COMMAND (echo)",
                  "REDACTED-COMMAND"]
        self.write("config.yaml", payload)
        self.write("overrides.yaml", payload)
        saved = SystemConfig(id="lab-1", ssh=SSHConfig(**{name: ssh[name] for name in (
            "host", "extra_hosts", "user", "key_path", "password", "sudo_password", "known_hosts_path", "commands")}))
        with patch.object(self, "saved_systems", [saved]):
            for ids in (True, False):
                with self.subTest(scrub_disk_identifiers=ids):
                    root = self.export(scrub_secrets=True, scrub_disk_identifiers=ids)
                    self.assertEqual(self.left(root, [*secrets, str(self.root)]), {})
                    config = yaml.safe_load((root / "config/config.yaml").read_text())
                    state = json.loads((root / "debug/state.json").read_text())
                    self.assertEqual(config["systems"][0]["ssh"]["commands"], hidden)
                    self.assertEqual(state["systems"][0]["ssh"]["commands"], hidden)
                    self.assertEqual(state["systems"][0]["ssh"]["host"], config["systems"][0]["ssh"]["host"])
                    target = config["backups"]["targets"][0]
                    self.assertEqual(target["provider"], "kept")
                    self.assertRegex(target["mount_options"], r"^vers=4\.2,addr=redacted-host-\d+\.invalid,ro$")
                    self.assertRegex(config["history"]["service_url"], r"^https://redacted-host-\d+\.invalid:8443/redacted$")
            kept = self.export(scrub_secrets=False, scrub_disk_identifiers=False)
        self.assertEqual(yaml.safe_load((kept / "config/config.yaml").read_text()), payload)
        self.assertEqual(json.loads((kept / "debug/state.json").read_text())["systems"][0]["ssh"]["commands"], ssh["commands"])
        self.assertEqual(self.left(kept, secrets)["config/config.yaml"], {secret.lower() for secret in secrets})

    def test_history_segments_hold_no_identifier(self) -> None:
        planter = self.plant_everywhere()
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("PRAGMA journal_mode = DELETE")
        segments = self.root / "segments"
        migrate_segmented_history(source=self.database, segments_directory=segments,
                                  cutoff="2025-01-03T00:00:00+00:00", key_id="synthetic-key-1", apply=True)
        root = self.export(segments=segments / "catalog.json")
        self.assertTrue(list(root.glob("history/segments/*.sqlite3")))
        self.assertEqual(self.left(root, planter.raw), {})

    def test_the_bundle_stays_readable_and_can_be_matched(self) -> None:
        serial, short, number = Planter().value().replace("5000c5", "SYNSER"), "AB12", "20260101"
        view = MultipathView(name="mpatha", device_name="dm-3", uuid="synthetic-uuid-77", path_device_name="sda",
                             alternate_path_device="sdb", lunid="synthetic-lun-77")
        self.write("details.json", {"slot_details": {"lab-1:shelf:0": {
            "system_id": "lab-1", "enclosure_id": "shelf", "slot": 0, "slot_fields": {
                "serial": serial, "gptid": "N/A", "device_name": "sda", "model": "SYNMODEL-9000", "logical_unit_id": "0",
                "size_bytes": 12026010112, "multipath": view.model_dump(mode="json")}},
            "lab-1:shelf:1": {"slot_fields": {"serial": "SYNMODEL-9000"}}, "lab-1:shelf:2": {"slot_fields": {"serial": short}},
            "lab-1:shelf:3": {"slot_fields": {"serial": "lab-1", "sas_address": number}}}})
        note = f"sda and da1 in lab-1, AB12, SYNMODEL-9000, 0, N/A, 2026-01-01T00:00:00Z 120260101 {serial.lower()}."
        self.write("mappings.json", {"slot_mappings": {"lab-1:shelf:0": {"notes": note, "slot": 0}}})
        self.write("config.yaml", {"systems": [{"id": "lab-1", "storage_views": [{
            "id": "v", "binding": {"serials": [serial], "device_names": ["sda"]}}]}]})
        self.insert("slot_events", id=1, observed_at="2025-01-01T00:00:00+00:00", system_id="lab-1", enclosure_key="shelf",
                    slot=0, slot_label="00", event_type="slot_identity_changed", previous_value=serial, current_value="sda",
                    serial=serial, details_json="{}")
        root = self.export()
        details = json.loads((root / "data/slot_detail_cache.json").read_text())["slot_details"]["lab-1:shelf:0"]
        fields = details["slot_fields"]
        alias, device = fields["serial"], fields["device_name"]
        self.assertRegex(alias, r"^serial-[0-9a-f]{12}$")
        self.assertEqual((fields["model"], fields["size_bytes"], details["system_id"]), ("SYNMODEL-9000", 12026010112, "lab-1"))
        self.assertEqual(fields["multipath"]["path_device_name"], device)
        self.assertNotIn("synthetic-", json.dumps(fields))
        self.assertEqual(json.loads((root / "data/slot_mappings.json").read_text())["slot_mappings"]["lab-1:shelf:0"]["notes"],
                         note.replace(serial.lower(), alias))
        binding = yaml.safe_load((root / "config/config.yaml").read_text())["systems"][0]["storage_views"][0]["binding"]
        self.assertEqual(binding, {"serials": [alias], "device_names": [device]})
        with closing(sqlite3.connect(root / "history/history.sqlite3")) as connection:
            self.assertEqual(connection.execute("SELECT serial, previous_value, current_value, system_id, enclosure_key, "
                                                "observed_at FROM slot_events").fetchone(),
                             (alias, alias, device, "lab-1", "shelf", "2025-01-01T00:00:00+00:00"))
        self.assertIn("This can't find:", (root / "debug/README.txt").read_text())

    def test_damaged_json_is_replaced_whole_with_either_option(self) -> None:
        self.insert("slot_events", id=1, observed_at="2025-01-01T00:00:00+00:00", system_id="lab-1", enclosure_key="shelf",
                    slot=0, slot_label="00", event_type="slot_identity_changed", details_json="{broken SYN0001QX0001")
        for secrets, identifiers in ((True, False), (False, True), (False, False)):
            with self.subTest(secrets=secrets, identifiers=identifiers):
                root = self.export(scrub_secrets=secrets, scrub_disk_identifiers=identifiers)
                with closing(sqlite3.connect(root / "history/history.sqlite3")) as connection:
                    details = connection.execute("SELECT details_json FROM slot_events").fetchone()[0]
                self.assertEqual(details, "REDACTED-DETAILS_JSON" if secrets or identifiers else "{broken SYN0001QX0001")

    def test_a_full_backup_is_never_scrubbed(self) -> None:
        planter = self.plant_everywhere()
        # Restorable files: the full backup checks them, a debug bundle only copies them.
        for name in ("config.yaml", "overrides.yaml", "profiles.yaml", "mappings.json", "aliases.json"):
            (self.root / name).unlink()
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE slot_state_current SET metric_observations_json = '{}'")
        root = self.unpack(self.service().export_bundle_to_file(
            packaging="zip", included_paths=["slot_detail_file", "history_db"]))
        self.assertEqual((root / "data/slot_detail_cache.json").read_bytes(), (self.root / "details.json").read_bytes())
        self.assertIn("history/history.sqlite3", self.left(root, planter.raw))

    def test_somebody_decided_about_every_text_field(self) -> None:
        undecided, gone = [], []
        types = {name: {field: info.annotation for field, info in model.model_fields.items()}
                 for name, model in all_models().items()}
        types["FailedDisk"] = typing.get_type_hints(FailedDisk)
        for name, fields_of in types.items():
            fine = set(FIELDS_WITHOUT_AN_IDENTIFIER.get(name, "").split())
            fields = {field for field, annotation in fields_of.items()
                      if holds_text(annotation) and not models_in(annotation)}
            undecided += [f"{name}.{field}" for field in fields - fine if not is_identifier(name, field)]
            gone += [f"{name}.{field}" for field in fine if field not in fields or is_identifier(name, field)]
        with closing(sqlite3.connect(self.database)) as connection:
            schema = history_schema(connection)
        for table, columns in schema.items():
            fine = set(f"{COLUMNS_WITHOUT_AN_IDENTIFIER.get(table, '')} {COLUMNS_READ_BY_ROW.get(table, '')}".split())
            texts = {column for column, declared in columns.items() if declared not in {"INTEGER", "REAL"}}
            undecided += [f"{table}.{column}" for column in texts - fine if column not in IDENTIFIER_FIELDS]
            gone += [f"{table}.{column}" for column in fine if column not in texts or column in IDENTIFIER_FIELDS]
        self.assertEqual(sorted(undecided), [], "Decide whether these hold a disk identifier. See the top of this file.")
        self.assertEqual(sorted(gone), [], "These are gone or are identifiers now. Remove them from the lists.")
        # A new source needs its models in MODELS and its file in plant_everywhere.
        self.assertEqual({key for key, group in BACKUP_GROUP_METADATA.items() if "debug" in group["bundle_types"]}, {
            "config_file", "runtime_overrides_file", "profile_file", "mapping_file", "sas_fabric_alias_file",
            "slot_detail_file", "history_db", "debug_state", "debug_readme"})

    def test_search_by_value(self) -> None:
        scrubber = DebugScrubber()
        wwn, uuid = "5000c5" + "0a" * 5, "1234abcd-" + "-".join(("1a2b",) * 3) + "-" + "0c" * 6
        fields, = scrubbed(scrubber, {"lunid": f"0x{wwn}", "logical_unit_id": f"0x{wwn.upper()}", "uuid": uuid,
                                       "serial": "SYNX12", "sas_address": "123456789012", "gptid": "UNKNOWN"})
        self.assertEqual(fields["lunid"], fields["logical_unit_id"])
        lun, serial = fields["lunid"], fields["serial"]
        for text, expected in (
            (f"naa.{wwn}", lun), (f"NAA.{wwn.upper()}!", f"{lun}!"), (f"/dev/disk/by-id/wwn-0x{wwn}", f"/dev/disk/by-id/wwn-{lun}"),
            (f"scsi-3{wwn}-part1", f"scsi-{lun}-part1"), (f"x{wwn}y", f"x{lun}y"),
            (" ".join((wwn[0], wwn[1:7], wwn[7:])), lun), ("é" + "-".join(re.findall("..", wwn)), f"é{lun}"),
            ("x" + ":".join(re.findall("..", wwn)) + "p1", f"x{lun}p1"),
            (f"{{{uuid.upper()}}}", f"{{{fields['uuid']}}}"), (uuid.replace("-", ""), fields["uuid"]),
            ("synx12/SYNX12", f"{serial}/{serial}"), ("SYNX123", "SYNX123"), ("status unknown", "status unknown"),
            ("n123456789012", f"n{fields['sas_address']}"), ("a" * 64, "a" * 64),
        ):
            with self.subTest(text):
                self.assertEqual(scrubber.sweep(text), expected)
        self.assertEqual(scrubber.sweep({wwn: 1, wwn.upper(): 123456789012, "n": 7}),
                         {lun: 1, f"{lun}-2": fields["sas_address"], "n": 7})

    def test_one_disk_has_one_alias_and_two_disks_have_two(self) -> None:
        """For random values in the names that udev, multipath, LUKS, GEOM, ESXi and the TrueNAS API give a disk."""
        hexes = ("0x{}", "/dev/disk/by-id/{}", "/dev/mapper/{}", "{{uuid}}{}")
        wrappers = {
            "wwn": (*hexes, "naa.{}", "wwn-0x{}", "scsi-3{}", "/dev/disk/by-id/scsi-3{}", "/dev/mapper/3{}",
                    "/dev/disk/by-id/dm-uuid-mpath-3{}", "disk/by-id/dm-uuid-part1-mpath-3{}", "multipath/{}",
                    "dm-name-enc-dm-uuid-mpath-3{}", "/dev/disk/by-dmuuid/mpath-3{}", "disk/by-dmuuid/dm-uuid-mpath-{}",
                    "/vmfs/devices/disks/naa.{}", "vml.0200000000{}", "vml.0200000000{}483732343041"),
            "eui": (*hexes, "eui.{}", "/dev/disk/by-id/nvme-eui.{}", "/vmfs/devices/disks/eui.{}", "scsi-2{}"),
            "uuid": (*hexes, "uuid.{}", "/dev/disk/by-id/nvme-uuid.{}", "gptid/{}", "/dev/gptid/{}", "luks-{}", "dm-name-luks-{}"),
            "serial": ("{}", "{{serial}}{}", "diskid/DISK-{}", "diskid/DISK-{}p2", "diskid/DISK-{}s1",
                       "/dev/diskid/DISK-{}p3"),
        }
        endings = ("", "-part1", "-part12", "p1", "p2", "s1", *(f":{number}" for number in range(1, 10)))
        luks = ("-luks-data", "-x", "-1-data", "-a", "-3", "-f-x", "-2b-data")
        rng = random.Random(2063)
        for turn in range(48):  # Each ending with each wrapper and a leading 2 and 3, and each other first digit.
            disks: list[tuple[str, str]] = []
            letters = "SY" + "".join(rng.choices("ABCDEFGHJKLMNPRTUVWXYZ0123456789", k=rng.randint(3, 14))) + "7"
            digits, wwn = str(rng.randrange(10**15, 10**16)), f"5000c5{rng.getrandbits(40):010x}"
            for base in (letters, digits, wwn.upper()):  # Serial numbers that look like a wrapped other one.
                disks += [("serial", form.format(base)) for form in (
                    "{}", "{}S1", "{}S2", "{}P1", "{}P2", "2{}", "3{}", "DISK-{}", "ATA-{}", "ENC-{}", "{}-PART1")]
            names = [(disk, wrapper.format(disk[1])) for disk in disks for wrapper in wrappers["serial"]]
            for first_digit in sorted({"2", "3", f"{turn % 16:x}"}):
                wwn, naa, eui, uuid = (
                    f"{first_digit}{rng.getrandbits(4 * size):0{size}x}" for size in (15, 31, 15, 31))
                shifted = f"{wwn[1:]}{turn % 9 + 1}"  # Another disk, if the first digit went and ":1" came in.
                ids = [("wwn", wwn), ("wwn", shifted), ("wwn", naa), ("eui", eui),
                       ("uuid", "-".join((uuid[:8], uuid[8:12], uuid[12:16], uuid[16:20], uuid[20:])))]
                disks += ids
                for disk in ids:
                    grouped = ":".join(re.findall("..", disk[1].replace("-", "")))
                    names += [(disk, disk[1]), (disk, grouped)]
                    names += [(disk, wrapper.format(disk[1]) + endings[(turn + number) % len(endings)])
                              for number, wrapper in enumerate((*wrappers[disk[0]], f"naa.{grouped}"))]
                names += [(ids[-1], f"/dev/disk/by-id/dm-uuid-CRYPT-LUKS{version}-{uuid}{luks[(turn + version) % len(luks)]}")
                          for version in (1, 2)]
            rows = [(disk, {rng.choice(("gptid", "device_name", "identifiers", "logical_unit_id")): name})
                    for disk, name in names]
            rows += [(disk, {"serial": disk[1]}) for disk in disks if disk[0] == "serial"]
            rng.shuffle(rows)
            scrubber = DebugScrubber()
            half = len(rows) // 2
            first, second = scrubbed(scrubber, [row for _, row in rows[:half]], [row for _, row in rows[half:]])
            aliases: dict[tuple[str, str], set[str]] = {}
            for (disk, _), row in zip(rows, first + second, strict=True):
                aliases.setdefault(disk, set()).update(row.values())
            self.assertEqual({disk: found for disk, found in aliases.items() if len(found) != 1}, {})
            alias = {disk: found.pop() for disk, found in aliases.items()}
            self.assertEqual(len(set(alias.values())), len(disks))
            for disk in disks:  # The whole value goes, not only the part that is also another disk.
                for spelling in (disk[1], disk[1].lower(), disk[1].upper()):
                    self.assertEqual(scrubber.sweep(f"bay 3: {spelling}, ok"), f"bay 3: {alias[disk]}, ok")
            # "DISK-…p2" is a partition and "DISK-…P2" another disk. A field shows it by case, the search ignores case.
            meant: dict[str, set[tuple[str, str]]] = {}
            for disk, name in names:
                meant.setdefault(name.lower(), set()).add(disk)
            for disk, name in names:
                if len(meant[name.lower()]) > 1:
                    continue
                note = scrubber.sweep(f"bay 3: {name}, ok")
                self.assertIn(alias[disk], note, name)
                self.assertNotIn(disk[1].lower(), note.lower())

    def test_an_id_that_starts_with_2_or_3_keeps_that_digit(self) -> None:
        vmfs, luks = "/vmfs/devices/disks/", "/dev/disk/by-id/dm-uuid-CRYPT-LUKS2-"
        # Put together here, so that none looks like the ID of a real disk.
        wwn, other, third = ("000c500" + digits for digits in ("11223344", "55667788", "99887766"))
        eui, uuid = "2000253" + "889010000", "1223344-" + "-".join(("aaaa", "4bbb", "8ccc")) + "-" + "112233445566"
        rows = (
            (f"2{wwn}", f"{vmfs}naa.2{wwn}:1"), (f"3{wwn}", f"{vmfs}naa.3{wwn}:1"), (f"2{other}", f"{vmfs}naa.2{other}:1"),
            (eui, f"{vmfs}eui.{eui}:1"), (f"2{third}", f"vml.02000000002{third}:1"), (f"2{uuid}", f"uuid.2{uuid}:1"),
            *((f"{first}{uuid}", f"{luks}{first}{uuid.replace('-', '')}-1-data") for first in "23"),
        )
        fields, notes, bare = scrubbed(DebugScrubber(), [{"gptid": name} for _, name in rows],
                                       [f"see {value}" for value, _ in rows], [{"logical_unit_id": rows[2][0]}])
        self.assertEqual(notes, [f"see {field['gptid']}" for field in fields])
        self.assertEqual(len(set(notes)), len({value for value, _ in rows}))
        self.assertEqual(bare[0]["logical_unit_id"], fields[2]["gptid"])

    def test_a_serial_number_inside_a_longer_name(self) -> None:
        serial, wwn = "SYNZL20ABCD", "5000c5" + "0a" * 5
        for name in (f"/dev/disk/by-id/ata-SYN16000NM-2KK103_{serial}-part1", f"scsi-SSYN_MODEL9000_{serial}",
                     f"nvme-SYN_MODEL_{serial}_1", f"t10.ATA_____SYN_MODEL_____{serial}", f"{serial}_{wwn}",
                     f"{{serial_lunid}}{serial}      _{wwn}"):
            with self.subTest(name):
                scrubber = DebugScrubber()
                scrubber.scrub_payload([{"device_name": name}, {"model": "SYN16000NM-2KK103"}])
                self.assertRegex(scrubber.sweep(f"see {serial.lower()}."), r"^see serial-[0-9a-f]{12}\.$")
                if wwn in name:
                    self.assertNotIn(wwn, scrubber.sweep(f"naa.{wwn}"))
        for serial in ("HD7W2VA592", "0XSYNZL4"):  # The form of a kernel name and of a hex number.
            scrubber = DebugScrubber()
            scrubber.scrub_payload({"device_name": f"{{serial}}{serial}"})
            self.assertNotIn(serial, scrubber.sweep(f"see {serial}."))
        for name, model, note in (("ata-SYN_SSD_870_EVO_500GB", "x", "500GB"), ("ata-SYN_MZ7LH960HAJR", "SYN MZ7LH960HAJR", "MZ7LH960HAJR"),
                                  ("scsi-0QEMU_QEMU_HARDDISK_drive-scsi0", "x", "drive-scsi0 HARDDISK")):
            with self.subTest(name):
                scrubber = DebugScrubber()
                scrubber.scrub_payload({"device_name": name, "model": model})
                self.assertEqual(scrubber.sweep(note), note)
        for event_first in (True, False):
            with self.subTest(known_serial_with_model=event_first):
                scrubber = DebugScrubber()
                learn = [
                    lambda: scrubber.scrub_payload({"serial": "SYNZL003", "model": "Model SYNZL003"}),
                    lambda: scrubber._event_value("slot_identity_changed", "ata-Fake_SYNZL003", scrubber._learn, learning=True),
                ]
                for step in reversed(learn) if event_first else learn:
                    step()
                alias = scrubber.sweep({"serial": "SYNZL003"})["serial"]
                self.assertEqual(scrubber.sweep("bay 1: SYNZL003 failed"), f"bay 1: {alias} failed")

    def test_the_order_of_reading_changes_nothing(self) -> None:
        """Also when a serial number is written like a wrapped ID: a note with the plain form gets the same alias."""
        rng = random.Random(2121)
        kinds = ("serial", "serial", "lunid", "gptid", "device_name", "identifiers", "event")
        forms = ("0x{}", "0x{}", "{}", "naa.{}", "scsi-3{}", "/dev/disk/by-id/wwn-0x{}-part1", "{{serial}}0x{}", "diskid/DISK-{}p1", "{}p1")
        for turn in range(150):
            ids = f"5000c5{rng.getrandbits(40):010x}", f"{rng.getrandbits(128):032x}"
            rows = [{rng.choice(kinds): rng.choice(forms).format(rng.choice(ids))} for _ in range(rng.randint(2, 6))]
            notes = [f"bay 3: {value}, ok" for value in (*ids, *(value for row in rows for value in row.values()))]
            results = []
            for _ in range(6):
                scrubber = DebugScrubber()
                for row in rng.sample(rows, len(rows)):
                    if "event" in row:
                        scrubber._event_value("slot_identity_changed", row["event"], scrubber._learn, learning=True)
                    else:
                        scrubber.scrub_payload(row)
                events = [scrubber._scrub_event("slot_identity_changed", row["event"]) for row in rows if "event" in row]
                results.append((scrubber.sweep(notes), scrubber.sweep(rows), events))
            with self.subTest(turn, rows=rows):
                self.assertTrue(all(result == results[0] for result in results))
                for value, note in zip(ids, results[0][0], strict=False):
                    if {"serial": f"0x{value}"} in rows and any(f"0x{value}" in row.values() and "serial" not in row for row in rows):
                        self.assertNotIn(value, note)

    def test_the_longest_value_at_a_place_is_replaced(self) -> None:
        uuid = "12345678-aaaa-4bbb-8ccc-" + "0a" * 6
        scrubber = DebugScrubber()
        fields, = scrubbed(scrubber, {"serial": "12345678", "uuid": uuid})
        for note in (uuid, uuid.replace("-", ":"), uuid.replace("-", " "), uuid.replace("-", "")):
            with self.subTest(note):
                self.assertEqual(scrubber.sweep(f"id {note}, bay 12345678"), f"id {fields['uuid']}, bay {fields['serial']}")

    def test_an_id_that_is_also_a_serial_number_is_found_in_any_groups(self) -> None:
        for sizes in ((8, 4, 4, 4, 12), (2,) * 16, (2,) * 8, (1, 6, 9)):
            digits = "50a0c5" + "0b" * (sum(sizes) // 2 - 3)
            groups = [digits[sum(sizes[:number]):sum(sizes[:number + 1])] for number in range(len(sizes))]
            spellings = [separator.join(groups) for separator in ("-", ":", " ", "")]
            for value in spellings:
                for rows in ([{"uuid": value}, {"serial": value}], [{"serial": value}, {"uuid": f"naa.{value}"}]):
                    with self.subTest(rows=rows):
                        scrubber = DebugScrubber()
                        alias, = {found for row in scrubbed(scrubber, *rows) for found in row.values()}
                        for spelling in spellings:
                            self.assertEqual(scrubber.sweep(f"id {spelling}, ok"), f"id {alias}, ok")

    def test_a_serial_number_that_only_an_event_has(self) -> None:
        """Whether "…p1" is a partition depends on it, as on one in a disk field."""
        for serial, disk, whole in (("SYN-AB1234p1", "SYN-AB1234p1", True), ("SYN-AB1234", "SYN-AB1234p1", True),
                                    ("SYN-AB1234P1", "SYN-AB1234p1", False)):
            for event_first in (True, False):
                with self.subTest(serial, event_first=event_first):
                    scrubber = DebugScrubber()
                    learn = [lambda: scrubber._event_value("slot_identity_changed", serial, scrubber._learn, learning=True),
                             lambda: scrubber.scrub_payload({"device_name": f"diskid/DISK-{disk}"})]
                    for step in learn if event_first else reversed(learn):
                        step()
                    event = scrubber._scrub_event("slot_identity_changed", serial)
                    device = scrubber.sweep({"device_name": f"diskid/DISK-{disk}"})["device_name"]
                    self.assertEqual(event == device, whole)
                    self.assertEqual(scrubber.sweep(f"bay 3: {serial}, ok"), f"bay 3: {event}, ok")

    def test_two_serials_that_differ_only_by_0x_keep_two_aliases_with_an_event(self) -> None:
        """A bay swap between 0x12345678 and 12345678 stays visible in History."""
        for event_first in (True, False):
            with self.subTest(event_first=event_first):
                scrubber = DebugScrubber()
                learn = [
                    lambda: scrubber.scrub_payload([{"serial": "0x12345678"}, {"serial": "12345678"}]),
                    lambda: [scrubber._event_value("slot_identity_changed", v, scrubber._learn, learning=True)
                             for v in ("0x12345678", "12345678")],
                ]
                for step in reversed(learn) if event_first else learn:
                    step()
                old = scrubber._scrub_event("slot_identity_changed", "0x12345678")
                new = scrubber._scrub_event("slot_identity_changed", "12345678")
                self.assertNotEqual(old, new)
                self.assertEqual(scrubber.sweep({"serial": "0x12345678"})["serial"], old)
                self.assertEqual(scrubber.sweep({"serial": "12345678"})["serial"], new)
                self.assertEqual(scrubber.sweep("bay 0x12345678 -> 12345678"), f"bay {old} -> {new}")

    def test_an_id_of_an_event_that_else_only_a_transport_address_holds(self) -> None:
        """A transport address is replaced in its own field only, but a note can name the ID of the event."""
        disk_id = "5000c5" + "0a" * 5
        for value in (disk_id, f"0x{disk_id}", f"naa.{disk_id}", f"diskid/DISK-0x{disk_id}"):
            for event_first in (True, False):
                with self.subTest(value, event_first=event_first):
                    scrubber = DebugScrubber()
                    learn = [lambda: scrubber._event_value("slot_identity_changed", value, scrubber._learn, learning=True),
                             lambda: scrubber.scrub_payload({"raw_status": {"transport_address": f"0x{disk_id}"}})]
                    for step in learn if event_first else reversed(learn):
                        step()
                    event = scrubber._scrub_event("slot_identity_changed", value)
                    self.assertNotIn(disk_id, event)
                    self.assertEqual(scrubber.sweep(f"removed {disk_id}"), f"removed {event}")
                    self.assertNotIn(disk_id, str(scrubber.sweep({"transport_address": f"0x{disk_id}"})))

    def test_an_event_with_a_shelf_id_makes_that_id_searched_in_notes(self) -> None:
        shelf_id = "50030480" + "11223344"
        plain = DebugScrubber()
        plain.scrub_payload({"enclosure_identifier": shelf_id, "identifiers": [shelf_id]})
        self.assertEqual(plain.sweep(f"shelf {shelf_id}"), f"shelf {shelf_id}")
        for value in (shelf_id, f"0x{shelf_id}", f"naa.{shelf_id}"):
            for event_first in (True, False):
                with self.subTest(value, event_first=event_first):
                    scrubber = DebugScrubber()
                    learn = [
                        lambda: scrubber._event_value("slot_identity_changed", value, scrubber._learn, learning=True),
                        lambda: scrubber.scrub_payload({"enclosure_identifier": shelf_id, "identifiers": [shelf_id]}),
                    ]
                    for step in learn if event_first else reversed(learn):
                        step()
                    event = scrubber._scrub_event("slot_identity_changed", value)
                    self.assertNotIn(shelf_id, event)
                    self.assertEqual(scrubber.sweep(f"removed {shelf_id}"), f"removed {event}")

    def test_file_names_and_files_that_are_not_utf8(self) -> None:
        if shutil.which("7z") is None:
            self.skipTest("7z is not installed")
        serials = ["SYNSER9001AB", "PROFILES", "SEGMENT-0001", "HISTORY.SQLITE3"]
        self.write("details.json", {"slot_details": {"0": {"slot_fields": {"serial": serials}}}})
        self.write("profiles.yaml", {"profiles": []})
        keys = self.root / "ssh"
        keys.mkdir()
        contents = {name: b"# caf\xe9 synser9001ab " + str(number).encode()
                    for number, name in enumerate(("SYNSER9001AB.txt", "synser9001ab.txt", "id_lab"))}
        for name, content in contents.items():
            (keys / name).write_bytes(content)
        root = self.export("7z", included_paths=["slot_detail_file", "profile_file", "history_db"])
        files = [path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()]
        manifest = json.loads((root / "manifest.json").read_text())
        self.assertEqual(sorted(files), sorted(["manifest.json", *(row["archive_path"] for row in manifest["files"])]))
        self.assertLessEqual({"config/profiles.yaml", "history/history.sqlite3"}, set(files))
        self.assertFalse(any(name.startswith("config/ssh/") for name in files))
        self.assertEqual(self.left(root, serials[:1]), {})


if __name__ == "__main__":
    unittest.main()
