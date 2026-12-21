"""Bootstrap receipts, shared via the admin-writable, UI-read-only config mount.

A new system can be bootstrapped before it has a saved ID. Bind the result to
its actual SSH endpoint and account instead of a draft ID or checkbox.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from app.config import SystemConfig
from app.models.domain import PlatformCapability
from app.services.atomic_write import write_atomically

ENABLE = 'In Admin, rerun service-account bootstrap with "Allow identify lights and TrueNAS disk inventory sync" selected.'


class BootstrapWritesUnavailable(ValueError):
    def __init__(self, message: str, *, not_dispatched: bool = True):
        super().__init__(message)
        self.not_dispatched = not_dispatched


_ALLOWED_URL_SCHEMES = frozenset({"http", "https", "ssh"})
_PLAIN_DNS_NAME_RE = re.compile(
    r"(?=.{1,253}\.?\Z)(?:[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?\.)*"
    r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?\.?"
)


def _valid_host_identity(candidate: str, *, bracketed: bool = False) -> str | None:
    if not candidate or len(candidate) > 255:
        return None
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        address = None
    if address is not None:
        if getattr(address, "scope_id", None) is not None or (bracketed and address.version != 6):
            return None
        return candidate.lower()
    if not bracketed and _PLAIN_DNS_NAME_RE.fullmatch(candidate):
        return candidate.lower()
    return None


def normalize_ssh_host(value: str | None) -> str | None:
    """Normalize a bare hostname, IP address, or clean URL host to its lowercase host identity."""
    if not isinstance(value, str):
        return None
    host = value.strip()
    if not host or not host.isascii() or not host.isprintable() or any(ch.isspace() for ch in host):
        return None
    bracketed = host.startswith("[") and host.endswith("]")
    direct = _valid_host_identity(host[1:-1] if bracketed else host, bracketed=bracketed)
    if direct is not None:
        return direct
    if "://" not in host or "?" in host or "#" in host:
        return None
    try:
        parsed = urlsplit(host)
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_URL_SCHEMES:
        return None
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return None
    if parsed.query or parsed.fragment or parsed.netloc.endswith(":"):
        return None
    if scheme == "ssh":
        if parsed.path or port is not None:
            return None
    else:
        if parsed.path not in ("", "/"):
            return None
        if port is not None and not (1 <= port <= 65535):
            return None
    if not parsed.hostname:
        return None
    return _valid_host_identity(parsed.hostname, bracketed=parsed.netloc.startswith("["))


def _receipt(config: str, host: str, port: int, user: str) -> Path:
    normalized = normalize_ssh_host(host) or host.strip().lower()
    identity = json.dumps([normalized, port, user], separators=(",", ":")).encode()
    return Path(config).parent / "bootstrap-grants" / hashlib.sha256(identity).hexdigest()


@contextmanager
def _locked_receipt(path: Path, platform: str):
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

        yield publish


def invalidate_write_grant(config: str, host: str, port: int, user: str, platform: str) -> None:
    path = _receipt(config, host, port, user)
    if path.exists():
        with _locked_receipt(path, platform) as publish:
            if _receipt_state(path, platform) is True:
                publish("unverified")


@contextmanager
def recording_bootstrap(config: str, host: str, port: int, user: str, platform: str):
    with _locked_receipt(_receipt(config, host, port, user), platform) as publish:
        # Revoke old proof before changing remote sudo rules. An interrupted
        # downgrade must not leave the old write receipt authorizing new work.
        publish("unverified")

        def record(installed: bool) -> None:
            publish("write" if installed else "read")

        yield record


def _read(config: str, system: SystemConfig, host: str | None) -> bool | None:
    if host is None or normalize_ssh_host(host) is None:
        return None
    return _receipt_state(_receipt(config, host, system.ssh.port, system.ssh.user), system.truenas.platform)


def _receipt_state(path: Path, platform: str) -> bool | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        with os.fdopen(os.open(path, flags), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None
            raw = file.read(64)
    except OSError:
        return None
    return {f"{platform}:write\n".encode(): True, f"{platform}:read\n".encode(): False}.get(raw)


def configured_url_hostname(host: str) -> str | None:
    """Extract the hostname from a configured URL or host:port for identity comparison only."""
    target = host if "://" in host else f"//{host}"
    try:
        parsed = urlsplit(target)
        identity = parsed.hostname
    except ValueError:
        return None
    if not identity and parsed.path and "/" not in parsed.path:
        identity = parsed.path
    return identity.lower() if identity else None


def _vip_identity(host: str) -> str | None:
    return normalize_ssh_host(host) or _valid_host_identity(configured_url_hostname(host.strip()) or "")


def _required_hosts(system: SystemConfig) -> set[str | None]:
    ssh = system.ssh
    skip_api_host = system.truenas.platform == "quantastor" and bool(ssh.ha_enabled or ssh.ha_nodes)
    api_host = _vip_identity(system.truenas.host) if skip_api_host else None

    hosts: set[str | None] = set()
    primary = ssh.host.strip() if isinstance(ssh.host, str) else ""
    if primary and not (api_host and _vip_identity(primary) == api_host):
        hosts.add(normalize_ssh_host(primary))

    for raw in (*ssh.extra_hosts, *(node.host for node in ssh.ha_nodes)):
        text = raw.strip() if isinstance(raw, str) else ""
        if not text:
            continue
        hosts.add(normalize_ssh_host(text))
    return hosts


def write_capability(config: str, system: SystemConfig) -> PlatformCapability:
    ssh = system.ssh
    if not ssh.enabled:
        return PlatformCapability(label="SSH sudo writes", status="unsupported", summary="SSH is disabled for this system.")
    hosts = _required_hosts(system)
    grants = {_read(config, system, host) for host in hosts} if ssh.user else set()
    if grants == {True}:
        return PlatformCapability(label="SSH sudo writes", status="available", summary="Bootstrap installed write permissions.")
    if False in grants:
        return PlatformCapability(label="SSH sudo writes", status="unavailable", summary=f"Bootstrap installed read-only permissions. {ENABLE}")
    return PlatformCapability(label="SSH sudo writes", status="partial", summary=f"SSH sudo write permissions are unverified. {ENABLE}")
