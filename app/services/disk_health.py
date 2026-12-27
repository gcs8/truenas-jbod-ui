"""What a source's own words and flags say of one disk's health.

The one list of health words: the inventory marks a bay Fault by it, and the
Storage Fabric payload grades each disk by it, so the two cannot disagree.
"""

from __future__ import annotations

import re

from app.models.domain import SlotState, SlotView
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
# Good only as the whole text: what follows a good word can take it back.
# ZFS (and its spares), StorCLI (and its spares), SES, Redfish and vendors.
_GOOD = frozenset({
    "online", "avail", "inuse", "onln", "optl", "optimal", "ugood", "dhs", "ghs", "jbod",
    "ok", "good", "healthy", "normal", "pass", "passed", "smart passed",
})
_SES_FLAGS = (
    ("ses_fault_sensed", "critical", "fault sensed"),
    ("ses_predicted_failure", "warning", "predicted failure"),
    ("ses_disabled", "warning", "disabled"),
    ("ses_fault_requested", "warning", "fault light requested"),
)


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


def disk_health(slot: SlotView, platform: str) -> dict[str, str]:
    """The disk's grade and the source's words for it.

    ``good`` needs a word known to be good and nothing against it. ``unknown``
    is a word nobody here knows; ``not_read`` is no word at all. The bay's own
    state is no health reading: it says healthy of any bay that holds a disk.
    """
    raw = slot.raw_status if isinstance(slot.raw_status, dict) else {}
    drive = raw.get("storcli_physical_drive")
    drive = drive if isinstance(drive, dict) else {}
    if isinstance(drive.get("storcli_physical_drive"), dict):
        drive = drive["storcli_physical_drive"]
    # An ESXi drive without a StorCLI state, and every plain Linux disk, gets
    # "ONLINE" from the inventory without a reading.
    own = normalize_text(drive.get("state") if drive else slot.health)
    if not own and slot.health in {"SMART passed", "SMART failed"}:
        own = slot.health
    if platform == "linux" and own == "ONLINE":
        own = None
    found = [(_grade_words(own), _words(own))] if own else []
    for value in (raw.get("status"), raw.get("value")):
        text = normalize_text(value) if isinstance(value, str) else None
        if text and (grade := _grade_words(text)) in ("critical", "warning"):
            found.append((grade, _words(text)))
    decoded = SESMapSlot(slot_number=-1)
    for text in (own, raw.get("status")):
        _apply_ses_status_bytes(decoded, text if isinstance(text, str) else None, None)
    found += [(grade, words) for key, grade, words in _SES_FLAGS
              if raw.get(key) is True or getattr(decoded, key.removeprefix("ses_"))]
    if (normalize_text(drive.get("smart_alert")) or "").lower() in {"yes", "true", "1", "on", "enabled"} or (drive.get("predictive_errors") or 0) > 0:
        found.append(("warning", "predicted failure"))
    for grade in ("critical", "warning"):
        words = list(dict.fromkeys(text for item, text in found if item == grade))
        if words:
            return {"health_grade": grade, "health_text": ", ".join(words)}
    if (slot.non_identify_state or slot.state) == SlotState.fault:
        return {"health_grade": "warning", "health_text": "fault in the bay view"}
    if not found or ((slot.non_identify_state or slot.state) == SlotState.unknown and not drive and found[0][0] == "good"):
        return {"health_grade": "not_read", "health_text": ""}
    return dict(zip(("health_grade", "health_text"), found[0]))
