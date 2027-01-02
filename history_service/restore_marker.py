"""Say that a restore was interrupted, for as long as its files can be a mix (#1967).

A restore leaves this small file next to config.yaml and next to the History
database before it replaces anything, and removes it when everything is in
place or back. The main UI sees only the first folder, History only the
second, and Admin both. The restoring process keeps a lock on the file, so a
marker without one means that the restore never finished.

A segmented restore also has its own journal. While that exists, the restore
is finished or undone with it, in Admin or with the recovery command (#2106);
otherwise restoring the backup again repairs the mix.

On a file system without locks a running restore can't be told from an
interrupted one: it is reported as interrupted until it ends, and a second
Admin is not kept from restoring at the same time.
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
from history_service.config import HistorySettings
from history_service.segment_catalog import activation_pending_path, path_entry_exists
from history_service.startup import recovery_command

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows is best effort; containers are Linux
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

NAME = ".truenas-jbod-ui-restore-interrupted"
SUMMARY = "A restore was interrupted"
REPAIRED = "The interrupted restore is repaired. Restart History."
MAX_BYTES = 1024 * 1024
MAX_LISTED_FILES = 12
_ID = re.compile(r"[0-9a-f]{32}")
_MOUNTINFO = Path("/proc/self/mountinfo")
_OCTAL = re.compile(r"\\([0-7]{3})")
_held: dict[Path, int] = {}


def _mount_points() -> tuple[Path, ...] | None:
    try:
        text = _MOUNTINFO.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return None
    return tuple(
        Path(os.path.normpath(_OCTAL.sub(lambda m: chr(int(m.group(1), 8)), fields[4])))
        for line in text.splitlines() if len(fields := line.split(" ")) > 4
    )


def _mounted_path(target: Path, mounts: Sequence[Path], *, directory: bool = True) -> Path | None:
    candidates = tuple(dict.fromkeys((Path(os.path.abspath(target)), Path(os.path.realpath(target)))))
    matches = [m for m in mounts if any(m == p or (directory and m.is_relative_to(p)) for p in candidates)]
    if not matches:
        return None
    nearest = min(matches, key=lambda p: len(p.parts))
    return candidates[0] if nearest in candidates else nearest


def require_replaceable_targets(targets: Iterable[tuple[Path, str, str]], *, folders: Iterable[Path]) -> None:
    """Refuse targets that are mount points before anything pauses or writes a marker (#2107)."""
    if not (mounts := _mount_points()):
        return
    for target, kind, label in targets:
        if (mounted := _mounted_path(target, mounts, directory=kind == "directory")) is None:
            continue
        folder = Path(os.path.abspath(target)).parent
        interrupted = any(read(place) is not None for place in folders)
        advice = f"Mount its parent folder ({folder}) instead" if kind == "directory" and mounted == Path(os.path.abspath(target)) else f"Mount its folder ({folder}) instead of the single file"
        next_step = "then restore the same backup again" if interrupted else f"or restore a backup without {label}"
        raise ValueError(f"{mounted} is mounted on its own and can't be replaced. {advice}, {next_step}. Nothing was changed.")


def shared_backup_folder(segments: Path, folder: Path, setting: str) -> str | None:
    """Why this restore could delete backups. It replaces the segments folder with everything in it (#2310)."""
    backups, replaced = folder.resolve(), segments.resolve()
    if not backups.is_relative_to(replaced) and not replaced.is_relative_to(backups):
        return None
    return (f"The backup folder {folder} and {segments} are not separate, and the restore replaces everything in the second one. "
            f"Move the backups to a folder of their own and set {setting} to it, then try again. Nothing was changed.")


class RestoreRunning(ValueError):
    """Another process holds the marker, so its restore has not ended."""

    def __init__(self) -> None:
        super().__init__(
            "Another restore is still running. Wait until it has finished, then try again. Nothing was changed."
        )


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


def sibling(target: Path, kind: Literal["previous", "restore", "mismatch"], attempt_id: str) -> Path:
    """Where the restore ``attempt_id`` keeps the earlier copy of ``target``, or stages the new one.

    "mismatch" is a restored copy that was not what the backup held. Nothing removes it.
    """
    return target.with_name(f".{target.name}.{kind}-{attempt_id}")


def before_restore(target: Path, attempt_id: str) -> Path:
    """Where the earlier History stays after the restore ``attempt_id``. Nothing removes it.

    A very long folder name is cut, because a file name can have 255 bytes.
    """
    name, ending = target.name, f".before-restore-{attempt_id}"
    while len(os.fsencode(name + ending)) > 255:
        name = name[:-1]  # Whole characters: half of one can't be shown in a page.
    return target.with_name(name + ending)


def _fsync_directory(folder: Path) -> None:
    descriptor = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _open(path: Path) -> int:
    return os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                   | getattr(os, "O_CLOEXEC", 0))


def _load(descriptor: int) -> Any:
    content = bytearray()
    while len(content) <= MAX_BYTES and (chunk := os.read(descriptor, MAX_BYTES + 1 - len(content))):
        content += chunk
    return json.loads(content[:MAX_BYTES])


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

    None without a marker, or while its restore still runs: that is no alarm.
    The name alone counts, so an unreadable marker gives an empty tuple.
    """
    try:
        return _examine(folder)
    except RestoreRunning:
        return None


def _examine(folder: Path) -> tuple[Attempt, ...] | None:
    """Like ``read``, but raises ``RestoreRunning`` while the restore runs."""
    path = Path(os.path.abspath(folder)) / NAME
    try:
        descriptor = _open(path)
    except FileNotFoundError:
        return None
    except OSError as error:
        return None if error.errno == errno.ENOTDIR else ()
    try:
        if _is_running(path, descriptor):
            raise RestoreRunning
        return tuple(Attempt.parse(item) for item in _load(descriptor)["attempts"])
    except RestoreRunning:
        raise
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("The restore marker %s cannot be read.", path)
        return ()
    finally:
        os.close(descriptor)


def _history_copies(attempt: Attempt) -> list[Path]:
    # A finished copy has its final name; an unfinished one starts with a dot.
    copies = [path for path in attempt.work_folder.glob("rollback/history-*/*") if not path.name.startswith(".")]
    for record in attempt.history.parent.glob(f"{attempt.history.name}.*before-restore-*.pending"):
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
            with suppress(OSError):
                for previous in (sibling(target, "previous", attempt.id), before_restore(target, attempt.id)):
                    files = [Path(f"{previous}{suffix}") for suffix in ("", "-journal", "-wal", "-shm")]
                    if files := [path for path in files if path_entry_exists(path)]:
                        kept.setdefault(target, files)
        with suppress(OSError):
            if attempt.history in attempt.targets and (copies := _history_copies(attempt)):
                kept.setdefault(attempt.history, copies)
    return [path for paths in kept.values() for path in paths]


def journal_operation(history: Path) -> str | None:
    """``rotate`` or ``segmented-restore``, "" for a journal that cannot be read, None without one."""
    from history_service.segmented_restore import read_activation_journal

    path = activation_pending_path(history)
    if not path_entry_exists(path):
        return None
    with suppress(OSError, ValueError):
        return str(read_activation_journal(path)[0]["operation"])
    return ""


def recovery_steps(history: Path, segments: Path | None) -> str | None:
    """What works while a segmented journal exists: a new restore would be refused."""
    if not path_entry_exists(activation_pending_path(history)):
        return None
    folder = shlex.quote(str(segments)) if segments else "<the segments folder>"
    command = recovery_command(
        f"scripts/rotate_segmented_history.py --source {shlex.quote(str(history))} "
        f"--segments-dir {folder} --recover --apply", admin=True,
    )
    # History may not be allowed to read a restore's journal. It can read its own rotation's.
    rotation = journal_operation(history) == "rotate"
    lead = "Admin can't repair this by itself. Stop" if rotation else "Choose Finish or undo at the top of the Admin page. Or stop"
    return f"{lead} the main UI and History, then finish or undo it on the server: {command}. Then start both again."


def describe(
    attempts: Sequence[Attempt], role: Literal["admin", "ui", "history"],
    history: Path | None = None, segments: Path | None = None,
) -> str:
    if role == "ui":
        steps = "Open Admin and follow the steps it shows."  # Only Admin sees History's journal.
    else:
        steps = "Restore the same backup again." if role == "admin" else "Open Admin and restore the same backup again."
        if attempts and (mounts := _mount_points()):
            for target in (path for attempt in attempts for path in attempt.targets):
                if (mounted := _mounted_path(target, mounts)) is not None:
                    action = "restore the same backup again" if role == "admin" else "open Admin and restore the same backup again"
                    steps = f"{mounted} is mounted on its own and can't be replaced. Mount {Path(os.path.abspath(target)).parent} instead, then {action}."
                    break
        with suppress(OSError):
            steps = (recovery_steps(history, segments) if history else None) or steps
    when = f" ({attempts[0].started_at})" if attempts else ""
    kept = earlier_files(attempts)
    listed = ", ".join(map(str, kept[:MAX_LISTED_FILES]))
    if len(kept) > MAX_LISTED_FILES:
        listed += f" and {len(kept) - MAX_LISTED_FILES} more"
    if role != "admin":
        files = f"Earlier files are kept: {listed}. Admin lists all of them." if kept else "Admin lists the earlier files."
    elif kept:
        files = f"Earlier files are kept: {listed}."
    else:
        files = "That restore had not set aside any earlier file." if attempts else "Which earlier files were kept is not known."
    return f"{SUMMARY}{when}. Settings and history can be a mix of old and new. {steps} {files}"


def history_paths() -> tuple[Path, Path | None]:
    """The configured database and segments folder. ``get_history_settings`` would also create folders."""
    fields = {"sqlite_path": "HISTORY_SQLITE_PATH", "segment_catalog_path": "HISTORY_SEGMENT_CATALOG_PATH"}
    settings = HistorySettings.model_validate(
        {field: value for field, name in fields.items() if (value := (os.getenv(name) or "").strip())}
    )
    catalog = settings.segment_catalog_path
    return Path(settings.sqlite_path), Path(catalog).parent if catalog else None


def notice(role: Literal["admin", "ui", "history"], *folders: Path) -> str | None:
    """What to tell a person, or None if no restore was interrupted."""
    found = [attempts for folder in folders if (attempts := read(folder)) is not None]
    # Up to v0.24.7 the journal is the only trace. Without a marker no restore of this version runs.
    if not found and role == "admin" and not has_marker(*folders):
        if journal_operation(history_paths()[0]) == "segmented-restore":
            found = [()]
    if not found:
        return None
    attempts = max(found, key=len)
    if role == "ui":
        return describe(attempts, role)
    # The configured paths, not the marker's: that can be damaged or about something else.
    return describe(attempts, role, *history_paths())


def page(text: str) -> str:
    """The reason on its own, for a page that cannot show more."""
    title = "Restore interrupted" if text.startswith((SUMMARY, REPAIRED)) else "History is not available"
    return (f"<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>{title}</title></head>"
            "<body style=\"font:16px/1.5 sans-serif;max-width:48rem;margin:3rem auto;padding:0 1rem;"
            f"overflow-wrap:anywhere\"><h1>{title}</h1><p>{html.escape(text)}</p></body></html>")


def has_marker(*folders: Path) -> bool:
    """Whether any marker exists in ``folders``, interrupted or still running."""
    for folder in folders:
        try:
            os.lstat(Path(os.path.abspath(folder)) / NAME)
        except FileNotFoundError:
            continue
        except OSError as error:
            if error.errno != errno.ENOTDIR:
                return True
        else:
            return True
    return False


def config_folder() -> Path:
    """Where config.yaml belongs. Settings cannot say it: the file can be missing or damaged."""
    default = Path(__file__).resolve().parents[1] / "config" / "config.yaml"  # As in app.config.
    return Path((os.getenv("APP_CONFIG_PATH") or "").strip() or default).parent


def remove_abandoned_work_folders(*folders: Path) -> int:
    """At start-up: remove leftover work folders, except those a marker names. Nothing while a restore runs."""
    try:
        require_none_running(*folders)
        return remove_unneeded_work_folders(*folders)
    except RestoreRunning:
        return 0


def remove_unneeded_work_folders(*folders: Path) -> int:
    """The same for a restore that holds the claims and has not written its marker yet."""
    found = [attempts for folder in folders if (attempts := _examine(folder)) is not None]
    keep = {attempt.work_folder for attempts in found for attempt in attempts}
    return work_folders.remove_abandoned(None if () in found else keep)


def _is_same_file(path: Path, descriptor: int) -> bool:
    with suppress(OSError):
        return os.path.samestat(path.lstat(), os.fstat(descriptor))
    return False


def _claim(folder: Path, *, wait: bool = False) -> int:
    """Open and lock the file that becomes the marker, so that no other restore can start.

    The lock moves with the file: whoever keeps the descriptor open is still restoring.
    """
    path = folder / f"{NAME}.new"
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    for _ in range(100):
        try:
            descriptor = os.open(path, flags | getattr(os, "O_CLOEXEC", 0), 0o644)
        except OSError as error:
            if error.errno != errno.ELOOP:
                raise
            path.unlink(missing_ok=True)
            continue
        try:
            if fcntl is not None:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
                except BlockingIOError:
                    raise RestoreRunning from None
                except OSError:
                    pass  # No locks here.
            if _is_same_file(path, descriptor):
                metadata = os.fstat(descriptor)
                if stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1:
                    return descriptor
                path.unlink()  # Not ours. Never write into it.
        except BaseException:
            os.close(descriptor)
            raise
        os.close(descriptor)
    raise OSError(errno.EBUSY, os.strerror(errno.EBUSY), str(path))


def _drop_claim(folder: Path, descriptor: int) -> None:
    path = folder / f"{NAME}.new"
    if _is_same_file(path, descriptor):
        with suppress(OSError):
            path.unlink()
    os.close(descriptor)


def require_none_running(*folders: Path) -> None:
    """Stop at once. The restore itself takes the lock only after it has read the whole backup."""
    for folder in folders:
        _examine(folder)
        if path_entry_exists(folder / f"{NAME}.new"):  # Possibly of a restore killed before it had a marker.
            with suppress(OSError):
                _drop_claim(folder, _claim(folder))


def _write(folder: Path, descriptor: int, attempts: Sequence[Attempt]) -> None:
    """Fill the claimed file and give it the marker's name."""
    try:
        os.fchmod(descriptor, 0o644)  # The main UI and History can run as another user.
        os.ftruncate(descriptor, 0)
        content = memoryview(json.dumps({"attempts": [attempt.payload() for attempt in attempts]}).encode())
        while content:
            content = content[os.write(descriptor, content):]
        os.fsync(descriptor)
        os.replace(folder / f"{NAME}.new", folder / NAME)
    except BaseException:
        _drop_claim(folder, descriptor)
        raise


def _second_names(target: Path) -> list[Path] | None:
    """Other names of the file ``target`` in its folder. None if it has no second name anywhere."""
    try:
        metadata = target.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink < 2:
        return None
    found: list[Path] = []
    for path in target.parent.iterdir():
        if path != target:
            with suppress(FileNotFoundError):
                if os.path.samestat(path.lstat(), metadata):
                    found.append(path)
    return sorted(found)


def _kept_name(target: Path, path: Path) -> bool:
    return re.fullmatch(re.escape(f".{target.name}.previous-") + _ID.pattern, path.name) is not None


def _require_one_name(target: Path, *, before: bool = False) -> None:
    """Before separation, account for every link, including those outside the folder."""
    if (names := _second_names(target)) is not None:
        if before:
            foreign = [path for path in names if not _kept_name(target, path)]
            if not foreign and target.lstat().st_nlink == 1 + len(names):
                return
            names = foreign
        where = ", ".join(map(str, names)) or "in another folder"
        unchanged = " Nothing was changed." if before else ""
        raise ValueError(f"{target} has a second name (a hard link): {where}. Remove the second name or make it a "
                         f"copy, then try again.{unchanged}")


def _separate(target: Path) -> None:
    """Give a kept earlier copy its own file while it is still a second name of ``target``.

    The disk says which ones are, not the marker: that can be damaged or gone.
    """
    for kept in _second_names(target) or ():
        if _kept_name(target, kept):
            _make_copy(kept)


def _make_copy(kept: Path) -> None:
    metadata = kept.lstat()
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


def journal_id(history: Path) -> str | None:
    """The restore a segmented journal belongs to, if it can be read."""
    with suppress(OSError, ValueError, AttributeError):
        descriptor = _open(activation_pending_path(history))
        try:
            return _load(descriptor).get("transaction_id")
        finally:
            os.close(descriptor)
    return None


def recovered(history: Path, settled: str | None, *, undone: bool, trusted: Iterable[Path]) -> None:
    """The recovery command settled the restore ``settled``, as far as its records name it.

    Removes the copies they did not name yet, only from the ``trusted`` folders:
    others can write to the marker. The marker stays if it is about anything
    else, such as an earlier restore or one next to an interrupted rotation.
    """
    folders = (config_folder(), history.parent)
    try:
        attempts = max((_examine(folder) or () for folder in folders), key=len)
    except RestoreRunning:
        return
    from history_service.restore_damaged_history import pending_restore

    # The journal never owns the damaged files. Keep naming them and advise
    # a retry until Admin has installed a replacement and cleared .pending.
    if not attempts or attempts[-1].id != settled or pending_restore(history):
        return
    places = {*trusted, *folders}
    _remove_named(places, attempts[-1].id, (".restore-", ".next-"))
    if undone and len(attempts) > 1:
        for folder in folders:
            if path_entry_exists(folder / NAME):
                descriptor = _claim(folder, wait=True)
                _write(folder, descriptor, attempts[:-1])
                os.close(descriptor)
                _fsync_directory(folder)
        return
    for attempt in attempts[:-1]:
        _remove_named(places, attempt.id, (".previous-", ".restore-", ".next-"))
    for folder in folders:
        with suppress(FileNotFoundError, NotADirectoryError):
            (folder / NAME).unlink()
            _fsync_directory(folder)


class RestoreMarker:
    """The marker of one restore, from the check that no other one runs until this one is decided.

    Leaving the block without a decision keeps what was written.
    """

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
        self.labels = labels
        self.interrupted = False
        self.earlier: tuple[Attempt, ...] = ()
        self._claims: dict[Path, int] = {}
        self._unusable: dict[Path, OSError] = {}

    def __enter__(self) -> RestoreMarker:
        try:
            for folder in self.folders:
                if not folder.is_dir() or any(os.path.samefile(folder, known) for known in self._claims):
                    continue  # Nothing there that could become a mix, or one folder with two names.
                try:
                    self._claims[folder] = _claim(folder)
                except OSError as error:
                    self._unusable[folder] = error
            # Only now: another restore gives up its claim no earlier than its marker is there.
            found = [attempts for folder in self.folders if (attempts := _examine(folder)) is not None]
            self.interrupted = bool(found)
            self.earlier = max(found, key=len, default=())
            self._require_repairable()
            self._require_writable(can_write=bool(self._claims))
        except BaseException:
            self.__exit__()
            raise
        return self

    def _require_repairable(self) -> None:
        steps = recovery_steps(self.history, self.segments)
        if steps and self.interrupted:
            raise ValueError(describe(self.earlier, "admin", self.history, self.segments))
        # A restore's journal can also put settings back. Up to v0.24.7 it's the only trace.
        # As before, an unreadable journal alone does not block a settings-only restore.
        if steps and (self.history in self.targets or journal_operation(self.history) == "segmented-restore"):
            raise ValueError(f"A segmented history rotation or restore was interrupted. {steps} Nothing was changed.")
        missing = {group for attempt in self.earlier for group in attempt.groups} - set(self.groups)
        if missing:
            names = ", ".join(self.labels.get(group, group) for group in sorted(missing))
            raise ValueError(
                f"An earlier restore was interrupted while it replaced {names} too, and this backup does not contain "
                "that. Restore the same backup again, or one that also contains it. Nothing was changed."
            )

        if self.segments is not None and self.history in self.targets:
            for target in self.targets:
                _require_one_name(target, before=True)

    def __exit__(self, *_: object) -> None:
        for folder in self.folders:
            if (claim := self._claims.pop(folder, None)) is not None:
                _drop_claim(folder, claim)
            if (held := _held.pop(folder / NAME, None)) is not None:
                os.close(held)

    def _require_writable(self, *, can_write: bool, warn: bool = True) -> None:
        for folder, error in self._unusable.items():
            if warn:
                logger.warning("Could not save the restore marker in %s: %s", folder, error)
            if not can_write or any(target.is_relative_to(folder) for target in self.targets):
                raise ValueError(
                    f"Admin can't write to {folder} ({error.strerror}), so an interrupted restore would go unnoticed. "
                    "Check the folder's owner and free space. Nothing was changed."
                ) from error

    def write(self, work_folder: Path) -> None:
        """Before the first change. Refuses the restore if no marker can be left where it is needed."""
        self._require_writable(can_write=bool(self._claims), warn=False)
        started_at = f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}"
        attempt = Attempt(self.id, started_at, work_folder, self.groups, self.targets, self.history, self.segments)
        written = False
        failed = False
        for folder in list(self._claims):
            try:
                self._put(folder, (*self.earlier, attempt))
                written = True
            except OSError as error:
                self._unusable[folder] = error
                failed = True
        if failed or not written:
            try:
                self._require_writable(can_write=written)
            except ValueError:
                self.undone()
                raise
        # Without a journal these only stand in the way of the next recovery. A damaged marker has no ID.
        for key in [earlier.id for earlier in self.earlier] or (["-import-seal-"] if self.interrupted else []):
            _remove_named({target.parent for target in self.targets}, key, ("-import-seal-",))
        for target in self.targets:
            _separate(target)
            if self.segments is not None and self.history in self.targets:
                _require_one_name(target)

    def _put(self, folder: Path, attempts: Sequence[Attempt]) -> None:
        descriptor = self._claims.pop(folder) if folder in self._claims else _claim(folder, wait=True)
        _write(folder, descriptor, attempts)
        earlier, _held[folder / NAME] = _held.get(folder / NAME), descriptor
        if earlier is not None:
            os.close(earlier)
        _fsync_directory(folder)

    def _remove_own(self) -> None:
        for folder in self.folders:
            path = folder / NAME
            # Without locks another restore can have put its own there meanwhile.
            if path in _held and _is_same_file(path, _held[path]):
                path.unlink()
                _fsync_directory(folder)

    def undone(self) -> None:
        """The files are as they were before this restore, so an earlier interruption is too."""
        if not self.interrupted:
            self._remove_own()
            return
        for folder in self.folders:
            if folder / NAME in _held:
                self._put(folder, self.earlier)

    def finished(self) -> None:
        """Every file is in place, also for the earlier interrupted restores."""
        # A retry can overwrite a damaged marker and lose the first ID. Our seals are gone; History is still locked.
        if self.interrupted and self.segments is not None and self.history in self.targets:
            prefix = ".truenas-jbod-ui-import-seal-"
            with suppress(OSError):
                if not path_entry_exists(activation_pending_path(self.history)) and not any(prefix in t.name for t in self.targets):
                    _remove_named({t.parent for t in self.targets}, "-import-seal-", (prefix,))
        for attempt in self.earlier:
            self._discard_leftovers(attempt)
        self._remove_own()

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
