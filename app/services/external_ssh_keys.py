"""Platform key names and paths. Admin reads only the public mount."""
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
_MANUAL_MAX_BYTES = 64 * 1024
_MANUAL_INVALID = "Cannot verify the selected SSH key file in Admin."
_NAME = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}")
_INVALID = "External SSH key unavailable or invalid. Refresh the key list and check the platform public keys."


def _legacy_platform_key(name: str, managed: Path, public: str, runtime: str) -> bool:
    # Managed keys live beside config.yaml in Admin and under /run/ssh in
    # the UI. An existing entry or an inconclusive lookup must win over a guess.
    if not _NAME.fullmatch(name) or name.endswith(".pub"):
        return False
    for path in (managed / name, Path("/run/ssh") / name):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        return False
    # Admin only knows the public mount. The UI need not mount it.
    if public:
        keys = ExternalSSHKeys(managed, PurePosixPath("/run/ssh"))
        return any(key["name"] == name for key in keys.entries([]))
    root = Path(runtime)
    if not root.is_absolute() or ".." in root.parts or not root.name:
        return False
    try:
        with _directory(root) as directory:
            return stat.S_ISREG(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode)
    except (ValueError, OSError):
        return False


def platform_key_binding(key_id: str | None, path: str, *, managed: Path | None = None) -> tuple[str | None, str]:
    """Map explicit paths; only infer legacy bindings for known, unambiguous keys."""
    runtime = os.getenv("KEY_LIBRARY_EXTERNAL_RUNTIME_DIR", "").strip()
    public = os.getenv("KEY_LIBRARY_EXTERNAL_DIR", "").strip()
    if not key_id and path and (runtime or public):
        candidate = PurePosixPath(path)
        if public and candidate.parent == PurePosixPath(public):
            key_id = candidate.name.removesuffix(".pub")
        elif runtime and candidate.parent == PurePosixPath(runtime):
            key_id = candidate.name
        elif (managed is not None and candidate.parent == PurePosixPath("/run/ssh")
              and _legacy_platform_key(candidate.name, managed, public, runtime)):
            key_id = candidate.name
    if not key_id:
        return None, path
    root = PurePosixPath(runtime)
    if (not root.is_absolute() or not root.name or ".." in root.parts
            or not _NAME.fullmatch(key_id) or key_id.endswith(".pub")):
        return key_id, ""  # Keep the failed binding, never the lower-priority path.
    return key_id, str(root / key_id)


@contextmanager
def _directory(path: Path) -> Iterator[int]:
    # Open each component relative to its pinned parent, including the mount itself.
    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        raise ValueError(_INVALID)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def open_platform_key(name: str) -> int:
    """Open the UI's private key relative to its pinned mount. Caller closes the fd."""
    _, path = platform_key_binding(name, "")
    if not path:
        raise ValueError(_INVALID)
    with _directory(Path(path).parent) as directory:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(_INVALID)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened):
                raise ValueError(_INVALID)
            return fd
        except BaseException:
            os.close(fd)
            raise


def _public_line(directory: int, filename: str) -> tuple[str, str]:
    info = os.stat(filename, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o444 or info.st_size > _MAX_BYTES:
        raise ValueError(_INVALID)
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    with os.fdopen(os.open(filename, flags, dir_fd=directory), "rb", buffering=4) as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened) or opened.st_size > _MAX_BYTES:
            raise ValueError(_INVALID)
        # Do not read a PEM/OpenSSH private body, even if named .pub.
        prefix = stream.read(4)
        if prefix not in (b"ssh-", b"ecds"):
            raise ValueError(_INVALID)
        # A buffered read retries short reads. Require a complete snapshot.
        raw = prefix + stream.read(_MAX_BYTES + 1 - len(prefix))
        if len(raw) != opened.st_size:
            raise ValueError(_INVALID)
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
    label = comment[0] if comment else ""
    return public, label if len(label) <= 256 and label.isascii() and label.isprintable() else ""


def _paths(path: str | PurePosixPath) -> set[Path]:
    # Check both the submitted spelling and symlink aliases. Normalize doubled
    # leading slashes, which Linux treats as a single root.
    return {Path("/" + value.lstrip("/")) for value in (
        str(Path(path).absolute()), os.path.abspath(path), os.path.realpath(path),
    )}


class ExternalSSHKeys:
    def __init__(self, key_dir: Path, runtime_dir: PurePosixPath) -> None:
        self.managed = (key_dir, runtime_dir)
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
        mounts = [self.public, self.runtime, *self.managed]
        for i in range(2):
            for other in mounts[i + 1:]:
                if any(a.is_relative_to(b) or b.is_relative_to(a) for a in _paths(mounts[i]) for b in _paths(other)):
                    warnings.append("Platform and managed SSH key directories must not overlap.")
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
                        if filename != name and name in files and _public_line(fd, name)[0] != public:
                            raise ValueError(_INVALID)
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

    def check_path(self, path: str | None, *, saving: bool = False) -> None:
        """Reserve both mounts from Admin login and the legacy private reader."""
        if not path or not (self.public or self.runtime):
            return
        roots = (self.public,) if saving else (self.public, self.runtime)
        candidates = _paths(path)
        if any(p.is_relative_to(root) for directory in roots if directory
               for root in _paths(directory) for p in candidates):
            if saving:
                raise ValueError("This is an Admin public key path. Select the platform key to save its UI path instead.")
            raise ValueError("Platform keys work only in the UI for SSH login. Use a password here. "
                             "For account setup, select the platform key from the list.")

    def read_manual(self, path: Path) -> bytes:
        """Recheck the actual open file before the legacy reader consumes it."""
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(_MANUAL_INVALID)
            flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
            with os.fdopen(os.open(path, flags), "rb") as stream:
                fd = stream.fileno()
                opened = os.fstat(fd)
                if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened):
                    raise ValueError(_MANUAL_INVALID)
                if self.public or self.runtime:
                    target = os.readlink(f"/proc/self/fd/{fd}")
                    if not os.path.isabs(target) or not os.path.samestat(opened, os.stat(target)):
                        raise ValueError(_MANUAL_INVALID)
                    self.check_path(target)
                content = stream.read(_MANUAL_MAX_BYTES + 1)
                if len(content) > _MANUAL_MAX_BYTES:
                    raise ValueError("The selected SSH key file exceeds 64 KiB.")
                return content
        except OSError:
            raise ValueError(_MANUAL_INVALID) from None

    def resolve(self, name: str | None, expected: str | None) -> tuple[str, str]:
        # Resolve only a validated name in the current directory snapshot. A
        # missing or changed selection must never fall through to a path read.
        if name and _NAME.fullmatch(name):
            for key in self.entries([]):
                if key["name"] == name:
                    if expected and expected != key["public_key"]:
                        raise ValueError("The platform key changed. Refresh the key list and verify its fingerprint.")
                    return key["public_key"], f"platform key {name}"
            raise ValueError(f"Platform SSH key '{name}' is unavailable. Check SSH Key Source and the platform public keys.")
        raise ValueError(_INVALID)
