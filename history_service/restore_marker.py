"""Say that a restore was interrupted, for as long as its files can be a mix (#1967).

A restore leaves this small file next to config.yaml and next to the History
database before it replaces anything, and removes it when everything is in
place or back. The main UI sees only the first folder, History only the
second, and Admin both. The restoring process keeps a lock on the file, so a
marker without one means that the restore never finished.

A segmented restore also has its own journal and recovery command. While that
journal exists, only the command can repair the mix; otherwise restoring the
backup again does.
"""

from __future__ import annotations

import errno
import html
import json
import logging
import os
import re
import shutil
import shlex
import stat
import tempfile
import uuid
from collections.abc import Collection, Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from history_service import restore_remainders, work_folders
from history_service.segment_catalog import activation_pending_path, path_entry_exists
from history_service.startup import recovery_command

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows is best effort; containers are Linux
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

NAME = ".truenas-jbod-ui-restore-interrupted"
SUMMARY = "A restore was interrupted"
MAX_BYTES = 1024 * 1024
MAX_LISTED_FILES = 12
_ID = re.compile(r"[0-9a-f]{32}")
_held: dict[Path, int] = {}


@dataclass(frozen=True)
class Attempt:
    """One restore: what it was going to replace, and where the earlier files go."""

    id: str
    started_at: str
    work_folder: Path
    groups: tuple[str, ...]
    targets: tuple[Path, ...]
    history: Path
    segments: Path | None

    def payload(self) -> dict[str, Any]:
        return {
            "id": self.id, "started_at": self.started_at, "work_folder": str(self.work_folder),
            "groups": list(self.groups), "targets": [str(path) for path in self.targets],
            "history": str(self.history), "segments": str(self.segments) if self.segments else None,
        }

    @classmethod
    def parse(cls, item: dict[str, Any]) -> Attempt:
        if _ID.fullmatch(item["id"]) is None:
            raise ValueError("Restore marker ID is invalid.")
        return cls(
            id=item["id"], started_at=str(item["started_at"]), work_folder=Path(item["work_folder"]),
            groups=tuple(map(str, item["groups"])), targets=tuple(map(Path, item["targets"])),
            history=Path(item["history"]), segments=Path(item["segments"]) if item["segments"] else None,
        )


def sibling(target: Path, kind: Literal["previous", "restore"], attempt_id: str) -> Path:
    """Where the restore ``attempt_id`` keeps the earlier copy of ``target``, or stages the new one."""
    return target.with_name(f".{target.name}.{kind}-{attempt_id}")


def _fsync_directory(folder: Path) -> None:
    descriptor = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _open(path: Path) -> int:
    return os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                   | getattr(os, "O_CLOEXEC", 0))


def _is_running(path: Path, descriptor: int) -> bool:
    if path in _held:
        return True
    if fcntl is None:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


def read(folder: Path) -> tuple[Attempt, ...] | None:
    """The interrupted restores the marker in ``folder`` lists, oldest first.

    None without a marker, or while its restore still runs. The name alone
    counts, so an unreadable marker gives an empty tuple.
    """
    path = Path(os.path.abspath(folder)) / NAME
    try:
        descriptor = _open(path)
    except FileNotFoundError:
        return None
    except OSError as error:
        return None if error.errno == errno.ENOTDIR else ()
    try:
        if _is_running(path, descriptor):
            return None
        content = bytearray()
        while len(content) <= MAX_BYTES and (chunk := os.read(descriptor, MAX_BYTES + 1 - len(content))):
            content += chunk
        return tuple(Attempt.parse(item) for item in json.loads(content[:MAX_BYTES])["attempts"])
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("The restore marker %s cannot be read.", path)
        return ()
    finally:
        os.close(descriptor)


def _history_copies(attempt: Attempt) -> list[Path]:
    # A finished copy has its final name; an unfinished one starts with a dot.
    copies = [path for path in attempt.work_folder.glob("rollback/history-*/*") if not path.name.startswith(".")]
    for record in attempt.history.parent.glob(f"{attempt.history.name}.damaged-before-restore-*.pending"):
        stem = record.name.removesuffix(".pending")
        copies += [path for path in record.parent.glob(f"{stem}*") if path != record]
    return sorted(copies)


def earlier_files(attempts: Iterable[Attempt]) -> list[Path]:
    """The kept earlier files that can be seen from here.

    The first interrupted restore has the oldest ones: what a later one set
    aside for the same target was already part of the mix.
    """
    kept: dict[Path, list[Path]] = {}
    for attempt in attempts:
        for target in attempt.targets:
            if path_entry_exists(previous := sibling(target, "previous", attempt.id)):
                kept.setdefault(target, [previous])
        with suppress(OSError):
            if attempt.history in attempt.targets and (copies := _history_copies(attempt)):
                kept.setdefault(attempt.history, copies)
    return [path for paths in kept.values() for path in paths]


def _steps(attempts: Sequence[Attempt], role: Literal["admin", "ui", "history"]) -> str:
    last = attempts[-1] if attempts else None
    if last is not None and last.segments is not None and last.history in last.targets:
        if role == "ui":
            return "Open Admin and follow the steps it shows."
        if path_entry_exists(activation_pending_path(last.history)):
            command = recovery_command(
                f"scripts/rotate_segmented_history.py --source {shlex.quote(str(last.history))} "
                f"--segments-dir {shlex.quote(str(last.segments))} --recover --apply", admin=True,
            )
            return f"Stop the main UI and History, then finish or undo it: {command}. Then start both again."
    if role == "admin":
        return "Restore the same backup again."
    return "Open Admin and restore the same backup again." + (" Then restart History." if role == "history" else "")


def describe(attempts: Sequence[Attempt], role: Literal["admin", "ui", "history"]) -> str:
    when = f" ({attempts[0].started_at})" if attempts else ""
    kept = earlier_files(attempts)
    listed = ", ".join(map(str, kept[:MAX_LISTED_FILES]))
    if len(kept) > MAX_LISTED_FILES:
        listed += f" and {len(kept) - MAX_LISTED_FILES} more"
    if role == "admin":
        files = f"Earlier files are kept until then: {listed}." if kept else "No earlier file had been set aside."
    else:
        files = f"Earlier files are kept: {listed}. Admin lists all of them." if kept else "Admin lists the earlier files."
    return (f"{SUMMARY}{when}. Settings and history can be a mix of old and new. "
            f"{_steps(attempts, role)} {files}")


def notice(role: Literal["admin", "ui", "history"], *folders: Path) -> str | None:
    """What to tell a person, or None if no restore was interrupted."""
    found = [attempts for folder in folders if (attempts := read(folder)) is not None]
    return describe(max(found, key=len), role) if found else None


def page(text: str) -> str:
    """The notice on its own, for a page that cannot show more."""
    return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>Restore interrupted</title></head>"
            "<body style=\"font:16px/1.5 sans-serif;max-width:48rem;margin:3rem auto;padding:0 1rem;"
            f"overflow-wrap:anywhere\"><h1>Restore interrupted</h1><p>{html.escape(text)}</p></body></html>")


def config_folder() -> Path:
    """Where config.yaml belongs. Settings cannot say it: the file can be missing or damaged."""
    default = Path(__file__).resolve().parents[1] / "config" / "config.yaml"  # As in app.config.
    return Path(os.getenv("APP_CONFIG_PATH") or default).parent


def remove_abandoned_work_folders(*folders: Path) -> int:
    """At start-up: remove leftover work folders, except those a marker names."""
    found = [attempts for folder in folders if (attempts := read(folder)) is not None]
    keep = {attempt.work_folder for attempts in found for attempt in attempts}
    return work_folders.remove_abandoned(None if () in found else keep)


def _write(folder: Path, attempts: Sequence[Attempt]) -> int:
    """Put the marker in place. Whoever keeps the returned descriptor open is still restoring."""
    path = folder / NAME
    temporary = folder / f"{NAME}.new"
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0), 0o644)
    try:
        os.chmod(temporary, 0o644)  # The main UI and History can run as another user.
        if fcntl is not None:
            with suppress(OSError):
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        content = memoryview(json.dumps({"attempts": [attempt.payload() for attempt in attempts]}).encode())
        while content:
            content = content[os.write(descriptor, content):]
        os.fsync(descriptor)
        os.replace(temporary, path)
    except BaseException:
        os.close(descriptor)
        temporary.unlink(missing_ok=True)
        raise
    _fsync_directory(folder)
    return descriptor


def _separate(kept: Path, target: Path) -> None:
    """Give the kept earlier copy its own file while it is still a second name of ``target``.

    A segmented restore refuses a file with two names.
    """
    try:
        metadata = kept.lstat()
        if not stat.S_ISREG(metadata.st_mode) or not os.path.samestat(metadata, target.lstat()):
            return
    except FileNotFoundError:
        return
    copy = kept.with_name(f"{kept.name}.next-{uuid.uuid4().hex}")
    try:
        with (kept.open("rb") as source,
              open(os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as output):
            shutil.copyfileobj(source, output)
            with suppress(PermissionError):
                os.fchown(output.fileno(), metadata.st_uid, metadata.st_gid)
            shutil.copystat(kept, copy)
            output.flush()
            os.fsync(output.fileno())
        os.replace(copy, kept)
    finally:
        copy.unlink(missing_ok=True)
    _fsync_directory(kept.parent)


def _remove_named(
    folders: Iterable[Path], attempt_id: str, parts: Collection[str], *, retired: bool = False,
) -> None:
    """Remove what one restore left next to its targets. Its ID is in every name."""
    for folder in folders:
        # A finished restore first moves what it deletes into a folder of its own.
        # The recovery command only reports those; a complete new restore replaces them.
        places = ("", f"{restore_remainders.PREFIX}*/") if retired else ("",)
        for path in [found for place in places for found in folder.glob(f"{place}.*{attempt_id}*")]:
            if not any(part in path.name for part in parts):
                continue
            try:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink()
                if path.parent != folder:
                    path.parent.rmdir()
            except OSError as error:
                logger.warning("Could not remove %s, left by an interrupted restore: %s", path, error)


def recovered(history: Path, *, undone: bool) -> None:
    """The recovery command settled what its records name. Remove the copies they did not name yet.

    If it undid the last restore, a mix that an earlier one left is still there.
    """
    folders = (config_folder(), history.parent)
    attempts = max((read(folder) or () for folder in folders), key=len)
    for attempt in attempts:
        _remove_named({target.parent for target in attempt.targets}, attempt.id, (".restore-", ".next-"))
    if undone and len(attempts) > 1:
        for folder in folders:
            if path_entry_exists(folder / NAME):
                os.close(_write(folder, attempts[:-1]))
        return
    clear(*folders)


def clear(*folders: Path) -> None:
    """Remove the marker once the files are one generation again."""
    for folder in folders:
        path = Path(os.path.abspath(folder)) / NAME
        with suppress(FileNotFoundError, NotADirectoryError):
            path.unlink()
            _fsync_directory(path.parent)


class RestoreMarker:
    """The marker of one restore. Leaving the block without a decision keeps it."""

    def __init__(
        self, *, config_folder: Path, history: Path, segments: Path | None, groups: Collection[str],
        targets: Collection[Path], labels: dict[str, str],
    ) -> None:
        self.id = uuid.uuid4().hex
        self.groups = tuple(groups)
        self.targets = tuple(Path(os.path.abspath(path)) for path in targets)
        self.history = Path(os.path.abspath(history))
        self.segments = Path(os.path.abspath(segments)) if segments else None
        self.folders = tuple(dict.fromkeys(Path(os.path.abspath(folder)) for folder in (config_folder, history.parent)))
        self.written: list[Path] = []
        found = [attempts for folder in self.folders if (attempts := read(folder)) is not None]
        self.interrupted = bool(found)
        self.earlier = max(found, key=len, default=())
        if self.interrupted and self.segments is not None and path_entry_exists(activation_pending_path(self.history)):
            raise ValueError(describe(self.earlier, "admin"))
        missing = {group for attempt in self.earlier for group in attempt.groups} - set(groups)
        if missing:
            names = ", ".join(labels.get(group, group) for group in sorted(missing))
            raise ValueError(
                f"An earlier restore was interrupted while it replaced {names} too, and this backup does not contain "
                "that. Restore the same backup again, or one that also contains it. Nothing was changed."
            )

    def __enter__(self) -> RestoreMarker:
        return self

    def __exit__(self, *_: object) -> None:
        for folder in self.folders:
            descriptor = _held.pop(folder / NAME, None)
            if descriptor is not None:
                os.close(descriptor)

    def write(self, work_folder: Path) -> None:
        """Before the first change. Refuses the restore if no marker can be left where it is needed."""
        for attempt in self.earlier:
            # Without a journal these only stand in the way of the next recovery.
            _remove_named({target.parent for target in self.targets}, attempt.id, ("-import-seal-",))
        started_at = f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}"
        attempt = Attempt(self.id, started_at, work_folder, self.groups, self.targets, self.history, self.segments)
        failed: tuple[Path, OSError] | None = None
        for folder in self.folders:
            if not folder.is_dir():
                continue  # Nothing there that could become a mix.
            try:
                self._put(folder, (*self.earlier, attempt))
                self.written.append(folder)
            except OSError as error:
                failed = (folder, error)
                logger.warning("Could not save the restore marker in %s: %s", folder, error)
                if any(target.is_relative_to(folder) for target in self.targets):
                    break
        else:
            if self.written or failed is None:
                for earlier in self.earlier:
                    for target in self.targets:
                        _separate(sibling(target, "previous", earlier.id), target)
                return
        folder, error = failed
        raise ValueError(
            f"Admin can't write to {folder} ({error.strerror}), so an interrupted restore would go unnoticed. "
            "Check the folder's owner and free space. Nothing was changed."
        ) from error

    def _put(self, folder: Path, attempts: Sequence[Attempt]) -> None:
        earlier = _held.get(folder / NAME)
        _held[folder / NAME] = _write(folder, attempts)
        if earlier is not None:
            os.close(earlier)

    def undone(self) -> None:
        """The files are as they were before this restore, so an earlier interruption is too."""
        if not self.interrupted:
            clear(*self.folders)
            return
        for folder in self.written:
            self._put(folder, self.earlier)

    def finished(self) -> None:
        """Every file is in place, also for the earlier interrupted restores."""
        for attempt in self.earlier:
            self._discard_leftovers(attempt)
        clear(*self.folders)

    def _discard_leftovers(self, attempt: Attempt) -> None:
        # The marker lies where others can write too. Only its ID is used, and
        # only next to this restore's own targets.
        _remove_named({target.parent for target in self.targets}, attempt.id,
                      (".previous-", ".restore-", ".next-", "-import-seal-"), retired=True)
        if self.history in self.targets:
            for copy in self.history.parent.glob(f".history-replacement-*/.{self.history.name}.*.restore"):
                with suppress(OSError):
                    copy.unlink()
        if attempt.work_folder.parent == Path(tempfile.gettempdir()):
            work_folders.discard(attempt.work_folder)
