"""Shared in-process and cross-process file locks for local state folders."""

from __future__ import annotations

import errno
import logging
import os
import stat
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from app.services.storage_writability import (
    StorageDirectoryCapacityExhausted,
    StorageDirectoryUnwritable,
    describe_capacity_failure,
    is_unwritable_error,
)

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows is best effort; containers are Linux
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# The filesystem has no flock (for example NFS without a lock manager).
UNSUPPORTED_LOCK_ERRNOS = frozenset({errno.ENOLCK, errno.EOPNOTSUPP, errno.ENOSYS})
# Opening the lock path found a directory (EISDIR), a socket or a device with
# no reader (ENXIO), or a symlink (ELOOP with O_NOFOLLOW). A link loop higher
# in the path also gives ELOOP, so these show only that the lock path could
# not be opened as a regular file, not what sits at its name.
NOT_REGULAR_LOCK_ERRNOS = frozenset({errno.ELOOP, errno.EISDIR, errno.ENXIO})

# Every store on one file shares one in-process writer lock, so two owners in
# one process serialize exactly as one shared store does (#1228). Readers take
# no lock: replacement is atomic, so a reader that finds the file changed under
# it has met a newer version and reads again. Entries go away with the last
# store that uses them.
_PATH_LOCKS: weakref.WeakValueDictionary[str, Any] = weakref.WeakValueDictionary()
_PATH_LOCKS_GUARD = threading.Lock()


def shared_path_lock(file_path: Path) -> threading.Lock:
    key = os.path.join(
        os.path.normcase(os.path.realpath(file_path.parent)),
        os.path.normcase(file_path.name),
    )
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


class FileLockUnavailable(RuntimeError):
    """A writer lock could not be acquired: busy, unsupported, not_regular or unwritable."""

    def __init__(self, lock_path: Path, reason: str) -> None:
        self.lock_path = lock_path
        self.reason = reason
        super().__init__(f"{lock_path}: {reason}")


def _try_acquire_file_lock(
    lock_path: Path,
    *,
    deadline: float | None = None,
    poll_seconds: float = 0.02,
) -> int | None:
    if fcntl is None:
        # No flock on this platform (Windows, best effort): only the
        # shared in-process lock applies.
        return None
    flags = (
        os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    )
    existed = os.path.lexists(lock_path)
    try:
        descriptor = os.open(lock_path, flags, 0o660)
    except OSError as exc:
        if exc.errno in NOT_REGULAR_LOCK_ERRNOS:
            raise FileLockUnavailable(lock_path, "not_regular") from exc
        if existed and exc.errno in (errno.EACCES, errno.EPERM):
            # The folder may be writable; this lock file is not.
            raise FileLockUnavailable(lock_path, "unwritable") from exc
        raise
    try:
        # os.stat and os.chmod on the descriptor (fstat/fchmod underneath) keep
        # this separate from the temp file's os.fstat/os.fchmod proofs, whose
        # fault-injection tests patch those two names.
        if not stat.S_ISREG(os.stat(descriptor).st_mode):
            raise FileLockUnavailable(lock_path, "not_regular")
        if not existed:
            os.chmod(descriptor, 0o660)
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return descriptor
            except BlockingIOError:
                if deadline is None or time.monotonic() >= deadline:
                    raise FileLockUnavailable(lock_path, "busy") from None
                time.sleep(poll_seconds)
            except OSError as exc:
                if exc.errno in UNSUPPORTED_LOCK_ERRNOS:
                    raise FileLockUnavailable(lock_path, "unsupported") from exc
                raise
    except BaseException:
        os.close(descriptor)
        raise


def acquire_file_lock(
    lock_path: Path,
    *,
    deadline: float | None = None,
    poll_seconds: float = 0.02,
    allow_unlocked: bool = False,
) -> int | None:
    try:
        return _try_acquire_file_lock(lock_path, deadline=deadline, poll_seconds=poll_seconds)
    except FileLockUnavailable as exc:
        if allow_unlocked and exc.reason != "busy":
            if exc.reason != "unsupported":
                logger.warning("Proceeding without lock %s (%s).", lock_path, exc.reason)
            return None
        raise


@contextmanager
def writer_lock(
    lock_path: Path,
    process_lock: threading.Lock,
    *,
    timeout: float,
    poll_seconds: float = 0.02,
    bound_thread_lock: bool = True,
    allow_unlocked: bool = False,
    lock_error: Callable[[Path, str], Exception] | None = None,
    unwritable_error: type[StorageDirectoryUnwritable] | None = None,
    skip_busy: bool = False,
) -> Iterator[bool]:
    if bound_thread_lock:
        deadline = time.monotonic() + timeout
        if not process_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise (lock_error or FileLockUnavailable)(lock_path, "busy")
    else:
        process_lock.acquire()
        deadline = time.monotonic() + timeout
    try:
        try:
            descriptor = acquire_file_lock(
                lock_path, deadline=deadline, poll_seconds=poll_seconds, allow_unlocked=allow_unlocked
            )
        except FileLockUnavailable as exc:
            if skip_busy and exc.reason == "busy":
                logger.warning("Skipping write for %s: writer lock busy.", lock_path)
                yield False
                return
            if lock_error is not None:
                raise lock_error(exc.lock_path, exc.reason) from exc.__cause__
            raise
        except OSError as exc:
            if unwritable_error is not None:
                capacity_reason = describe_capacity_failure(exc, lock_path.parent)
                if capacity_reason is not None:
                    raise StorageDirectoryCapacityExhausted(lock_path.parent, capacity_reason) from exc
                if is_unwritable_error(exc):
                    raise unwritable_error(lock_path.parent) from exc
            raise
        try:
            yield True
        finally:
            if descriptor is not None:
                os.close(descriptor)
    finally:
        process_lock.release()


class FolderPresenceLock:
    """Best-effort advisory lock held on one path to coordinate copies."""

    def __init__(self, lock_path: Path | None) -> None:
        self.lock_path = lock_path
        self._lock = threading.Lock()
        self._fd: int | None = None
        self._contested = False

    @property
    def contested(self) -> bool:
        with self._lock:
            return self._contested

    def check(self) -> bool:
        with self._lock:
            if self.lock_path is None or not self.lock_path.parent.is_dir():
                self._contested = False
                return False
            if self._fd is not None:
                return False
            try:
                self._fd = acquire_file_lock(self.lock_path, deadline=None, allow_unlocked=True)
                self._contested = False
            except FileLockUnavailable as exc:
                self._contested = exc.reason == "busy"
            except OSError:
                self._contested = False
            return self._contested

    def close(self) -> None:
        with self._lock:
            self._contested = False
            fd, self._fd = self._fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
