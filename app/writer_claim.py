"""One UI and one History process per data directory, independent of the helper fence."""

from __future__ import annotations

import atexit
import logging
import os
import re
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

_HEARTBEAT_SECONDS = 5
_STALE_SECONDS = 3 * _HEARTBEAT_SECONDS
# App factories and History startup retries in the same process share its claim.
_owned: dict[tuple[int, int, int], int] = {}
_guard = threading.Lock()


class WriterClaimError(RuntimeError):
    """A fixed, public-safe reason for refusing writer startup."""


@contextmanager
def writer_heartbeat(directory: Path, role: Literal["ui", "history"]):
    """Run only while serving. Importing a service must not start threads."""
    info = (directory / f".tnj-{role}.lock").lstat()
    fd = _owned[os.getpid(), info.st_dev, info.st_ino]
    stop = threading.Event()

    def heartbeat() -> None:
        while not stop.wait(_HEARTBEAT_SECONDS):
            try:
                os.utime(fd)
            except OSError:
                # The kernel lock remains authoritative even if the clock stops.
                logging.getLogger(__name__).error("Cannot refresh the writer heartbeat.")
                return

    worker = threading.Thread(target=heartbeat, name="writer-heartbeat", daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()


def _hold_until_exit(fd: int, identity: tuple[int, int, int]) -> None:
    def release() -> None:
        if os.getpid() != identity[0]:
            return
        try:
            os.ftruncate(fd, 0)
            os.fsync(fd)
        finally:
            os.close(fd)  # Never unlink: every contender must lock the same inode.

    atexit.register(release)
    _owned[identity] = fd


def claim_writer(directory: Path, role: Literal["ui", "history"]) -> None:
    """Claim before opening stores, starting collectors or installing write handlers."""
    try:
        import fcntl

        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f".tnj-{role}.lock"
        flags = os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
        with _guard:
            fd = os.open(path, flags, 0o600)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise WriterClaimError("The writer claim must be a regular file with one link.")
                identity = (os.getpid(), info.st_dev, info.st_ino)
                if identity in _owned:
                    return
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise WriterClaimError(f"Another instance owns this data directory ({role}).") from None
                # A clean exit leaves an empty file. After a crash wait out the
                # last heartbeat *under* the lock; age alone never evicts a peer.
                previous = os.fstat(fd)
                if previous.st_size:
                    marker = os.pread(fd, 37, 0)
                    if previous.st_size <= 36 and marker == bytes(previous.st_size):
                        logging.getLogger(__name__).warning("Recovering a zero-filled writer claim (%s).", role)
                    elif not re.fullmatch(rb"tnj:[0-9a-f]{32}", marker):
                        raise WriterClaimError("Unexpected writer claim contents. Check the data directory.")
                    stale_at = previous.st_mtime + _STALE_SECONDS
                    remaining = stale_at - time.time()
                    if remaining > 0:
                        time.sleep(min(remaining, _STALE_SECONDS))
                    if os.fstat(fd).st_mtime_ns != previous.st_mtime_ns:
                        raise WriterClaimError("Writer heartbeat changed during startup.")
                    if time.time() < stale_at:
                        logging.getLogger(__name__).warning(
                            "Writer heartbeat is still fresh after the bounded wait (%s). Check the clock.", role,
                        )
                if not os.path.samestat(previous, path.lstat()) or os.fstat(fd).st_nlink != 1:
                    raise WriterClaimError("The writer claim changed during startup.")
                owner = f"tnj:{uuid.uuid4().hex}".encode("ascii")
                if os.write(fd, owner) != len(owner):
                    raise WriterClaimError("Could not save the writer claim.")
                os.ftruncate(fd, len(owner))
                os.fsync(fd)
                _hold_until_exit(fd, identity)
                fd = -1
            finally:
                if fd >= 0:
                    os.close(fd)
    except (ImportError, OSError) as exc:
        raise WriterClaimError("Cannot claim the data directory. Check write access and filesystem locking.") from exc
