from __future__ import annotations

import base64
import errno
import hashlib
import os
import re
import stat
import threading
from pathlib import Path, PurePosixPath
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from app.config import Settings
from app.services.atomic_write import write_atomically
from app.services.external_ssh_keys import ExternalSSHKeys

_KEY_WRITE_LOCK = threading.Lock()


def configured_key_paths(settings: Settings) -> tuple[str, ...]:
    paths = (settings.ssh.key_path, *(system.ssh.key_path for system in settings.systems))
    return tuple(dict.fromkeys(path for path in paths if path))


def configured_platform_keys(settings: Settings) -> tuple[tuple[str, str, str], ...]:
    return tuple((system.id, system.ssh.key_id, system.ssh.key_path)
                 for system in settings.systems if system.ssh.key_id)


def private_key_warnings(
    paths: tuple[str, ...], platform_keys: tuple[tuple[str, str, str], ...] = (),
) -> list[str]:
    """Never open a key or follow its final symlink. Only the UI checks platform mounts."""
    warnings = []
    present = set()
    for path in paths:
        label = f"SSH private key {path!r}"
        try:
            info = Path(path).lstat()
            present.add(path)
        except FileNotFoundError:
            # The default key path can be unused (SSH off or password-only).
            continue
        except (OSError, ValueError):
            warnings.append(f"{label}: cannot check permissions. Check the path and directory access.")
            continue
        remedy = "Use chmod 600 for owner-only access or chmod 640 with the application group (APP_GID)."
        if not stat.S_ISREG(info.st_mode):
            reason = "is a symlink" if stat.S_ISLNK(info.st_mode) else "is not a regular file"
            warnings.append(f"{label} {reason}. Configure a regular private key file instead. {remedy}")
            continue
        try:
            # Both services use the UI identity, even when admin runs as root.
            uid = int(os.getenv("APP_UID") or "10001")
            gid = int(os.getenv("APP_GID") or "10001")
        except ValueError:
            warnings.append(f"{label}: cannot check ownership. Set APP_UID and APP_GID to numeric IDs.")
            continue
        if (info.st_uid not in (0, uid) or info.st_mode & (stat.S_IRWXO | stat.S_IWGRP)
                or (info.st_mode & stat.S_IRGRP and info.st_gid != gid)):
            warnings.append(f"{label} has unsafe ownership or permissions. Set the owner to root or APP_UID. {remedy}")
    for system, name, path in platform_keys:
        if path not in present:
            warnings.append(f"System {system}: platform SSH key {name!r} is unavailable. Check ssh.key_id and the UI mount.")
    return warnings


def list_keys_with_warnings(manager: SSHKeyManager, settings: Settings) -> tuple[list[dict[str, Any]], list[str]]:
    # A configured key need not be in the picker directory or parseable.
    platform_paths = {path for _, _, path in configured_platform_keys(settings)}
    warnings = private_key_warnings(tuple(p for p in configured_key_paths(settings) if p not in platform_paths))
    keys = manager.list_keys(warnings=warnings)
    for key in keys:
        if key.get("source") == "external":
            key["used_by"] = [system.id for system in settings.systems
                              if system.ssh.key_id == key["name"] or (
                                  not system.ssh.key_id and "key_path" in system.ssh.model_fields_set
                                  and system.ssh.key_path == key["runtime_private_path"])]
    return keys, warnings


class SSHKeyManager:
    def __init__(self, config_path: str, runtime_dir: str = "/run/ssh") -> None:
        self.config_path = Path(config_path)
        self.key_dir = self.config_path.parent / "ssh"
        self.runtime_dir = PurePosixPath(runtime_dir)
        self.external = ExternalSSHKeys(self.key_dir, self.runtime_dir)

    def list_keys(self, *, warnings: list[str] | None = None) -> list[dict[str, Any]]:
        keys: list[dict[str, Any]] = []
        # Listing also runs on read-only installs with no managed directory.
        try:
            paths = sorted(self.key_dir.iterdir(), key=lambda item: item.name.lower())
        except FileNotFoundError:
            paths = []
        for path in paths:
            if not self._is_private_key_candidate(path):
                continue
            try:
                keys.append(self._describe_private_key(path))
            except (ValueError, FileNotFoundError, PermissionError):
                continue
            except OSError as exc:
                if exc.errno != errno.ELOOP:  # Replaced by a symlink during listing.
                    raise
        for key in self.external.entries(warnings if warnings is not None else []):
            key["fingerprint"] = self.fingerprint(key["public_key"])
            keys.append(key)
        return keys

    def generate_keypair(self, name: str) -> dict[str, Any]:
        normalized_name = self._normalize_key_name(name)
        if not normalized_name:
            raise ValueError("A key name is required.")
        if any(key["name"].lower() == normalized_name for key in self.external.entries([])):
            raise ValueError("Platform-provided SSH keys are read-only. Choose another name or update the platform.")

        private_key = ed25519.Ed25519PrivateKey.generate()
        private_bytes = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.OpenSSH,
            encryption_algorithm=serialization.NoEncryption(),
        )
        public_text = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.OpenSSH,
            format=serialization.PublicFormat.OpenSSH,
        ).decode("ascii")

        self.key_dir.mkdir(parents=True, exist_ok=True)
        private_path = self.key_dir / normalized_name
        public_path = Path(f"{private_path}.pub")
        with _KEY_WRITE_LOCK:
            if private_path.exists() or public_path.exists():
                raise ValueError(f"An SSH key named '{normalized_name}' already exists.")
            # The private key is created group-readable for the app group and never
            # broader: it does not pass through the umask default on the way in.
            self._write_bytes_atomic(private_path, private_bytes, mode=0o640)
            try:
                self._write_bytes_atomic(
                    public_path,
                    f"{public_text} truenas-jbod-ui:{normalized_name}\n".encode("utf-8"),
                    mode=0o644,
                )
            except BaseException:
                private_path.unlink(missing_ok=True)
                raise
        return self._describe_private_key(private_path)

    @staticmethod
    def _normalize_key_name(name: str) -> str:
        normalized = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(name or "").strip()).strip(".-_")
        return normalized[:128].lower()

    @staticmethod
    def _is_private_key_candidate(path: Path) -> bool:
        name = path.name
        if name.startswith("."):
            return False
        if name.endswith((".pub", ".tmp", ".bak", ".old")):
            return False
        if name in {"authorized_keys", "known_hosts"}:
            return False
        return True

    def _describe_private_key(self, path: Path) -> dict[str, Any]:
        # Verify the opened file too: a directory entry may change during listing.
        entry = path.lstat()
        if not stat.S_ISREG(entry.st_mode):
            raise ValueError("File is not a regular private key.")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as handle:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(entry, opened):
                raise ValueError("File is not a regular private key.")
            private_key = self._load_private_key(handle.read())
        public_text = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.OpenSSH,
            format=serialization.PublicFormat.OpenSSH,
        ).decode("ascii")
        public_path = Path(f"{path}.pub")
        runtime_public_path = self.runtime_dir / public_path.name
        return {
            "name": path.name,
            "algorithm": public_text.split(" ", 1)[0],
            "private_path": str(path),
            "public_path": str(public_path) if public_path.exists() else None,
            "runtime_private_path": str(self.runtime_dir / path.name),
            "runtime_public_path": str(runtime_public_path) if public_path.exists() else None,
            "public_key": public_text,
            "fingerprint": self.fingerprint(public_text),
        }

    @staticmethod
    def _load_private_key(payload: bytes):
        for loader in (
            serialization.load_ssh_private_key,
            serialization.load_pem_private_key,
        ):
            try:
                return loader(payload, password=None)
            except (TypeError, ValueError):
                continue
        raise ValueError("File is not a supported private key.")

    @staticmethod
    def fingerprint(public_text: str) -> str:
        parts = public_text.strip().split()
        if len(parts) < 2:
            raise ValueError("SSH public key payload is malformed.")
        key_blob = base64.b64decode(parts[1].encode("ascii"))
        digest = hashlib.sha256(key_blob).digest()
        return f"SHA256:{base64.b64encode(digest).decode('ascii').rstrip('=')}"

    @staticmethod
    def _write_bytes_atomic(path: Path, content: bytes, *, mode: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomically(path, lambda handle: handle.write(content), binary=True, mode=mode)
