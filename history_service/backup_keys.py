"""Admission of optional key material. Never accept a restore path from an archive."""
from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from history_service import restore_marker


def mounted(path: Path) -> bool:
    return restore_marker._mounted_path(path, restore_marker._mount_points() or ()) is not None


def files(root: Path, admit: Callable[[], None]) -> Iterator[tuple[Path, int]]:
    """Charge directories too. A projected secret or unreadable file omits the whole group."""
    if mounted(root):
        raise PermissionError
    try:
        root.lstat()
    except FileNotFoundError:
        return
    pending = [root]
    while pending:
        folder = pending.pop()
        if not stat.S_ISDIR(folder.lstat().st_mode):
            raise PermissionError
        with os.scandir(folder) as entries:
            for entry in entries:
                admit()
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(entry.path))
                elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_mode & 0o444:
                    raise PermissionError
                elif entry.name != ".gitkeep" or info.st_size:
                    yield Path(entry.path), info.st_size


def restore_mode(owner: tuple[int, int] | None) -> int:
    """Only share app-owned files with the non-root overlay's separate backup user."""
    try:
        uid, gid = int(os.environ["APP_UID"]), int(os.environ["APP_GID"])
        # Older overlays use 0:APP_GID for Admin and default to backup UID 1000.
        backup = int(os.getenv("BACKUP_UID") or (1000 if os.geteuid() == 0 else uid))
    except (KeyError, ValueError):
        return 0o600
    if (os.getenv("APP_SERVICE_ROLE") == "admin" and owner == (uid, gid) and uid > 0
            and os.getegid() == gid > 0 and backup >= 0 and backup != uid):
        return 0o640
    return 0o600


def read_only(path: Path) -> bool:
    try:
        # Atomic replacement needs access to the folder, not write bits on a regular file.
        if path.is_dir() or mounted(path):
            if not (path.stat().st_mode & 0o222 and os.access(path, os.W_OK)):
                return True
        path = path.parent
        while not path.exists():
            if path == path.parent:
                return True
            path = path.parent
        return not (path.stat().st_mode & 0o222 and os.access(path, os.W_OK | os.X_OK))
    except PermissionError:
        return True


def notice(settings: Any, kept: list[str], data: Path) -> str:
    config = Path(settings.config_file).absolute().parent
    notes = [f"Kept existing or read-only files: {', '.join(kept)}."] if kept else []
    for system in settings.systems:
        ssh = system.ssh
        key = Path(ssh.key_path) if ssh.enabled and ssh.key_path else None
        if key and key.parent == Path("/run/ssh"):
            key = config / "ssh" / key.name
        token = Path(system.truenas.token_secret_file) if system.truenas.token_secret_file else None
        if token and token.parent == Path("/run/ssh"):
            token = config / "ssh" / token.name
        for label, path in (("SSH key", key), ("Proxmox token secret", token), ("TLS trust", system.truenas.tls_ca_bundle_path),
                            ("known hosts", ssh.enabled and ssh.strict_host_key_checking and ssh.known_hosts_path)):
            if not path:
                continue
            candidate = Path(path)
            if ".." in candidate.parts or not (candidate.is_relative_to(config) or candidate.is_relative_to(data)):
                notes.append(f"Check external {label} for {system.id}.")
            else:
                try:
                    if candidate.is_file():
                        continue
                except (OSError, ValueError):
                    pass
                notes.append(f"Provide {label} for {system.id}.")
    return " ".join(notes)


def occupied(path: Path) -> bool:
    """Directory activation swaps a whole tree. Never retire live keys, even unrelated ones."""
    try:
        return path.exists() and (not path.is_dir() or any(
            p.name != ".gitkeep" or p.is_symlink() or p.stat().st_size for p in path.iterdir()
        ))
    except PermissionError:
        return True
