"""Inspect interrupted restore retirements without trusting their contents as paths."""

from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from history_service.segment_catalog import file_identity, hash_descriptor, scan_folder

PREFIX = ".segmented-restore-retired-"
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_MANUAL = ("Keep the listed remainders and manually compare each with the restore records "
           "and a verified backup before removing anything.")


def describe(paths: list[Path]) -> dict[str, Any]:
    return {"retired_remainders": sorted(map(str, paths)), "manual_step": _MANUAL} if paths else {}


@contextmanager
def _directory(name: str | Path, *, parent: int | None = None) -> Iterator[int]:
    fd = os.open(name, _DIRECTORY, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def discover(folder: Path) -> list[Path]:
    try:
        with _directory(folder) as fd:
            names = scan_folder(fd, role="restore retirement folder", matches=lambda n: n.startswith(PREFIX))
    except (FileNotFoundError, NotADirectoryError):
        # Never traverse a linked folder. The caller checks history identity.
        return []
    return [folder / name for name in names]


def _metadata_matches(metadata: os.stat_result, record: dict[str, Any]) -> bool:
    return (metadata.st_dev, metadata.st_ino, stat.S_IMODE(metadata.st_mode),
            metadata.st_uid, metadata.st_gid) == (
        record["device"], record["inode"], record["mode"], record["uid"], record["gid"]
    )


def _file(parent: int, name: str, record: dict[str, Any], *, remove: bool) -> bool:
    def current() -> os.stat_result:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)

    entry = current()
    if not (stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1 and _metadata_matches(entry, record)
            and entry.st_size == record["size_bytes"]):
        return False
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        opened = os.fstat(fd)
        identity = file_identity(entry)
        if (file_identity(opened) != identity or hash_descriptor(fd, opened, changed="Retired file changed.")
                != record["sha256"] or file_identity(os.fstat(fd)) != identity or file_identity(current()) != identity):
            return False
        if remove:
            os.unlink(name, dir_fd=parent)
        return True
    finally:
        os.close(fd)


def _children(record: dict[str, Any]) -> dict[str, dict[str, tuple[str, dict[str, Any]]]]:
    children: dict[str, dict[str, tuple[str, dict[str, Any]]]] = {}
    for kind, items in (("file", record["files"]), ("directory", record["directories"])):
        for item in items:
            parent, name = os.path.split(item["path"])
            children.setdefault(parent, {})[name] = (kind, item)
    return children


def _tree(parent: int, name: str, record: dict[str, Any], children: dict, relative: str,
          *, remove: bool) -> bool:
    with _directory(name, parent=parent) as fd:
        if relative.count("/") > 64 or not _metadata_matches(os.fstat(fd), record):
            return False
        expected = children.get(relative, {})
        # Reject extras. Use only the trusted record for traversal and removal;
        # missing descendants are exactly what interrupted removal can leave.
        with os.scandir(fd) as entries:
            if any(entry.name not in expected for entry in entries):
                return False
        for child, (kind, item) in expected.items():
            try:
                if kind == "file":
                    matched = _file(fd, child, item, remove=remove)
                else:
                    matched = _tree(fd, child, item, children, item["path"], remove=remove)
            except FileNotFoundError:
                continue
            if not matched:
                return False
        if remove:
            if not os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=parent, follow_symlinks=False)):
                return False
            os.fsync(fd)
            os.rmdir(name, dir_fd=parent)
        return True


def _settle(path: Path, allowed: dict[str, dict[str, Any]], *, apply: bool) -> bool:
    with _directory(path.parent) as parent, _directory(path.name, parent=parent) as fd:
        wrapper = os.fstat(fd)
        if wrapper.st_uid != os.geteuid() or stat.S_IMODE(wrapper.st_mode) != 0o700:
            return False
        with os.scandir(fd) as entries:
            entry = next(entries, None)
            if entry is None or next(entries, None) is not None:
                return False
            # Use the record's basename for every subsequent operation.
            name = next((key for key in allowed if key == entry.name), None)
        if name is None:
            return False
        try:
            os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            return False  # The supposed retired copy still has its original name.
        record = allowed[name]
        children = _children(record) if record["kind"] == "directory" else {}
        for remove in ((False, True) if apply else (False,)):
            if record["kind"] == "file":
                matched = _file(fd, name, record, remove=remove)
            else:
                matched = _tree(fd, name, record, children, "", remove=remove)
            if not matched:
                return False
        if apply:
            if not os.path.samestat(wrapper, os.stat(path.name, dir_fd=parent, follow_symlinks=False)):
                return False
            os.fsync(fd)
            os.rmdir(path.name, dir_fd=parent)
            os.fsync(parent)
        return True


def settle(paths: list[Path], artifacts: dict[Path, dict[str, Any]], *, apply: bool) -> dict[str, Any]:
    by_folder: dict[Path, dict[str, dict[str, Any]]] = {}
    for path, record in artifacts.items():
        if record["kind"] != "missing":
            by_folder.setdefault(path.parent, {})[path.name] = record
    held = []
    for path in paths:
        allowed = by_folder.get(path.parent)
        if allowed:
            try:
                if _settle(path, allowed, apply=apply):
                    continue
            except (OSError, ValueError):
                pass  # no broader cleanup after a mismatch or an incomplete unlink
        held.append(path)
    return describe(held)
