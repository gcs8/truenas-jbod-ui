"""Locks between processes that share a data folder (#1677).

These locks only ever help. When one cannot be had for any reason other than
another process holding it, the caller goes on without it, as it did before
there was a lock. Bay assignments are stricter and keep their own lock in
``mapping_store``.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import suppress
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows is best effort; containers are Linux
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# How long a save waits for another process to finish its own.
SAVE_LOCK_SECONDS = 2.0
_OPEN_FLAGS = getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_reported: set[Path] = set()


class FileLockBusy(RuntimeError):
    """Another process holds the lock."""


def acquire_file_lock(lock_path: Path, timeout: float = 0.0) -> int | None:
    """A descriptor to close when done, or None to go on without the lock."""
    if fcntl is None:
        return None
    descriptor = None
    try:
        existed = os.path.lexists(lock_path)
        descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT | _OPEN_FLAGS, 0o660)
        if not existed:
            os.chmod(descriptor, 0o660)
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return descriptor
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise FileLockBusy(str(lock_path)) from None
                time.sleep(0.02)
    except BaseException as exc:
        if descriptor is not None:
            os.close(descriptor)
        if not isinstance(exc, OSError):
            raise
        if lock_path not in _reported:
            _reported.add(lock_path)
            logger.warning("Going on without the lock %s: %s", lock_path, exc)
        return None


class HeldFileLock:
    """A lock that one copy keeps while it does a job, with a note for the others."""

    def __init__(self, lock_path: Path | None) -> None:
        self.lock_path = lock_path
        # time.monotonic() of the last sign of the process that holds the lock:
        # the start of the wait, or its last note. None while nobody else holds it.
        self.waiting_since: float | None = None
        self._descriptor: int | None = None
        self._guard = threading.Lock()

    @property
    def held_elsewhere(self) -> bool:
        return self.waiting_since is not None

    def acquire(self) -> bool:
        """False only while another process holds the lock."""
        with self._guard:
            try:
                if self.lock_path is not None and self._descriptor is None:
                    self._descriptor = acquire_file_lock(self.lock_path)
                    if self._descriptor is not None:
                        with suppress(OSError):
                            os.ftruncate(self._descriptor, 0)  # The note of an earlier holder is not news.
                self.waiting_since = None
            except FileLockBusy:
                if self.waiting_since is None:
                    self.waiting_since = time.monotonic()
            return not self.held_elsewhere

    def release(self) -> None:
        with self._guard:
            descriptor, self._descriptor = self._descriptor, None
            self.waiting_since = None
            if descriptor is not None:
                os.close(descriptor)

    def write_note(self, note: str) -> None:
        """Leave a note in the lock file; does nothing without the lock."""
        with self._guard, suppress(OSError):
            if self._descriptor is not None:
                os.ftruncate(self._descriptor, os.pwrite(self._descriptor, note.encode(), 0))

    def read_note(self) -> str:
        if self.lock_path is None:
            return ""
        try:
            descriptor = os.open(self.lock_path, os.O_RDONLY | _OPEN_FLAGS)
        except OSError:
            return ""
        try:
            return os.read(descriptor, 65536).decode()
        except (OSError, UnicodeDecodeError):
            return ""
        finally:
            os.close(descriptor)
