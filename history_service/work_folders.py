"""Temporary folders of backups and restores that a killed process cannot leave for good (#1967).

They hold unencrypted copies of settings, keys and history. The process that
makes one keeps a lock on it until it ends, however it ends, so the next start
can tell an abandoned folder from one that another process still uses.
"""

from __future__ import annotations

import errno
import logging
import os
import re
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Collection, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows is best effort; containers are Linux
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

RESTORE_PREFIX = "truenas-jbod-ui-import-"
CHECK_PREFIX = "truenas-jbod-ui-check-"
_SUFFIX = ".job"
_BACKUP_LOCK_FILE = ".scheduled-backup.lock"
_ARCHIVE = r"jbod-scheduled-backup-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\.(?:7z|tar\.zst\.enc)"
_JOB_BACKUP_TMP = re.compile(rf"\.{_ARCHIVE}\.[0-9a-f]{{32}}{re.escape(_SUFFIX)}\.tmp")
_UNFINISHED_BACKUP = re.compile(
    rf"(?:\.{_ARCHIVE}\.[0-9a-f]{{32}}(?:{re.escape(_SUFFIX)})?\.tmp|{_ARCHIVE}\.partial)"
)
_NAME = re.compile(
    r"truenas-jbod-ui-(?:import|export|debug-export|file-import|7z-import|json-keys|check"
    r"|admitted-import|admin-import|admin-catalog)-[A-Za-z0-9_]+(?:\.job)?"
)
# Releases before this one took no lock, and some file systems have none.
UNLOCKED_KEEP_SECONDS = 24 * 60 * 60
_held: dict[Path, int] = {}
_guard = threading.Lock()


def _lock(path: Path) -> tuple[int | None, bool]:
    """``(descriptor, locked)``; no descriptor means that another process uses the folder."""
    descriptor = os.open(
        path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        if fcntl is None:
            return descriptor, False
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return descriptor, True
    except BlockingIOError:
        os.close(descriptor)
        return None, False
    except OSError:
        return descriptor, False


def _is_open_folder(path: Path, descriptor: int) -> bool:
    with suppress(OSError):
        return os.path.samestat(os.fstat(descriptor), path.lstat())
    return False


def make(prefix: str) -> Path:
    """Like ``tempfile.mkdtemp``. Remove the folder as usual when the job is done."""
    for _ in range(8):
        path = Path(tempfile.mkdtemp(prefix=prefix, suffix=_SUFFIX))
        with _guard:
            for known in [known for known, held in _held.items() if not _is_open_folder(known, held)]:
                os.close(_held.pop(known))
            if path in _held:
                return path
            try:
                descriptor, _ = _lock(path)
            except FileNotFoundError:
                descriptor = None
            if descriptor is not None:
                if _is_open_folder(path, descriptor):
                    _held[path] = descriptor
                    return path
                os.close(descriptor)
            # A process that just started took the new folder for an abandoned one. Make another.
    return path  # Without a lock; the job fails by itself if the folder is gone.


@contextmanager
def work_folder(prefix: str) -> Iterator[Path]:
    path = make(prefix)
    try:
        yield path
    finally:
        shutil.rmtree(path)


def discard(path: Path) -> bool:
    """Remove one of these folders unless a process uses it."""
    if _NAME.fullmatch(path.name) is None:
        return False
    try:
        metadata = path.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid():
            return False
        descriptor, locked = _lock(path)
    except FileNotFoundError:
        return False
    except OSError as error:
        logger.warning("Could not check the abandoned work folder %s: %s", path, error)
        return False
    if descriptor is None:
        return False
    try:
        if not (locked and path.name.endswith(_SUFFIX)) and time.time() - metadata.st_mtime < UNLOCKED_KEEP_SECONDS:
            return False
        if not _is_open_folder(path, descriptor):
            return False
        for folder, _, _ in os.walk(path):
            os.chmod(folder, 0o700)  # The admitted copy of an upload is read-only.
        shutil.rmtree(path)
        return True
    except OSError as error:
        logger.warning("Could not remove the abandoned work folder %s: %s", path, error)
        return False
    finally:
        os.close(descriptor)


def remove_abandoned(keep: Collection[Path] | None) -> int:
    """Remove what killed backups and restores left in the temporary folder.

    ``keep`` are the folders an interrupted restore still needs; None means
    that they are not known, so every restore's folder stays.
    """
    root = Path(tempfile.gettempdir())
    try:
        names = sorted(name for name in os.listdir(root) if _NAME.fullmatch(name))
    except OSError as error:
        logger.warning("Could not look for abandoned work folders in %s: %s", root, error)
        return 0
    removed = 0
    for name in names:
        if name.startswith(RESTORE_PREFIX) if keep is None else root / name in keep:
            continue
        removed += discard(root / name)
    if removed:
        logger.info("Removed %d work folders that killed backups or restores left in %s.", removed, root)
    return removed


def _open_backup_folder_lock(dir_fd: int, folder: Path, uid: int) -> tuple[int | None, bool, bool]:
    """Acquire ``.scheduled-backup.lock`` in ``dir_fd`` if present.

    Returns ``(lock_fd, folder_locked, stop)``. ``stop`` is True when another
    backup job holds the lock or the lock file cannot be verified.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        lock_fd = os.open(_BACKUP_LOCK_FILE, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return None, False, False
    except OSError:
        logger.warning("Kept unfinished backup files in %s because the backup lock could not be verified.", folder)
        return None, False, True
    try:
        meta = os.fstat(lock_fd)
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != uid or stat.S_IMODE(meta.st_mode) & 0o077:
            logger.warning("Kept unfinished backup files in %s because the backup lock could not be verified.", folder)
            os.close(lock_fd)
            return None, False, True
        if fcntl is None:
            os.close(lock_fd)
            return None, False, False
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info("Kept unfinished backup files in %s because another backup job is running.", folder)
            os.close(lock_fd)
            return None, False, True
        except OSError:
            os.close(lock_fd)
            return None, False, False
        current = os.stat(_BACKUP_LOCK_FILE, dir_fd=dir_fd, follow_symlinks=False)
        if not os.path.samestat(meta, current):
            logger.warning("Kept unfinished backup files in %s because the backup lock could not be verified.", folder)
            os.close(lock_fd)
            return None, False, True
        return lock_fd, True, False
    except OSError:
        os.close(lock_fd)
        logger.warning("Kept unfinished backup files in %s because the backup lock could not be verified.", folder)
        return None, False, True


def remove_abandoned_backups(
    folder: Path,
    *,
    keep: Collection[str] = (),
    lock_held: bool = False,
) -> tuple[int, int]:
    """Remove abandoned TNJ unfinished backup files in ``folder``.

    Lock-marked ``.job.tmp`` files owned by this user are removed as soon as
    both the folder lock and the file lock are free. Older unlocked ``.tmp``
    and ``.partial`` files still wait ``UNLOCKED_KEEP_SECONDS``. Files whose
    ownership or lock state cannot be proved are kept and logged.
    """
    try:
        dir_fd = os.open(
            folder,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
        )
    except FileNotFoundError:
        return 0, 0
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR) and folder.is_symlink():
            logger.warning("Kept unfinished backup files in %s because the folder is a link.", folder)
        return 0, 0
    removed = removed_bytes = 0
    now, uid = time.time(), os.geteuid()
    folder_lock_fd: int | None = None
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        try:
            with os.scandir(dir_fd) as entries:
                names = sorted(
                    entry.name
                    for entry in entries
                    if entry.name not in keep and _UNFINISHED_BACKUP.fullmatch(entry.name) is not None
                )
        except OSError:
            return 0, 0
        if not names:
            return 0, 0
        if lock_held:
            folder_locked = True
        else:
            folder_lock_fd, folder_locked, stop = _open_backup_folder_lock(dir_fd, folder, uid)
            if stop:
                return 0, 0
        for name in names:
            try:
                fd = os.open(name, open_flags, dir_fd=dir_fd)
            except FileNotFoundError:
                continue
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    logger.warning("Kept unfinished backup file %s in %s because it is a link.", name, folder)
                else:
                    logger.warning("Kept unfinished backup file %s in %s because its owner could not be proved.", name, folder)
                continue
            try:
                meta = os.fstat(fd)
                if not stat.S_ISREG(meta.st_mode):
                    logger.warning("Kept unfinished backup file %s in %s because it is not a regular file.", name, folder)
                    continue
                if meta.st_uid != uid:
                    logger.warning("Kept unfinished backup file %s in %s because another user owns it.", name, folder)
                    continue
                if meta.st_nlink != 1:
                    logger.warning("Kept unfinished backup file %s in %s because it has another link.", name, folder)
                    continue
                locked = False
                if fcntl is not None:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                    except BlockingIOError:
                        logger.info("Kept unfinished backup file %s in %s because another job is still writing it.", name, folder)
                        continue
                    except OSError:
                        locked = False
                if _JOB_BACKUP_TMP.fullmatch(name) is not None:
                    if not (locked and folder_locked and stat.S_IMODE(meta.st_mode) & 0o077 == 0):
                        logger.warning("Kept unfinished backup file %s in %s because its owner could not be proved.", name, folder)
                        continue
                elif now - meta.st_mtime <= UNLOCKED_KEEP_SECONDS:
                    logger.warning("Kept unfinished backup file %s in %s because its owner could not be proved.", name, folder)
                    continue
                current = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                if not os.path.samestat(meta, current) or current.st_nlink != 1:
                    logger.warning("Kept unfinished backup file %s in %s because it changed during the check.", name, folder)
                    continue
                os.unlink(name, dir_fd=dir_fd)
                removed, removed_bytes = removed + 1, removed_bytes + meta.st_size
            except FileNotFoundError:
                continue
            except OSError:
                logger.warning("Kept unfinished backup file %s in %s because it could not be removed.", name, folder)
            finally:
                os.close(fd)
        if removed:
            with suppress(OSError):
                os.fsync(dir_fd)
    finally:
        if folder_lock_fd is not None:
            os.close(folder_lock_fd)
        os.close(dir_fd)
    if removed:
        logger.info("Removed %d unfinished backup %s (%d bytes) from %s.", removed, "file" if removed == 1 else "files", removed_bytes, folder)
    return removed, removed_bytes
