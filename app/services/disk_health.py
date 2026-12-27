"""What a source's own words and flags say of one disk's health.

The one list of health words: the inventory marks a bay Fault by it, and the
Storage Fabric payload grades each disk by it, so the two cannot disagree.
"""

from __future__ import annotations

from collections.abc import Mapping
import math
import re
from typing import Any

from app.models.domain import SlotSmartHealth, SlotState, SlotView
from app.models.smart_health import is_scsi_test_sense, smart_health_result
from app.services.parsers import SES_STATUS_BYTES_REGEX, SESMapSlot, _apply_ses_status_bytes, normalize_text

# Words of a failed disk, found anywhere in the text, and StorCLI's
# abbreviations (offline, unconfigured bad), found as whole words.
_FAILED = re.compile(r"fault|fail|unavail|offline|removed|critical|unrecoverable|\b(?:offln|ubad|ubunsp|msng)\b")
# A disk can take this word from its pool, so it is a warning for the disk.
_DEGRADED = re.compile(r"degrad|\bdgrd\b")
# "No fault" and "0 faults" report none. SES "Noncritical" is a condition code
# of its own: a Dell EN-8435A shelf reports it on every populated bay.
_DENIED = re.compile(r"\b(?:no|zero|0)\s+(?:faults?|failures?)\b|\bnon[-\s]?critical\b")
_NONCRITICAL = re.compile(r"non[-\s]?critical")
# Good only as the whole text: what follows a good word can take it back.
# ZFS (and its spares), StorCLI (and its spares), SES, Redfish and vendors.
_GOOD = frozenset({
    "online", "avail", "inuse", "onln", "optl", "optimal", "ugood", "dhs", "ghs", "jbod",
    "ok", "good", "healthy", "normal", "pass", "passed", "smart passed",
})
_PLACEHOLDER = frozenset({"unknown", "unknown!", "n/a", "none", "not read", "not reported", "unavailable"})
_TRUTHY_FLAGS = frozenset({"yes", "true", "1", "on", "enabled"})
_PREDICTIVE_KEYS = ("predictive_errors", "predictiveErrors", "errCountPredictive")
_SES_FLAGS = (
    ("ses_fault_sensed", "critical", "fault sensed"),
    ("ses_predicted_failure", "warning", "predicted failure"),
    ("ses_disabled", "warning", "disabled"),
    ("ses_fault_requested", "warning", "fault light requested"),
)


def without_denied_faults(text: str) -> str:
    return _DENIED.sub(" ", text.lower())


def positive_count(value: object) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float)):
        return math.isfinite(value) and value > 0
    return isinstance(value, str) and value.strip().isdigit() and int(value.strip()) > 0


def _bad_grade(text: str) -> str | None:
    if is_scsi_test_sense(text):
        return None
    word = without_denied_faults(text)
    if smart_health_result(text) == "failed" or _FAILED.search(word):
        return "critical"
    if _DEGRADED.search(word):
        return "warning"
    return None


def health_is_bad(*values: str | None) -> bool:
    return any(_bad_grade(value) is not None for value in values if value)


def health_is_good(*values: str | None) -> bool:
    return any(_grade_words(value) == "good" for value in values if value)


def _grade_words(text: str) -> str:
    """One text's grade, with its SES status bytes read as bytes."""
    if bad := _bad_grade(text):
        return bad
    if is_scsi_test_sense(text):
        return "unknown"
    status = SES_STATUS_BYTES_REGEX.search(text)
    if without_denied_faults(text).strip() == "warning":
        return "warning"
    if status:
        # The low four bits of the first byte are the status code; 1 is OK.
        text = text[:status.start()] if int(status.group(1), 16) & 0x0F == 1 else ""
    return "good" if text.strip().lower() in _GOOD else "unknown"


def _words(text: str) -> str:
    return SES_STATUS_BYTES_REGEX.sub("", text).strip().lower()


def is_noncritical_text(text: str | None) -> bool:
    return bool(text and _NONCRITICAL.fullmatch(_words(text)))


def _unwrap_storcli(raw: Mapping[str, Any]) -> Mapping[str, Any]:
    drive = raw.get("storcli_physical_drive")
    return (drive["storcli_physical_drive"] if isinstance(drive.get("storcli_physical_drive"), Mapping) else drive) if isinstance(drive, Mapping) else {}


def _ses_state(raw: Mapping[str, Any], *extra_texts: str | None) -> tuple[SESMapSlot | None, bool, str | None]:
    ses_status = normalize_text(raw.get("status")) if isinstance(raw.get("status"), str) else None
    decoded: SESMapSlot | None = None
    for text in (raw.get("status"), *extra_texts):
        if isinstance(text, str) and "(" in text:
            if decoded is None:
                decoded = SESMapSlot(slot_number=-1)
            _apply_ses_status_bytes(decoded, text, None)
    fault_sensed = raw.get("ses_fault_sensed") is True or bool(decoded and decoded.fault_sensed)
    latched = fault_sensed and (is_noncritical_text(ses_status) or (ses_status is None and any(is_noncritical_text(t) for t in extra_texts)))
    return decoded, latched, ses_status


def is_latched_noncritical_fault_sensed(raw: Mapping[str, Any] | None, *extra_texts: str | None) -> bool:
    return _ses_state(raw if isinstance(raw, Mapping) else {}, *extra_texts)[1]


def raw_fault_evidence(raw: Mapping[str, Any] | None, *extra_texts: str | None, include_advisory_ses: bool = False) -> list[tuple[str, str]]:
    """Fault evidence from controller alerts, predictive counts, serial-matched BMC, QuantaStor SMART and SES."""
    raw_map = raw if isinstance(raw, dict) else (raw if isinstance(raw, Mapping) else {})
    if not raw_map and not any(isinstance(t, str) and "(" in t for t in extra_texts):
        return []
    found: list[tuple[str, str]] = []
    drive = _unwrap_storcli(raw_map)
    disk_raw = raw_map.get("disk_raw") if isinstance(raw_map.get("disk_raw"), Mapping) else {}
    if any(
        (src.get("smart_alert") is True or (isinstance(src.get("smart_alert"), str) and src["smart_alert"].strip().lower() in _TRUTHY_FLAGS))
        or any(positive_count(src.get(k)) for k in _PREDICTIVE_KEYS)
        for src in (raw_map, drive, disk_raw) if src
    ):
        found.append(("warning", "predicted failure"))
    if any(isinstance(src.get("smartHealthTest"), str) and smart_health_result(src["smartHealthTest"]) == "failed" for src in (disk_raw, raw_map) if src):
        found.append(("critical", "smart failed"))
    if raw_map.get("bmc_match_source") == "serial" and isinstance(raw_map.get("bmc_health"), str) and (grade := _bad_grade(raw_map["bmc_health"])):
        found.append((grade, _words(raw_map["bmc_health"])))
    decoded, latched, ses_status = _ses_state(raw_map, *extra_texts)
    for key, grade, words in _SES_FLAGS:
        if not include_advisory_ses and key in ("ses_disabled", "ses_fault_requested"):
            continue
        if raw_map.get(key) is True or (decoded is not None and getattr(decoded, key.removeprefix("ses_"))):
            if key == "ses_fault_sensed" and (latched or (not include_advisory_ses and ses_status and not health_is_good(ses_status))):
                continue
            found.append((grade, words))
    return found


def decide_occupied_slot_state(
    slot_health: str | None, raw: Mapping[str, Any] | None, *, platform: str,
    smart_health: SlotSmartHealth | None = None, extra_values: tuple[str | None, ...] = (), base_fault: bool = False,
) -> SlotState:
    """One server colour decision for an occupied bay: red (fault), green (healthy), or blue (unknown)."""
    raw_map = raw if isinstance(raw, dict) else (raw if isinstance(raw, Mapping) else {})
    values = (slot_health, *extra_values)
    if base_fault or (smart_health and smart_health.result == "failed") or health_is_bad(*values) or raw_fault_evidence(raw_map, *values):
        return SlotState.fault
    if health_is_good(*values):
        return SlotState.healthy
    if smart_health and smart_health.result == "healthy" and smart_health.current:
        latched = is_latched_noncritical_fault_sensed(raw_map, *values)
        if not any(v and _words(v) not in _PLACEHOLDER and not (latched and is_noncritical_text(v)) for v in values if isinstance(v, str)):
            return SlotState.healthy
    return SlotState.unknown


def disk_health(slot: SlotView, platform: str) -> dict[str, str]:
    """The disk's grade and the source's words for it.

    ``good`` needs a word known to be good and nothing against it. ``unknown``
    is a word nobody here knows; ``not_read`` is no word at all. The bay's own
    state is no health reading: it says healthy of any bay that holds a disk.
    """
    raw = slot.raw_status if isinstance(slot.raw_status, dict) else {}
    drive = _unwrap_storcli(raw)
    # An ESXi drive without a StorCLI state, and a plain Linux disk without
    # vendor health, gets no reading from an invented "ONLINE".
    own = normalize_text(drive.get("state") if drive else slot.health)
    if platform == "linux" and own == "ONLINE" and not raw.get("vendor_raw"):
        own = None
    if is_latched_noncritical_fault_sensed(raw, own) and is_noncritical_text(own):
        own = None
    found = [(_grade_words(own), _words(own))] if own else []
    for value in (raw.get("status"), raw.get("value")):
        text = normalize_text(value) if isinstance(value, str) else None
        if text and (grade := _grade_words(text)) in ("critical", "warning"):
            found.append((grade, _words(text)))
    found.extend(raw_fault_evidence(raw, own, include_advisory_ses=True))
    smart = slot.smart_health
    if smart and smart.result == "failed":
        found.append(("critical", "smart failed"))
    for grade in ("critical", "warning"):
        words = list(dict.fromkeys(text for item, text in found if item == grade))
        if words:
            return {"health_grade": grade, "health_text": ", ".join(words)}
    if (slot.non_identify_state or slot.state) == SlotState.fault:
        return {"health_grade": "warning", "health_text": "fault in the bay view"}
    if smart and smart.result == "healthy" and smart.current and (not found or (found[0][0] == "unknown" and _words(own or "") in _PLACEHOLDER)):
        return {"health_grade": "good", "health_text": "smart passed"}
    if not found or ((slot.non_identify_state or slot.state) == SlotState.unknown and not drive and found[0][0] == "good"):
        return {"health_grade": "not_read", "health_text": ""}
    return dict(zip(("health_grade", "health_text"), found[0]))
