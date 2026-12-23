"""Replaces secrets and disk identifiers in a debug bundle."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit


class DebugScrubber:
    SECRET_FIELD_NAMES = {
        "api_key",
        "api_password",
        "refresh_token",
        "password",
        "sudo_password",
        "passphrase",
        "bootstrap_password",
        "bootstrap_sudo_password",
        "public_key",
    }
    HOST_FIELD_NAMES = {"host", "truenas_host", "ssh_host", "tls_server_name", "connect_host", "server_hostname"}
    USER_FIELD_NAMES = {"api_user", "ssh_user", "bootstrap_user", "service_user"}
    PATH_FIELD_NAMES = {
        "key_path",
        "known_hosts_path",
        "tls_ca_bundle_path",
        "config_file",
        "runtime_overrides_file",
        "profile_file",
        "mapping_file",
        "sas_fabric_alias_file",
        "slot_detail_cache_file",
        "log_file",
        "history_db",
        "bundle_path",
        "source_path",
        "private_path",
        "public_path",
        "runtime_private_path",
        "runtime_public_path",
    }
    DEVICE_NAME_FIELD_NAMES = {"device_name", "multipath_device"}
    DEVICE_IDENTIFIER_FIELD_NAMES = {
        "serial",
        "gptid",
        "disk_identity_key",
        "logical_unit_id",
        "sas_address",
        "attached_sas_address",
        "transport_address",
        "persistent_id",
        "candidate_id",
        "multipath_lunid",
    }
    HOST_LIST_FIELD_NAMES = {"extra_hosts", "ssh_extra_hosts"}
    DEVICE_NAME_LIST_FIELD_NAMES = {"smart_device_names"}
    IDENTIFIER_LIST_FIELD_NAMES = {"identifiers"}

    def __init__(
        self,
        *,
        scrub_secrets: bool = True,
        scrub_disk_identifiers: bool = True,
    ) -> None:
        self.scrub_secrets = scrub_secrets
        self.scrub_disk_identifiers = scrub_disk_identifiers
        self._host_aliases: dict[str, str] = {}
        self._path_aliases: dict[str, str] = {}
        self._user_aliases: dict[str, str] = {}
        self._device_name_aliases: dict[str, str] = {}

    def scrub_payload(self, value: Any, *, parent_key: str | None = None) -> Any:
        if isinstance(value, dict):
            scrubbed: dict[str, Any] = {}
            for key, child in value.items():
                key_text = str(key)
                normalized_key = key_text.lower()
                if self.scrub_secrets and normalized_key in self.SECRET_FIELD_NAMES:
                    scrubbed[key_text] = self._secret_placeholder(normalized_key, child)
                elif self.scrub_secrets and normalized_key in self.HOST_FIELD_NAMES:
                    scrubbed[key_text] = self.alias_host(child)
                elif self.scrub_secrets and normalized_key in self.USER_FIELD_NAMES:
                    scrubbed[key_text] = self.alias_user(child)
                elif self.scrub_secrets and normalized_key in self.PATH_FIELD_NAMES:
                    scrubbed[key_text] = self.alias_path(child)
                elif self.scrub_disk_identifiers and normalized_key in self.DEVICE_NAME_FIELD_NAMES:
                    scrubbed[key_text] = self.alias_device_name(child)
                elif self.scrub_disk_identifiers and normalized_key in self.DEVICE_IDENTIFIER_FIELD_NAMES:
                    scrubbed[key_text] = self.alias_identifier(normalized_key, child)
                elif normalized_key == "details_json" and isinstance(child, str):
                    scrubbed[key_text] = self.scrub_json_text(child)
                else:
                    scrubbed[key_text] = self.scrub_payload(child, parent_key=normalized_key)
            return scrubbed
        if isinstance(value, list):
            normalized_parent = str(parent_key or "").lower()
            if self.scrub_secrets and normalized_parent in self.HOST_LIST_FIELD_NAMES:
                return [self.alias_host(item) for item in value]
            if self.scrub_disk_identifiers and normalized_parent in self.DEVICE_NAME_LIST_FIELD_NAMES:
                return [self.alias_device_name(item) for item in value]
            if self.scrub_disk_identifiers and normalized_parent in self.IDENTIFIER_LIST_FIELD_NAMES:
                return [self.alias_identifier("identifier", item) for item in value]
            return [self.scrub_payload(item, parent_key=parent_key) for item in value]
        return value

    def scrub_json_text(self, raw_text: str) -> str:
        if not self.scrub_secrets and not self.scrub_disk_identifiers:
            return raw_text
        try:
            decoded = json.loads(raw_text)
        except json.JSONDecodeError:
            if self.scrub_secrets:
                return self._secret_placeholder("details_json", raw_text)
            return raw_text
        return json.dumps(self.scrub_payload(decoded), sort_keys=True)

    def alias_host(self, value: Any) -> Any:
        text = str(value or "").strip()
        if not text:
            return value
        if text in self._host_aliases:
            return self._host_aliases[text]
        alias_host = f"redacted-host-{len(self._host_aliases) + 1:02d}.invalid"
        if "://" in text:
            parsed = urlsplit(text)
            alias_netloc = alias_host
            if parsed.port:
                alias_netloc = f"{alias_netloc}:{parsed.port}"
            alias_value = urlunsplit((parsed.scheme or "https", alias_netloc, parsed.path, parsed.query, parsed.fragment))
        else:
            alias_value = alias_host
        self._host_aliases[text] = alias_value
        return alias_value

    def alias_user(self, value: Any) -> Any:
        text = str(value or "").strip()
        if not text:
            return value
        if text not in self._user_aliases:
            self._user_aliases[text] = f"user-{len(self._user_aliases) + 1:02d}"
        return self._user_aliases[text]

    def alias_path(self, value: Any) -> Any:
        text = str(value or "").strip()
        if not text:
            return value
        if text not in self._path_aliases:
            suffix = Path(text).suffix
            self._path_aliases[text] = f"/redacted/path-{len(self._path_aliases) + 1:02d}{suffix}"
        return self._path_aliases[text]

    def alias_device_name(self, value: Any) -> Any:
        text = str(value or "").strip()
        if not text:
            return value
        if text not in self._device_name_aliases:
            self._device_name_aliases[text] = f"device-{len(self._device_name_aliases) + 1:02d}"
        return self._device_name_aliases[text]

    @staticmethod
    def alias_identifier(category: str, value: Any) -> Any:
        text = str(value or "").strip()
        if not text:
            return value
        digest = hashlib.sha256(f"{category}:{text}".encode("utf-8")).hexdigest()[:12]
        return f"{category}-{digest}"

    @staticmethod
    def _secret_placeholder(category: str, value: Any) -> Any:
        if value in {None, ""}:
            return value
        return f"REDACTED-{category.upper()}"


def build_scrubbed_history_snapshot_file(
    snapshot_path: Path,
    scrubber: DebugScrubber,
    target_path: Path,
) -> Path:
    shutil.copyfile(snapshot_path, target_path)
    connection = sqlite3.connect(target_path)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA secure_delete=ON")
        (
            slot_state_rules,
            slot_event_rules,
            metric_sample_rules,
            metric_rollup_rules,
        ) = _history_scrubbing_rules(scrubber)
        if slot_state_rules:
            _scrub_history_table(connection, "slot_state_current", slot_state_rules)
        if slot_event_rules:
            _scrub_history_table(connection, "slot_events", slot_event_rules)
        if metric_sample_rules:
            _scrub_history_table(connection, "metric_samples", metric_sample_rules)
        if metric_rollup_rules:
            _scrub_history_table(connection, "metric_rollups", metric_rollup_rules)
        connection.commit()
        connection.execute("VACUUM")
    finally:
        connection.close()
    return target_path


def _history_scrubbing_rules(
    scrubber: DebugScrubber,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    slot_state_rules: dict[str, Any] = {}
    slot_event_rules: dict[str, Any] = {}
    metric_sample_rules: dict[str, Any] = {}
    metric_rollup_rules: dict[str, Any] = {}
    if scrubber.scrub_disk_identifiers:
        common_rules = {
            "device_name": scrubber.alias_device_name,
            "serial": lambda value: scrubber.alias_identifier("serial", value),
            "gptid": lambda value: scrubber.alias_identifier("gptid", value),
            "persistent_id_label": lambda value: scrubber.alias_identifier("persistent_id", value),
            "disk_identity_key": lambda value: scrubber.alias_identifier("disk_identity_key", value),
            "logical_unit_id": lambda value: scrubber.alias_identifier("logical_unit_id", value),
            "sas_address": lambda value: scrubber.alias_identifier("sas_address", value),
        }
        slot_state_rules.update(
            {
                **common_rules,
                "multipath_device": scrubber.alias_device_name,
                "multipath_lunid": lambda value: scrubber.alias_identifier("multipath_lunid", value),
            }
        )
        slot_event_rules.update(common_rules)
        metric_sample_rules.update(common_rules)
        metric_rollup_rules.update(common_rules)
    if scrubber.scrub_secrets or scrubber.scrub_disk_identifiers:
        slot_event_rules["details_json"] = scrubber.scrub_json_text
    return slot_state_rules, slot_event_rules, metric_sample_rules, metric_rollup_rules


def _scrub_history_table(
    connection: sqlite3.Connection,
    table_name: str,
    scrubbing_rules: dict[str, Any],
) -> None:
    cursor = connection.execute(f"SELECT rowid AS _rowid_, * FROM {table_name}")
    while rows := cursor.fetchmany(500):
        for row in rows:
            updates: dict[str, Any] = {}
            for column_name, scrubber in scrubbing_rules.items():
                if column_name not in row.keys():
                    continue
                value = row[column_name]
                if value in {None, ""}:
                    continue
                scrubbed = scrubber(value)
                if scrubbed != value:
                    updates[column_name] = scrubbed
            if not updates:
                continue
            set_clause = ", ".join(f"{column} = ?" for column in updates)
            parameters = [updates[column] for column in updates] + [row["_rowid_"]]
            connection.execute(
                f"UPDATE {table_name} SET {set_clause} WHERE rowid = ?",
                parameters,
            )
