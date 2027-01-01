"""Temporary folders of backups and restores that a killed process cannot leave for good (#1967).

They hold unencrypted copies of settings, keys and history. The process that
makes one keeps a lock on it until it ends, however it ends, so the next start
can tell an abandoned folder from one that another process still uses.
"""

from __future__ import annotations

import json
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
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows is best effort; containers are Linux
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

RESTORE_PREFIX = "truenas-jbod-ui-import-"
CHECK_PREFIX = "truenas-jbod-ui-check-"
_SUFFIX = ".job"
_ARCHIVE = r"jbod-scheduled-backup-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\.(?:7z|tar\.zst\.enc)"
_UNFINISHED_BACKUP = re.compile(rf"(?:\.{_ARCHIVE}\.[0-9a-f]{{32}}\.tmp|{_ARCHIVE}\.partial)")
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


def _started(pid: int) -> int:
    """When a process started, in clock ticks since the system started."""
    return int(Path(f"/proc/{pid}/stat").read_text(errors="replace").rpartition(")")[2].split()[19])


def _this_process() -> dict[str, Any]:
    """Enough to tell later, without a file lock, that this process has ended.

    ``container`` stays the same when Docker restarts a container. Containers that share a
    network share the host name file, and two LXCs with Docker can use the same ``upperdir``.
    """
    mounts = Path("/proc/self/mountinfo").read_text(errors="replace")
    name = re.search(r"(\S+ \S*/containers/[0-9a-f]{64}/hostname) /etc/hostname ", mounts)
    layer = re.search(r"(?m)^\S+ \S+ \S+ / / .*[ ,]upperdir=([^,\s]+)", mounts)
    return {
        "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "pids": os.readlink("/proc/self/ns/pid"), "pid": os.getpid(), "started": _started(os.getpid()),
        "container": [name[1], layer[1]] if name and layer else None,
    }


def note_writer(note: Path, name: str) -> None:
    """Note that this process starts to write the backup file ``name``. Without a note the file is only kept longer."""
    with suppress(Exception):  # A backup must not fail because of its note.
        new = note.with_suffix(".new")
        new.unlink(missing_ok=True)
        with new.open("x") as handle:
            json.dump({"name": name, **_this_process()}, handle)
        os.replace(new, note)


def file_of_ended_writer(note: Path) -> str | None:
    """The file named in ``note`` if the process that wrote it has surely ended, otherwise None."""
    try:
        writer, now = json.loads(note.read_text()), _this_process()
        if writer["boot"] != now["boot"]:
            return None  # In a copy of a virtual machine, the original may still be writing.
        if writer["pids"] == now["pids"]:
            # The system gives this number out again only when no process of the old container is left.
            try:
                os.kill(writer["pid"], 0)
                ended = _started(writer["pid"]) != writer["started"]
            except ProcessLookupError:
                ended = True
        else:
            # An earlier start of this same container. Any other container may still be writing.
            ended = now["container"] is not None and writer["container"] == now["container"]
        return writer["name"] if ended else None
    except Exception:  # noqa: BLE001 - not known, so the file waits for a day
        return None


def remove_abandoned_backups(
    folder: Path, *, keep: Collection[str] = (), ended: str | None = None
) -> tuple[int, int]:
    """Remove TNJ unfinished backup files in ``folder`` older than a day, and ``ended``, whose writer is gone."""
    try:
        dir_fd = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return 0, 0
    removed = removed_bytes = 0
    now, uid = time.time(), os.geteuid()
    try:
        with suppress(OSError), os.scandir(dir_fd) as entries:
            for entry in entries:
                if entry.name in keep or _UNFINISHED_BACKUP.fullmatch(entry.name) is None:
                    continue
                with suppress(OSError):
                    meta = os.stat(entry.name, dir_fd=dir_fd, follow_symlinks=False)
                    if stat.S_ISREG(meta.st_mode) and meta.st_uid == uid and (
                        entry.name == ended or now - meta.st_mtime > UNLOCKED_KEEP_SECONDS
                    ):
                        os.unlink(entry.name, dir_fd=dir_fd)
                        removed, removed_bytes = removed + 1, removed_bytes + meta.st_size
    finally:
        os.close(dir_fd)
    if removed:
        logger.info("Removed %d unfinished backup %s (%d bytes) from %s.", removed, "file" if removed == 1 else "files", removed_bytes, folder)
    return removed, removed_bytes
