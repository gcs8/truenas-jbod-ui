"""What the health words of a SMART source say: failed, healthy or no clear result (#2072).

Every source has its own words. smartctl's text prints ``PASSED``, ``FAILED!``
or ``UNKNOWN!`` for ATA and NVMe, and ``OK`` or a sentence with its SCSI sense
code for SAS (ataprint.cpp, nvmeprint.cpp, scsiprint.cpp and scsicmds.cpp).
Proxmox and QuantaStor pass smartctl's words on. QuantaStor also puts sentences
of its own there, such as a warning about an error counter.
"""

from __future__ import annotations

import re
from typing import Literal

SmartHealthResult = Literal["failed", "healthy"]

HEALTHY_WORDS = frozenset({"PASSED", "PASS", "OK", "HEALTHY"})
# The words that history counts as a failed disk.
FAILED_WORDS = frozenset({"BAD", "CRITICAL", "FAIL", "FAILED", "FAILING", "FAULT", "OFFLINE"})

_USABLE_WORDS = frozenset({"UGOOD", "GHS", "DHS"})
WORDS_LIMIT = 256

# smartctl ends each SAS problem with its sense code. 5d is "failure
# prediction", and 5d/ff is that message sent as a test. 0b is a warning, for
# example about heat or the enclosure, which a good disk reports too.
_SENSE_CODE = re.compile(r"\[ASC=([0-9A-F]+),\s*ASCQ=([0-9A-F]+)\]$")
# The same sentences without the code. Only complete ones count: words nobody
# knows must not make a good disk a failed one.
_PREDICTED_FAILURE = re.compile(
    r"(?:(?:MEDIA |LOGICAL UNIT |SPARE AREA EXHAUSTION )?FAILURE|SPARE AREA EXHAUSTION)"
    r" PREDICTION THRESHOLD EXCEEDED"
    r"|MEDIA IMPENDING FAILURE ENDURANCE LIMIT MET"
    r"|HARDWARE IMPENDING FAILURE POWER LOSS PROTECTION CIRCUIT AREA EXHAUSTION FAILURE"
    r"|(?:HARDWARE|CONTROLLER|DATA CHANNEL|SERVO|SPINDLE|FIRMWARE) IMPENDING FAILURE"
    r"(?: (?:GENERAL HARD DRIVE FAILURE|(?:DRIVE|DATA|SEEK) ERROR RATE TOO HIGH|TOO MANY BLOCK REASSIGNS"
    r"|(?:ACCESS|START UNIT) TIMES TOO HIGH|CHANNEL PARAMETRICS|CONTROLLER DETECTED"
    r"|(?:THROUGHPUT|SEEK TIME) PERFORMANCE|(?:SPIN-UP|DRIVE CALIBRATION) RETRY COUNT))?"
)


def smart_health_result(words: str | None) -> SmartHealthResult | None:
    """Failed, healthy, or None: these words give no clear result."""
    text = (words or "").strip().upper()
    if text.removesuffix("!") in FAILED_WORDS:
        return "failed"
    if text in HEALTHY_WORDS:
        return "healthy"
    code = _SENSE_CODE.search(text)
    if code:
        return "failed" if int(code[1], 16) == 0x5D and int(code[2], 16) != 0xFF else None
    return "failed" if _PREDICTED_FAILURE.fullmatch(text) else None


def is_scsi_test_sense(words: str | None) -> bool:
    """Whether these words carry the SCSI failure-prediction test code (5d/ff)."""
    code = _SENSE_CODE.search((words or "").strip().upper())
    return bool(code and int(code[1], 16) == 0x5D and int(code[2], 16) == 0xFF)


def ends_smart_failure(words: str | None) -> bool:
    """Whether these words end an earlier failure of the same disk (#2063). A word without a clear result doesn't.

    StorCLI's words for a disk that its controller calls good but doesn't use do:
    they are no SMART result, but a repaired disk would count as failed forever.
    """
    return smart_health_result(words) == "healthy" or (words or "").strip().upper() in _USABLE_WORDS


def gives_reason(words: str | None) -> bool:
    """Whether a failed disk's words say more than that it failed."""
    return bool(words) and words.upper().removesuffix("!") not in FAILED_WORDS


def shorten_words(words: str) -> str:
    return words if len(words) <= WORDS_LIMIT else f"{words[:WORDS_LIMIT - 1]}\u2026"
