"""Missing SMART observations are provenance, never numeric history samples."""
from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
from datetime import datetime
from typing import Any

from history_service.domain import MetricSample, SlotStateRecord, history_utc_instant
from history_service.operation_bounds import ALLOWED_HISTORY_METRICS

# A century of continuous operation is a generous ceiling for a physical disk.
MAX_POWER_ON_HOURS = 876_600
STATES = ("absent", "refused", "invalid", "unavailable")
OBSERVATION_STATES = frozenset(STATES)
OBSERVATION_REASON_CODES = frozenset({"smart_batch_failed", "ui_api_auth_failed"})
MAX_METRIC_OBSERVATIONS_JSON_BYTES = 4096
MAX_OBSERVATION_TIMESTAMP_BYTES = 128
_OBSERVATION_MARKER_FIELDS = frozenset({"state", "observed_at", "reason_code"})
_OBSERVATION_REQUIRED_FIELDS = frozenset({"state", "observed_at"})
INVALID_METRIC_OBSERVATIONS_MESSAGE = (
    "History database metric observation data is invalid; expected a bounded object "
    "using known metric, state, and reason codes."
)
OVERSIZED_METRIC_OBSERVATIONS_MESSAGE = (
    "History database metric observation data exceeds the "
    f"{MAX_METRIC_OBSERVATIONS_JSON_BYTES}-byte per-row limit."
)
logger = logging.getLogger(__name__)
_corrupt_warning_lock = threading.Lock()
_corrupt_warning_emitted = False


class MetricObservationValidationError(ValueError):
    """A restored or stored SMART observation marker is not safe to consume."""


def _invalid_observations(*, oversized: bool = False) -> MetricObservationValidationError:
    return MetricObservationValidationError(
        OVERSIZED_METRIC_OBSERVATIONS_MESSAGE if oversized else INVALID_METRIC_OBSERVATIONS_MESSAGE
    )


def _object_without_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _invalid_observations()
        result[key] = value
    return result


def decode_metric_observations(encoded: Any) -> dict[str, dict[str, str]]:
    """Decode one bounded marker object, refusing ambiguous or unknown fields."""
    if not isinstance(encoded, str):
        raise _invalid_observations()
    try:
        encoded_size = len(encoded.encode("utf-8"))
    except UnicodeError as exc:
        raise _invalid_observations() from exc
    if encoded_size > MAX_METRIC_OBSERVATIONS_JSON_BYTES:
        raise _invalid_observations(oversized=True)
    try:
        decoded = json.loads(encoded, object_pairs_hook=_object_without_duplicate_keys)
    except MetricObservationValidationError:
        raise
    except (json.JSONDecodeError, RecursionError, TypeError, ValueError) as exc:
        raise _invalid_observations() from exc
    if not isinstance(decoded, dict):
        raise _invalid_observations()
    for name, marker in decoded.items():
        if name not in ALLOWED_HISTORY_METRICS or not isinstance(marker, dict):
            raise _invalid_observations()
        fields = frozenset(marker)
        if not _OBSERVATION_REQUIRED_FIELDS.issubset(fields) or not fields.issubset(_OBSERVATION_MARKER_FIELDS):
            raise _invalid_observations()
        state = marker.get("state")
        if not isinstance(state, str) or state not in OBSERVATION_STATES:
            raise _invalid_observations()
        observed_at = marker.get("observed_at")
        if not isinstance(observed_at, str):
            raise _invalid_observations()
        try:
            if len(observed_at.encode("utf-8")) > MAX_OBSERVATION_TIMESTAMP_BYTES:
                raise _invalid_observations()
            parsed_time = datetime.fromisoformat(
                f"{observed_at[:-1]}+00:00" if observed_at.endswith("Z") else observed_at
            )
        except MetricObservationValidationError:
            raise
        except (UnicodeError, ValueError, OverflowError) as exc:
            raise _invalid_observations() from exc
        if parsed_time.tzinfo is None:
            raise _invalid_observations()
        if "reason_code" in marker:
            reason_code = marker.get("reason_code")
            if not isinstance(reason_code, str) or reason_code not in OBSERVATION_REASON_CODES:
                raise _invalid_observations()
    return decoded


def valid_metric_observations(encoded: Any) -> bool:
    try:
        decode_metric_observations(encoded)
    except Exception:
        # SQLite user-defined functions must reduce malformed rows to false;
        # an escaping exception becomes OperationalError and rolls back good samples.
        return False
    return True


def require_valid_metric_observations(connection: sqlite3.Connection) -> None:
    """Refuse a restored database whose optional marker column is not bounded."""
    if not has_observation_column(connection):
        return
    bad_shape = connection.execute(
        """
        SELECT typeof(metric_observations_json),
               length(CAST(metric_observations_json AS BLOB))
        FROM slot_state_current
        WHERE typeof(metric_observations_json) != 'text'
           OR length(CAST(metric_observations_json AS BLOB)) > ?
        LIMIT 1
        """,
        (MAX_METRIC_OBSERVATIONS_JSON_BYTES,),
    ).fetchone()
    if bad_shape is not None:
        raise _invalid_observations(
            oversized=isinstance(bad_shape[1], int)
            and bad_shape[1] > MAX_METRIC_OBSERVATIONS_JSON_BYTES
        )
    for (encoded,) in connection.execute(
        """
        SELECT metric_observations_json
        FROM slot_state_current
        WHERE metric_observations_json != '{}'
        """
    ):
        decode_metric_observations(encoded)


def _warn_corrupt_observations_once() -> None:
    global _corrupt_warning_emitted
    if _corrupt_warning_emitted:
        return
    with _corrupt_warning_lock:
        if _corrupt_warning_emitted:
            return
        logger.warning(
            "Ignoring corrupt stored SMART observation provenance; history values remain readable."
        )
        _corrupt_warning_emitted = True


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


def update_metric_observations(
    connection: sqlite3.Connection,
    updates: list[tuple[str, str, str, int]],
) -> None:
    """Patch observation rows, replacing any corrupt stored base object first."""
    if not updates:
        return
    clear_only: list[tuple[str, str, str, int]] = []
    active_updates: list[tuple[str, str, str, int]] = []
    for item in updates:
        encoded_patch = item[0]
        try:
            decoded_patch = json.loads(encoded_patch)
        except (TypeError, ValueError):
            active_updates.append(item)
            continue
        if isinstance(decoded_patch, dict) and all(val is None for val in decoded_patch.values()):
            clear_only.append(item)
        else:
            active_updates.append(item)

    connection.create_function(
        "history_metric_observations_valid",
        1,
        lambda encoded: int(valid_metric_observations(encoded)),
        deterministic=True,
    )
    if clear_only:
        # Healthy ticks only clear prior non-readings; skip rows already at '{}'.
        connection.executemany(
            """
            UPDATE slot_state_current
            SET metric_observations_json = json_patch(
                CASE
                    WHEN NOT json_valid(metric_observations_json)
                    THEN '{}'
                    WHEN history_metric_observations_valid(metric_observations_json)
                    THEN metric_observations_json
                    ELSE '{}'
                END,
                ?
            )
            WHERE system_id = ? AND enclosure_key = ? AND slot = ?
              AND metric_observations_json != '{}'
            """,
            clear_only,
        )
    if active_updates:
        connection.executemany(
            """
            UPDATE slot_state_current
            SET metric_observations_json = json_patch(
                CASE
                    WHEN NOT json_valid(metric_observations_json)
                    THEN '{}'
                    WHEN history_metric_observations_valid(metric_observations_json)
                    THEN metric_observations_json
                    ELSE '{}'
                END,
                ?
            )
            WHERE system_id = ? AND enclosure_key = ? AND slot = ?
            """,
            active_updates,
        )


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
        elif reason in ("absent", "refused", "unavailable") or summary.get("available") is False or summary.get("unavailable_since"):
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
    if encoded is not None and encoded != "{}":
        try:
            recorded = decode_metric_observations(encoded)
        except MetricObservationValidationError:
            _warn_corrupt_observations_once()
            recorded = {}
        for name, marker in recorded.items():
            if name not in payload["latest_values"]:
                continue
            samples = payload["metrics"][name]
            if samples:
                sample_at = history_utc_instant(samples[0].get("observed_at"))
                marker_at = history_utc_instant(marker["observed_at"])
                if sample_at is not None and marker_at is not None and sample_at > marker_at:
                    continue
            current[name] = marker
            payload["latest_values"][name] = None
    if current:
        payload["metric_observations"] = current
    return payload
