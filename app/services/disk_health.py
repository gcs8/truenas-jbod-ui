"""What a source's own words and flags say of one disk's health.

The one list of health words: the inventory marks a bay Fault by it, and the
Storage Fabric payload grades each disk by it, so the two cannot disagree.
"""

from __future__ import annotations

import re
from typing import Any

from app.models.domain import SlotState, SlotView
from app.models.smart_health import FAILED_WORDS, is_scsi_test_sense, smart_health_result
from app.services.parsers import SES_STATUS_BYTES_REGEX, SESMapSlot, _apply_ses_status_bytes, normalize_text

# Words of a failed disk, found anywhere in the text, and StorCLI's
# abbreviations (offline, unconfigured bad), found as whole words.
_FAILED = re.compile(r"(?:^|[^a-z0-9])fault|fail|unavail|offline|removed|critical|unrecoverable|\b(?:offln|ubad|ubunsp|msng)\b")
# A disk can take this word from its pool, so it is a warning for the disk.
_DEGRADED = re.compile(r"degrad|\bdgrd\b")
# "No fault" and "0 faults" report none. SES "Noncritical" is a condition code
# of its own: a Dell EN-8435A shelf reports it on every populated bay.
_DENIED = re.compile(r"\b(?:no|zero|0)\s+(?:faults?|failures?)\b|\bnon[-\s]?critical\b")
# Good only as the whole text: what follows a good word can take it back.
# ZFS (and its spares), StorCLI (and its spares), SES, Redfish and vendors.
_GOOD = frozenset({
    "online", "avail", "inuse", "onln", "optl", "optimal", "ugood", "dhs", "ghs", "jbod",
    "ok", "good", "healthy", "normal", "pass", "passed",
})
_SES_FLAGS = (
    ("ses_fault_sensed", "critical", "fault sensed"),
    ("ses_predicted_failure", "warning", "predicted failure"),
    ("ses_disabled", "warning", "disabled"),
    ("ses_fault_requested", "warning", "fault light requested"),
)


def health_words() -> dict[str, Any]:
    """These words for the Storage Fabric page: patterns that Python and JavaScript read alike.

    The page needs them for health text that came without a grade. It doesn't
    judge a sentence with a SCSI sense code: that needs the code, not the words.
    """
    failed = "|".join(sorted(FAILED_WORDS)).lower()
    return {
        "denied": _DENIED.pattern,
        "coded": r"\[asc=",
        "failed": rf"{_FAILED.pattern}|^(?:{failed})!?$",
        "warning": rf"{_DEGRADED.pattern}|^\s*warning\s*$",
        "good": sorted(_GOOD),
    }


def without_denied_faults(text: str) -> str:
    return _DENIED.sub(" ", text.lower())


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


def _ses_ok(text: str) -> bool:
    status = SES_STATUS_BYTES_REGEX.search(text)
    return status is None or int(status.group(1), 16) & 0x0F == 1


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
    plain = SES_STATUS_BYTES_REGEX.sub("", text).strip().lower()
    return plain if _ses_ok(text) or (plain and plain not in _GOOD) else text.strip().lower()


def _positive(value: object) -> bool:
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        return text.isdecimal() and bool(text.strip("0"))
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < float("inf")


def assess_disk(
    health: str | None, raw: dict[str, Any], member: str | None = None, *,
    state: str | None = None, smart_only: bool = False,
) -> tuple[SlotState, str, str]:
    """Occupied bay state, Fabric grade and words. A mapping alone is not a reading."""
    # A Proxmox disk reports only SMART. Never grade its word as a controller state.
    if smart_only or not isinstance(raw, dict):
        raw = {}
    # A live bay wraps the card record; a saved view candidate is the record itself.
    drive = raw.get("storcli_physical_drive")
    if isinstance(drive, dict) and isinstance(drive.get("storcli_physical_drive"), dict):
        drive = drive["storcli_physical_drive"]
    disk = raw.get("disk_raw")
    disk = disk if isinstance(disk, dict) else raw
    source = drive.get("state") if isinstance(drive, dict) else health
    own = normalize_text(source) if not smart_only and isinstance(source, str) else None
    found = [(_grade_words(own), _words(own))] if own else []
    status = raw.get("status")
    bmc = raw.get("bmc_health") if raw.get("bmc_match_source") == "serial" else None
    for value in (member, status, raw.get("value"), bmc):
        if isinstance(value, str) and value and value != own:
            grade = _grade_words(value)
            if grade in ("critical", "warning") or grade == "good" and value in (member, status):
                found.append((grade, _words(value)))
    smart = health if smart_only else disk.get("smartHealthTest")
    if not smart_only and isinstance(smart, str) and smart.startswith("[") and smart.endswith("]"):
        smart = smart[1:-1]  # QuantaStor CLI
    result = smart_health_result(smart) if isinstance(smart, str) else None
    if result:
        found.append(("critical", "smart failed") if result == "failed" else ("good", "smart passed"))
    decoded = None
    for text in (own, status):
        if isinstance(text, str) and "(" in text:
            decoded = decoded or SESMapSlot(slot_number=-1)
            _apply_ses_status_bytes(decoded, text, None)
    # Some enclosures latch this pair on every populated bay. Do not mask any other flag.
    ses_word = status if isinstance(status, str) and status.strip() else own or ""
    sensed = raw.get("ses_fault_sensed") is True or (decoded and decoded.fault_sensed)
    latched = sensed and re.fullmatch(r"non[-\s]?critical", _words(ses_word))
    advisory = []
    for key, grade, words in _SES_FLAGS:
        if key == "ses_fault_sensed" and latched:
            continue
        if raw.get(key) is True or (decoded and getattr(decoded, key.removeprefix("ses_"))):
            if key in ("ses_disabled", "ses_fault_requested"):
                advisory.append(words)
            else:
                found.append((grade, words))
    for source in (drive, disk):
        if not isinstance(source, dict):
            continue
        if str(source.get("smart_alert")).strip().lower() in {"yes", "1", "true", "on", "enabled"} or any(
            _positive(source.get(k)) for k in ("predictive_errors", "predictiveErrors", "errCountPredictive")
        ):
            found.append(("warning", "predicted failure"))
    for grade in ("critical", "warning"):
        words = list(dict.fromkeys(text for item, text in found if item == grade))
        if words:
            return SlotState.fault, grade, ", ".join(words)
    if state == SlotState.fault:
        return SlotState.fault, "warning", "fault in the bay view"
    good = next((words for grade, words in found if grade == "good"), None) if state != SlotState.unknown else None
    if advisory:  # A light request is not a disk failure.
        return SlotState.healthy if good else SlotState.unknown, "warning", ", ".join(advisory)
    if good:
        return SlotState.healthy, "good", good
    if found and found[0][0] == "unknown" and not (latched and found[0][1] == _words(ses_word)):
        return SlotState.unknown, *found[0]
    return SlotState.unknown, "not_read", ""


def disk_health(slot: SlotView, platform: str) -> dict[str, str]:
    _, grade, words = assess_disk(slot.health, slot.raw_status or {}, state=slot.non_identify_state or slot.state,
                                  smart_only=platform == "proxmox")
    return {"health_grade": grade, "health_text": words}