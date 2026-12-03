"""Missing SMART observations are provenance, never numeric history samples."""
from __future__ import annotations

import json
import logging
import math
import sqlite3
from typing import Any

from history_service.domain import MetricSample, SlotStateRecord

# A century of continuous operation is a generous ceiling for a physical disk.
MAX_POWER_ON_HOURS = 876_600
STATES = ("absent", "refused", "invalid", "unavailable")


# Keep the base schema and release-era slot upserts unchanged. The trigger also
# runs for older binaries: replacing a disk must never inherit its predecessor's markers.
DISK_IDENTITY_FIELDS = ("serial", "model", "gptid", "logical_unit_id", "disk_identity_key")


def has_observation_column(connection: sqlite3.Connection) -> bool:
    return any(row[1] == "metric_observations_json"
               for row in connection.execute("PRAGMA table_info(slot_state_current)").fetchall())


def prepare_observation_write(connection: sqlite3.Connection) -> None:
    # SQLite DDL doesn't begin a transaction implicitly. Serialize the first
    # writers and roll back the schema along with a failed observation batch.
    connection.execute("BEGIN IMMEDIATE")
    if not has_observation_column(connection):
        connection.execute("ALTER TABLE slot_state_current ADD COLUMN metric_observations_json TEXT NOT NULL DEFAULT '{}'")
    fields = ("present", *DISK_IDENTITY_FIELDS)
    changed = " OR ".join(f"OLD.{name} IS NOT NEW.{name}" for name in fields)
    connection.execute(f"""
        CREATE TRIGGER IF NOT EXISTS clear_replaced_disk_observations
        AFTER UPDATE OF {', '.join(fields)} ON slot_state_current
        WHEN NEW.metric_observations_json != '{{}}' AND ({changed})
        BEGIN
            UPDATE slot_state_current SET metric_observations_json = '{{}}' WHERE rowid = NEW.rowid;
        END
    """)


def valid_lifetime(value: Any) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and 0 <= value <= MAX_POWER_ON_HOURS and (not isinstance(value, float) or value.is_integer()))


def build_metric_samples(slot_record: SlotStateRecord, summary: dict[str, Any], observed_at: str,
                         field_names: tuple[str, ...], *, states: dict | None = None,
                         reason_code: str | None = None, logger: logging.Logger) -> list[MetricSample]:
    samples = []
    unread = summary.get("unread_fields")
    reason = summary.get("unavailable_reason")
    for field_name in field_names:
        value = summary.get(field_name)
        state = None
        if isinstance(unread, list) and field_name in unread and value is None:
            state = "refused"
        elif reason in ("absent", "refused", "unavailable") or summary.get("available") is False:
            state = reason if reason in STATES else "unavailable"
        elif value is None:
            state = "absent"
        elif field_name == "power_on_hours" and not valid_lifetime(value):
            state = "invalid"
            if isinstance(value, (int, float)) and value < 0:
                logger.warning("Skipping negative power_on_hours for system %s, enclosure %s, slot %s",
                               slot_record.system_id, slot_record.enclosure_key, slot_record.slot)
        elif (not isinstance(value, (int, float)) or isinstance(value, int) and not -(2**63) <= value < 2**63
              or isinstance(value, float) and not math.isfinite(value)):
            state = "invalid"
        if states is not None:
            # Null in a JSON merge patch clears a preceding non-reading on recovery.
            # An omitted nested key would retain a prior batch failure's reason in json_patch.
            states[field_name] = {"state": state, "observed_at": observed_at, "reason_code": reason_code} if state else None
        if state:
            continue
        value_integer = int(value) if isinstance(value, int) else None
        value_real = value if isinstance(value, float) else None
        samples.append(
            MetricSample(
                observed_at=observed_at,
                system_id=slot_record.system_id,
                system_label=slot_record.system_label,
                enclosure_key=slot_record.enclosure_key,
                enclosure_id=slot_record.enclosure_id,
                enclosure_label=slot_record.enclosure_label,
                slot=slot_record.slot,
                slot_label=slot_record.slot_label,
                metric_name=field_name,
                value_integer=value_integer,
                value_real=value_real,
                device_name=slot_record.device_name,
                serial=slot_record.serial,
                model=slot_record.model,
                state=slot_record.state,
                gptid=slot_record.gptid,
                persistent_id_label=slot_record.persistent_id_label,
                disk_identity_key=slot_record.disk_identity_key,
                logical_unit_id=slot_record.logical_unit_id,
                sas_address=slot_record.sas_address,
            )
        )
    return samples


def apply_observations(payload: dict, encoded: str | None) -> dict:
    """Do not promote a retained sample over a later non-reading."""
    current = {}
    lifetime = payload["latest_values"].get("power_on_hours")
    if lifetime is not None and not valid_lifetime(lifetime):
        current["power_on_hours"] = {"state": "invalid", "observed_at": payload["metrics"]["power_on_hours"][0]["observed_at"]}
        payload["latest_values"]["power_on_hours"] = None  # Leave the historical sample intact.
    if encoded and encoded != "{}":
        for name, marker in json.loads(encoded).items():
            if name not in payload["latest_values"]:
                continue
            samples = payload["metrics"][name]
            if samples and samples[0]["observed_at"] > marker["observed_at"]:
                continue
            current[name] = marker
            payload["latest_values"][name] = None
    if current:
        payload["metric_observations"] = current
    return payload
