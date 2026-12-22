"""One place to recognise and explain an unwritable data or history directory.

Docker creates a bind mount as root:root; the containers run as uid 10001, so
every write fails with EACCES until the host directory is chowned. The strings
here are what an operator reads, in the log and in the UI.
"""
from __future__ import annotations

import errno
import os
import sqlite3
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from app.compose_profiles import kubernetes_runtime

UNWRITABLE_ERRNOS = frozenset(
    {
        errno.EACCES,
        errno.EPERM,
        errno.EROFS,
    }
)

SAVE_DETAIL = "Could not save: the data folder is not writable by the app. See Troubleshooting."

# SQLite reports a read-only directory as a message with no errno, so the
# errno test alone misses exactly the startup failure this module explains.
# These messages may be permission failures; startup checks capacity for the
# ambiguous open failure. Locked and malformed databases keep their own error.
SQLITE_UNWRITABLE_MESSAGES = (
    "attempt to write a readonly database",
    "unable to open database file",
)

# The operator runs the repair on the Docker host, where the container paths
# do not exist. Compose binds these host sources, so name those instead.
CONTAINER_BIND_SOURCES = (
    ("/app/backup-status", "./backup-status"),
    ("/app/config", "./config"),
    ("/app/data", "./data"),
    ("/app/history", "./history"),
    ("/app/logs", "./logs"),
)


def host_repair_path(directory: Path | str) -> str:
    """Use the mounted path in Kubernetes and the bind source on a Docker host."""
    if kubernetes_runtime():
        return str(directory)
    text = Path(directory).as_posix()
    for container, host in CONTAINER_BIND_SOURCES:
        if text == container:
            return host
        if text.startswith(container + "/"):
            return host + text[len(container):]
    return str(directory)


def _running_identity() -> tuple[int | None, int | None]:
    geteuid = getattr(os, "geteuid", None)
    getegid = getattr(os, "getegid", None)
    return (
        geteuid() if callable(geteuid) else None,
        getegid() if callable(getegid) else None,
    )


def _ownership_and_remedy(path: Path, *, access: str, recursive: bool) -> str:
    """``(owner, running identity). Remedy`` for a path the app cannot use."""
    running_uid, running_gid = _running_identity()
    try:
        owner_uid: int | None = path.stat().st_uid
    except OSError:
        owner_uid = None

    owner = f"owned by uid {owner_uid}" if owner_uid is not None else "owner unknown"
    running = f"running as uid {running_uid}" if running_uid is not None else "running as this user"
    target = host_repair_path(path)
    if kubernetes_runtime():
        remedy = (
            f"Check the Kubernetes volume mount and pod security context for {access} access to {target}. "
            "Stop all writers before repairing ownership. Do not recursively change segmented history."
        )
    elif recursive:
        remedy = (
            f"On the Docker host, for {access} access to {target}, follow the guarded ownership procedure in "
            "Troubleshooting (wiki/Troubleshooting.md#a-non-root-container-gets-permission-denied). "
            "Stop every writer and keep them stopped during repair; "
            "do not recursively change segmented history."
        )
    elif running_uid is None or running_gid is None:
        remedy = f"On the Docker host, give the app user {access} access to {target}."
    else:
        remedy = f"On the Docker host run: sudo chown {running_uid}:{running_gid} {target}"
    return f"({owner}, {running}). {remedy}"


def describe_unwritable_directory(directory: Path | str) -> str:
    """Return the one line that tells an operator what to do about `directory`."""
    path = Path(directory)
    return f"Cannot write to {path} {_ownership_and_remedy(path, access='write', recursive=True)}"


def is_read_only_mount(path: Path | str) -> bool:
    """True when `path` sits on a filesystem mounted read-only (EROFS).

    An unknown mount state is False, so the caller keeps its ownership text.
    """
    statvfs = getattr(os, "statvfs", None)
    read_only_flag = getattr(os, "ST_RDONLY", 0)
    if statvfs is None or not read_only_flag:
        return False
    try:
        return bool(statvfs(path).f_flag & read_only_flag)
    except OSError:
        return False


AUTO_PIN_REMEDY = 'Admin can save new host keys with "Trust this host key" if it has write access.'


def describe_read_only_known_hosts_mount(path: Path, *, file_exists: bool, auto_pin: bool) -> str:
    """Name a read-only mount instead of an ownership problem (#1066)."""
    target = host_repair_path(path.parent)
    remedy = f"Mount {target} read-write to pin keys automatically."
    if file_exists:
        return (
            f"The known-hosts file {path} is on a read-only mount, so new host keys cannot be saved automatically. "
            f"Hosts are still checked against the keys already in it. {AUTO_PIN_REMEDY} {remedy}"
        )
    if not auto_pin:
        remedy = f"Before starting the UI, create an empty {path.name} in {target} or trust a host in Admin."
    return (
        f"The known-hosts folder {path.parent} is on a read-only mount and has no {path.name} file, "
        f"so SSH cannot verify host keys. {remedy}"
    )


def describe_capacity_failure(exc: BaseException, directory: Path | str) -> str | None:
    """Explain explicit capacity/quota faults or evidenced SQLite open failures."""
    quota_errno = getattr(errno, "EDQUOT", None)
    quota = quota_errno is not None and isinstance(exc, OSError) and exc.errno == quota_errno
    full = isinstance(exc, OSError) and (exc.errno == errno.ENOSPC or quota)
    if type(exc) is sqlite3.OperationalError:
        message = str(exc).strip().lower()
        full = message == "database or disk is full"
        if message == "unable to open database file":
            statvfs = getattr(os, "statvfs", None)
            if statvfs is None:
                return None
            try:
                space = statvfs(directory)
            except OSError:
                return None
            # Read-only filesystems can report zero available blocks/inodes
            # without being full (for example squashfs and iso9660).
            if getattr(space, "f_flag", 0) & getattr(os, "ST_RDONLY", 0):
                return None
            # Some filesystems do not report inode counts (f_files == 0).
            full = space.f_bavail == 0 or (space.f_files > 0 and space.f_favail == 0)
    if not full:
        return None
    cause = "the filesystem capacity or quota is exhausted" if quota else "the filesystem is full"
    quota_remedy = " and check the applicable quota" if quota else ""
    location = "In Kubernetes" if kubernetes_runtime() else "On the Docker host"
    return (
        f"Cannot write to {directory} because {cause}. "
        f"{location}, free space or inodes on the volume containing "
        f"{host_repair_path(directory)}{quota_remedy}."
    )


class StorageDirectoryUnwritable(RuntimeError):
    """A save failed because its directory is not writable by this process."""

    error_code = "storage_directory_unwritable"
    public_detail = SAVE_DETAIL

    def __init__(self, directory: Path | str) -> None:
        self.directory = Path(directory)
        self.operator_message = describe_unwritable_directory(self.directory)
        super().__init__(self.operator_message)


class StorageDirectoryCapacityExhausted(StorageDirectoryUnwritable):
    """An explicit capacity fault, handled by the existing save-refusal routes."""

    error_code = "data_directory_capacity_exhausted"
    public_detail = "Could not save: the data folder has insufficient capacity. See Troubleshooting."

    def __init__(self, directory: Path | str, operator_message: str) -> None:
        self.directory = Path(directory)
        self.operator_message = operator_message
        RuntimeError.__init__(self, operator_message)


def is_unwritable_error(exc: BaseException) -> bool:
    if isinstance(exc, OSError) and exc.errno in UNWRITABLE_ERRNOS:
        return True
    if type(exc) is sqlite3.OperationalError:
        return str(exc).strip().lower() in SQLITE_UNWRITABLE_MESSAGES
    return False


def unwritable_directory_error(
    exc: BaseException,
    directory: Path | str,
) -> StorageDirectoryUnwritable | None:
    """Translate a permission-shaped OSError into the named error, or return None."""
    if not is_unwritable_error(exc):
        return None
    return StorageDirectoryUnwritable(directory)


def probe_writable_directories(directories: Iterable[Path | str | None]) -> list[str]:
    """Create and delete a probe file in each directory; one operator line per refusal.

    Permission and explicit capacity failures are reported; anything else is
    left for the code that actually writes there to surface.
    Missing directories are created first, as the stores do on first write.
    """
    problems: list[str] = []
    seen: set[str] = set()
    for raw in directories:
        if not raw:
            continue
        directory = Path(raw)
        key = os.path.normcase(os.path.abspath(directory))
        if key in seen:
            continue
        seen.add(key)
        probe = directory / f".write-probe-{os.getpid()}-{uuid.uuid4().hex}"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(descriptor)
            probe.unlink()
        except OSError as exc:
            capacity_reason = describe_capacity_failure(exc, directory)
            if capacity_reason is not None:
                problems.append(capacity_reason)
            elif is_unwritable_error(exc):
                problems.append(describe_unwritable_directory(directory))
    return problems


@dataclass(frozen=True)
class KnownHostsFile:
    path: str
    auto_pin: bool
    derived: bool = False


def merge_known_hosts_files(files: Iterable[KnownHostsFile]) -> list[KnownHostsFile]:
    """Probe each path once. Any automatic writer needs the shared file writable."""
    merged: dict[str, KnownHostsFile] = {}
    for file in files:
        if not file or not file.path or not str(file.path).strip():
            continue
        key = os.path.normcase(os.path.abspath(file.path))
        if key not in merged or file.auto_pin:
            merged[key] = file
    return list(merged.values())


def probe_known_hosts_files(files: Iterable[KnownHostsFile]) -> list[str]:
    """Known-hosts problems the UI cannot operate through (health ``down``)."""

    return check_known_hosts_files(files)[0]


def probe_read_only_known_hosts_files(files: Iterable[KnownHostsFile]) -> list[str]:
    """Read-only files needed for automatic pinning (health ``degraded``)."""

    return check_known_hosts_files(files)[1]


def check_known_hosts_files(
    files: Iterable[KnownHostsFile],
) -> tuple[list[str], list[str]]:
    """Check known-hosts files; one operator line per finding.

    Returns ``(problems, read_only)``. Only operator-chosen files need folder
    checks here; the UI already probes the data folder. Existing paths must be readable
    regular files; only automatic pinning also requires write access.

    For configured paths a missing parent is reported rather than created:
    a configured path usually names a host bind mount, and
    creating the folder inside the container would pin keys where they vanish
    on the next restart. The app keeps running either way; SSH reports its own
    host-key errors until the path is fixed.
    """
    problems: list[str] = []
    read_only: list[str] = []
    for file in merge_known_hosts_files(files):
        path = Path(file.path)
        parent = path.parent
        try:
            parent_is_dir = parent.is_dir()
            # A dangling link is an invalid pin path, not a missing file we can create.
            file_exists = parent_is_dir and path.exists(follow_symlinks=False)
            if file.derived and not file_exists:
                continue
            if file_exists and not path.is_file():
                remedy = (
                    "Check the data folder and make sure known_hosts is a regular file."
                    if file.derived else "Check the bind mount and point ssh.known_hosts_path at a file."
                )
                problems.append(
                    f"The known-hosts path {path} is not a regular file, so SSH cannot verify host keys. {remedy}"
                )
                continue
        except OSError:
            if file.derived and not os.access(parent, os.X_OK):
                continue  # The directory probe reports inaccessible data folders.
            # A folder the app cannot enter: SSH cannot read the file either.
            problems.append(
                f"Cannot open the known-hosts folder {parent}, so SSH cannot verify host keys "
                f"{_ownership_and_remedy(parent, access='read', recursive=True)}"
            )
            continue
        if not parent_is_dir:
            problems.append(
                f"The known-hosts file {path} is set in ssh.known_hosts_path, but its folder {parent} "
                "does not exist. Create or mount that folder, or remove the setting to use the "
                "data folder's known_hosts."
            )
            continue
        if file_exists and not os.access(path, os.R_OK):
            # Strict host-key checking loads this file; unreadable means SSH fails.
            problems.append(
                f"The known-hosts file {path} is not readable by the app, so SSH cannot verify "
                f"host keys {_ownership_and_remedy(path, access='read', recursive=False)}"
            )
            continue
        if file_exists and not file.auto_pin:
            continue
        target = path if file_exists else parent
        if not os.access(target, os.W_OK):
            if is_read_only_mount(target):
                # #1066: uid 0 cannot write a file uid 0 owns on a read-only
                # bind; the ownership text would contradict itself.
                (read_only if file_exists else problems).append(
                    describe_read_only_known_hosts_mount(path, file_exists=file_exists, auto_pin=file.auto_pin)
                )
            elif target == parent:
                problems.append(describe_unwritable_directory(parent))
            else:
                read_only.append(
                    f"The known-hosts file {path} is not writable by the app, so new host keys "
                    f"cannot be saved automatically. {AUTO_PIN_REMEDY} "
                    f"For automatic pinning, give the UI write access to {path} "
                    f"{_ownership_and_remedy(path, access='write', recursive=False)}"
                )
    return problems, read_only
