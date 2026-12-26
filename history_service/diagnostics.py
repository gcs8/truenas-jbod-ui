"""Fixed-vocabulary diagnostics for the history collector.

The history dashboard is read by operators who cannot open a container log, so
every failure it shows has to be a sentence they can act on. Raw exception text
is not safe to publish: it carries URLs, filesystem paths and appliance replies.
This module maps failures onto a closed vocabulary of kinds, each with one fixed
sentence plus an optional bounded detail built only from safe scalars (a status
code, a timeout, an exception class name). The raw text stays in the logs.
"""

from __future__ import annotations

import errno
import json
import re
import sqlite3

MAX_DIAGNOSTIC_SUMMARY_CHARS = 160

UNEXPECTED_COLLECTION_SUMMARY = "Unexpected collector error; see the service logs."
UNEXPECTED_RETENTION_SUMMARY = "Unexpected retention error; see the service logs."
UNEXPECTED_BACKUP_SUMMARY = "Unexpected backup error; see the service logs."

# Retention guard vocabulary. Retention must never wait on a failing backup
# forever, so it either waits with a published deadline or says it went ahead.
RETENTION_SKIP_WAITING_FOR_BACKUP = (
    "Waiting for a successful database backup before pruning."
)
RETENTION_RAN_WITHOUT_BACKUP = (
    "Pruned without a recent database backup because backups are failing."
)
# The wait anchor is durable state. If it cannot be read or written, the bound
# on the wait cannot be honoured, so pruning stops rather than guessing.
RETENTION_SKIP_ANCHOR_UNAVAILABLE = (
    "Not pruning: the retention wait record could not be read or written."
)

SOURCE_FAILURE_SENTENCES: dict[str, str] = {
    "source_unreachable": "Could not reach the main UI service.",
    "source_timeout": "The main UI did not answer within the request timeout.",
    "source_busy": "Inventory is temporarily unavailable from the main UI.",
    "source_rejected": "The main UI rejected the request.",
    "source_bad_payload": "The main UI returned a response the collector could not read.",
    "source_error_reply": "The main UI reported an error for this request.",
}

RETENTION_FAILURE_SENTENCES: dict[str, str] = {
    "retention_batch_too_large": (
        "Retention batch size is too large; lower HISTORY_RETENTION_BATCH_SIZE."
    ),
    "database_read_only": "The history database is read-only.",
    "disk_full": "The disk holding the history database is full.",
    "disk_io_error": "The history database reported a disk I/O error.",
    "database_locked": "The history database was locked by another writer.",
    "permission_denied": "The history service may not write its database directory.",
    "missing_database": "The history database file is missing.",
    "backup_status_mode": (
        "The scheduled backup status file has unsafe permissions (expected 0640); "
        "segmented cleanup waits until it is fixed."
    ),
}

# Ordered most specific first; matched against the lowercased exception text.
_RETENTION_MESSAGE_RULES: tuple[tuple[str, str], ...] = (
    ("too many sql variables", "retention_batch_too_large"),
    ("readonly database", "database_read_only"),
    ("read-only database", "database_read_only"),
    ("attempt to write a readonly database", "database_read_only"),
    ("database or disk is full", "disk_full"),
    ("no space left on device", "disk_full"),
    ("disk i/o error", "disk_io_error"),
    ("database is locked", "database_locked"),
    ("permission denied", "permission_denied"),
    ("unable to open database file", "missing_database"),
)

BACKUP_FAILURE_SENTENCES: dict[str, str] = {
    "database_read_only": "The history database is read-only.",
    "disk_full": "The disk holding the history backups is full.",
    "disk_io_error": "The history database reported a disk I/O error.",
    "database_locked": "The history database was locked by another writer.",
    "permission_denied": "The history service may not write the backup directory.",
    "missing_database": "The history backup directory is missing.",
    "retention_batch_too_large": "The backup could not be written in one statement.",
}

_RETENTION_ERRNO_KINDS: dict[int, str] = {
    errno.ENOSPC: "disk_full",
    errno.EDQUOT: "disk_full",
    errno.EIO: "disk_io_error",
    errno.EACCES: "permission_denied",
    errno.EPERM: "permission_denied",
    errno.EROFS: "database_read_only",
    errno.ENOENT: "missing_database",
}


def _bounded(summary: str) -> str:
    if len(summary) <= MAX_DIAGNOSTIC_SUMMARY_CHARS:
        return summary
    return summary[: MAX_DIAGNOSTIC_SUMMARY_CHARS - 1].rstrip() + "…"


def _with_detail(sentence: str, detail: str | None) -> str:
    return _bounded(f"{sentence} ({detail})" if detail else sentence)


class HistorySourceError(RuntimeError):
    """A main-UI request failure that already knows how to describe itself."""

    def __init__(
        self,
        message: str,
        *,
        kind: str,
        detail: str | None = None,
        status_code: int | None = None,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        # Only a recognized root-inventory rejection carries a configured registry.
        self.unavailable_system: str | None = None
        self.other_systems: list[dict[str, str]] = []
        # The HTTP status of a rejected request, so callers can tell a route
        # the main UI does not have (404/405) from a real failure.
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds
        self.summary = _with_detail(
            SOURCE_FAILURE_SENTENCES.get(kind, UNEXPECTED_COLLECTION_SUMMARY),
            detail,
        )

    @classmethod
    def unreachable(cls, message: str) -> "HistorySourceError":
        return cls(message, kind="source_unreachable")

    @classmethod
    def timeout(cls, message: str, *, timeout_seconds: int | float) -> "HistorySourceError":
        return cls(message, kind="source_timeout", detail=f"timeout {int(timeout_seconds)} s")

    @classmethod
    def rejected(cls, message: str, *, status_code: int, retry_after: str | None = None) -> "HistorySourceError":
        # Inventory uses integer seconds. Do not parse an unbounded header or
        # treat an unhinted 503 as a refresh in progress.
        delay = (retry_after or "").strip(" \t")
        if status_code == 503 and re.fullmatch(r"[0-9]{1,5}", delay):
            return cls(
                message, kind="source_busy", detail="HTTP 503", status_code=503,
                retry_after_seconds=int(delay),
            )
        return cls(
            message,
            kind="source_rejected",
            detail=f"HTTP {int(status_code)}",
            status_code=int(status_code),
        )

    def read_unavailable_registry(self, body: str) -> None:
        if self.status_code != 503 or self.kind != "source_rejected":
            return
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            return
        if (not isinstance(payload, dict) or payload.get("ok") is not False
                or payload.get("error") != "inventory_discovery_unavailable"):
            return
        selected = payload.get("selected_system_id")
        systems = payload.get("systems")
        if not isinstance(selected, str) or not selected or not isinstance(systems, list):
            return
        ids: dict[str, None] = {}
        for item in systems:
            key = item.get("id") if isinstance(item, dict) else None
            if not isinstance(key, str) or not key or key.strip() != key or key in ids:
                return
            ids[key] = None
        if selected not in ids:
            return
        self.unavailable_system = selected
        self.other_systems = [{"id": key} for key in ids if key != selected]

    @classmethod
    def bad_payload(cls, message: str) -> "HistorySourceError":
        return cls(message, kind="source_bad_payload")

    @classmethod
    def error_reply(cls, message: str) -> "HistorySourceError":
        return cls(message, kind="source_error_reply")


def classify_collection_failure(exc: BaseException) -> tuple[str, str]:
    """Return the fixed (kind, sentence) pair for a collection failure."""

    if isinstance(exc, HistorySourceError):
        return exc.kind, exc.summary
    return "unexpected", _with_detail(UNEXPECTED_COLLECTION_SUMMARY, type(exc).__name__)


def _classify_storage_failure(
    exc: BaseException,
    sentences: dict[str, str],
    fallback: str,
) -> tuple[str, str]:
    kind: str | None = None
    raw_errno = getattr(exc, "errno", None)
    if isinstance(raw_errno, int):
        kind = _RETENTION_ERRNO_KINDS.get(raw_errno)
    if kind is None:
        message = str(exc).lower()
        for needle, candidate in _RETENTION_MESSAGE_RULES:
            if needle in message:
                kind = candidate
                break
    detail = type(exc).__name__
    if kind is None or kind not in sentences:
        return "unexpected", _with_detail(fallback, detail)
    return kind, _with_detail(sentences[kind], detail)


def classify_retention_failure(exc: BaseException) -> tuple[str, str]:
    """Return the fixed (kind, sentence) pair for a retention failure."""

    return _classify_storage_failure(
        exc,
        RETENTION_FAILURE_SENTENCES,
        UNEXPECTED_RETENTION_SUMMARY,
    )


def classify_backup_failure(exc: BaseException) -> tuple[str, str]:
    """Return the fixed (kind, sentence) pair for a backup snapshot failure."""

    return _classify_storage_failure(
        exc,
        BACKUP_FAILURE_SENTENCES,
        UNEXPECTED_BACKUP_SUMMARY,
    )


# Structured fields for the "History collection pass failed" record (#1170).
# The safe formatters keep only the exception class, never its message, so the
# record names the failing stage and a coarse error class from fixed values.
HISTORY_METRICS_SERVICE_NAME = "enclosure-history"
COLLECTION_FAILURE_EVENT = "history_collection_failed"
COLLECTION_FAILURE_STAGES = frozenset(
    {
        "pass_start",
        "inventory_read",
        "scope_enumeration",
        "slot_state_write",
        "smart_read",
        "metric_write",
        "backup",
        "retention",
        "completion",
        "post_pass_status",
    }
)
COLLECTION_FAILURE_CONTEXT_ATTRIBUTE = "_history_collection_failure_context"
_SQLITE_PRIMARY_CODE_CLASSES = {
    sqlite3.SQLITE_BUSY: "busy_locked",
    sqlite3.SQLITE_LOCKED: "busy_locked",
    sqlite3.SQLITE_FULL: "full",
    sqlite3.SQLITE_IOERR: "io",
    sqlite3.SQLITE_CORRUPT: "corrupt",
    sqlite3.SQLITE_NOTADB: "corrupt",
}
# Only for errors raised without SQLite's codes; the message itself is never logged.
_SQLITE_MESSAGE_CLASSES = (
    ("database is locked", "busy_locked"),
    ("database table is locked", "busy_locked"),
    ("database or disk is full", "full"),
    ("disk i/o error", "io"),
    ("database disk image is malformed", "corrupt"),
    ("file is not a database", "corrupt"),
)
_SAFE_SCOPE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")
_SAFE_SQLITE_ERRORNAME = re.compile(r"SQLITE_[A-Z_]{1,48}")
_SAFE_SOURCE_ERROR_KIND = re.compile(r"[a-z][a-z_]{0,47}")
_SAFE_LOCK_HOLDER = re.compile(r"[a-z][a-z_]{0,31}")
_FAILURE_CHAIN_LIMIT = 16


def _failure_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(chain) < _FAILURE_CHAIN_LIMIT:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def _sqlite_error_class(error: sqlite3.Error, code: int | None) -> str:
    if code is not None:
        return _SQLITE_PRIMARY_CODE_CLASSES.get(code & 0xFF, "other")
    message = str(error).lower()
    for fragment, error_class in _SQLITE_MESSAGE_CLASSES:
        if fragment in message:
            return error_class
    return "other"


def collection_failure_log_fields(
    exc: BaseException,
    *,
    stage: str | None,
    scope_id: str | None,
) -> dict[str, str | int]:
    """Allowlisted log fields for a failed collection pass.

    Every value is an int, a fixed vocabulary word, or an identifier matching
    a narrow pattern. Exception messages, SQL text, paths and host names never
    leave this function.
    """

    fields: dict[str, str | int] = {
        "event": COLLECTION_FAILURE_EVENT,
        "component": HISTORY_METRICS_SERVICE_NAME,
        "failure_stage": stage if stage in COLLECTION_FAILURE_STAGES else "unknown",
    }
    if isinstance(scope_id, str) and _SAFE_SCOPE_ID.fullmatch(scope_id):
        fields["scope_id"] = scope_id
    chain = _failure_chain(exc)
    source_error = next((item for item in chain if isinstance(item, HistorySourceError)), None)
    if source_error is not None:
        kind = getattr(source_error, "kind", None)
        if isinstance(kind, str) and _SAFE_SOURCE_ERROR_KIND.fullmatch(kind):
            fields["source_error_kind"] = kind
    sqlite_error = next((item for item in chain if isinstance(item, sqlite3.Error)), None)
    if sqlite_error is not None:
        code = getattr(sqlite_error, "sqlite_errorcode", None)
        if isinstance(code, bool) or not isinstance(code, int):
            code = None
        name = getattr(sqlite_error, "sqlite_errorname", None)
        if code is not None:
            fields["sqlite_errorcode"] = code
        if isinstance(name, str) and _SAFE_SQLITE_ERRORNAME.fullmatch(name):
            fields["sqlite_errorname"] = name
        fields["sqlite_error_class"] = _sqlite_error_class(sqlite_error, code)
        lock_holder = getattr(sqlite_error, "holder", None)
        if isinstance(lock_holder, str) and _SAFE_LOCK_HOLDER.fullmatch(lock_holder):
            fields["lock_holder"] = lock_holder
    return fields
