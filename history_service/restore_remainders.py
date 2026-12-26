"""Inspect interrupted restore retirements without trusting their contents as paths."""

from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from history_service.rename_noreplace import rename_noreplace_in
from history_service.segment_catalog import file_identity, hash_descriptor, printable_name, scan_folder

PREFIX = ".segmented-restore-retired-"
_RECLAIM = PREFIX + "reclaim."
# Windows has neither flag; the History store imports this module there too.
_DIRECTORY = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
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


def _discarded_child(parent: int, fd: int, allowed: dict[str, dict[str, Any]]) -> str | None:
    with os.scandir(fd) as entries:
        entry = next(entries, None)
        if entry is None:
            return None
        if entry.name not in allowed or next(entries, None) is not None:
            raise ValueError("Unexpected retirement contents.")
        name = entry.name
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return name
    raise ValueError("Discarded copy still has its original name.")


def _match_child(fd: int, name: str, record: dict[str, Any], *, remove: bool) -> bool:
    if record["kind"] == "file":
        return _file(fd, name, record, remove=remove)
    return _tree(fd, name, record, _children(record), "", remove=remove)


def _check_wrapper(parent: int, name: str, wrapper: os.stat_result) -> None:
    entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if (not os.path.samestat(wrapper, entry) or entry.st_uid != os.geteuid()
            or stat.S_IMODE(entry.st_mode) != 0o700):
        raise ValueError("Retirement folder changed or is not private.")


def _settle(path: Path, allowed: dict[str, dict[str, Any]], transaction_id: str, *, apply: bool) -> Path | None:
    """Return the actual name to hold if interrupted, else None."""
    try:
        with _directory(path.parent) as parent, _directory(path.name, parent=parent) as fd:
            wrapper = os.fstat(fd)
            _check_wrapper(parent, path.name, wrapper)
            claim = f"{_RECLAIM}{transaction_id}.{wrapper.st_dev:x}.{wrapper.st_ino:x}"
            if path.name.startswith(_RECLAIM) and path.name != claim:
                return path
            name = _discarded_child(parent, fd, allowed)
            if name is None and path.name != claim:
                return path  # Anonymous empty folders have no transaction evidence.
            if name is not None:
                record = allowed[name]
                if not _match_child(fd, name, record, remove=False):
                    return path
                if path.name != claim:
                    # Bind this directory to the authenticated transaction before
                    # deleting its evidence. Never replace an existing claim.
                    try:
                        os.stat(claim, dir_fd=parent, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        return path
                    if apply:
                        _check_wrapper(parent, path.name, wrapper)
                        rename_noreplace_in(parent, path.name, claim)
                        path = path.with_name(claim)
                if apply:
                    os.fsync(parent)  # also covers a restart immediately after the rename
                    _check_wrapper(parent, path.name, wrapper)
                    if not _match_child(fd, name, record, remove=True):
                        return path
            if apply:
                os.fsync(fd)
                _check_wrapper(parent, path.name, wrapper)
                os.rmdir(path.name, dir_fd=parent)  # never removes a nonempty directory
                os.fsync(parent)
            return None
    except (OSError, ValueError):
        return path  # No broader cleanup; report the new name if already renamed.


def settle(paths: list[Path], artifacts: dict[Path, dict[str, Any]], *, transaction_id: str,
           apply: bool) -> dict[str, Any]:
    by_folder: dict[Path, dict[str, dict[str, Any]]] = {}
    for path, record in artifacts.items():
        if record["kind"] != "missing":
            by_folder.setdefault(path.parent, {})[path.name] = record
    held = []
    reclaimed = []
    for path in paths:
        allowed = by_folder.get(path.parent)
        remaining = _settle(path, allowed, transaction_id, apply=apply) if allowed else path
        if remaining is None:
            reclaimed.append(printable_name(path.name))
        else:
            held.append(remaining)
    report = describe(held)
    if reclaimed:
        report["reclaimed" if apply else "would_reclaim"] = sorted(reclaimed)
    return report
