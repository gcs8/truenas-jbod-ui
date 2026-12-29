"""Open the history database without crash-looping on an unwritable or full directory.

A bind mount Docker created as root:root makes `HistoryStore.__init__` raise
PermissionError at import, and `restart: unless-stopped` then loops the
container with a bare traceback. This module retries a bounded number of times
(an operator fixing ownership while the container comes up is the common case)
and then fails once with the path and the appropriate recovery action, recording
the same reason for `/healthz` and for anything else that wants to report it.

The caller decides what a terminal failure means. `history_service.main` keeps
the process up and serves the recorded reason, because restarting does not
change a directory's ownership: a rethrow here would only repeat the retries
and the traceback under `restart: unless-stopped`.
"""
from __future__ import annotations

import logging
import signal
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable, TypeVar

from app.compose_profiles import kubernetes_runtime
from app.services.storage_writability import (
    describe_capacity_failure,
    describe_unwritable_directory,
    is_unwritable_error,
)

T = TypeVar("T")

DEFAULT_ATTEMPTS = 3
DEFAULT_INITIAL_BACKOFF_SECONDS = 2.0
# Another copy of History on the same folder holds the write lock for each write,
# usually for milliseconds, but longer while it cleans up or is backed up (#2099).
WRITE_LOCK_WAIT_SECONDS = 30.0
WRITE_LOCK_RETRY_SECONDS = 0.25
WRITE_LOCK_BUSY_REASON = (
    "History did not start: another copy of History, a backup or a restore kept its folder locked "
    f"for {WRITE_LOCK_WAIT_SECONDS:.0f} seconds. The container restarts and tries again."
)

logger = logging.getLogger(__name__)

_startup_failure_reason: str | None = None


def recovery_command(arguments: str, *, admin: bool = False) -> str:
    """Describe an offline check with the volumes needed for its role."""
    if kubernetes_runtime():
        role = "Admin mounts and APP_SERVICE_ROLE=admin" if admin else "History mounts"
        return f"a one-off Kubernetes Job with the {role}, started while all writers are stopped, that runs python {arguments}"
    if admin:
        return f"docker compose run --rm --no-deps -e APP_SERVICE_ROLE=admin --entrypoint python enclosure-admin {arguments}"
    return f"docker compose run --rm --entrypoint python enclosure-history {arguments}"


class HistoryStartupError(RuntimeError):
    """The history database could not be opened; `reason` is the operator line."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class HistoryStartupBusy(RuntimeError):
    """The folder stayed locked. Unlike a HistoryStartupError, starting again helps."""


class HistorySchemaVersionError(HistoryStartupError):
    """The database on disk is outside the schema versions this build supports.

    Raised before startup writes anything, so the file is left byte-identical.
    Retrying cannot help: only a different build, or a different path, can.
    """


def recorded_startup_failure() -> str | None:
    """The reason the last startup attempt failed, or None if it succeeded."""
    return _startup_failure_reason


def _record(reason: str | None) -> None:
    global _startup_failure_reason
    _startup_failure_reason = reason


def _resolve_directory(directory: Path | str | Callable[[], Path | str]) -> Path | str:
    """Resolve a directory that may only be knowable after settings load."""
    if callable(directory):
        try:
            return directory()
        except Exception:  # pragma: no cover - the reason must survive this
            return "the history directory"
    return directory


def _call_when_unlocked(factory: Callable[[], T], sleep: Callable[[float], None]) -> T:
    # PID 1 ignores default SIGTERM. Check between attempts rather than interrupt a migration.
    stopped = False

    def stop(_signum: int, _frame: object) -> None:
        nonlocal stopped
        stopped = True

    def check_stop() -> None:
        if stopped:
            raise SystemExit(128 + signal.SIGTERM)

    previous = signal.getsignal(signal.SIGTERM)
    handle = threading.current_thread() is threading.main_thread() and previous in (signal.SIG_DFL, signal.SIG_IGN)
    try:
        if handle:
            signal.signal(signal.SIGTERM, stop)
        store = _retry_locked_store(factory, sleep, check_stop)
    finally:
        if handle:
            signal.signal(signal.SIGTERM, previous)
        check_stop()  # Also instead of an error that would be retried.
    return store


def _retry_locked_store(factory: Callable[[], T], sleep: Callable[[float], None], check_stop: Callable[[], None]) -> T:
    waited = 0.0
    while True:
        check_stop()
        try:
            return factory()
        except sqlite3.OperationalError as exc:
            # Imported here so that this module still loads where fcntl does not exist.
            from history_service.migration_lock import HistoryWriteLockBusy

            if not isinstance(exc, HistoryWriteLockBusy):
                raise
            if waited >= WRITE_LOCK_WAIT_SECONDS:
                raise HistoryStartupBusy(WRITE_LOCK_BUSY_REASON) from exc
        if not waited:
            logger.info("The History folder is locked by another process; waiting up to %.0f seconds.", WRITE_LOCK_WAIT_SECONDS)
        sleep(WRITE_LOCK_RETRY_SECONDS)
        waited += WRITE_LOCK_RETRY_SECONDS


def open_history_store_with_retries(
    factory: Callable[[], T],
    *,
    directory: Path | str | Callable[[], Path | str],
    attempts: int = DEFAULT_ATTEMPTS,
    initial_backoff_seconds: float = DEFAULT_INITIAL_BACKOFF_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Call `factory`, retrying permission or capacity failures, then fail with a reason.

    Anything else is raised unchanged on the first
    attempt: a pending lifecycle marker or a corrupt database is not something a
    retry can fix. A write lock held by another process is waited for, and does
    not use up an attempt.
    """
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    backoff = initial_backoff_seconds
    for attempt in range(1, attempts + 1):
        try:
            store = _call_when_unlocked(factory, sleep)
        except HistoryStartupBusy:
            _record(WRITE_LOCK_BUSY_REASON)
            logger.error("%s", WRITE_LOCK_BUSY_REASON)
            raise
        except HistoryStartupError as exc:
            # Already a terminal operator line (an unsupported schema version, for
            # example). Record it so /healthz reports the same words the log has.
            _record(exc.reason)
            logger.error("%s", exc.reason)
            raise
        except Exception as exc:
            resolved_directory = _resolve_directory(directory)
            reason = describe_capacity_failure(exc, resolved_directory)
            if reason is not None:
                reason = reason.removesuffix(".") + ", then restart the history service."
            if reason is None:
                if not is_unwritable_error(exc):
                    _record(None)
                    raise
                reason = describe_unwritable_directory(resolved_directory)
            if attempt >= attempts:
                _record(reason)
                logger.error("%s", reason)
                raise HistoryStartupError(reason) from exc
            logger.warning("%s Retrying in %.1fs.", reason, backoff)
            sleep(backoff)
            backoff *= 2
        else:
            _record(None)
            return store
    raise AssertionError("unreachable")
