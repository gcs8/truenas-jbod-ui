"""One UI and one History writer per directory, separate from the helper fence."""
from __future__ import annotations

import asyncio
import errno
import os
import stat
import threading
from contextlib import asynccontextmanager, suppress
from functools import cache
from pathlib import Path

from app.services.storage_writability import describe_capacity_failure, describe_unwritable_directory


class WriterLock:
    def __init__(self, directory: Path, role: str):
        self.path = directory / f".tnj-{role}.lock"
        self.pid = os.getpid()
        self.fd: int | None = None
        self.busy = False
        self.guard = threading.Lock()
        self.reason = (f"Another instance owns this data directory ({role}). "
                       "Stop the other instance. This service retries automatically.")

    def _after_fork(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def check_worker(self) -> None:
        if self.pid != os.getpid():
            raise RuntimeError("Cannot serve a preloaded app in a forked worker. Use one worker without preload.")

    def acquire(self) -> bool:
        """False only for contention. Keep the descriptor until process exit."""
        self.check_worker()
        with self.guard:
            if self.fd is not None or os.name != "posix":
                return True
            import fcntl

            flags = os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
            try:
                fd = os.open(self.path, flags | os.O_CREAT | os.O_EXCL, 0o660)
            except FileExistsError:
                fd = os.open(self.path, flags)
            else:
                with suppress(OSError):  # Some mounts enforce their own group mode.
                    os.fchmod(fd, 0o660)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise OSError(errno.EINVAL, "Expected a regular writer lock")
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    self.busy = True
                    return False
                self.fd = fd
                self.busy = False
                os.register_at_fork(after_in_child=self._after_fork)
                return True
            finally:
                if self.fd is None:
                    os.close(fd)

    def probe_ui(self, problems: list[str]) -> None:
        try:
            if not self.acquire():
                problems.append(self.reason)
        except OSError as exc:
            if exc.errno in (errno.ENOLCK, errno.EOPNOTSUPP, errno.ENOSYS):
                return  # As before, unsupported locks refuse saves, not readiness.
            if not problems:  # The folder can be writable even when the lock is not.
                problems.append(describe_capacity_failure(exc, self.path.parent) or describe_unwritable_directory(self.path))

    @asynccontextmanager
    async def refused(self, app):
        self.check_worker()

        async def retry():
            while True:
                await asyncio.sleep(3)
                with suppress(OSError):
                    if await asyncio.to_thread(self.acquire):
                        # No store or collector started here. Let the supervisor
                        # run normal startup, which must win the lock again.
                        os._exit(75)

        task = asyncio.create_task(retry())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


# Repeated app factories and History startup retries share the same handle.
writer_lock = cache(WriterLock)
_ui_dirs: dict[Path, WriterLock] = {}


def admit_ui(paths) -> WriterLock:
    writer = writer_lock(Path(paths.mapping_file).absolute().parent, "ui")
    try:
        writer.acquire()
    except OSError:
        for path in (paths.mapping_file, paths.sas_fabric_alias_file, paths.slot_detail_cache_file):
            _ui_dirs[Path(path).absolute().parent] = writer
    return writer


def check_ui_write(directory: Path) -> None:
    # A save or cache write can race the next folder probe after repair.
    writer = _ui_dirs.get(directory.absolute()) if _ui_dirs else None
    if writer and not writer.acquire():
        raise PermissionError(errno.EACCES, writer.reason)
