from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Sequence

from history_service import lost_history, restore_remainders
from history_service.config import get_history_settings
from history_service.rename_noreplace import rename_noreplace_in
from history_service.restore_damaged_history import finish_pending, opens_alone
from history_service.restore_marker import sibling as restore_sibling
from history_service.segment_catalog import (
    PublicationLink,
    hash_descriptor,
    open_regular_file,
    path_entry_exists,
    printed_names,
    read_descriptor,
    require_unchanged,
    scan_folder,
    unlisted_segment_files,
)
from history_service.segment_reader import SegmentedHistoryReader
from history_service.startup import HistoryStartupError

ACTIVATION_JOURNAL_VERSION = 1
# A segmented restore that also activates configuration files records every
# such target and the whole-import decision. Older builds refuse this version
# instead of recovering history alone (#1196).
WHOLE_IMPORT_JOURNAL_VERSION = 2
WHOLE_IMPORT_DECISIONS = frozenset({"pending", "commit", "rollback"})
IMPORT_SEAL_PURPOSE = "restore-import-seal"
# Recovery returns this state, changing nothing, while a configuration folder
# the application knows about holds a restore record it did not settle.
CONFIGURATION_RECOVERY_INCOMPLETE = "configuration-recovery-incomplete"
# Recovery returns this state, changing nothing, when a folder it lists under
# the history lock holds more than its scan bounds.
RECOVERY_SCAN_LIMIT_REACHED = "recovery-scan-limit-reached"
MAX_ACTIVATION_JOURNAL_BYTES = 1024 * 1024
SEGMENTED_CATALOG_NOT_SET_MESSAGE = (
    "This backup contains segmented history but HISTORY_SEGMENT_CATALOG_PATH is not "
    "set on this deployment."
)
RESTORE_PHASES = frozenset(
    {
        "prepared",
        "hot-parked",
        "hot-replaced",
        "segments-parked",
        "segments-replaced",
        "cleanup",
    }
)
_TRANSACTION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_IMPORT_SEAL_NAME = re.compile(r"\.truenas-jbod-ui-import-seal-[A-Za-z0-9_-]{1,64}\Z")


logger = logging.getLogger(__name__)


class ImportRollbackIncompleteError(RuntimeError):
    """A failed import could not be fully undone; the message names what is left."""


class UnreadableRestoreJSON(ValueError):
    """The private file was read but did not contain complete JSON."""


class SegmentedRestoreRecoveryRefused(ValueError):
    """Recovery stopped before changing anything; ``reason`` names why."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def segmented_integrity_message(stage: str) -> str:
    logger.error("Segmented history restore integrity check failed at stage: %s.", stage)
    return (
        "The restore was stopped because a history file changed while it was being "
        "copied or swapped into place."
    )


def journaled_restore_integrity_message(stage: str) -> str:
    logger.error("Journaled restore integrity check failed at stage: %s.", stage)
    return (
        "The restore was stopped because a restored file changed while it was being "
        "copied or swapped into place."
    )


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(
        path,
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("History activation journal contains a duplicate JSON key.")
        result[key] = value
    return result


def record_file(path: Path, *, expected_size: int | None = None) -> dict[str, Any]:
    changed = "Segmented restore artifact changed while it was being recorded."
    with open_regular_file(
        path,
        invalid="Segmented restore artifact must be a single-link regular file.",
    ) as (descriptor, before):
        if expected_size is not None and before.st_size != expected_size:
            # A file of another size cannot match; it is not read at all.
            raise ValueError("Segmented restore artifact does not match its record.")
        sha256 = hash_descriptor(descriptor, before, changed=changed)
        require_unchanged(path, descriptor, before, changed=changed)
    return {
        "kind": "file",
        "sha256": sha256,
        "size_bytes": before.st_size,
        "device": before.st_dev,
        "inode": before.st_ino,
        "mode": stat.S_IMODE(before.st_mode),
        "uid": before.st_uid,
        "gid": before.st_gid,
    }


def record_optional_file(path: Path) -> dict[str, Any]:
    if not path_entry_exists(path):
        return {"kind": "missing"}
    return record_file(path)


def _relative_path(value: Any, *, label: str) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Segmented restore {label} is invalid.")
    path = Path(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError(f"Segmented restore {label} is invalid.")
    return path


def _tree_paths(root: Path, max_entries: int | None) -> list[Path]:
    """Every entry below ``root``, sorted; more than ``max_entries`` is refused."""
    paths: list[Path] = []
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                path = Path(entry.path)
                paths.append(path)
                if max_entries is not None and len(paths) > max_entries:
                    raise ValueError("Segmented restore tree holds more entries than its record.")
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)
    return sorted(paths)


def record_tree(root: Path, *, max_entries: int | None = None) -> dict[str, Any]:
    root_metadata = os.stat(root, follow_symlinks=False)
    if stat.S_ISLNK(root_metadata.st_mode) or not stat.S_ISDIR(root_metadata.st_mode):
        raise ValueError("Segmented restore tree must be a directory.")
    directories: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    for path in _tree_paths(root, max_entries):
        relative = path.relative_to(root).as_posix()
        metadata = os.stat(path, follow_symlinks=False)
        if stat.S_ISLNK(metadata.st_mode):
            raise ValueError("Segmented restore tree must not contain symlinks.")
        if stat.S_ISDIR(metadata.st_mode):
            directories.append(
                {
                    "path": relative,
                    "device": metadata.st_dev,
                    "inode": metadata.st_ino,
                    "mode": stat.S_IMODE(metadata.st_mode),
                    "uid": metadata.st_uid,
                    "gid": metadata.st_gid,
                }
            )
        elif stat.S_ISREG(metadata.st_mode):
            record = record_file(path)
            record["path"] = relative
            files.append(record)
        else:
            raise ValueError("Segmented restore tree contains an unsupported entry.")
    after = os.stat(root, follow_symlinks=False)
    if (
        after.st_dev,
        after.st_ino,
        after.st_mode,
        after.st_uid,
        after.st_gid,
        after.st_mtime_ns,
        after.st_ctime_ns,
    ) != (
        root_metadata.st_dev,
        root_metadata.st_ino,
        root_metadata.st_mode,
        root_metadata.st_uid,
        root_metadata.st_gid,
        root_metadata.st_mtime_ns,
        root_metadata.st_ctime_ns,
    ):
        raise ValueError("Segmented restore tree changed while it was being recorded.")
    return {
        "kind": "directory",
        "device": root_metadata.st_dev,
        "inode": root_metadata.st_ino,
        "mode": stat.S_IMODE(root_metadata.st_mode),
        "uid": root_metadata.st_uid,
        "gid": root_metadata.st_gid,
        "directories": directories,
        "files": files,
    }


def record_optional_tree(path: Path) -> dict[str, Any]:
    if not path_entry_exists(path):
        return {"kind": "missing"}
    return record_tree(path)


def _valid_owner_mode_record(record: Any, *, kind: str) -> bool:
    return (
        isinstance(record, dict)
        and record.get("kind") == kind
        and type(record.get("device")) is int
        and record["device"] >= 0
        and type(record.get("inode")) is int
        and record["inode"] > 0
        and type(record.get("mode")) is int
        and 0 <= record["mode"] <= 0o7777
        and type(record.get("uid")) is int
        and record["uid"] >= 0
        and type(record.get("gid")) is int
        and record["gid"] >= 0
    )


def _valid_file_record(record: Any) -> bool:
    return (
        _valid_owner_mode_record(record, kind="file")
        and type(record.get("size_bytes")) is int
        and record["size_bytes"] >= 0
        and isinstance(record.get("sha256"), str)
        and _SHA256.fullmatch(record["sha256"]) is not None
    )


def file_matches(path: Path, record: Any) -> bool:
    if not _valid_file_record(record):
        return False
    try:
        return record_file(path, expected_size=record["size_bytes"]) == record
    except (OSError, ValueError):
        return False


def _valid_tree_record(record: Any) -> bool:
    if not _valid_owner_mode_record(record, kind="directory"):
        return False
    directories = record.get("directories")
    files = record.get("files")
    if not isinstance(directories, list) or not isinstance(files, list):
        return False
    seen: set[str] = set()
    for item in directories:
        if not (
            isinstance(item, dict)
            and type(item.get("device")) is int
            and item["device"] >= 0
            and type(item.get("inode")) is int
            and item["inode"] > 0
            and type(item.get("mode")) is int
            and 0 <= item["mode"] <= 0o7777
            and type(item.get("uid")) is int
            and item["uid"] >= 0
            and type(item.get("gid")) is int
            and item["gid"] >= 0
        ):
            return False
        try:
            relative = _relative_path(item.get("path"), label="directory path").as_posix()
        except ValueError:
            return False
        if relative in seen:
            return False
        seen.add(relative)
    for item in files:
        if not _valid_file_record(item):
            return False
        try:
            relative = _relative_path(item.get("path"), label="file path").as_posix()
        except ValueError:
            return False
        if relative in seen:
            return False
        seen.add(relative)
    return True


def tree_matches(path: Path, record: Any) -> bool:
    if not _valid_tree_record(record):
        return False
    try:
        # A tree with more entries than its record cannot match, so the walk
        # stops there instead of listing whatever else the folder holds.
        entries = len(record["directories"]) + len(record["files"])
        return record_tree(path, max_entries=entries) == record
    except (OSError, ValueError):
        return False


def _read_private_json(
    path: Path, *, invalid: str, changed: str, publication: PublicationLink | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Read a bounded private JSON file and its exact record.

    A FIFO, device or folder put in its place is refused without waiting: it
    goes through the one bounded, non-blocking reader recovery uses (#1196).
    """
    with open_regular_file(path, invalid=invalid, private=True, single_link=publication is None) as (descriptor, before):
        if publication is not None:
            require_unchanged(publication.temporary, descriptor, publication.published, changed=changed)
        content = read_descriptor(
            descriptor,
            before,
            limit=MAX_ACTIVATION_JOURNAL_BYTES,
            invalid=invalid,
        )
        require_unchanged(path, descriptor, before, changed=changed)
    try:
        payload = json.loads(content, object_pairs_hook=_reject_duplicate_json_keys)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UnreadableRestoreJSON(invalid) from exc
    return payload, {
        "kind": "file",
        "sha256": hashlib.sha256(content).hexdigest(),
        "size_bytes": len(content),
        "device": before.st_dev,
        "inode": before.st_ino,
        "mode": stat.S_IMODE(before.st_mode),
        "uid": before.st_uid,
        "gid": before.st_gid,
    }


def read_activation_journal(
    path: Path, *, rotation_publication: PublicationLink | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    payload, record = _read_private_json(
        path,
        invalid="History activation journal is invalid.",
        changed="History activation journal changed while it was being read.",
        publication=rotation_publication,
    )
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("operation"), str)
        or payload.get("operation") not in {"rotate", "segmented-restore"}
        or (rotation_publication is not None and (
            payload.get("operation") != "rotate" or payload.get("phase") != "prepared"
            or any(key in payload for key in ("new_segment", "staged_hot", "candidate_catalog"))
        ))
        or type(payload.get("journal_version")) is not int
        or payload.get("journal_version")
        not in (
            {ACTIVATION_JOURNAL_VERSION, WHOLE_IMPORT_JOURNAL_VERSION}
            if payload.get("operation") == "segmented-restore"
            else {ACTIVATION_JOURNAL_VERSION}
        )
    ):
        raise ValueError("History activation journal is invalid.")
    return payload, record


def write_restore_journal(path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Create ``path`` complete or not at all: recovery can do nothing with half a record (#1967)."""
    if path_entry_exists(path):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(path))
    temporary = _journal_update_path(path, str(payload.get("transaction_id")))
    _write_private_json(temporary, payload)
    try:
        _rename_new(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    _fsync_directory(path.parent)
    return record_file(path)


def _rename_new(source: Path, target: Path) -> None:
    parent = os.open(target.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        rename_noreplace_in(parent, source.name, target.name)
    except OSError as error:
        if error.errno not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
            raise
        os.replace(source, target)  # No such rename here. The caller holds the history lock.
    finally:
        os.close(parent)


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    content = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    descriptor = os.open(
        path,
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    created_metadata = os.fstat(descriptor)
    try:
        view = memoryview(content)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("Segmented restore journal write was incomplete.")
            view = view[written:]
        os.fsync(descriptor)
    except BaseException:
        os.close(descriptor)
        descriptor = -1
        try:
            current = os.stat(path, follow_symlinks=False)
            if (current.st_dev, current.st_ino) == (
                created_metadata.st_dev,
                created_metadata.st_ino,
            ):
                path.unlink()
                _fsync_directory(path.parent)
        finally:
            raise
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    _fsync_directory(path.parent)


def _journal_update_path(path: Path, transaction_id: str) -> Path:
    return path.with_name(f"{path.name}.next-{transaction_id}")


def import_seal_path(folder: Path, transaction_id: str) -> Path:
    """Record a restore keeps inside each configuration folder it changes.

    The journal lives in the history folder, which lower-trust services can
    write. The restore rewrites this record durably before each target in the
    folder changes, and recovery acts only on targets it lists, so only a
    writer of that folder can make recovery act on it (#1196).
    """
    return folder / f".truenas-jbod-ui-import-seal-{transaction_id}"


def find_import_seals(
    folders: Iterable[Path], *, retired: list[Path] | None = None,
) -> list[dict[str, Any]]:
    """Name the restore folder records present in ``folders``, opening none.

    ``folders`` must come from the application's own settings, never from the
    history volume. Only those folders are listed, one level deep and within
    the scan bounds (``RecoveryScanLimitReached`` past them). A record is
    matched by its exact name; a folder that exists but cannot be listed is
    reported as unreadable, because its records are unknown (#1196).
    """
    found: list[dict[str, Any]] = []
    for folder in folders:
        try:
            names = scan_folder(
                folder,
                role="configuration folder",
                matches=lambda name: (_IMPORT_SEAL_NAME.fullmatch(name) is not None
                                      or (retired is not None and name.startswith(restore_remainders.PREFIX))),
            )
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            found.append({"folder": str(folder), "device": None, "inode": None, "unreadable": True})
            continue
        for name in names:
            if retired is not None and name.startswith(restore_remainders.PREFIX):
                retired.append(Path(folder) / name)
                continue
            try:
                metadata = os.stat(Path(folder) / name, follow_symlinks=False)
            except FileNotFoundError:
                continue
            found.append(
                {
                    "folder": str(folder),
                    "device": metadata.st_dev,
                    "inode": metadata.st_ino,
                    "unreadable": False,
                }
            )
    return found


def configuration_recovery_incomplete(
    unsettled: Sequence[dict[str, Any]],
    *,
    apply: bool,
) -> dict[str, Any]:
    """The receipt for records recovery found but did not settle; nothing changed.

    A folder that could not be listed is reported apart from the folders
    where records were seen: its contents are unknown, not evidence.
    """
    held = sorted({item["folder"] for item in unsettled if not item["unreadable"]})
    unreadable = sorted({item["folder"] for item in unsettled if item["unreadable"]})
    sentences: list[str] = []
    if held:
        sentences.append(
            "Configuration recovery is incomplete: the configuration folders listed "
            "under folders hold restore records that this recovery did not settle, so "
            "an interrupted restore may have left configuration and history from "
            "different generations. Review those folders before removing the records."
        )
    if unreadable:
        sentences.append(
            "The configuration folders listed under unreadable_folders could not be "
            "read, so it is not known whether they contain restore records. Make each one "
            "readable and searchable by the user that runs recovery (for example "
            "chmod u+rx on the folder, as its owner) and run recovery again."
        )
    sentences.append("Recovery changed nothing.")
    return {
        "apply": apply,
        "recovery_state": CONFIGURATION_RECOVERY_INCOMPLETE,
        "folders": printed_names(held),
        "folder_count": len(held),
        "unreadable_folders": printed_names(unreadable),
        "unreadable_folder_count": len(unreadable),
        "message": " ".join(sentences),
    }


def replace_restore_journal(
    path: Path,
    payload: dict[str, Any],
    *,
    current_record: dict[str, Any],
) -> dict[str, Any]:
    """Durably replace an authenticated restore journal with ``payload``.

    The journal path never disappears: the new content is written and fsynced
    beside it, then renamed over it, then the directory is fsynced.
    """
    if not file_matches(path, current_record):
        raise ValueError("History activation journal changed before it could be updated.")
    transaction_id = payload.get("transaction_id")
    if not isinstance(transaction_id, str) or _TRANSACTION_ID.fullmatch(transaction_id) is None:
        raise ValueError("Segmented restore transaction ID is invalid.")
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_ACTIVATION_JOURNAL_BYTES:
        # Recovery cannot read a larger journal, so refuse before activation.
        raise ValueError("The restore touches too many files to record for crash recovery.")
    update_path = _journal_update_path(path, transaction_id)
    _write_private_json(update_path, payload)
    os.replace(update_path, path)
    _fsync_directory(path.parent)
    return record_file(path)


def _artifact_name(value: Any, *, expected: str, label: str) -> str:
    if not isinstance(value, str) or Path(value).name != value or value != expected:
        raise ValueError(f"Segmented restore {label} is invalid.")
    return value


def _restore_paths(
    source: Path,
    segments_directory: Path,
    journal: dict[str, Any],
) -> dict[str, Any]:
    transaction_id = journal.get("transaction_id")
    if not isinstance(transaction_id, str) or _TRANSACTION_ID.fullmatch(transaction_id) is None:
        raise ValueError("Segmented restore transaction ID is invalid.")
    # Type before membership: a JSON list or object is unhashable and would
    # escape the validation-error path as a TypeError (#1287).
    phase = journal.get("phase")
    if not isinstance(phase, str) or phase not in RESTORE_PHASES:
        raise ValueError("Segmented restore phase is invalid.")
    generation_id = journal.get("generation_id")
    if not isinstance(generation_id, str) or not generation_id:
        raise ValueError("Segmented restore generation ID is invalid.")
    hot = journal.get("hot")
    segments = journal.get("segments")
    if not isinstance(hot, dict) or not isinstance(segments, dict):
        raise ValueError("Segmented restore journal is invalid.")
    _artifact_name(hot.get("target_name"), expected=source.name, label="hot target")
    _artifact_name(
        hot.get("staged_name"),
        expected=f".{source.name}.restore-{transaction_id}",
        label="staged hot path",
    )
    _artifact_name(
        hot.get("previous_name"),
        expected=f".{source.name}.previous-{transaction_id}",
        label="prior hot path",
    )
    _artifact_name(
        segments.get("target_name"),
        expected=segments_directory.name,
        label="segments target",
    )
    _artifact_name(
        segments.get("staged_name"),
        expected=f".{segments_directory.name}.restore-{transaction_id}",
        label="staged segments path",
    )
    _artifact_name(
        segments.get("previous_name"),
        expected=f".{segments_directory.name}.previous-{transaction_id}",
        label="prior segments path",
    )
    prior_hot = hot.get("prior")
    candidate_hot = hot.get("candidate")
    prior_segments = segments.get("prior")
    candidate_segments = segments.get("candidate")
    if not (
        isinstance(prior_hot, dict)
        and isinstance(prior_hot.get("kind"), str)
        and prior_hot.get("kind") in {"file", "missing"}
        and _valid_file_record(candidate_hot)
        and isinstance(prior_segments, dict)
        and isinstance(prior_segments.get("kind"), str)
        and prior_segments.get("kind") in {"directory", "missing"}
        and _valid_tree_record(candidate_segments)
    ):
        raise ValueError("Segmented restore journal artifact record is invalid.")
    if prior_hot.get("kind") == "file" and not _valid_file_record(prior_hot):
        raise ValueError("Segmented restore prior hot record is invalid.")
    if prior_segments.get("kind") == "directory" and not _valid_tree_record(prior_segments):
        raise ValueError("Segmented restore prior segments record is invalid.")
    return {
        "hot": hot,
        "segments": segments,
        "prior_hot": prior_hot,
        "candidate_hot": candidate_hot,
        "prior_segments": prior_segments,
        "candidate_segments": candidate_segments,
        "staged_hot_path": source.parent / hot["staged_name"],
        "previous_hot_path": source.parent / hot["previous_name"],
        "staged_segments_path": segments_directory.parent / segments["staged_name"],
        "previous_segments_path": segments_directory.parent / segments["previous_name"],
    }


def _require_known_location(
    path: Path,
    *,
    allowed: tuple[tuple[Callable[[Path, Any], bool], Any], ...],
    label: str,
) -> None:
    if not path_entry_exists(path):
        return
    if not any(matcher(path, record) for matcher, record in allowed):
        raise ValueError(f"Segmented restore {label} is divergent.")


def _retire_authenticated(
    path: Path,
    *,
    authenticate: Callable[[Path], bool],
    label: str,
) -> None:
    quarantine = Path(tempfile.mkdtemp(prefix=restore_remainders.PREFIX, dir=path.parent))
    os.chmod(quarantine, 0o700)
    moved = quarantine / path.name
    try:
        os.replace(path, moved)
        _fsync_directory(path.parent)
        if not authenticate(moved):
            if not path_entry_exists(path):
                os.replace(moved, path)
                _fsync_directory(path.parent)
            raise ValueError(f"Segmented restore {label} integrity check failed.")
        if moved.is_dir() and not moved.is_symlink():
            shutil.rmtree(moved)
        else:
            moved.unlink()
        _fsync_directory(quarantine)
    finally:
        try:
            quarantine.rmdir()
        except OSError:
            pass
        _fsync_directory(path.parent)


def _remove_if_present(
    path: Path,
    *,
    matcher: Callable[[Path, Any], bool],
    record: Any,
    label: str,
) -> None:
    if path_entry_exists(path):
        _retire_authenticated(
            path,
            authenticate=lambda candidate: matcher(candidate, record),
            label=label,
        )


def remove_recorded_file(path: Path, record: dict[str, Any], *, label: str) -> None:
    _remove_if_present(
        path,
        matcher=file_matches,
        record=record,
        label=label,
    )


def remove_recorded_tree(path: Path, record: dict[str, Any], *, label: str) -> None:
    _remove_if_present(
        path,
        matcher=tree_matches,
        record=record,
        label=label,
    )


def _restore_prior_file(
    target: Path,
    previous: Path,
    prior: dict[str, Any],
    candidate: dict[str, Any],
) -> None:
    if prior.get("kind") == "missing":
        _remove_if_present(target, matcher=file_matches, record=candidate, label="candidate hot")
        return
    if file_matches(target, prior):
        _remove_if_present(previous, matcher=file_matches, record=prior, label="duplicate prior hot")
        return
    if not file_matches(previous, prior):
        raise ValueError("Segmented restore prior hot artifact is unavailable.")
    _remove_if_present(target, matcher=file_matches, record=candidate, label="candidate hot")
    os.replace(previous, target)
    _fsync_directory(target.parent)


def _restore_prior_tree(
    target: Path,
    previous: Path,
    prior: dict[str, Any],
    candidate: dict[str, Any],
) -> None:
    if prior.get("kind") == "missing":
        _remove_if_present(target, matcher=tree_matches, record=candidate, label="candidate segments")
        return
    if tree_matches(target, prior):
        _remove_if_present(
            previous,
            matcher=tree_matches,
            record=prior,
            label="duplicate prior segments",
        )
        return
    if not tree_matches(previous, prior):
        raise ValueError("Segmented restore prior segment tree is unavailable.")
    _remove_if_present(target, matcher=tree_matches, record=candidate, label="candidate segments")
    os.replace(previous, target)
    _fsync_directory(target.parent)


def _restore_prior_target(
    target: Path,
    previous: Path,
    prior: dict[str, Any],
    candidate: dict[str, Any],
    *,
    matcher: Callable[[Path, Any], bool],
) -> None:
    if prior.get("kind") == "missing":
        _remove_if_present(target, matcher=matcher, record=candidate, label="candidate configuration")
        return
    if matcher(target, prior):
        _remove_if_present(
            previous,
            matcher=matcher,
            record=prior,
            label="duplicate prior configuration",
        )
        return
    if not matcher(previous, prior):
        raise SegmentedRestoreRecoveryRefused(
            "prior-generation-unavailable",
            "Segmented restore prior configuration is unavailable.",
        )
    _remove_if_present(target, matcher=matcher, record=candidate, label="candidate configuration")
    os.replace(previous, target)
    _fsync_directory(target.parent)


def _journal_invalid(detail: str) -> SegmentedRestoreRecoveryRefused:
    return SegmentedRestoreRecoveryRefused(
        "journal-invalid",
        f"Segmented restore journal is invalid: {detail}",
    )


def _paths_overlap(first: Path, second: Path) -> bool:
    try:
        common = os.path.commonpath((str(first), str(second)))
    except ValueError:
        return False
    return common in {str(first), str(second)}


def _valid_folder_identity(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and type(value.get("device")) is int
        and value["device"] >= 0
        and type(value.get("inode")) is int
        and value["inode"] > 0
    )


def _normalized_absolute(value: Any) -> bool:
    return (
        isinstance(value, str)
        and os.path.isabs(value)
        and os.path.normpath(value) == value
        and Path(value).name not in {"", ".", ".."}
    )


def _parse_configuration_target(item: Any, *, transaction_id: str) -> dict[str, Any]:
    """Validate one recorded configuration target; ``ValueError`` names the fault."""
    if not isinstance(item, dict):
        raise ValueError("a target entry is not an object.")
    if not _normalized_absolute(item.get("path")):
        raise ValueError("a target path is not a normalized absolute path.")
    path = Path(item["path"])
    kind = item.get("kind")
    if not isinstance(kind, str) or kind not in {"file", "directory"}:
        raise ValueError("a target kind is not recognised.")
    validate = _valid_file_record if kind == "file" else _valid_tree_record
    prior = item.get("prior")
    candidate = item.get("candidate")
    if not validate(candidate) or not isinstance(prior, dict):
        raise ValueError("a target record is malformed.")
    if prior.get("kind") != "missing" and not validate(prior):
        raise ValueError("a prior target record is malformed.")
    if not _valid_folder_identity(item.get("parent")):
        raise ValueError("a target parent record is malformed.")
    try:
        _artifact_name(
            item.get("staged_name"),
            expected=f".{path.name}.restore-{transaction_id}",
            label="staged configuration path",
        )
        _artifact_name(
            item.get("previous_name"),
            expected=f".{path.name}.previous-{transaction_id}",
            label="prior configuration path",
        )
    except ValueError as exc:
        raise ValueError("a target artifact name is unexpected.") from exc
    return {
        "entry": item,
        "path": path,
        "kind": kind,
        "parent": item["parent"],
        "staged": path.parent / item["staged_name"],
        "previous": path.parent / item["previous_name"],
        "prior": prior,
        "candidate": candidate,
        "matcher": file_matches if kind == "file" else tree_matches,
    }


def _require_disjoint(
    targets: list[dict[str, Any]],
    protected: list[Path],
    transaction_id: str,
) -> None:
    claimed = list(protected)
    for target in targets:
        record_path = import_seal_path(target["path"].parent, transaction_id)
        claimed.extend((record_path, _journal_update_path(record_path, transaction_id)))
    for target in targets:
        paths = (target["path"], target["staged"], target["previous"])
        for path in paths:
            if any(_paths_overlap(path, other) for other in claimed):
                raise ValueError("a target overlaps history or another target.")
        claimed.extend(paths)


def read_import_seal(
    path: Path,
    *,
    transaction_id: str,
    folder: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read one configuration folder's restore record and check its shape.

    The record must be a private single-link file owned by this user, written
    for ``transaction_id`` and naming ``folder`` as its own folder.
    """
    payload, record = _read_private_json(
        path,
        invalid="Restore folder record is invalid.",
        changed="Restore folder record changed while it was being read.",
    )
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None or record["uid"] != geteuid():
        raise ValueError("Restore folder record is invalid.")
    anchor = payload.get("anchor") if isinstance(payload, dict) else None
    expected_keys = {"purpose", "transaction_id", "folder", "anchor", "targets"}
    if anchor == folder:
        expected_keys |= {"folders", "decision", "history"}
    if (
        not isinstance(payload, dict)
        or set(payload) != expected_keys
        or payload["purpose"] != IMPORT_SEAL_PURPOSE
        or payload["transaction_id"] != transaction_id
        or payload["folder"] != folder
        or not _normalized_absolute(anchor)
        or not isinstance(payload["targets"], list)
    ):
        raise ValueError("Restore folder record is invalid.")
    if anchor == folder:
        folders = payload["folders"]
        if (
            payload["decision"] not in WHOLE_IMPORT_DECISIONS
            or not isinstance(payload["history"], list)
            or not isinstance(folders, list)
            or not folders
            or not all(
                isinstance(item, dict)
                and set(item) == {"path", "device", "inode"}
                and _normalized_absolute(item["path"])
                and _valid_folder_identity(item)
                for item in folders
            )
            or folders[0]["path"] != folder
            or len({item["path"] for item in folders}) != len(folders)
        ):
            raise ValueError("Restore folder record is invalid.")
    return payload, record


def _unsealed() -> SegmentedRestoreRecoveryRefused:
    return SegmentedRestoreRecoveryRefused(
        "configuration-target-unsealed",
        "The restore journal names a configuration file whose folder holds no "
        "matching restore seal, so it was not written by the restore that "
        "changed that folder. Recovery changed nothing.",
    )


def _load_folder_record(
    folder: Path, transaction_id: str, *, allow_torn_first_write: bool = False,
) -> dict[str, Any]:
    path = import_seal_path(folder, transaction_id)
    try:
        payload, record = read_import_seal(
            path,
            transaction_id=transaction_id,
            folder=str(folder),
        )
    except (OSError, ValueError) as exc:
        if allow_torn_first_write and isinstance(exc, UnreadableRestoreJSON):
            raise
        raise _unsealed() from exc
    return {"folder": str(folder), "path": path, "payload": payload, "record": record}


def _require_configuration_folder(folder: Path, identity: dict[str, Any] | None) -> None:
    cursor = folder
    try:
        while True:
            metadata = os.stat(cursor, follow_symlinks=False)
            if not stat.S_ISDIR(metadata.st_mode):
                raise OSError("not a directory")
            if cursor == cursor.parent:
                break
            cursor = cursor.parent
        folder_metadata = os.stat(folder, follow_symlinks=False)
    except OSError as exc:
        raise SegmentedRestoreRecoveryRefused(
            "configuration-target-unavailable",
            "This interrupted restore also changed configuration files that are "
            "not reachable here. Run recovery where the configuration volume is "
            "mounted (the admin service).",
        ) from exc
    if identity is not None and (folder_metadata.st_dev, folder_metadata.st_ino) != (
        identity["device"],
        identity["inode"],
    ):
        raise SegmentedRestoreRecoveryRefused(
            "configuration-target-unavailable",
            "This interrupted restore also changed configuration files, but their "
            "folder here is not the one the restore used. Run recovery where the "
            "same configuration volume is mounted (the admin service).",
        )


def _unnamed_first_record(
    journal: dict[str, Any], configuration_records: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """The first folder's record of a restore that stopped before its journal named it.

    The record is written first. While it lists no target and no other folder,
    the restore had not changed anything, so there is nothing to choose (#1967).
    """
    if journal.get("journal_version") != ACTIVATION_JOURNAL_VERSION:
        return []
    for item in configuration_records:
        if item["unreadable"]:
            continue
        try:
            found = _load_folder_record(Path(item["folder"]), journal["transaction_id"])
        except SegmentedRestoreRecoveryRefused:
            continue
        payload = found["payload"]
        if payload["anchor"] != item["folder"] or payload["targets"] or payload["decision"] != "pending":
            continue
        if [entry["path"] for entry in payload["folders"]] == [item["folder"]]:
            return [found]
    return []


def _configuration_targets(
    *,
    journal: dict[str, Any],
    journal_record: dict[str, Any],
    journal_path: Path,
    source: Path,
    segments_directory: Path,
) -> tuple[list[dict[str, Any]], str | None, list[dict[str, Any]]]:
    """Resolve the configuration targets, decision and folder records of a journal.

    The journal lives in the history folder, which lower-trust services can
    write, so it is only an index: it names the transaction and the first
    configuration folder. Each configuration folder holds the restore's own
    record of every target in it; the first folder's record also lists every
    folder and holds the decision and the history records. Recovery acts only
    on targets those records list, and refuses a journal target they do not
    list exactly (#1196); ``_require_recorded_history`` does the same for the
    journal's history records.
    """
    if journal.get("journal_version") != WHOLE_IMPORT_JOURNAL_VERSION:
        return [], None, []
    recorded = journal.get("targets")
    if not isinstance(recorded, list):
        raise _journal_invalid("the target list is missing.")
    transaction_id = journal["transaction_id"]
    protected = [
        source,
        Path(f"{source}-wal"),
        Path(f"{source}-shm"),
        Path(f"{source}-journal"),
        segments_directory,
        journal_path,
        _journal_update_path(journal_path, transaction_id),
        source.parent / f".{source.name}.restore-{transaction_id}",
        source.parent / f".{source.name}.previous-{transaction_id}",
        segments_directory.parent / f".{segments_directory.name}.restore-{transaction_id}",
        segments_directory.parent / f".{segments_directory.name}.previous-{transaction_id}",
    ]
    anchor_reference = journal.get("anchor")
    if not (
        isinstance(anchor_reference, dict)
        and set(anchor_reference) == {"path", "device", "inode"}
        and _normalized_absolute(anchor_reference["path"])
        and _valid_folder_identity(anchor_reference)
    ):
        raise _journal_invalid("the first configuration folder is not recorded.")
    indexed: list[dict[str, Any]] = []
    for item in recorded:
        try:
            indexed.append(_parse_configuration_target(item, transaction_id=transaction_id))
        except ValueError as exc:
            raise _journal_invalid(str(exc)) from exc
    try:
        _require_disjoint(indexed, protected, transaction_id)
    except ValueError as exc:
        raise _journal_invalid(str(exc)) from exc
    # Only the identity that wrote the journal may follow its configuration
    # paths; anyone else could otherwise point recovery at files it cannot
    # write itself.
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None or journal_record.get("uid") != geteuid():
        raise SegmentedRestoreRecoveryRefused(
            "journal-owner-mismatch",
            "This interrupted restore also changed configuration files and its "
            "journal was written by a different user. Run recovery as the user "
            "that ran the restore (the admin service), with the configuration "
            "volume mounted.",
        )
    anchor_folder = anchor_reference["path"]
    _require_configuration_folder(Path(anchor_folder), anchor_reference)
    records = {anchor_folder: _load_folder_record(Path(anchor_folder), transaction_id)}
    anchor = records[anchor_folder]["payload"]
    if anchor["anchor"] != anchor_folder:
        raise _unsealed()
    listed = [item["path"] for item in anchor["folders"]]
    for target in indexed:
        folder = target["path"].parent
        _require_configuration_folder(folder, target["parent"])
        if str(folder) not in records:
            records[str(folder)] = _load_folder_record(folder, transaction_id)
        if str(folder) not in listed:
            raise _unsealed()
        if target["entry"] not in records[str(folder)]["payload"]["targets"]:
            raise SegmentedRestoreRecoveryRefused(
                "configuration-target-unrecorded",
                "The restore journal names a configuration file that the restore's "
                "own record in that folder does not list, or lists differently. "
                "Recovery changed nothing.",
            )
    # The first folder's list, not the journal, decides which folders recovery
    # converges, so a journal that omits a folder cannot leave it behind.
    targets: list[dict[str, Any]] = []
    for identity in anchor["folders"]:
        folder = Path(identity["path"])
        _require_configuration_folder(folder, identity)
        if identity["path"] not in records:
            if not path_entry_exists(import_seal_path(folder, transaction_id)):
                # The import lists a folder before writing that folder's
                # record, and changes nothing in it until the record exists.
                continue
            # Listed before its first write, but not yet indexed or live.
            records[identity["path"]] = _load_folder_record(
                folder, transaction_id, allow_torn_first_write=True,
            )
        # Every folder record must name this first folder; a record planted in
        # a folder its writer controls cannot claim the others.
        if records[identity["path"]]["payload"]["anchor"] != anchor_folder:
            raise _unsealed()
        for item in records[identity["path"]]["payload"]["targets"]:
            try:
                target = _parse_configuration_target(item, transaction_id=transaction_id)
            except ValueError as exc:
                raise _unsealed() from exc
            if target["path"].parent != folder or (
                target["parent"]["device"],
                target["parent"]["inode"],
            ) != (identity["device"], identity["inode"]):
                raise _unsealed()
            targets.append(target)
    try:
        _require_disjoint(targets, protected, transaction_id)
    except ValueError as exc:
        raise _unsealed() from exc
    for target in targets:
        matcher = target["matcher"]
        for location, allowed in (
            (target["path"], (target["prior"], target["candidate"])),
            (target["staged"], (target["candidate"],)),
            (target["previous"], (target["prior"],)),
        ):
            if path_entry_exists(location) and not any(
                matcher(location, record) for record in allowed
            ):
                raise SegmentedRestoreRecoveryRefused(
                    "configuration-target-divergent",
                    "A configuration file changed after the interrupted restore; "
                    "recovery kept every file for review.",
                )
    ordered = [records[path] for path in listed if path in records]
    return targets, anchor["decision"], ordered


def _history_location(path: str | Path) -> str:
    """Spell a history path with every link above its folder followed.

    The folder's own name and the name inside it stay as given: recovery
    never follows a link there. Links higher up only say where the folder is
    mounted, so the same folder reached through one is the same history.
    This reads link targets and writes nothing.
    """
    folder, name = os.path.split(os.path.abspath(path))
    above, folder_name = os.path.split(folder)
    try:
        above = os.path.realpath(above)
    except (OSError, ValueError):
        pass
    return os.path.join(above, folder_name, name)


def _require_recorded_history(
    anchor: dict[str, Any],
    journal: dict[str, Any],
    source: Path,
    segments_directory: Path,
) -> None:
    """Refuse unless the journal's history records are the first folder's.

    The journal's history records are only an index too: they must be the ones
    the first configuration folder's record holds, or a writer of the history
    folder could choose which history recovery keeps (#1196). The prior and
    candidate records must be exactly the recorded ones. The paths must be the
    recorded ones as given, or once the links above the history folder are
    followed: a restore refuses to run through such a link, so its record
    holds the folder's real place.
    """
    accepted = [
        [
            {
                "path": spell(path),
                "kind": kind,
                "prior": journal[name]["prior"],
                "candidate": journal[name]["candidate"],
            }
            for name, kind, path in (
                ("hot", "file", source),
                ("segments", "directory", segments_directory),
            )
        ]
        for spell in (os.path.abspath, _history_location)
    ]
    if anchor["history"] not in accepted:
        raise SegmentedRestoreRecoveryRefused(
            "history-target-unrecorded",
            "The restore journal's history records do not match the restore's own "
            "record in the first configuration folder. Recovery changed nothing.",
        )


def _remove_journal_update(journal_path: Path, transaction_id: str) -> None:
    update_path = _journal_update_path(journal_path, transaction_id)
    if not path_entry_exists(update_path):
        return
    try:
        payload, record = read_activation_journal(update_path)
    except (OSError, ValueError):
        # A torn update is not authenticated evidence; leave it for review.
        return
    if payload.get("transaction_id") == transaction_id:
        remove_recorded_file(update_path, record, label="activation journal update")


def _remove_import_seals(folder_records: list[dict[str, Any]], transaction_id: str) -> None:
    # The first folder's record names the others, so it goes last.
    for folder_record in reversed(folder_records):
        update_path = _journal_update_path(folder_record["path"], transaction_id)
        if path_entry_exists(update_path):
            try:
                _, update_record = read_import_seal(
                    update_path,
                    transaction_id=transaction_id,
                    folder=folder_record["folder"],
                )
            except (OSError, ValueError):
                # A torn update is not the restore's record; leave it for review.
                update_record = None
            if update_record is not None:
                remove_recorded_file(update_path, update_record, label="restore import seal")
        remove_recorded_file(
            folder_record["path"],
            folder_record["record"],
            label="restore import seal",
        )


def _can_undo_finished(
    paths: dict[str, Any], configuration_targets: list[dict[str, Any]],
) -> bool:
    """Whether everything from before a restore that is fully in place can still come back (#2106).

    Undoing it deletes the restored copy, so the earlier History must also
    open. The caller has compared every earlier copy that exists with its record.
    """
    return _earlier_history_opens(paths["previous_hot_path"], paths["previous_segments_path"]) and all(
        target["prior"].get("kind") == "missing" or path_entry_exists(target["previous"])
        for target in configuration_targets
    )


def _earlier_history_opens(hot: Path, segments: Path) -> bool:
    try:
        SegmentedHistoryReader.from_catalog(hot_path=hot, catalog_path=segments / "catalog.json").verify_catalog_segments()
    except ValueError:
        return False
    return opens_alone(hot)


def _app_reported_a_problem(source: Path, hot: Path, segments: Path) -> bool:
    """Whether the app called this History paused, damaged, lost or in need of recovery, and nobody has decided since.

    The database has moved to ``hot``. What was noted beside it is still beside ``source``.
    """
    from history_service.store import HistoryStore

    live = HistoryStore(str(source), initialize=False)
    earlier = HistoryStore(str(hot), segment_catalog_path=segments / "catalog.json", initialize=False)
    if live.read_collection_pause()[0]:
        return True
    live._require_no_pending_quarantine_intent(restoring=True)
    with lost_history._look(hot) as connection:  # Leaves no file beside it.
        if live.read_quarantine_recovery(archived=connection) is not None:
            return True
    state = lost_history.live_history(earlier)
    if state.kind == "fine" and state.started_at is None:
        return False
    settings = get_history_settings()  # Says which backups are known, for the database it names.
    return Path(settings.sqlite_path).absolute() == source.absolute() and lost_history.find_loss(
        earlier, state, lost_history.recorded_backups(settings), lost_history._own_copies(settings),
    ) is not None


def _earlier_history_is_damaged(source: Path, hot: Path, segments: Path) -> bool:
    """Also if the app said so, or a segment file is not in the catalogue. Neither stops an undo. Not knowing counts as yes."""
    try:
        if _app_reported_a_problem(source, hot, segments):
            return True
        _, listed, _ = SegmentedHistoryReader.load_catalog_metadata(hot_path=hot, catalog_path=segments / "catalog.json")
        if unlisted_segment_files(segments, [segment.path for segment in listed], hot):
            return True
    except (HistoryStartupError, OSError, ValueError, sqlite3.Error):
        return True
    return not _earlier_history_opens(hot, segments)


def keep_damaged_history(source: Path, segments_directory: Path, journal: dict[str, Any]) -> list[str]:
    """Before the earlier History is deleted: if any part of it is damaged, rename what is left of it (#2307).

    Returns what is kept. The database goes first, as it does when a sound History is
    deleted. After a kill, its new name says that the segments are to be kept too. Before
    that the answer is the same each time: the pause and the notices end only after the journal is gone.
    """
    attempt = journal["transaction_id"]
    moves = [
        (restore_sibling(live, "previous", attempt), live.with_name(f"{live.name}.damaged-before-restore-{attempt}"))
        for live in (source, segments_directory)
    ]
    (hot, kept_hot), (segments, _) = moves
    if path_entry_exists(hot):
        damaged = _earlier_history_is_damaged(source, hot, segments)
    else:
        damaged = path_entry_exists(kept_hot) or (
            journal["hot"]["prior"]["kind"] == "missing" and bool(journal["segments"]["prior"].get("files")))
    kept = []
    for earlier, target in moves:
        if damaged and path_entry_exists(earlier):
            os.replace(earlier, target)
            _fsync_directory(target.parent)
        if path_entry_exists(target):
            kept.append(str(target))
    return kept


def _record_undo(folder_record: dict[str, Any], transaction_id: str) -> None:
    """Replace the commit decision before the first change, so that a repeated recovery undoes too."""
    path = folder_record["path"]
    _journal_update_path(path, transaction_id).unlink(missing_ok=True)  # Of an undo killed right here.
    payload = {**folder_record["payload"], "decision": "rollback"}
    folder_record["record"] = replace_restore_journal(path, payload, current_record=folder_record["record"])


def recover_segmented_restore(
    *,
    source: Path,
    segments_directory: Path,
    journal_path: Path,
    journal: dict[str, Any],
    journal_record: dict[str, Any],
    apply: bool,
    configuration_records: Sequence[dict[str, Any]] = (),
    retired: Sequence[Path] = (),
    choice: Literal["finish", "undo"] | None = None,
) -> dict[str, Any]:
    """Recover one segmented restore journal.

    Without a ``choice`` the recorded decision is followed. A person can also
    undo a restore that is fully in place, while all earlier files are there.

    ``configuration_records`` are the restore records found, by name only,
    in the configuration folders the application's own settings name (see
    ``find_import_seals``). If any of them is not one this recovery settles,
    recovery changes nothing and returns ``configuration-recovery-incomplete``:
    the journal may have been edited, downgraded or replaced, and a whole
    generation must not be reported while such a record remains (#1196).
    """
    if journal.get("operation") != "segmented-restore":
        raise ValueError("Segmented restore journal is invalid.")
    source = source.absolute()
    segments_directory = segments_directory.absolute()
    for suffix in ("-wal", "-shm", "-journal"):
        if path_entry_exists(Path(f"{source}{suffix}")):
            raise ValueError("Segmented restore recovery refuses SQLite sidecar artifacts.")
    paths = _restore_paths(source, segments_directory, journal)
    configuration_targets, decision, folder_records = _configuration_targets(
        journal=journal,
        journal_record=journal_record,
        journal_path=journal_path,
        source=source,
        segments_directory=segments_directory,
    )
    if decision is None and (folder_records := _unnamed_first_record(journal, configuration_records)):
        decision = "pending"
    settled = {
        (folder_record["record"]["device"], folder_record["record"]["inode"])
        for folder_record in folder_records
    }
    unsettled = [
        item
        for item in configuration_records
        if item["unreadable"] or (item["device"], item["inode"]) not in settled
    ]
    if unsettled:
        # The find authorizes nothing: it only stops a success report.
        return {**configuration_recovery_incomplete(unsettled, apply=apply),
                **restore_remainders.describe(list(retired))}
    if decision is not None:
        # folder_records[0] is the first folder's record.
        _require_recorded_history(
            folder_records[0]["payload"], journal, source, segments_directory
        )
    prior_hot = paths["prior_hot"]
    candidate_hot = paths["candidate_hot"]
    prior_segments = paths["prior_segments"]
    candidate_segments = paths["candidate_segments"]
    staged_hot = paths["staged_hot_path"]
    previous_hot = paths["previous_hot_path"]
    staged_segments = paths["staged_segments_path"]
    previous_segments = paths["previous_segments_path"]

    # A live copy that is neither generation was changed as it was installed.
    # It is set aside, never deleted, and only once the whole prior generation
    # is known to be there (#1436).
    mismatched = [
        live
        for live, matcher, known in (
            (source, file_matches, (prior_hot, candidate_hot)),
            (segments_directory, tree_matches, (prior_segments, candidate_segments)),
        )
        if path_entry_exists(live) and not any(matcher(live, record) for record in known)
    ]
    _require_known_location(
        staged_hot,
        allowed=((file_matches, candidate_hot),),
        label="staged hot database",
    )
    _require_known_location(
        previous_hot,
        allowed=((file_matches, prior_hot),),
        label="prior hot database",
    )
    _require_known_location(
        staged_segments,
        allowed=((tree_matches, candidate_segments),),
        label="staged segment tree",
    )
    _require_known_location(
        previous_segments,
        allowed=((tree_matches, prior_segments),),
        label="prior segment tree",
    )

    candidate_live = file_matches(source, candidate_hot) and tree_matches(
        segments_directory,
        candidate_segments,
    )
    configuration_candidate_live = all(
        target["matcher"](target["path"], target["candidate"])
        for target in configuration_targets
    )
    # A whole import converges every target to the decision recorded in its
    # first configuration folder, never to anything the journal says; an
    # undecided whole import returns to the prior generation. A history-only
    # journal finishes forward only when the candidate is fully live.
    if decision is None:
        finish_candidate = candidate_live
    else:
        finish_candidate = decision == "commit"
    if choice == "finish" and not finish_candidate:
        raise SegmentedRestoreRecoveryRefused(
            "finish-unavailable",
            "The restore stopped before it was complete, so it can only be undone.",
        )
    if choice == "undo" and finish_candidate:
        if not (candidate_live and configuration_candidate_live and _can_undo_finished(paths, configuration_targets)):
            raise SegmentedRestoreRecoveryRefused(
                "undo-unavailable",
                "There is no complete earlier History that can be read, so the restore can only be finished.",
            )
        finish_candidate = False
    # A history-only journal cannot grant new deletion authority. Require the
    # independent first-folder record from a settings-derived configuration
    # folder. The selected side must also be available before anything is removed.
    retired_paths = set(retired)
    scanned = {item["folder"] for item in configuration_records}
    for folder_record in folder_records:
        if folder_record["folder"] not in scanned:
            retired_paths.update(restore_remainders.discover(Path(folder_record["folder"])))
    artifacts = {}
    if folder_records and any(
        item["folder"] == folder_records[0]["folder"] and not item["unreadable"]
        and (item["device"], item["inode"]) == (
            folder_records[0]["record"]["device"], folder_records[0]["record"]["inode"]
        ) for item in configuration_records
    ):
        copy, generation = ("previous", "prior") if finish_candidate else ("staged", "candidate")
        artifacts = {
            paths[f"{copy}_{part}_path"]: paths[f"{generation}_{part}"] for part in ("hot", "segments")
        }
        artifacts.update({target[copy]: target[generation] for target in configuration_targets})
    if finish_candidate and not (candidate_live and configuration_candidate_live):
        raise SegmentedRestoreRecoveryRefused(
            "committed-generation-incomplete",
            "The interrupted restore was committed, but not every restored file "
            "still holds the committed generation; recovery kept every file for review.",
        )
    if finish_candidate:
        try:
            reader = SegmentedHistoryReader.from_catalog(
                hot_path=source,
                catalog_path=segments_directory / "catalog.json",
                allow_pending_activation=True,
            )
            if reader.catalog_payload().get("generation_id") != journal["generation_id"]:
                raise ValueError("Segmented restore candidate generation ID does not match.")
            reader.verify_catalog_segments()
        except ValueError as exc:
            raise ValueError("Segmented restore candidate generation integrity check failed.") from exc
        remainder_report = restore_remainders.settle(
            sorted(retired_paths), artifacts, transaction_id=journal["transaction_id"], apply=apply,
        )
        if not apply:
            return {
                **remainder_report,
                "apply": False,
                "phase": journal["phase"],
                "recovery_state": "candidate-ready-to-finalize",
                "undo_possible": _can_undo_finished(paths, configuration_targets),
            }
        damaged_history = keep_damaged_history(source, segments_directory, journal)
        _remove_if_present(
            previous_hot,
            matcher=file_matches,
            record=prior_hot,
            label="prior hot database",
        )
        _remove_if_present(
            previous_segments,
            matcher=tree_matches,
            record=prior_segments,
            label="prior segment tree",
        )
        _remove_if_present(
            staged_hot,
            matcher=file_matches,
            record=candidate_hot,
            label="staged hot database",
        )
        _remove_if_present(
            staged_segments,
            matcher=tree_matches,
            record=candidate_segments,
            label="staged segment tree",
        )
        for target in configuration_targets:
            _remove_if_present(
                target["previous"],
                matcher=target["matcher"],
                record=target["prior"],
                label="prior configuration",
            )
            _remove_if_present(
                target["staged"],
                matcher=target["matcher"],
                record=target["candidate"],
                label="staged configuration",
            )
        _remove_journal_update(journal_path, journal["transaction_id"])
        _remove_if_present(
            journal_path,
            matcher=file_matches,
            record=journal_record,
            label="activation journal",
        )
        _remove_import_seals(folder_records, journal["transaction_id"])
        damaged_history += finish_pending(source, recovering=True)
        return {
            **remainder_report,
            **({"damaged_history": damaged_history} if damaged_history else {}),
            "apply": True,
            "phase": journal["phase"],
            "recovery_state": "candidate-finalized",
        }

    prior_hot_available = prior_hot.get("kind") == "missing" or file_matches(
        source, prior_hot
    ) or file_matches(previous_hot, prior_hot)
    prior_segments_available = prior_segments.get("kind") == "missing" or tree_matches(
        segments_directory, prior_segments
    ) or tree_matches(previous_segments, prior_segments)
    if not prior_hot_available or not prior_segments_available:
        raise ValueError("Segmented restore prior generation is unavailable.")
    for target in configuration_targets:
        matcher = target["matcher"]
        if not (
            target["prior"].get("kind") == "missing"
            or matcher(target["path"], target["prior"])
            or matcher(target["previous"], target["prior"])
        ):
            raise SegmentedRestoreRecoveryRefused(
                "prior-generation-unavailable",
                "The configuration from before the interrupted restore is no longer "
                "available, so recovery cannot return to it; every file was kept.",
            )
    if apply and decision == "commit":
        _record_undo(folder_records[0], journal["transaction_id"])
    remainder_report = restore_remainders.settle(
        sorted(retired_paths), artifacts, transaction_id=journal["transaction_id"], apply=apply,
    )
    set_aside = {
        live: restore_sibling(live, "mismatch", journal["transaction_id"])
        for live in (source, segments_directory)
    }
    if kept := [str(aside) for live, aside in set_aside.items() if live in mismatched or path_entry_exists(aside)]:
        remainder_report["mismatched_copies"] = kept
    if not apply:
        return {
            **remainder_report,
            "apply": False,
            "phase": journal["phase"],
            "recovery_state": "prior-generation-ready-to-restore",
        }
    for live in mismatched:
        _rename_new(live, set_aside[live])
        _fsync_directory(live.parent)
    _restore_prior_file(source, previous_hot, prior_hot, candidate_hot)
    _restore_prior_tree(
        segments_directory,
        previous_segments,
        prior_segments,
        candidate_segments,
    )
    _remove_if_present(
        staged_hot,
        matcher=file_matches,
        record=candidate_hot,
        label="staged hot database",
    )
    _remove_if_present(
        staged_segments,
        matcher=tree_matches,
        record=candidate_segments,
        label="staged segment tree",
    )
    for target in configuration_targets:
        _restore_prior_target(
            target["path"],
            target["previous"],
            target["prior"],
            target["candidate"],
            matcher=target["matcher"],
        )
        _remove_if_present(
            target["staged"],
            matcher=target["matcher"],
            record=target["candidate"],
            label="staged configuration",
        )
    _remove_journal_update(journal_path, journal["transaction_id"])
    _remove_if_present(
        journal_path,
        matcher=file_matches,
        record=journal_record,
        label="activation journal",
    )
    _remove_import_seals(folder_records, journal["transaction_id"])
    return {
        **remainder_report,
        "apply": True,
        "phase": journal["phase"],
        "recovery_state": "prior-generation-restored",
    }
