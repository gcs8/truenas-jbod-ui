"""Descriptor-based reads of scheduler configuration and state documents."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import BinaryIO

# The settings loader builds the whole YAML document in memory.
MAX_STRUCTURED_YAML_MEMBER_BYTES = 2 * 1024 * 1024


def open_document(path: Path) -> BinaryIO:
    """Open a regular file for binary reads without following a final symlink."""
    return open(path, "rb", opener=_open_regular_fd)


def _open_regular_fd(path: str, _flags: int) -> int:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    entry = os.lstat(path) if not (nofollow and nonblock) else None
    if entry is not None and not stat.S_ISREG(entry.st_mode):
        raise ValueError("Backup document is not a regular file.")
    descriptor = os.open(
        path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | nofollow | nonblock | getattr(os, "O_BINARY", 0),
    )
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or (entry is not None and not os.path.samestat(entry, opened)):
            raise ValueError("Backup document is not a regular file or changed while opening.")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def read_document(source: BinaryIO, max_bytes: int) -> bytes:
    """Read exactly the admitted size from an open document, subject to its byte limit."""
    size = os.fstat(source.fileno()).st_size
    if size > max_bytes:
        raise ValueError("Backup document exceeds its size limit.")
    content = source.read(size + 1)
    if len(content) != size:
        raise ValueError("Backup document changed size while reading.")
    return content
