from __future__ import annotations

import re
from collections import Counter
from typing import Any

from app.services.sas_diagnostics.common import (
    FAULT_FAMILY_LABELS,
    FAULT_FAMILY_SEVERITIES,
    fault_family_likely_layer,
    fault_family_priority,
    fault_family_severity,
    severity_rank,
)
from app.services.sas_diagnostics.lsi_loginfo import (
    decode_lsi_loginfo,
    loginfo_is_rejected,
    malformed_controller_tail_result,
    malformed_loginfo_result,
)
from app.services.sas_diagnostics.scsi import (
    decode_scsi_cdb_message,
    decode_scsi_sense_event,
    decode_scsi_status_value,
    parse_asc_ascq,
)


DEFAULT_EVENT_TABLE_PAGE_SIZE = 25
MAX_DIAGNOSTIC_TEXT_LENGTH = 384
MAX_DIAGNOSTIC_COLLECTION_ITEMS = 64
MAX_DIAGNOSTIC_NUMERIC_TOKEN_LENGTH = 32

# Application severity follows the decoded status, not its numeric/text spelling.
SCSI_STATUS_SEVERITIES = {
    "GOOD": "info",
    "CHECK CONDITION": "warning",
    "CONDITION MET": "info",
    "BUSY": "warning",
    "RESERVATION CONFLICT": "warning",
    "TASK SET FULL": "warning",
    "ACA ACTIVE": "warning",
    "TASK ABORTED": "error",
}

# A host changed a setting of the disk: mode or log parameters, or its clock.
HARMLESS_UNIT_ATTENTIONS = frozenset({(0x2A, 0x01), (0x2A, 0x02), (0x2A, 0x10)})

# Codes that name a condition of the disk even when it sends them without a
# sense key, as worded in the T10 list (T10_ASC_ASCQ_SOURCE). Codes with a rule
# in _sense_fault_family have their severity from there.
ATTENTION_SENSE_CODES = frozenset({
    (0x00, 0x17), (0x01, 0x00), (0x02, 0x00), (0x06, 0x00), (0x12, 0x00), (0x13, 0x00), (0x30, 0x07),
    (0x38, 0x07), (0x38, 0x08), (0x38, 0x09), (0x51, 0x00), (0x51, 0x01), (0x65, 0x00),
})

FREEBSD_ERRNO_SOURCE = {
    "name": "FreeBSD intro(2) errno list",
    "url": "https://man.freebsd.org/cgi/man.cgi?apropos=0&manpath=freebsd&query=intro&sektion=2",
}

FREEBSD_ERRNO_LABELS = {
    5: ("EIO", "Input/output error"),
}


def new_mpr_event_summary() -> dict[str, Any]:
    return {
        "event_count": 0,
        "error_count": 0,
        "warning_count": 0,
        "retry_count": 0,
        "sense_count": 0,
        "ioc_terminated_count": 0,
        "devices": set(),
        "targets": set(),
        "loginfo_counts": Counter(),
        "loginfo_rejected_count": 0,
        "sense_counts": Counter(),
        "cam_status_counts": Counter(),
        "fault_family_counts": Counter(),
        "operation_counts": Counter(),
        "finding_records": {},
        "decoded_records": [],
        "recent_events": [],
    }


def decode_mpr_dmesg_event(event: dict[str, Any]) -> dict[str, Any]:
    event_type = str(event.get("event_type") or "")
    message = str(event.get("message") or "")
    if event_type == "cdb":
        return decode_scsi_cdb_message(message)
    if event_type == "scsi_sense":
        return decode_scsi_sense_event(event)
    if event_type == "cam_status":
        return _decode_cam_status_event(message)
    if event_type == "cam_error":
        return _decode_cam_error_event(message)
    if event_type == "scsi_status":
        return _decode_scsi_status_event(message)
    if event_type == "retry":
        return {
            "label": "Command retry scheduled",
            "family": "retry",
            "likely_layer": "OS retry path",
            "description": "The OS is retrying a command after transport or sense data indicated failure.",
        }
    if event_type == "ioc_terminated":
        if event.get("controller_tail_malformed"):
            # The first tail is not in the kernel's form: no field of it, or
            # of any later tail, is decoded.
            return malformed_controller_tail_result(str(event.get("controller_tail_raw") or ""))
        loginfo = str(event.get("loginfo") or "").lower()
        decoded_loginfo = decode_lsi_loginfo(loginfo)
        if decoded_loginfo:
            return decoded_loginfo
        if event.get("loginfo") is not None:
            # The field was printed but is not a number: say so, never absent.
            return malformed_loginfo_result(loginfo)
        return {
            "label": "Controller terminated SCSI IO",
            "family": "controller_terminated_io",
            "likely_layer": "HBA path or downstream SAS fabric",
            "description": "The HBA reported an IO terminated before normal completion.",
            "loginfo": loginfo or None,
        }
    return {}


def make_decoded_event_record(event: dict[str, Any], *, event_id: str, sequence: int) -> dict[str, Any]:
    decoded = decode_mpr_dmesg_event(event)
    record: dict[str, Any] = {
        "id": event_id,
        "event_id": event_id,
        "sequence": sequence,
        "source": event.get("source"),
        "controller": event.get("controller"),
        "device": event.get("device"),
        "target": event.get("target"),
        "message": event.get("message"),
        "event_type": event.get("event_type"),
        "severity": event.get("severity") or "info",
        "raw_line": event.get("line"),
        "decoded": decoded,
    }
    for key in ("bus", "lun", "smid", "loginfo", "asc", "reason", "timestamp_raw", "controller_tail_malformed"):
        if event.get(key) is not None:
            record[key] = event.get(key)
    for key in (
        "label",
        "family",
        "likely_layer",
        "description",
        "operation",
        "direction",
        "opcode",
        "service_action",
        "cdb_hex",
        "byte_count",
        "cdb_malformed",
        "cdb_raw",
        "controller_tail_malformed",
        "controller_tail_raw",
        "lba",
        "transfer_blocks",
        "allocation_length",
        "parameter_list_length",
        "sense_key",
        "sense_label",
        "asc_label",
        "asc_malformed",
        "log_page_code",
        "log_page",
        "log_page_control",
        "log_page_control_label",
        "log_save_parameters",
        "log_page_source",
        "log_subpage_code",
        "sas_phy_log_concepts",
        "vendor",
        "source_attribution",
        "decode_confidence",
        "decode_source",
        "decoder_note",
        "reported_operation",
        "cam_status",
        "scsi_status",
        "scsi_status_code",
        "cam_error_code",
        "cam_error_code_raw",
        "cam_retry_state",
        "errno_name",
        "errno_label",
        "service_action_label",
    ):
        if decoded.get(key) is not None:
            record[key] = decoded.get(key)
    if not record.get("label"):
        record["label"] = event.get("reason") or event.get("message") or "Kernel event"
    if record.get("event_type") == "scsi_sense" and record.get("family") in FAULT_FAMILY_SEVERITIES:
        harmless = event.get("sense_key") == "UNIT ATTENTION" and parse_asc_ascq(event.get("asc")) in HARMLESS_UNIT_ATTENTIONS
        record["severity"] = "info" if harmless else fault_family_severity(str(record["family"]))
    elif record["severity"] == "info" and parse_asc_ascq(event.get("asc")) in ATTENTION_SENSE_CODES:
        record["severity"] = "warning"
    if record.get("event_type") == "scsi_status":
        status = str(decoded.get("scsi_status") or "").upper()
        record["severity"] = SCSI_STATUS_SEVERITIES.get(status, record["severity"])
    if not record.get("likely_layer") and record.get("family"):
        record["likely_layer"] = fault_family_likely_layer(str(record["family"]))
    fingerprint = _finding_fingerprint(record)
    if fingerprint:
        record["fingerprint"] = fingerprint
    return {
        key: bound_diagnostic_value(value)
        for key, value in record.items()
        if value is not None
    }


def bound_diagnostic_value(value: Any) -> Any:
    if isinstance(value, str):
        if len(value) <= MAX_DIAGNOSTIC_TEXT_LENGTH:
            return value
        return f"{value[: MAX_DIAGNOSTIC_TEXT_LENGTH - 3]}..."
    if isinstance(value, dict):
        return {
            key: bound_diagnostic_value(item)
            for key, item in list(value.items())[:MAX_DIAGNOSTIC_COLLECTION_ITEMS]
        }
    if isinstance(value, (list, tuple)):
        return [
            bound_diagnostic_value(item)
            for item in list(value)[:MAX_DIAGNOSTIC_COLLECTION_ITEMS]
        ]
    return value


def _mpr_target_sort_key(value: Any) -> tuple[int, int, str]:
    if value is None:
        return (2, 0, "")
    text = str(value)
    if text.isascii() and text.isdigit():
        return (0, int(text), text)
    return (1, 0, text)


def _count_name(counts: Counter, name: str) -> None:
    """Count a name from the log. Each bay's answer repeats the map, so a made-up
    log must not fill it: names after the first 64 count together as "other".
    A real log has a handful.
    """
    full = name not in counts and len(counts) >= MAX_DIAGNOSTIC_COLLECTION_ITEMS
    counts["other" if full else name] += 1


def record_mpr_event_summary(summary: dict[str, Any], event: dict[str, Any], record: dict[str, Any]) -> None:
    summary["event_count"] += 1
    if record.get("severity") == "error":
        summary["error_count"] += 1
    elif record.get("severity") == "warning":
        summary["warning_count"] += 1
    event_type = str(event.get("event_type") or "message")
    if event_type == "retry":
        summary["retry_count"] += 1
    if event_type == "scsi_sense":
        summary["sense_count"] += 1
        if event.get("reason"):
            # Kernel free text is bounded like row text before it becomes a key.
            _count_name(summary["sense_counts"], bound_diagnostic_value(str(event["reason"])))
    if event_type == "ioc_terminated":
        summary["ioc_terminated_count"] += 1
    if event_type == "cam_status":
        cam_status = str(event.get("message") or "").split(":", 1)[-1].strip()
        if cam_status:
            _count_name(summary["cam_status_counts"], bound_diagnostic_value(cam_status))
    if event.get("device"):
        summary["devices"].add(event["device"])
    if event.get("target"):
        summary["targets"].add(event["target"])
    if event.get("controller_tail_malformed"):
        summary["loginfo_rejected_count"] += 1
    elif event.get("loginfo") is not None:
        # A loginfo that is not a 32-bit hex number is never decoded, so it is
        # counted as rejected instead of becoming a summary key.
        if loginfo_is_rejected(event["loginfo"]):
            summary["loginfo_rejected_count"] += 1
        else:
            _count_name(summary["loginfo_counts"], event["loginfo"])
    family = str(record.get("family") or "")
    if family:
        summary["fault_family_counts"][family] += 1
        _record_finding(summary, record)
    operation = str(record.get("operation") or "")
    if operation:
        _count_name(summary["operation_counts"], operation)
    compact_event = {
        key: bound_diagnostic_value(value)
        for key, value in event.items()
        if key
        in {
            "event_id",
            "controller",
            "device",
            "target",
            "message",
            "event_type",
            "severity",
            "loginfo",
            "asc",
            "reason",
            "timestamp_raw",
        }
        and value
    }
    summary["recent_events"].append(compact_event)
    summary["recent_events"] = summary["recent_events"][-12:]
    summary["decoded_records"].append(record)


def finalize_mpr_event_summary(summary: dict[str, Any]) -> dict[str, Any]:
    fault_family_counts = dict(summary["fault_family_counts"])
    top_findings = _top_mpr_findings(summary)
    primary_fault = top_findings[0] if top_findings else None
    decoded_records = list(summary["decoded_records"])
    sampled_records = decoded_records[-DEFAULT_EVENT_TABLE_PAGE_SIZE:]
    return {
        "event_count": summary["event_count"],
        "error_count": summary["error_count"],
        "warning_count": summary["warning_count"],
        "retry_count": summary["retry_count"],
        "sense_count": summary["sense_count"],
        "ioc_terminated_count": summary["ioc_terminated_count"],
        "devices": sorted(summary["devices"]),
        "targets": sorted(summary["targets"], key=_mpr_target_sort_key),
        "loginfo_counts": dict(summary["loginfo_counts"]),
        "loginfo_rejected_count": summary["loginfo_rejected_count"],
        "sense_counts": dict(summary["sense_counts"]),
        "cam_status_counts": dict(summary["cam_status_counts"]),
        "fault_family_counts": fault_family_counts,
        "operation_counts": dict(summary["operation_counts"]),
        "top_findings": top_findings,
        "primary_fault": primary_fault,
        "operator_summary": _mpr_operator_summary(summary, primary_fault),
        "recent_events": list(summary["recent_events"]),
        "event_table": {
            "schema_version": 2,
            "total_count": len(decoded_records),
            "page_size": DEFAULT_EVENT_TABLE_PAGE_SIZE,
            "sample_count": len(sampled_records),
            "sample_limit": DEFAULT_EVENT_TABLE_PAGE_SIZE,
            "sample_kind": "recent",
            "truncated": len(sampled_records) < len(decoded_records),
            "rows": sampled_records,
        },
    }


def merge_mpr_event_summaries(controller: dict[str, Any], disk: dict[str, Any]) -> dict[str, Any]:
    """Join the finalized summaries of a target's controller lines and of one disk there.

    No line is read again and no controller table is copied for each disk. Only the
    fault families, a short fixed list, can be on both sides: the driver's lines
    about a target ("Controller reported ... tgt") have a loginfo and no operation,
    CAM status or sense, and a disk's lines have no loginfo.
    """
    if not controller or not disk:
        return dict(controller or disk)
    merged: dict[str, Any] = {"devices": disk["devices"], "targets": disk["targets"]}
    for key, value in disk.items():
        if key == "fault_family_counts":
            merged[key] = dict(Counter(controller[key]) + Counter(value))
        elif key.endswith("_counts"):
            merged[key] = value or controller[key]
        elif key.endswith("_count"):
            merged[key] = controller[key] + value
    # Each side has its own top findings; a finding names its disk, so none is on both.
    merged["top_findings"] = sorted(controller["top_findings"] + disk["top_findings"], key=_finding_rank)[:6]
    merged["primary_fault"] = next(iter(merged["top_findings"]), None)
    merged["operator_summary"] = _mpr_operator_summary(merged, merged["primary_fault"])
    tables = controller["event_table"], disk["event_table"]
    rows = sorted(tables[0]["rows"] + tables[1]["rows"], key=lambda row: row["sequence"])[-DEFAULT_EVENT_TABLE_PAGE_SIZE:]
    total = tables[0]["total_count"] + tables[1]["total_count"]
    merged["event_table"] = {
        **tables[1], "total_count": total, "sample_count": len(rows), "truncated": len(rows) < total, "rows": rows,
    }
    return merged


def _record_finding(summary: dict[str, Any], record: dict[str, Any]) -> None:
    fingerprint = record.get("fingerprint")
    if not fingerprint:
        return
    findings = summary["finding_records"]
    finding = findings.setdefault(
        fingerprint,
        {
            "fingerprint": fingerprint,
            "family": record.get("family"),
            "label": record.get("label") or FAULT_FAMILY_LABELS.get(str(record.get("family") or "")),
            "severity": record.get("severity") or fault_family_severity(str(record.get("family") or "")),
            "likely_layer": record.get("likely_layer"),
            "count": 0,
            "controllers": set(),
            "devices": set(),
            "targets": set(),
            "loginfo": record.get("loginfo"),
            "asc": record.get("asc"),
            "asc_label": record.get("asc_label"),
            "opcode": record.get("opcode"),
            "operation": record.get("operation"),
            "last_event_id": record.get("event_id"),
        },
    )
    record_severity = record.get("severity") or fault_family_severity(str(record.get("family") or ""))
    if severity_rank(record_severity) < severity_rank(finding.get("severity")):
        finding["severity"] = record_severity
    finding["count"] += 1
    finding["last_event_id"] = record.get("event_id")
    for key in ("controllers", "devices", "targets"):
        singular = key[:-1]
        if record.get(singular):
            finding[key].add(record[singular])


def _decode_cam_status_event(message: str) -> dict[str, Any]:
    status = _message_value_after_colon(message)
    lowered = status.lower()
    if lowered == "ccb request completed with an error":
        label = "CAM completed command with an error"
        description = "The FreeBSD CAM layer saw the CCB complete with a failed command status."
    elif lowered == "scsi status error":
        label = "CAM reported SCSI status error"
        description = "The FreeBSD CAM layer reported that target SCSI status, not clean transport completion, drove the failure."
    else:
        label = f"CAM status: {status}" if status else "CAM transport status"
        description = "The FreeBSD CAM layer reported a non-clean command status."
    return {
        "label": label,
        "family": "cam_error",
        "likely_layer": "OS CAM transport layer",
        "description": description,
        "cam_status": status or None,
    }


def _decode_scsi_status_event(message: str) -> dict[str, Any]:
    status = _message_value_after_colon(message)
    return decode_scsi_status_value(status)


def _decode_cam_error_event(message: str) -> dict[str, Any]:
    # ASCII digits only: int() would also convert other scripts' digits.
    match = re.search(r"Error\s+(?P<code>[0-9]+)\s*,\s*(?P<state>.+)$", message, re.IGNORECASE)
    if not match:
        return {
            "label": f"CAM error: {message.strip()}" if message.strip() else "CAM error",
            "family": "cam_error",
            "likely_layer": "FreeBSD CAM transport layer",
            "description": "The FreeBSD CAM layer reported a command error.",
        }
    code_token = match.group("code")
    if len(code_token) > MAX_DIAGNOSTIC_NUMERIC_TOKEN_LENGTH:
        return {
            "label": "CAM error: numeric code too long to decode",
            "family": "cam_error",
            "likely_layer": "FreeBSD CAM transport layer",
            "description": "The FreeBSD CAM layer reported a command error with an oversized numeric code.",
            "cam_error_code_raw": f"{code_token[: MAX_DIAGNOSTIC_NUMERIC_TOKEN_LENGTH - 3]}...",
            "cam_retry_state": bound_diagnostic_value(match.group("state").strip()),
            "decode_confidence": "unconfirmed",
            "decode_source": "freebsd_cam_errno",
            "source_attribution": dict(FREEBSD_ERRNO_SOURCE),
            "decoder_note": "CAM numeric error code was too long to decode safely; bounded raw evidence was retained.",
        }
    code = int(code_token)
    state = match.group("state").strip()
    errno_name, errno_label = FREEBSD_ERRNO_LABELS.get(code, (None, None))
    label_head = f"CAM {errno_name}" if errno_name else f"CAM error {code}"
    decoded: dict[str, Any] = {
        "label": f"{label_head}: {state}",
        "family": "cam_error",
        "likely_layer": "FreeBSD CAM transport layer",
        "description": "The FreeBSD CAM layer reported an OS-level command failure for this disk/path.",
        "cam_error_code": code,
        "cam_retry_state": state,
        "decode_confidence": "observed",
        "decode_source": "freebsd_cam_errno",
        "source_attribution": dict(FREEBSD_ERRNO_SOURCE),
    }
    if errno_name:
        decoded["errno_name"] = errno_name
        decoded["errno_label"] = errno_label
        decoded["description"] = (
            f"The FreeBSD CAM layer reported {errno_name} ({errno_label}) and {state.lower()} for this disk/path."
        )
    else:
        decoded["decoder_note"] = "CAM reported a numeric error code that is not in the current local errno table."
    return decoded


def _message_value_after_colon(message: str) -> str:
    if ":" not in message:
        return message.strip()
    return message.split(":", 1)[1].strip()


def _finding_fingerprint(record: dict[str, Any]) -> str | None:
    family = record.get("family")
    if not family:
        return None
    parts = [
        str(family),
        str(record.get("label") or ""),
        str(record.get("loginfo") or ""),
        str(record.get("asc") or ""),
        str(record.get("opcode") or ""),
        str(record.get("service_action") or ""),
        str(record.get("operation") or ""),
        str(record.get("controller") or ""),
        str(record.get("device") or ""),
        str(record.get("target") or ""),
    ]
    return "|".join(part for part in parts if part)


def _top_mpr_findings(summary: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for finding in summary["finding_records"].values():
        family = str(finding.get("family") or "")
        rows.append(
            {
                "fingerprint": finding["fingerprint"],
                "family": family,
                "label": finding.get("label") or FAULT_FAMILY_LABELS.get(family, family.replace("_", " ").title()),
                "count": finding.get("count", 0),
                "severity": finding.get("severity") or fault_family_severity(family),
                "likely_layer": finding.get("likely_layer") or fault_family_likely_layer(family),
                "affected": {
                    "controllers": sorted(finding["controllers"]),
                    "devices": sorted(finding["devices"]),
                    "targets": sorted(finding["targets"], key=_mpr_target_sort_key),
                },
                "loginfo": finding.get("loginfo"),
                "asc": finding.get("asc"),
                "asc_label": finding.get("asc_label"),
                "opcode": finding.get("opcode"),
                "operation": finding.get("operation"),
                "last_event_id": finding.get("last_event_id"),
            }
        )
    rows.sort(key=_finding_rank)
    return rows[:6]


def _finding_rank(item: dict[str, Any]) -> tuple[int, int, int, str]:
    return (
        severity_rank(item.get("severity")),
        -int(item.get("count") or 0),
        fault_family_priority(str(item.get("family") or "")),
        str(item.get("label") or ""),
    )


def _mpr_operator_summary(summary: dict[str, Any], primary_fault: dict[str, Any] | None) -> str | None:
    if not summary.get("event_count"):
        return None
    devices = sorted(summary["devices"])
    targets = sorted(summary["targets"], key=_mpr_target_sort_key)
    scope = ""
    if devices:
        scope = f" on {', '.join(devices[:4])}"
        if len(devices) > 4:
            scope += f" +{len(devices) - 4}"
    elif targets:
        scope = f" on target {', '.join(targets[:4])}"
        if len(targets) > 4:
            scope += f" +{len(targets) - 4}"
    if primary_fault:
        warnings = summary["warning_count"]
        warned = f", {warnings} warning{'' if warnings == 1 else 's'}" if warnings else ""
        return f"{primary_fault['label']}{scope}: {summary['error_count']} errors, {summary['retry_count']} retries{warned}"
    # Without an error the warnings are what there is to look at.
    kind = "error" if summary["error_count"] else "warning"
    count = summary[f"{kind}_count"]
    faults = f": {count} {kind}{'' if count == 1 else 's'}" if count else ""
    return f"Kernel reported {summary['event_count']} MPR/CAM events{scope}{faults}"
