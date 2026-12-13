"""Preserve inactive migration files under the history write lock."""
from __future__ import annotations

import logging
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from history_service.segment_catalog import PublicationLink, file_identity, hash_descriptor, open_regular_file, require_unchanged

QUARANTINE = ".migration-quarantine"
logger = logging.getLogger(__name__)


@contextmanager
def _folder(directory: Path, *, create: bool) -> Iterator[int | None]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(directory, flags)
    try:
        if create:
            try:
                os.mkdir(QUARANTINE, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
        try:
            fd = os.open(QUARANTINE, flags, dir_fd=parent)
        except FileNotFoundError:
            if create:
                raise
            yield None
            return
        try:
            st = os.fstat(fd)
            if st.st_dev != os.fstat(parent).st_dev:
                raise ValueError("History migration quarantine must share the segments filesystem.")
            if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) not in (0o700, 0o2700):
                raise ValueError("History migration quarantine must be an owner-only directory.")
            if create:
                os.fsync(parent)
            yield fd
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def check_quarantine(directory: Path) -> None:
    with _folder(directory, create=False):
        pass


def _name(path: Path, st: os.stat_result) -> str:
    return f"{st.st_dev:x}-{st.st_ino:x}-{path.name}"


def parking_started(path: Path, st: os.stat_result) -> bool:
    if st.st_nlink != 2:
        return False
    with _folder(path.parent, create=False) as fd:
        if fd is not None:
            try:
                retained = os.stat(_name(path, st), dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return False
            return os.path.samestat(retained, st)
    return False


def check_park(path: Path, st: os.stat_result) -> None:
    if not stat.S_ISREG(st.st_mode) or (st.st_nlink != 1 and not parking_started(path, st)):
        raise ValueError("History migration quarantine link set is invalid.")
    with _folder(path.parent, create=False) as fd:
        if fd is not None:
            try:
                target = os.stat(_name(path, st), dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return
            if not os.path.samestat(target, st):
                raise ValueError("History migration quarantine destination conflicts.")


def park(path: Path, st: os.stat_result) -> None:
    """No-overwrite move. A crash after the durable link can replay the unlink."""
    check_park(path, st)
    with _folder(path.parent, create=True) as fd:
        assert fd is not None
        name = _name(path, st)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if file_identity(os.stat(path.name, dir_fd=parent, follow_symlinks=False)) != file_identity(st):
                raise ValueError("History migration artifact changed before quarantine.")
            try:
                os.link(path.name, name, src_dir_fd=parent, dst_dir_fd=fd, follow_symlinks=False)
            except FileExistsError:
                pass
            current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if current.st_nlink != 2 or not os.path.samestat(current, st) or not os.path.samestat(
                os.stat(name, dir_fd=fd, follow_symlinks=False), current,
            ):
                raise ValueError("History migration quarantine link set is invalid.")
            os.fsync(fd)
            os.unlink(path.name, dir_fd=parent)
            os.fsync(parent)
            logger.warning("Retained %s in %s/%s", path.name, QUARANTINE, name)
        finally:
            os.close(parent)


def save_copy(
    path: Path, directory: Path, *, label: str, evidence: os.stat_result, apply: bool = True,
) -> None:
    """Retain exact bytes without removing or replacing an existing copy.

    A killed writer may leave a prefix. Verify it before appending the rest;
    the active file remains untouched until its whole copy is durable.
    """
    invalid = "History migration artifact changed before quarantine."
    with open_regular_file(path, invalid=invalid, single_link=False) as (source, opened):
        require_unchanged(path, source, evidence, changed=invalid)
        with _folder(directory, create=apply) as directory_fd:
            if directory_fd is None:
                return
            digest = hash_descriptor(source, opened, changed=invalid)
            name = f"{digest}-{label}"
            os.lseek(source, 0, os.SEEK_SET)
            flags = os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_RDWR if apply else os.O_RDONLY)
            try:
                entry = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                if not apply:
                    return
                flags |= os.O_CREAT | os.O_EXCL
            else:
                if not stat.S_ISREG(entry.st_mode):
                    raise ValueError("History migration quarantine destination conflicts.")
            fd = os.open(name, flags, 0o600, dir_fd=directory_fd)
            with os.fdopen(fd, "r+b" if apply else "rb") as retained:
                st = os.fstat(fd)
                if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid()
                        or stat.S_IMODE(st.st_mode) != 0o600 or st.st_size > opened.st_size):
                    raise ValueError("History migration quarantine destination conflicts.")
                remaining = opened.st_size if apply else st.st_size
                while remaining:
                    chunk = os.read(source, min(remaining, 1024 * 1024))
                    if not chunk:
                        raise ValueError(invalid)
                    prefix = retained.read(len(chunk))
                    if not chunk.startswith(prefix):
                        raise ValueError("History migration quarantine destination conflicts.")
                    if len(prefix) < len(chunk):
                        if not apply:
                            raise ValueError(invalid)
                        retained.write(chunk[len(prefix):])
                    remaining -= len(chunk)
                require_unchanged(path, source, opened, changed=invalid)
                if not apply:
                    return
                retained.flush()
                os.fsync(fd)
                current = os.fstat(fd)
                if (current.st_nlink != 1 or current.st_size != opened.st_size or not os.path.samestat(
                    current, os.stat(name, dir_fd=directory_fd, follow_symlinks=False),
                )):
                    raise ValueError(invalid)
            os.fsync(directory_fd)
        logger.warning("Retained %s in %s/%s", label, QUARANTINE, name)


def finish_publication(path: Path, link: PublicationLink, *, apply: bool) -> None:
    save_copy(path, path.parent, label=link.temporary.name, evidence=link.published, apply=apply)
    if apply:
        link.finish(path)
