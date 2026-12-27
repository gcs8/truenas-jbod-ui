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
_ARCHIVE = r"jbod-scheduled-backup-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\.(?:7z|tar\.zst\.enc)"
_BACKUP_TEMP = (
    re.compile(rf"\.(?P<final>{_ARCHIVE})\.[0-9a-f]{{32}}\.tmp"),
    re.compile(rf"(?P<final>{_ARCHIVE})\.partial"),
)
_LOCAL_FS = frozenset(
    {"bcachefs", "btrfs", "ext2", "ext3", "ext4", "f2fs", "jfs", "overlay", "ramfs", "reiserfs", "tmpfs", "xfs", "zfs"}
)
_MOUNTINFO, _OCTAL = Path("/proc/self/mountinfo"), re.compile(r"\\([0-7]{3})")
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


def lock_open_file(path: Path, descriptor: int) -> bool | None:
    """Lock ``descriptor`` if supported; None if busy, False if ``path`` moved."""
    if fcntl is not None:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        except OSError:
            pass
    return _is_open_folder(path, descriptor)


def _lock_trust(folder: Path, dir_fd: int) -> str | None:
    if fcntl is None:
        return "file locks are unavailable"
    target = Path(os.path.realpath(folder))
    with suppress(OSError):
        if not (resolved := os.readlink(f"/proc/self/fd/{dir_fd}")).endswith(" (deleted)"):
            target = Path(resolved)
    try:
        lines = _MOUNTINFO.read_text(encoding="utf-8", errors="surrogateescape").splitlines()
    except OSError:
        return "file system could not be checked"
    mounts = [
        (len(m.parts), right[0], f"{left[5]},{right[2] if len(right) > 2 else ''}")
        for line in lines
        if (parts := line.partition(" - "))[1]
        and len(left := parts[0].split(" ")) >= 6
        and (right := parts[2].split(" "))[0]
        and (m := Path(os.path.normpath(_OCTAL.sub(lambda x: chr(int(x.group(1), 8)), left[4]))))
        and (target == m or target.is_relative_to(m))
    ]
    if not mounts:
        return "file system could not be checked"
    _, fstype, raw_opts = max(enumerate(mounts), key=lambda item: (item[1][0], item[0]))[1]
    opts = set(raw_opts.split(","))
    if fstype not in _LOCAL_FS or "nolock" in opts or any(opt.startswith("local_lock=") for opt in opts):
        return f"file system {fstype!r} does not guarantee file locks"
    return None


def _same_entry(dir_fd: int, name: str, meta: os.stat_result) -> bool:
    with suppress(OSError):
        return os.path.samestat(os.stat(name, dir_fd=dir_fd, follow_symlinks=False), meta)
    return False


def remove_abandoned_backups(folder: Path, *, keep: Collection[str] = (), partials: bool = False) -> tuple[int, int]:
    """Remove abandoned TNJ unfinished backup files in ``folder``; return ``(count, bytes)``."""
    pattern = _BACKUP_TEMP[1 if partials else 0]
    try:
        dir_fd = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        return 0, 0
    except OSError as error:
        logger.warning("Could not look for unfinished backup files in %s: %s", folder, error)
        return 0, 0
    removed = removed_bytes = left = left_bytes = 0
    reasons: set[str] = set()
    trust: list[str | None] = []
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        with os.scandir(dir_fd) as entries:
            matches = sorted((e.name, m.group("final")) for e in entries if e.name not in keep and (m := pattern.fullmatch(e.name)))
        for name, final in matches:
            fd, size, reason = None, 0, None
            try:
                fd = os.open(name, open_flags, dir_fd=dir_fd)
                meta = os.fstat(fd)
                size = meta.st_size if stat.S_ISREG(meta.st_mode) else 0
                if not stat.S_ISREG(meta.st_mode):
                    reason = "not a regular file"
                elif meta.st_uid != os.geteuid():
                    reason = "owned by another user"
                else:
                    if fcntl is not None:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if not trust:
                        trust.append(_lock_trust(folder, dir_fd))
                    if trust[0] is not None:
                        reason = trust[0]
                    elif meta.st_nlink != 1 and not (not partials and meta.st_nlink == 2 and _same_entry(dir_fd, final, meta)):
                        reason = "file has another link"
                    elif _same_entry(dir_fd, name, meta):
                        os.unlink(name, dir_fd=dir_fd)
                        removed, removed_bytes = removed + 1, removed_bytes + size
            except (BlockingIOError, FileNotFoundError):
                continue
            except OSError as error:
                if fd is None and error.errno != errno.ELOOP:
                    with suppress(OSError):
                        size = os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_size
                reason = "not a regular file" if error.errno == errno.ELOOP else (error.strerror or type(error).__name__)
            finally:
                if fd is not None:
                    os.close(fd)
            if reason is not None:
                left, left_bytes = left + 1, left_bytes + size
                reasons.add(reason)
        if removed:
            with suppress(OSError):
                os.fsync(dir_fd)
            logger.info("Removed %d unfinished backup %s (%d bytes) from %s.", removed, "file" if removed == 1 else "files", removed_bytes, folder)
        if left:
            logger.warning("Left %d unfinished backup %s (%d bytes) in %s: ownership could not be decided (%s).", left, "file" if left == 1 else "files", left_bytes, folder, "; ".join(sorted(reasons)))
    finally:
        os.close(dir_fd)
    return removed, removed_bytes
