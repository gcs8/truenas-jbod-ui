"""Map SSH pin files to portable bundle members without trusting archive paths."""
from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterable
from pathlib import Path


DEFAULT_MEMBER = "data/known_hosts"


def sources(
    config_root: Path,
    default: Path,
    configured: Iterable[str | None],
    *,
    limit: int,
    covered: tuple[Path, ...],
) -> tuple[dict[str, Path], list[str]]:
    """Only local settings supply destinations, even when restoring config.yaml."""
    roots = (("data", default.absolute().parent), ("config", config_root.absolute()))
    files = {DEFAULT_MEMBER: default}
    seen = {default.absolute()}
    warnings = []
    for raw in configured:
        if not raw:
            continue
        path = Path(raw).absolute()
        if path in seen:
            continue
        if len(seen) >= limit:
            raise ValueError("Too many configured Known Hosts paths.")
        seen.add(path)
        for label, root in roots:
            if path != root and path.is_relative_to(root) and ".." not in path.parts:
                # Selected directory groups already own these files. A second
                # member would overlap the directory during activation.
                if any(path.is_relative_to(folder) for folder in covered):
                    break
                # Keep arbitrary filenames out of archive paths. The root label
                # distinguishes identical relative names on separate mounts.
                name = f"{label}/{path.relative_to(root).as_posix()}"
                token = hashlib.sha256(name.encode()).hexdigest()
                files[f"data/known_hosts.d/{token}"] = path
                break
        else:
            warnings.append(f"Skipped ssh.known_hosts_path {path}: outside config and data roots or unsafe.")
    return files, warnings


def open_source(path: Path) -> int:
    """Open every component relative to its pinned parent, including for sizing."""
    path = path.absolute()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Known Hosts source must be a regular file, not a symlink or special file.")
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            opened = os.fstat(descriptor)
            if not os.path.samestat(info, opened) or opened.st_nlink != 1:
                raise ValueError("Known Hosts source changed or has multiple links.")
            return descriptor
        except BaseException:
            os.close(descriptor)
            raise
    except NotADirectoryError as exc:
        raise ValueError("Known Hosts source folders must be directories, not symlinks.") from exc
    finally:
        os.close(parent)
