"""Bootstrap receipts, shared via the admin-writable, UI-read-only config mount.

A new system can be bootstrapped before it has a saved ID. Bind the result to
its actual SSH endpoint and account instead of a draft ID or checkbox.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path

from app.config import SystemConfig
from app.models.domain import PlatformCapability
from app.services.atomic_write import write_atomically

ENABLE = 'In Admin, rerun service-account bootstrap with "Allow identify lights and TrueNAS disk inventory sync" selected.'


class BootstrapWritesUnavailable(ValueError):
    def __init__(self, message: str, *, not_dispatched: bool = True):
        super().__init__(message)
        self.not_dispatched = not_dispatched


def _receipt(config: str, host: str, port: int, user: str) -> Path:
    identity = json.dumps([host.strip().lower(), port, user], separators=(",", ":")).encode()
    return Path(config).parent / "bootstrap-grants" / hashlib.sha256(identity).hexdigest()


@contextmanager
def recording_bootstrap(config: str, host: str, port: int, user: str, platform: str):
    path = _receipt(config, host, port, user)
    path.parent.mkdir(mode=0o750, exist_ok=True)
    # Lock a stable sibling, not the receipt inode replaced at publication.
    # Closing it releases the lock even if the installer dies during SSH.
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path.with_suffix(".lock"), flags, 0o640), "r+b", buffering=0) as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("The bootstrap receipt lock is not a regular, private file.")
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("Cannot lock this account's bootstrap receipt. Check for another bootstrap in progress.") from exc

        def publish(state: str) -> None:
            write_atomically(path, lambda handle: handle.write(f"{platform}:{state}\n".encode()), binary=True, mode=0o640)

        # Revoke old proof before changing remote sudo rules. An interrupted
        # downgrade must not leave the old write receipt authorizing new work.
        publish("unverified")

        def record(installed: bool) -> None:
            publish("write" if installed else "read")

        yield record


def _read(config: str, system: SystemConfig, host: str) -> bool | None:
    path = _receipt(config, host, system.ssh.port, system.ssh.user)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        with os.fdopen(os.open(path, flags), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None
            raw = file.read(64)
    except OSError:
        return None
    return {f"{system.truenas.platform}:write\n".encode(): True,
            f"{system.truenas.platform}:read\n".encode(): False}.get(raw)


def write_capability(config: str, system: SystemConfig) -> PlatformCapability:
    ssh = system.ssh
    if not ssh.enabled:
        return PlatformCapability(label="SSH sudo writes", status="unsupported", summary="SSH is disabled for this system.")
    hosts = {host for host in (ssh.host, *ssh.extra_hosts, *(n.host for n in ssh.ha_nodes)) if host}
    grants = {_read(config, system, host) for host in hosts} if ssh.user else set()
    if grants == {True}:
        return PlatformCapability(label="SSH sudo writes", status="available", summary="Bootstrap installed write permissions.")
    if False in grants:
        return PlatformCapability(label="SSH sudo writes", status="unavailable", summary=f"Bootstrap installed read-only permissions. {ENABLE}")
    return PlatformCapability(label="SSH sudo writes", status="partial", summary=f"SSH sudo write permissions are unverified. {ENABLE}")
