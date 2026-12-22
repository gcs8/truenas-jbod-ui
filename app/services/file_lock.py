"""Shared in-process and cross-process file locks for local state folders."""

from __future__ import annotations

import errno
import logging
import os
import stat
import threading
import time
import weakref
from collections.abc import Callable, Iterable, Iterator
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
UNSUPPORTED_LOCK_ERRNOS = frozenset({errno.ENOLCK, errno.EOPNOTSUPP, errno.ENOSYS})
NOT_REGULAR_LOCK_ERRNOS = frozenset({errno.ELOOP, errno.EISDIR, errno.ENXIO})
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


def acquire_file_lock(
    lock_path: Path,
    *,
    deadline: float | None = None,
    poll_seconds: float = 0.02,
    allow_unsupported: bool = False,
) -> int | None:
    if fcntl is None:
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
            raise FileLockUnavailable(lock_path, "unwritable") from exc
        raise
    try:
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
                    if allow_unsupported:
                        os.close(descriptor)
                        return None
                    raise FileLockUnavailable(lock_path, "unsupported") from exc
                raise
    except BaseException:
        os.close(descriptor)
        raise


@contextmanager
def writer_lock(
    lock_path: Path,
    process_lock: threading.Lock,
    *,
    timeout: float,
    poll_seconds: float = 0.02,
    allow_unsupported: bool = False,
    lock_error: Callable[[Path, str], Exception] | None = None,
    unwritable_error: type[StorageDirectoryUnwritable] | None = None,
    skip_unavailable: bool = False,
) -> Iterator[bool]:
    deadline = time.monotonic() + timeout
    if not process_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
        if skip_unavailable:
            logger.debug("Skipping write for %s: lock busy.", lock_path)
            yield False
            return
        raise (lock_error or FileLockUnavailable)(lock_path, "busy")
    try:
        try:
            descriptor = acquire_file_lock(
                lock_path, deadline=deadline, poll_seconds=poll_seconds, allow_unsupported=allow_unsupported
            )
        except FileLockUnavailable as exc:
            if skip_unavailable:
                log = logger.debug if exc.reason == "busy" else logger.warning
                log("Skipping write for %s: lock %s.", lock_path, exc.reason)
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
    """Best-effort advisory lock held on one or more folders to notice other copies."""

    def __init__(self, lock_name: str) -> None:
        self.lock_name = lock_name
        self._lock = threading.Lock()
        self._fds: dict[Path, int] = {}

    def _try_open(self, directory: Path) -> tuple[bool, int | None]:
        try:
            return True, acquire_file_lock(directory / self.lock_name, deadline=None, allow_unsupported=True)
        except FileLockUnavailable as exc:
            return exc.reason != "busy", None
        except OSError:
            return True, None

    def check(self, directories: Iterable[Path]) -> bool:
        targets = tuple(dict.fromkeys(directories))
        contested = False
        with self._lock:
            for directory in tuple(self._fds):
                if directory not in targets:
                    os.close(self._fds.pop(directory))
            for directory in targets:
                if directory in self._fds or not directory.is_dir():
                    continue
                ok, fd = self._try_open(directory)
                if not ok:
                    contested = True
                elif fd is not None:
                    self._fds[directory] = fd
        return contested

    @contextmanager
    def pass_lock(self, directory: Path | None, *, persist: bool = True) -> Iterator[bool]:
        transient_fd: int | None = None
        if directory is None or not directory.is_dir():
            yield True
            return
        with self._lock:
            if directory in self._fds:
                acquired = True
            else:
                acquired, fd = self._try_open(directory)
                if acquired and fd is not None:
                    if persist:
                        self._fds[directory] = fd
                    else:
                        transient_fd = fd
        try:
            yield acquired
        finally:
            if transient_fd is not None:
                os.close(transient_fd)

    def is_contested(self, directory: Path | None) -> bool:
        if fcntl is None or directory is None:
            return False
        with self._lock:
            if directory in self._fds:
                return False
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(directory / self.lock_name, flags)
        except OSError:
            return False
        try:
            if not stat.S_ISREG(os.stat(fd).st_mode):
                return False
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            except OSError:
                return False
            return False
        finally:
            os.close(fd)

    def close(self) -> None:
        with self._lock:
            for fd in self._fds.values():
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._fds.clear()

    def __del__(self) -> None:
        self.close()
