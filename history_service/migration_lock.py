from __future__ import annotations

import errno
import hashlib
import os
import socket
import sqlite3
import stat
import threading
import time
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

try:
    import fcntl
except ImportError as exc:  # pragma: no cover - production containers are Linux
    raise RuntimeError("Segmented history migration locking requires POSIX flock support.") from exc

# Every history write lock used to resolve the path, stat it, and read and parse
# /proc/self/mountinfo again, which a slot bundle paid fifteen times over (#457).
# The validated address is cached on the file identity (device, inode, link
# count, mode) rather than on mtime: the live database is written constantly, so
# an mtime key would never hit, while every rejection this function raises
# depends on the identity, which changes when the file is replaced or mounted
# over.
LOCK_ADDRESS_CACHE_MAX_ENTRIES = 64
_lock_address_cache: dict[tuple[str, int, int, int, int], bytes] = {}
_lock_address_cache_lock = threading.Lock()


def clear_lock_address_cache() -> None:
    """Drop every cached lock address (used by tests and lifecycle changes)."""

    with _lock_address_cache_lock:
        _lock_address_cache.clear()


def lock_address_cache_size() -> int:
    with _lock_address_cache_lock:
        return len(_lock_address_cache)


def _decode_mountinfo_path(value: str) -> str:
    return (
        value.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def _database_path_is_mount_point(database_path: Path) -> bool:
    try:
        lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise RuntimeError("History migration locking requires Linux mountinfo.") from exc
    target = os.path.normpath(str(Path(database_path).absolute()))
    for line in lines:
        fields = line.split()
        if len(fields) > 4 and os.path.normpath(_decode_mountinfo_path(fields[4])) == target:
            return True
    return False


def _history_lock_address(database_path: Path) -> bytes:
    database_path = Path(database_path).absolute()
    try:
        metadata = os.stat(database_path, follow_symlinks=False)
    except FileNotFoundError:
        metadata = None
    cache_key: tuple[str, int, int, int, int] | None = None
    if metadata is not None:
        cache_key = (
            str(database_path),
            int(metadata.st_dev),
            int(metadata.st_ino),
            int(metadata.st_nlink),
            int(metadata.st_mode),
        )
        with _lock_address_cache_lock:
            cached = _lock_address_cache.get(cache_key)
        if cached is not None:
            return cached
    canonical_parent = database_path.parent.resolve(strict=True)
    canonical_path = canonical_parent / database_path.name
    if metadata is not None:
        if _database_path_is_mount_point(canonical_path):
            raise ValueError("History database file mount points are not supported; mount its parent directory.")
        if stat.S_ISLNK(metadata.st_mode):
            raise ValueError("History database path must not be a symlink.")
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("History database path must be a regular file.")
        if metadata.st_nlink != 1:
            raise ValueError("History database hard-link aliases are not supported.")
    digest = hashlib.sha256(os.fsencode(canonical_path)).hexdigest()[:40]
    address = f"\0truenas-jbod-history-{digest}".encode("ascii")
    if cache_key is not None:
        with _lock_address_cache_lock:
            if len(_lock_address_cache) >= LOCK_ADDRESS_CACHE_MAX_ENTRIES:
                _lock_address_cache.clear()
            _lock_address_cache[cache_key] = address
    return address


def _history_lock_directory(database_path: Path) -> Path:
    return Path(database_path).absolute().parent.resolve(strict=True)


FAIL_FAST_LOCK_HOLDERS = frozenset({"migration", "restore", "rotation", "startup"})
_HOLDER_TAG_ORDER = (
    "migration", "restore", "rotation", "startup", "backup", "retention", "write", "read_open", "health_probe",
)
LOCK_HOLDER_KINDS = frozenset(_HOLDER_TAG_ORDER)
_lock_options_var: ContextVar[tuple[str | None, bool]] = ContextVar("history_lock_options", default=(None, False))
_write_wait_budget: ContextVar[WriteLockWaitBudget | None] = ContextVar("history_write_wait_budget", default=None)


@dataclass
class WriteLockWaitBudget:
    per_write_seconds: float
    pass_remaining_seconds: float
    stop_event: threading.Event | None = None
    should_continue: Callable[[], bool] | None = None
    deadline_monotonic: float | None = None

    def stopped(self) -> bool:
        return bool((self.stop_event and self.stop_event.is_set()) or (self.should_continue and not self.should_continue()))

    def write_deadline(self, now: float) -> float:
        limit = min(max(0.0, self.per_write_seconds), max(0.0, self.pass_remaining_seconds))
        return now + (min(limit, max(0.0, self.deadline_monotonic - now)) if self.deadline_monotonic is not None else limit)

    def spend(self, seconds: float) -> None:
        self.pass_remaining_seconds = max(0.0, self.pass_remaining_seconds - max(0.0, seconds))


@contextmanager
def write_lock_wait_budget(budget: WriteLockWaitBudget) -> Iterator[WriteLockWaitBudget]:
    token = _write_wait_budget.set(budget)
    try:
        yield budget
    finally:
        _write_wait_budget.reset(token)


@contextmanager
def lock_options(*, holder: str | None = None, use_wait_budget: bool = False) -> Iterator[None]:
    token = _lock_options_var.set((holder, use_wait_budget))
    try:
        yield
    finally:
        _lock_options_var.reset(token)


def _identify_lock_holder(address: bytes) -> str | None:
    flags = socket.SOCK_DGRAM | getattr(socket, "SOCK_CLOEXEC", 0)
    for kind in _HOLDER_TAG_ORDER:
        with socket.socket(socket.AF_UNIX, flags) as probe:
            try:
                probe.connect(address + b":" + kind.encode("ascii"))
                return kind
            except OSError:
                pass
    return None


class HistoryWriteLockBusy(sqlite3.OperationalError):
    """The socket or shared directory lock could not be acquired immediately."""

    def __init__(self, message: str, *, holder: str | None = None) -> None:
        super().__init__(message)
        self.holder = holder


def _busy_error(holder: str | None) -> HistoryWriteLockBusy:
    suffix = f" (holder: {holder})" if holder else ""
    return HistoryWriteLockBusy(f"History migration lock is held{suffix}; write was not committed.", holder=holder)


@contextmanager
def history_snapshot_lock(database_path: Path) -> Iterator[None]:
    """Give an active retention pass up to five minutes, without replaying a snapshot."""
    deadline = time.monotonic() + 300
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(history_write_lock(database_path, blocking=False, holder="backup"))
                break
            except HistoryWriteLockBusy as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise HistoryWriteLockBusy(
                        "History write lock still busy after five minutes; no snapshot taken.", holder=exc.holder
                    ) from exc
                time.sleep(min(1.0, remaining))
        yield


@contextmanager
def history_write_lock(database_path: Path, *, blocking: bool, holder: str | None = None) -> Iterator[None]:
    address = _history_lock_address(database_path)
    hint_holder, use_budget = _lock_options_var.get()
    effective_holder = holder if holder is not None else hint_holder
    effective_holder = effective_holder if effective_holder in LOCK_HOLDER_KINDS else None
    budget = _write_wait_budget.get() if use_budget else None
    sock_flags = socket.SOCK_DGRAM | getattr(socket, "SOCK_CLOEXEC", 0)
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    lock_socket = tag_socket = None
    directory_descriptor, started_wait, wait_deadline = -1, None, None
    try:
        while True:
            lock_socket = socket.socket(socket.AF_UNIX, sock_flags)
            try:
                lock_socket.bind(address)
                directory_descriptor = os.open(_history_lock_directory(database_path), dir_flags)
                if not stat.S_ISDIR(os.fstat(directory_descriptor).st_mode):
                    raise ValueError("History database parent must be a directory.")
                fcntl.flock(directory_descriptor, fcntl.LOCK_EX | (fcntl.LOCK_NB if not blocking or budget else 0))
                break
            except OSError as exc:
                if directory_descriptor >= 0:
                    os.close(directory_descriptor)
                    directory_descriptor = -1
                lock_socket.close()
                lock_socket = None
                if not isinstance(exc, BlockingIOError) and exc.errno != errno.EADDRINUSE:
                    raise
                if blocking and budget is None:
                    time.sleep(0.05)
                    continue
                current_holder = _identify_lock_holder(address)
                if budget is None or current_holder in FAIL_FAST_LOCK_HOLDERS or budget.stopped():
                    if started_wait is not None and budget is not None:
                        budget.spend(time.monotonic() - started_wait)
                    raise _busy_error(current_holder) from exc
                now = time.monotonic()
                if started_wait is None:
                    started_wait, wait_deadline = now, budget.write_deadline(now)
                if (remaining := (wait_deadline or now) - now) <= 0:
                    budget.spend(now - started_wait)
                    raise _busy_error(current_holder) from exc
                step = min(0.01, remaining)
                budget.stop_event.wait(step) if budget.stop_event is not None else time.sleep(step)
        if started_wait is not None and budget is not None:
            budget.spend(time.monotonic() - started_wait)
        if effective_holder is not None:
            candidate_tag = socket.socket(socket.AF_UNIX, sock_flags)
            try:
                candidate_tag.bind(address + b":" + effective_holder.encode("ascii"))
                tag_socket = candidate_tag
            except OSError:
                candidate_tag.close()
        yield
    finally:
        if tag_socket is not None:
            tag_socket.close()
        if directory_descriptor >= 0:
            try:
                fcntl.flock(directory_descriptor, fcntl.LOCK_UN)
            finally:
                os.close(directory_descriptor)
        if lock_socket is not None:
            lock_socket.close()
