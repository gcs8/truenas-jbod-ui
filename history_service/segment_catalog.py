from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from app.compose_profiles import mode_without_fs_group

SEGMENTED_BACKUP_SCHEMA_VERSION = 2
SEGMENT_CATALOG_VERSION = 1
HISTORY_SEGMENT_GROUP_KEY = "history_segments"
MIGRATION_PENDING_MARKER = ".migration-pending.json"
ACTIVATION_PENDING_SUFFIX = ".segmented-activation-pending.json"
MAX_HISTORY_SEGMENT_BYTES = 1536 * 1024 * 1024
SEGMENT_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")

# Recovery reads what the history volume holds as untrusted input (#1196).
# A catalog entry is well under 1 KiB, so this is far above any real catalog.
MAX_CATALOG_BYTES = 128 * 1024 * 1024
# A folder listed while the history lock is held: entries visited and names
# kept. Real history, segment and settings folders hold a few thousand
# entries at most and one or two matching names.
MAX_RECOVERY_SCAN_ENTRIES = 1_000_000
MAX_RECOVERY_SCAN_MATCHES = 1_000
MAX_PRINTED_NAMES = 10
UNPRINTABLE_NAME = "<name not shown>"
_PRINTABLE_NAME = re.compile(r"[A-Za-z0-9._/-]{1,255}\Z")
_HASH_CHUNK_BYTES = 1024 * 1024


def path_entry_exists(path: str | os.PathLike[str]) -> bool:
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def unlisted_segment_files(folder: Path, listed: Iterable[Path], hot: Path) -> list[Path]:
    """Segment files in ``folder`` that its catalogue does not name. ``hot`` can lie there too."""
    known = {hot.absolute(), *(path.absolute() for path in listed)}
    return [
        path for path in folder.iterdir()
        if path.name.endswith(".sqlite3") and not path.name.startswith(".") and path.absolute() not in known
    ]


@contextmanager
def open_regular_file(
    path: str | os.PathLike[str],
    *,
    invalid: str,
    private: bool = False,
    single_link: bool = True,
) -> Iterator[tuple[int, os.stat_result]]:
    """Open ``path`` once for reading: no link followed, never blocking.

    A FIFO, socket, device or folder is refused before it is opened. The
    opened descriptor must be a regular file, with one link unless
    ``single_link`` is false (with ``private``, one that only its owner can
    read); callers read through it and check it with ``require_unchanged``
    instead of opening the path again (#1196). The segment catalog passes
    ``single_link=False``: its publisher links the new name before it removes
    the temporary one, so a real catalog can carry two names.
    """
    entry = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(entry.st_mode) and not stat.S_ISLNK(entry.st_mode):
        raise ValueError(invalid)
    # A symlink fails here, at the O_NOFOLLOW open.
    descriptor = os.open(
        path,
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0),
    )
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or (single_link and metadata.st_nlink != 1)
            or (private and mode_without_fs_group(metadata) & 0o077)
        ):
            raise ValueError(invalid)
        yield descriptor, metadata
    finally:
        os.close(descriptor)


def file_identity(metadata: os.stat_result) -> tuple[int, ...]:
    """Identity and change evidence, excluding read-induced access times."""
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_mode,
        metadata.st_nlink,
        metadata.st_uid,
        metadata.st_gid,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def require_unchanged(
    path: str | os.PathLike[str],
    descriptor: int,
    opened: os.stat_result,
    *,
    changed: str,
) -> None:
    """The descriptor and the path still name the file as it was opened."""
    identity = file_identity(opened)
    if (
        file_identity(os.fstat(descriptor)) != identity
        or file_identity(os.stat(path, follow_symlinks=False)) != identity
    ):
        raise ValueError(changed)


def read_descriptor(descriptor: int, opened: os.stat_result, *, limit: int, invalid: str) -> bytes:
    """Read the whole file, refusing one larger than ``limit`` bytes."""
    if opened.st_size > limit:
        raise ValueError(invalid)
    chunks: list[bytes] = []
    total = 0
    while chunk := os.read(descriptor, min(_HASH_CHUNK_BYTES, limit + 1 - total)):
        total += len(chunk)
        if total > limit:
            raise ValueError(invalid)
        chunks.append(chunk)
    return b"".join(chunks)


def hash_descriptor(descriptor: int, opened: os.stat_result, *, changed: str) -> str:
    """SHA-256 of the file, reading no more than its size when it was opened."""
    digest = hashlib.sha256()
    remaining = opened.st_size
    while remaining > 0 and (chunk := os.read(descriptor, min(_HASH_CHUNK_BYTES, remaining))):
        remaining -= len(chunk)
        digest.update(chunk)
    if remaining or os.read(descriptor, 1):
        raise ValueError(changed)
    return digest.hexdigest()


class RecoveryScanLimitReached(ValueError):
    """A folder held more than recovery lists under the history lock."""

    def __init__(self, role: str, entries: int, matches: int) -> None:
        self.role = role
        self.entries = entries
        self.matches = matches
        super().__init__(
            f"Recovery changed nothing: the {role} holds more than recovery examines "
            f"while it holds the history lock (at most {MAX_RECOVERY_SCAN_ENTRIES} entries "
            f"and {MAX_RECOVERY_SCAN_MATCHES} matching names); it stopped after {entries} "
            f"entries with {matches} matching names. Remove what does not belong there and "
            "run recovery again."
        )


def scan_folder(
    folder: int | str | os.PathLike[str],
    *,
    role: str,
    matches: Callable[[str], bool],
) -> list[str]:
    """The sorted names in ``folder`` that ``matches`` accepts, within the scan bounds."""
    entries_seen = 0
    names: list[str] = []
    with os.scandir(folder) as entries:
        for entry in entries:
            entries_seen += 1
            if entries_seen > MAX_RECOVERY_SCAN_ENTRIES:
                raise RecoveryScanLimitReached(role, entries_seen - 1, len(names))
            if matches(entry.name):
                if len(names) >= MAX_RECOVERY_SCAN_MATCHES:
                    raise RecoveryScanLimitReached(role, entries_seen, len(names) + 1)
                names.append(entry.name)
    return sorted(names)


def printable_name(value: str) -> str:
    """``value`` when it is short printable ASCII from a small set, else a fixed token."""
    return value if _PRINTABLE_NAME.fullmatch(value) else UNPRINTABLE_NAME


def printed_names(values: Sequence[str]) -> list[str]:
    """At most ``MAX_PRINTED_NAMES`` of ``values``, each through ``printable_name``."""
    return [printable_name(value) for value in values[:MAX_PRINTED_NAMES]]


def describe_names(values: Sequence[str]) -> str:
    """Quoted printable names, at most ten, then how many more were found."""
    text = ", ".join(json.dumps(name) for name in printed_names(values))
    hidden = len(values) - MAX_PRINTED_NAMES
    return f"{text} and {hidden} more" if hidden > 0 else text


class PublicationLink(NamedTuple):
    temporary: Path
    published: os.stat_result

    def finish(self, path: Path) -> None:
        # The history write lock serializes publishers. Keep both name checks,
        # the unlink and its durability barrier in the same opened directory.
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            expected = file_identity(self.published)
            for name in (path.name, self.temporary.name):
                if file_identity(os.stat(name, dir_fd=directory, follow_symlinks=False)) != expected:
                    raise ValueError("History publication link changed before cleanup.")
            os.unlink(self.temporary.name, dir_fd=directory)
            os.fsync(directory)
            remaining = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            if remaining.st_nlink != 1 or not os.path.samestat(remaining, self.published):
                raise ValueError("History publication changed during cleanup.")
        finally:
            os.close(directory)


def publication_link(path: Path, *, prefix: str, invalid: str) -> PublicationLink | None:
    """Recognize only the two names left by the no-replace JSON publisher."""
    published = path.lstat()
    if published.st_nlink == 1:
        return None
    if stat.S_ISREG(published.st_mode) and published.st_nlink == 2:
        name_pattern = re.compile(re.escape(prefix) + r"[a-z0-9_]{8}\.json")
        for name in scan_folder(
            path.parent, role="publication folder", matches=lambda name: name_pattern.fullmatch(name) is not None,
        ):
            temporary = path.with_name(name)
            if os.path.samestat(temporary.lstat(), published):
                return PublicationLink(temporary, published)
    raise ValueError(invalid)


def activation_pending_path(hot_path: str | os.PathLike[str]) -> Path:
    hot = Path(hot_path).absolute()
    return hot.with_name(f".{hot.name}{ACTIVATION_PENDING_SUFFIX}")


def _require_identifier(value: Any, *, label: str) -> str:
    if not isinstance(value, str) or not SEGMENT_ID_PATTERN.fullmatch(value):
        raise ValueError(f"Backup bundle {label} is invalid.")
    return value


def _require_timestamp(value: Any, *, label: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"Backup bundle {label} is invalid.")
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"Backup bundle {label} is invalid.") from exc
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError(f"Backup bundle {label} is invalid.")
    return timestamp


def validate_segmented_manifest(manifest: dict[str, Any], *, file_backed: bool = False) -> None:
    generation = manifest.get("generation")
    if not isinstance(generation, dict):
        raise ValueError("Backup bundle generation must be an object.")
    _require_identifier(generation.get("generation_id"), label="generation ID")
    if generation.get("complete") is not True:
        raise ValueError("Backup bundle generation is incomplete.")
    if type(generation.get("baseline")) is not bool:
        raise ValueError("Backup bundle generation baseline flag is invalid.")
    parent_generation_id = generation.get("parent_generation_id")
    if parent_generation_id is not None:
        _require_identifier(parent_generation_id, label="parent generation ID")
    if type(generation.get("min_reader_version")) is not int:
        raise ValueError("Backup bundle generation minimum reader version is invalid.")
    if generation["min_reader_version"] > SEGMENTED_BACKUP_SCHEMA_VERSION:
        raise ValueError("Backup bundle requires a newer segmented-history reader.")

    catalog = manifest.get("history_catalog")
    if not isinstance(catalog, dict):
        raise ValueError("Backup bundle history catalog must be an object.")
    if type(catalog.get("catalog_version")) is not int or catalog["catalog_version"] != SEGMENT_CATALOG_VERSION:
        raise ValueError("Backup bundle history catalog version is unsupported.")
    if catalog.get("hot_member_key") != "history_db":
        raise ValueError("Backup bundle history catalog hot member is invalid.")
    for collection_name in ("segments", "tombstones"):
        collection = catalog.get(collection_name)
        if not isinstance(collection, list):
            raise ValueError(
                f"Backup bundle history catalog {collection_name} must be a list."
            )
        if any(not isinstance(entry, dict) for entry in collection):
            raise ValueError(
                f"Backup bundle history catalog {collection_name} entries must be objects."
            )

    segment_ids: set[str] = set()
    supersedes_by_segment: dict[str, set[str]] = {}
    for segment in catalog["segments"]:
        segment_id = _require_identifier(segment.get("segment_id"), label="segment ID")
        if segment_id in segment_ids:
            raise ValueError("Backup bundle history catalog contains a duplicate segment ID.")
        segment_ids.add(segment_id)
        supersedes = segment.get("supersedes")
        if not isinstance(supersedes, list):
            raise ValueError("Backup bundle history catalog segment supersedes list is invalid.")
        normalized_supersedes = {
            _require_identifier(value, label="superseded segment ID")
            for value in supersedes
        }
        if len(normalized_supersedes) != len(supersedes) or segment_id in normalized_supersedes:
            raise ValueError("Backup bundle history catalog segment supersedes list is invalid.")
        supersedes_by_segment[segment_id] = normalized_supersedes

    for segment in catalog["segments"]:
        segment_id = str(segment["segment_id"])
        coverage_start = _require_timestamp(segment.get("coverage_start"), label="segment coverage")
        coverage_end = _require_timestamp(segment.get("coverage_end"), label="segment coverage")
        if coverage_end < coverage_start:
            raise ValueError("Backup bundle history catalog segment coverage is invalid.")
        _require_timestamp(segment.get("sealed_at"), label="segment sealed timestamp")
        expected_member_key = f"history-segment:{segment_id}"
        expected_archive_path = f"history/segments/{segment_id}.sqlite3"
        if segment.get("member_key") != expected_member_key:
            raise ValueError("Backup bundle history catalog segment member key is invalid.")
        if segment.get("archive_path") != expected_archive_path:
            raise ValueError("Backup bundle history catalog segment archive path is invalid.")
        file_members = [
            entry
            for entry in manifest.get("files", [])
            if isinstance(entry, dict) and entry.get("key") == expected_member_key
        ]
        if len(file_members) != 1:
            raise ValueError("Backup bundle history catalog segment is missing its file member.")
        file_member = file_members[0]
        if (
            file_member.get("group_key") != HISTORY_SEGMENT_GROUP_KEY
            or file_member.get("archive_path") != expected_archive_path
        ):
            raise ValueError("Backup bundle history catalog segment file member is invalid.")
        digest = segment.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Backup bundle history catalog segment digest is invalid.")
        if file_member.get("sha256") != digest:
            raise ValueError("Backup bundle history catalog segment file digest does not match.")
        size_bytes = segment.get("size_bytes")
        if type(size_bytes) is not int or size_bytes < 0:
            raise ValueError("Backup bundle history catalog segment size is invalid.")
        if not file_backed and size_bytes > MAX_HISTORY_SEGMENT_BYTES:
            raise ValueError("Backup bundle history catalog segment size exceeds its byte limit.")
        if file_member.get("size_bytes") != size_bytes:
            raise ValueError("Backup bundle history catalog segment file size does not match.")

    referenced_member_keys = {
        f"history-segment:{segment['segment_id']}" for segment in catalog["segments"]
    }
    for file_member in manifest.get("files", []):
        if not isinstance(file_member, dict):
            continue
        if file_member.get("group_key") != HISTORY_SEGMENT_GROUP_KEY:
            continue
        if file_member.get("key") not in referenced_member_keys:
            raise ValueError("Backup bundle contains an unreferenced history segment file member.")

    tombstone_replacements: dict[str, str] = {}
    for tombstone in catalog["tombstones"]:
        segment_id = _require_identifier(tombstone.get("segment_id"), label="tombstone segment ID")
        replacement_id = _require_identifier(
            tombstone.get("superseded_by"),
            label="tombstone replacement segment ID",
        )
        if (
            segment_id in tombstone_replacements
            or segment_id in segment_ids
            or replacement_id not in segment_ids
            or segment_id not in supersedes_by_segment.get(replacement_id, set())
        ):
            raise ValueError("Backup bundle history catalog tombstone is invalid.")
        tombstone_replacements[segment_id] = replacement_id
    declared_supersedes = {
        superseded_id: replacement_id
        for replacement_id, superseded_ids in supersedes_by_segment.items()
        for superseded_id in superseded_ids
    }
    if declared_supersedes != tombstone_replacements:
        raise ValueError("Backup bundle history catalog tombstones do not match supersedes declarations.")

    hot_members = [
        entry
        for entry in manifest.get("files", [])
        if isinstance(entry, dict) and entry.get("key") == "history_db"
    ]
    if (
        len(hot_members) != 1
        or hot_members[0].get("group_key") != "history_db"
        or hot_members[0].get("archive_path") != "history/history.sqlite3"
        or type(hot_members[0].get("size_bytes")) is not int
        or hot_members[0]["size_bytes"] < 0
        or not isinstance(hot_members[0].get("sha256"), str)
        or re.fullmatch(r"[0-9a-f]{64}", hot_members[0]["sha256"]) is None
    ):
        raise ValueError("Backup bundle hot history member is invalid.")
    hot_groups = [
        entry
        for entry in manifest.get("groups", [])
        if isinstance(entry, dict) and entry.get("key") == "history_db"
    ]
    if (
        len(hot_groups) != 1
        or hot_groups[0].get("selected") is not True
        or hot_groups[0].get("present") is not True
        or hot_groups[0].get("restore_mode") != "history_db"
    ):
        raise ValueError("Backup bundle hot history group is invalid.")
