"""Notice that the disk of a ``filesystem`` target isn't mounted (#1964).

An unmounted disk leaves an ordinary folder behind. Copies written there land on
the server's own disk and are read back as good. So the scheduler remembers, per
target and folder, that the folder was once on a disk of its own. If the same
folder is later on the app's disk, copying and clean-up stop there.

Nothing is written to the target. A new, empty disk in the same place goes on
working, because it isn't the app's disk either. What can't be told from here: a
disk that was never seen mounted, and a folder that falls back to a third disk.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from pathlib import Path

from .documents import open_document
from .policy import ArchiveTarget

logger = logging.getLogger(__name__)

MAX_RECORD_BYTES = 1024 * 1024
# Settings and full backups run in threads of one process.
_SAVE_LOCK = threading.Lock()


class BackupDiskNotMounted(ConnectionError):
    job_message = "The backup disk isn't mounted. Mount the disk and run the backup again, or change the folder."


def _device(path: Path) -> int:
    """The device that holds ``path``, or would hold it once its folders are made."""
    while True:
        try:
            return path.stat().st_dev
        except FileNotFoundError:
            if path == path.parent:
                raise
            path = path.parent


class TargetDisks:
    def __init__(self, state_dir: Path, name: str = "target-disks.json") -> None:
        self._state_dir = state_dir
        self._path = state_dir / name

    def require(self, target: ArchiveTarget) -> None:
        """Raise ``ConnectionError`` if this target's own disk is gone."""
        if target.settings.provider != "filesystem":
            return
        self.require_folder(target.settings.root, target.target_id)

    def require_folder(self, root: str, target_id: str, *, job: bool = False) -> None:
        try:
            seen = self._load()
            own_disk = _device(Path(root)) not in {_device(Path("/")), _device(self._state_dir)}
        except OSError as exc:
            # Opening the target reports a folder that can't be read.
            logger.warning("The disk of backup target %s could not be checked (%s).", target_id, type(exc).__name__)
            return
        previous = seen.get(target_id)
        known = isinstance(previous, str) and Path(previous.strip()) == Path(root)
        if own_disk and not known:
            self._save(target_id, root)
        elif known and not own_disk:
            if job:
                raise BackupDiskNotMounted(BackupDiskNotMounted.job_message)
            raise ConnectionError(
                "The backup disk isn't mounted. Mount the disk and restart the backup container, or change the folder."
            )

    def _load(self) -> dict[str, str]:
        try:
            with open_document(self._path) as source:
                seen = json.loads(source.read(MAX_RECORD_BYTES))
        except FileNotFoundError:
            return {}
        except ValueError:
            logger.warning("The record of backup target disks is damaged; starting a new one.")
            return {}
        return seen if isinstance(seen, dict) else {}

    def _save(self, target_id: str, root: str) -> None:
        temporary = self._path.with_name(f".{self._path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with _SAVE_LOCK:
                seen = self._load()  # another target may have been saved meanwhile
                descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump({**seen, target_id: root}, handle, sort_keys=True)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, self._path)
        except OSError as exc:  # the backup matters more than this record
            logger.warning("The disk of a backup target could not be recorded (%s).", type(exc).__name__)
        finally:
            temporary.unlink(missing_ok=True)
