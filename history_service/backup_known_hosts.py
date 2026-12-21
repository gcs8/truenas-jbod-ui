"""Map SSH pin files to portable bundle members without trusting archive paths."""
from __future__ import annotations

import errno
import hashlib
import os
import stat
from collections.abc import Iterable, Mapping
from pathlib import Path


DEFAULT_MEMBER = "data/known_hosts"


def sources(
    config_root: Path,
    default: Path,
    configured: Iterable[str | None],
    *,
    limit: int,
    covered: tuple[Path, ...],
    recovery: bool = False,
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
            if recovery:
                break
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


def validate_restore_paths(
    names: Iterable[str],
    local: Mapping[str, Path],
    restored: Mapping[str, Path],
    files: Iterable[Mapping[str, object]],
) -> None:
    """A bundle can confirm an operator-selected target but cannot authorize one."""
    for name in names:
        target = local.get(name)
        if target is None:
            # Untrusted source metadata is a display hint, never a filesystem path.
            display = str(restored[name]) if name in restored else next(
                (item.get("source_path") for item in files if isinstance(item, dict) and item.get("archive_path") == name),
                None,
            )
            if not isinstance(display, str) or not display:
                raise ValueError("Known Hosts member is not configured here and has no source path.")
            raise ValueError(
                "Known Hosts member is not configured here. Verify the backup source path and set "
                "ssh.known_hosts_path in the local configuration to the corresponding file under "
                f"config or data before restoring (backup path: {ascii(display[:4096])})."
            )
        if restored.get(name) != target:
            raise ValueError(
                f"The restored configuration must also set ssh.known_hosts_path to {str(target)!r}. "
                "Use a backup with matching paths or restore it in its original layout."
            )


class UnsafeSource(ValueError):
    """Skip this path only. Read, snapshot and budget failures must still abort."""


def open_source(path: Path) -> int:
    """Open every component relative to its pinned parent, including for sizing."""
    path = path.absolute()
    flags = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise UnsafeSource("expected a regular file, not a symlink, hard link or special file")
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            opened = os.fstat(descriptor)
            if not os.path.samestat(info, opened) or opened.st_nlink != 1:
                raise ValueError("Known Hosts source changed or has multiple links.")
            return descriptor
        except BaseException:
            os.close(descriptor)
            raise
    except OSError as exc:
        if exc.errno in (errno.ENOTDIR, errno.ELOOP):
            raise UnsafeSource("symlink or non-directory in the path") from exc
        raise
    finally:
        os.close(parent)
