"""Admin's read-only view of platform-provided public keys. Never open the UI mount."""
from __future__ import annotations

import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization

_MAX_BYTES = 16384
_NAME = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}")
_INVALID = "External SSH key unavailable or invalid. Refresh the key list and check the platform public keys."


@contextmanager
def _directory(path: Path) -> Iterator[int]:
    # Open each component relative to its pinned parent, including the mount itself.
    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        raise ValueError(_INVALID)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _public_line(directory: int, filename: str) -> tuple[str, str]:
    info = os.stat(filename, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
        raise ValueError(_INVALID)
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    with os.fdopen(os.open(filename, flags, dir_fd=directory), "rb", buffering=0) as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened) or opened.st_size > _MAX_BYTES:
            raise ValueError(_INVALID)
        # Do not read a PEM/OpenSSH private body, even if named .pub.
        prefix = stream.read(4)
        if prefix not in (b"ssh-", b"ecds"):
            raise ValueError(_INVALID)
        raw = prefix + stream.read(_MAX_BYTES + 1 - len(prefix))
    line = raw.decode("utf-8").removesuffix("\n").removesuffix("\r")
    if len(raw) > _MAX_BYTES or not line.replace("\t", " ").isprintable() or re.search(
        r"private[\s_-]*key|-----BEGIN|openssh-key-v1|b3BlbnNzaC1rZXktdjE", line, re.I
    ):
        raise ValueError(_INVALID)
    algorithm, encoded, *comment = line.split(maxsplit=2)
    public = f"{algorithm} {encoded}"
    key = serialization.load_ssh_public_key(public.encode("ascii"))
    # Reject padding junk, certificates and extra data accepted by permissive decoders.
    if key.public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH) != public.encode("ascii"):
        raise ValueError(_INVALID)
    return public, comment[0] if comment else ""


class ExternalSSHKeys:
    def __init__(self) -> None:
        public = os.getenv("KEY_LIBRARY_EXTERNAL_DIR", "").strip()
        runtime = os.getenv("KEY_LIBRARY_EXTERNAL_RUNTIME_DIR", "").strip()
        self.public = Path(public) if public else None
        self.runtime = PurePosixPath(runtime) if runtime else None

    def entries(self, warnings: list[str]) -> list[dict[str, Any]]:
        if not self.public and not self.runtime:
            return []
        if not self.public or not self.runtime or any(
            not path.is_absolute() or ".." in path.parts or not path.name for path in (self.public, self.runtime)
        ):
            warnings.append("Set both KEY_LIBRARY_EXTERNAL_DIR and KEY_LIBRARY_EXTERNAL_RUNTIME_DIR to absolute directories.")
            return []
        keys = []
        try:
            with _directory(self.public) as fd:
                files = set(os.listdir(fd))
                for name in sorted({f.removesuffix(".pub") for f in files}):
                    filename = f"{name}.pub" if f"{name}.pub" in files else name
                    try:
                        if not _NAME.fullmatch(name) or name.endswith(".pub"):
                            raise ValueError(_INVALID)
                        public, comment = _public_line(fd, filename)
                    except (OSError, ValueError, UnsupportedAlgorithm):
                        warnings.append("Skipped an unsafe or invalid platform SSH public key. Check the public directory.")
                        continue
                    keys.append({
                        "name": name, "source": "external", "read_only": True,
                        "algorithm": public.split()[0], "public_key": public, "comment": comment,
                        "public_path": str(self.public / filename), "admin_key_path": str(self.public / name),
                        "runtime_private_path": str(self.runtime / name),
                    })
        except (OSError, ValueError):
            warnings.append("Cannot read the platform SSH public key directory. Check KEY_LIBRARY_EXTERNAL_DIR.")
        return keys

    def resolve(self, path: str, expected: str | None) -> tuple[str, str] | None:
        # Never fall through to the legacy private-key reader for this mount,
        # even after a key has disappeared or been replaced since selection.
        if not self.public or not Path(os.path.abspath(path)).is_relative_to(self.public):
            return None
        for key in self.entries([]):
            if path in (key["admin_key_path"], key["public_path"]):
                if expected and expected != key["public_key"]:
                    raise ValueError("The platform key changed. Refresh the key list and verify its fingerprint.")
                return key["public_key"], f"platform key {key['name']}"
        raise ValueError(_INVALID)
