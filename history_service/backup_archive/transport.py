"""Remote archive targets for finished backup files.

Adapted from switch-explorer's ``app/services/config_backup_archive.py`` (at
``816ef86``): the same six providers (filesystem, FTP/FTPS, SFTP via paramiko,
SMB via the smbprotocol direct client, NFS via a job-scoped mount, and S3 via
boto3), refactored to the shared ``ArchiveTarget`` interface and with the
defects found in review fixed (see #573 and gcs8/switch-explorer#179):

* NFS mounts on ``mkdtemp()`` and the mount point is only ``rmdir``'d after a
  confirmed unmount (retry, then ``umount -l``). Nothing here ever removes a
  directory tree, so a failed unmount cannot delete files on the export.
* SFTP verifies the server host key against a known_hosts file; an unknown key
  fails unless trust-on-first-use is explicitly enabled for that target.
* Uploads go to ``<name>.partial``, are verified, and are then renamed into
  place (S3: a single put or multipart upload, then verify).
* Every upload is streamed from disk and checked: size plus SHA-256 read back
  where the protocol allows it (S3: stored SHA-256 metadata plus ETag, or a
  streamed re-GET). FTP checks the remote size only; its SHA-256 is the hash of
  the bytes sent, and ``StoredObject.upload_check`` is ``"size"`` so callers
  never describe it as a content readback (#722).
* Object names are validated and every target stays below its app-owned root.
* Credentials come from private ``*_file`` secret files only.
* "Ensure directory" loops only tolerate "already exists" and then confirm the
  path really is a directory.

Pruning is intentionally absent: the lifecycle module decides what to delete
from its catalog and calls ``delete()`` by exact name.

The backup scheduler sidecar (``history_service/backup_scheduler``) ships
archives through it; ``get`` streams a remote copy back for download/restore.
"""

from __future__ import annotations

import errno
import ftplib
import hashlib
import io
import logging
import os
import posixpath
import re
import shutil
import socket
import ssl
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO, Protocol, runtime_checkable

import paramiko

from history_service.backup_archive.errors import SMB_REPLY_SECURITY_DETAIL, describe_error, is_smb_reply_security_error
from history_service.backup_archive.settings import (
    ArchiveConfigError,
    ArchiveTargetSettings,
    filesystem_roots_overlap,
    normalized_root_parts,
    read_secret_file,
)

logger = logging.getLogger(__name__)

CHUNK_SIZE = 1024 * 1024
PARTIAL_SUFFIX = ".partial"
MAX_LISTING_LINES = 100_000  # Of one FTP folder. ftplib keeps all of them before it returns the first.
MAX_LISTING_SECONDS = 600
MAX_NAME_LENGTH = 1024
MAX_NAME_DEPTH = 8
S3_MULTIPART_THRESHOLD = 64 * 1024 * 1024
S3_MULTIPART_CHUNKSIZE = 64 * 1024 * 1024
SFTP_PREFETCH_MAX_REQUESTS = 64
NFS_UMOUNT_ATTEMPTS = 3
NFS_UMOUNT_RETRY_DELAY_SECONDS = 2.0
MOUNT_COMMAND_TIMEOUT_SECONDS = 45
PROBE_CONTENT = b"truenas-jbod-ui archive destination test\n"

_NAME_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,254}$")


class ArchiveTransportError(RuntimeError):
    """A transfer or remote operation failed."""


class ArchiveVerificationError(ArchiveTransportError):
    """The readback check did not match what was sent."""


class ArchiveDownloadTooLargeError(ArchiveVerificationError):
    """A download grew past the catalogued size, so it cannot match the catalogue."""


class NfsUnmountError(ArchiveTransportError):
    """The NFS export could not be confirmed unmounted; the mount point was left in place."""


class DependencyMissingError(ArchiveTransportError):
    """An optional client library for this provider is not installed."""


@dataclass(frozen=True, slots=True)
class RemoteObject:
    name: str
    size: int
    modified: datetime | None


@dataclass(frozen=True, slots=True)
class StoredObject:
    name: str
    size: int
    sha256: str
    verified: bool
    # How ``verified`` was established at upload (#722): "readback" means the
    # stored content was read back and hashed; "provider_checksum" means the
    # provider's own checksum (an S3 ETag) matched the bytes sent and nothing
    # was read back (#1202); "size" means only the remote size was compared.
    # In the last two ``sha256`` is the hash of the bytes sent. An explicit
    # verify always downloads and checks size and SHA-256.
    upload_check: str = "readback"


class ArchivePublicationUncertainError(ArchiveTransportError):
    """The object is visible, but its directory entry may not be durable."""

    def __init__(self, stored: StoredObject) -> None:
        super().__init__("Archive object was published, but directory durability could not be confirmed.")
        self.stored = stored


@dataclass(frozen=True, slots=True)
class DescriptorDownloadDestination:
    """One new file created relative to a directory descriptor."""

    directory: int
    name: str


DownloadDestination = Path | DescriptorDownloadDestination


@runtime_checkable
class ArchiveTarget(Protocol):
    provider: str

    @property
    def transport_encrypted(self) -> bool: ...

    def put(self, local_path: Path, name: str) -> StoredObject: ...

    def list(self, prefix: str = "") -> list[RemoteObject]: ...

    def delete(self, name: str) -> bool | None: ...

    def get(self, name: str, local_path: DownloadDestination, *, limit: int | None = None) -> tuple[int, str]: ...

    def test(self) -> dict[str, Any]: ...


# --------------------------------------------------------------------------
# Names and local streaming helpers
# --------------------------------------------------------------------------


def validate_object_name(name: str) -> tuple[str, ...]:
    """Return the '/'-separated segments of a safe relative object name.

    Rejects absolute names, backslashes, '.', '..', empty segments, control or
    unusual characters, and names ending in the reserved '.partial' suffix.
    """

    if not isinstance(name, str) or not name:
        raise ValueError("Archive object name is required.")
    if len(name) > MAX_NAME_LENGTH:
        raise ValueError("Archive object name is too long.")
    if name.startswith("/") or "\\" in name or "\x00" in name:
        raise ValueError("Archive object name must be a relative '/'-separated path.")
    parts = tuple(name.split("/"))
    if len(parts) > MAX_NAME_DEPTH:
        raise ValueError("Archive object name is nested too deeply.")
    for part in parts:
        if part in {"", ".", ".."}:
            raise ValueError("Archive object name must not contain empty, '.', or '..' segments.")
        if not _NAME_SEGMENT_RE.match(part):
            raise ValueError(f"Archive object name segment is not allowed: {part!r}")
    if name.endswith(PARTIAL_SUFFIX):
        raise ValueError("Archive object names must not end in the reserved '.partial' suffix.")
    return parts


def _validate_prefix(prefix: str) -> str:
    if not prefix:
        return ""
    trimmed = prefix[:-1] if prefix.endswith("/") else prefix
    validate_object_name(trimmed)
    return prefix


# The storage behind a folder went away; this is not an answer about one file.
_STORAGE_GONE_ERRNOS = frozenset(
    {
        errno.EIO, errno.ESTALE, errno.ENODEV, errno.ENXIO, errno.ENOTCONN, errno.ESHUTDOWN,
        errno.EHOSTDOWN, errno.EHOSTUNREACH, errno.ENETDOWN, errno.ENETUNREACH,
    }
)


def _is_listable_name(name: str) -> bool:
    try:
        validate_object_name(name)
    except ValueError:
        return False
    return True


@contextmanager
def _open_local_source(local_path: Path, *, directory: int | None = None) -> Iterator[tuple[BinaryIO, int]]:
    # O_NONBLOCK: a FIFO in place of the source (an upload file, or a kept copy
    # on a filesystem/NFS target read back by grooming) must not block the open
    # before the regular-file check refuses it (#1188). A regular file is put
    # back into blocking mode, so its reads are unchanged.
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        descriptor = os.open(Path(local_path), flags, dir_fd=directory)
    except OSError as exc:
        raise ArchiveTransportError("Archive source must be a readable regular file.") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise ArchiveTransportError("Archive source must be a readable regular file.")
        if getattr(os, "O_NONBLOCK", 0):
            os.set_blocking(descriptor, True)
    except BaseException:
        os.close(descriptor)
        raise
    handle = os.fdopen(descriptor, "rb")
    try:
        yield handle, metadata.st_size
    finally:
        handle.close()


class _HashingReader(io.RawIOBase):
    """File-like wrapper that hashes (and counts) bytes as a client library reads them."""

    def __init__(self, source: BinaryIO) -> None:
        super().__init__()
        self._source = source
        self.sha256 = hashlib.sha256()
        self.size = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        chunk = self._source.read(size if size is not None and size >= 0 else CHUNK_SIZE)
        if chunk:
            self.sha256.update(chunk)
            self.size += len(chunk)
        return chunk

    def readinto(self, buffer: Any) -> int:
        chunk = self.read(len(buffer))
        buffer[: len(chunk)] = chunk
        return len(chunk)


def _copy_stream(source: Any, write: Callable[[bytes], Any], limit: int | None = None) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    while True:
        chunk = source.read(CHUNK_SIZE)
        if not chunk:
            break
        size += len(chunk)
        _check_download_limit(size, limit)
        write(chunk)
        digest.update(chunk)
    return size, digest.hexdigest()


def _check_download_limit(size: int, limit: int | None) -> None:
    if limit is not None and size > limit:
        raise ArchiveDownloadTooLargeError("Archive download is larger than expected; stopped before the catalogue check.")


def _hash_stream(source: Any, expected_size: int | None = None) -> tuple[int, str]:
    size = 0

    def check_size(chunk: bytes) -> None:
        nonlocal size
        size += len(chunk)
        if expected_size is not None and size > expected_size:
            # _copy_stream reads fixed-size chunks: at most one excess chunk
            # is consumed, never the remainder of an oversized response.
            raise ArchiveVerificationError("Archive readback is larger than the bytes sent.")

    return _copy_stream(source, check_size)


def _check_readback(label: str, expected_size: int, expected_sha: str, size: int, sha: str | None) -> None:
    if size != expected_size:
        raise ArchiveVerificationError(
            f"{label} readback size mismatch: sent {expected_size} bytes, found {size}."
        )
    if sha is not None and sha != expected_sha:
        raise ArchiveVerificationError(f"{label} readback SHA-256 does not match the bytes sent.")


@contextmanager
def _download_destination(local_path: DownloadDestination) -> Iterator[BinaryIO]:
    """Create one private destination exclusively; remove it on failure."""

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    if isinstance(local_path, DescriptorDownloadDestination):
        if local_path.name in {"", ".", ".."} or "/" in local_path.name or "\\" in local_path.name:
            raise ValueError("A descriptor-relative download destination must be one file name.")
        descriptor = os.open(
            local_path.name,
            flags,
            0o600,
            dir_fd=local_path.directory,
        )

        def remove() -> None:
            os.unlink(local_path.name, dir_fd=local_path.directory)

    else:
        path = Path(local_path)
        descriptor = os.open(path, flags, 0o600)

        def remove() -> None:
            os.unlink(path)

    try:
        with os.fdopen(descriptor, "wb") as handle:
            yield handle
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            remove()
        except FileNotFoundError:
            pass
        raise


def _probe_name() -> str:
    return f"archive-probe-{uuid.uuid4().hex}.tmp"


class _TargetBase:
    provider = ""

    @property
    def transport_encrypted(self) -> bool:
        return False

    def put(self, local_path: Path, name: str) -> StoredObject:  # pragma: no cover - abstract
        raise NotImplementedError

    def delete(self, name: str) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    def get(self, name: str, local_path: DownloadDestination, *, limit: int | None = None) -> tuple[int, str]:  # pragma: no cover - abstract
        """Stream object ``name`` into a new private file; return (size, sha256).

        With ``limit``, fail once more than ``limit`` bytes arrive.
        """
        raise NotImplementedError

    def test(self) -> dict[str, Any]:
        """Write, verify, and delete a small probe object below the target root."""

        started = time.monotonic()
        probe = _probe_name()
        try:
            with tempfile.TemporaryDirectory(prefix="archive-probe-") as scratch:
                local = Path(scratch) / "probe"
                local.write_bytes(PROBE_CONTENT)
                stored = self.put(local, probe)
            try:
                self.delete(probe)
            except Exception as exc:  # report the failed cleanup, do not mask it
                raise ArchiveTransportError(f"Probe written but could not be deleted: {describe_error(exc)}") from exc
            upload_check = stored.upload_check
            detail = f"{self.provider} archive destination is writable"
            if not stored.verified:
                detail += "; readback could not confirm the content."
            elif upload_check == "size":
                # #722: no content was read back; say exactly what was checked.
                detail += (
                    "; the remote size matched and SHA-256 was computed on the bytes sent"
                    " (the content was not read back)."
                )
            elif upload_check == "provider_checksum":
                detail += "; the provider's checksum matched the bytes sent (the content was not read back)."
            else:
                detail += " and readback matched."
            ok = True
        except Exception as exc:  # the probe reports any failure instead of raising
            ok = False
            upload_check = None
            detail = describe_error(exc)
        return {
            "ok": ok,
            "detail": detail,
            "duration_ms": round((time.monotonic() - started) * 1000),
            "provider": self.provider,
            "transport_encrypted": self.transport_encrypted,
            "upload_check": upload_check,
        }


# --------------------------------------------------------------------------
# Filesystem (also used for NFS once mounted)
# --------------------------------------------------------------------------


class LocalDirectoryTarget(_TargetBase):
    """A directory on a local or already-mounted filesystem."""

    def __init__(
        self,
        root: Path,
        *,
        provider: str = "filesystem",
        confine_to: Path | None = None,
        encrypted: bool = True,
        local_archive_root: Path | None = None,
    ) -> None:
        self.provider = provider
        self._encrypted = encrypted
        self._root = Path(root)
        self._confine_to = Path(confine_to) if confine_to is not None else None
        self._local_archive_root = Path(local_archive_root) if local_archive_root is not None else None
        self._root_real: Path | None = None
        self._read_files: dict[str, os.stat_result] = {}
        # The scheduler supplies policy-wide identity admission. It must run at
        # each mutation, including when lifecycle reuses an already-open target.
        self.before_mutation: Callable[[], None] = lambda: None

    @property
    def transport_encrypted(self) -> bool:
        # A local directory never crosses the network; NFS reports its mount security.
        return self._encrypted

    def _check_overlap(self, root_abs: Path) -> None:
        if self._local_archive_root is not None:
            try:
                overlaps_local = filesystem_roots_overlap(self._local_archive_root, root_abs)
            except ArchiveConfigError as exc:
                raise ArchiveTransportError(str(exc)) from exc
            if overlaps_local:
                raise ArchiveTransportError(
                    "Filesystem archive target must not overlap the local archive root."
                )

    def _ensure_root(self) -> Path:
        if self._root_real is not None:
            return self._root_real
        root_abs = self._root.absolute()
        self._check_overlap(root_abs)
        if self._confine_to is not None:
            base = Path(os.path.realpath(self._confine_to))
            try:
                base_meta = os.lstat(base)
            except OSError as exc:
                raise ArchiveTransportError("Archive root resolves outside its mount.") from exc
            if not stat.S_ISDIR(base_meta.st_mode):
                raise ArchiveTransportError("Archive root resolves outside its mount.")
            confine_abs = self._confine_to.absolute()
            relative: Path | None = None
            for anchor in (confine_abs, base):
                try:
                    relative = root_abs.relative_to(anchor)
                    break
                except ValueError:
                    continue
            if relative is None or ".." in relative.parts:
                raise ArchiveTransportError("Archive root resolves outside its mount.")
            current = base
            for part in relative.parts:
                current = current / part
                try:
                    metadata = os.lstat(current)
                except FileNotFoundError:
                    with suppress(FileExistsError):
                        os.mkdir(current, 0o750)
                    metadata = os.lstat(current)
                except OSError as exc:
                    raise ArchiveTransportError("Archive root could not be inspected.") from exc
                if stat.S_ISLNK(metadata.st_mode):
                    raise ArchiveTransportError("Archive root resolves outside its mount.")
                if not stat.S_ISDIR(metadata.st_mode):
                    raise ArchiveTransportError("Archive root is not a directory.")
            real = Path(os.path.realpath(current))
            if real != base and base not in real.parents:
                raise ArchiveTransportError("Archive root resolves outside its mount.")
        else:
            missing = []
            current = root_abs
            while not current.exists() and current != current.parent:
                missing.append(current)
                current = current.parent
            for directory in reversed(missing):
                try:
                    os.mkdir(directory, 0o750)
                except FileExistsError as exc:
                    if not directory.is_dir():
                        raise ArchiveTransportError("Archive root is not a directory.") from exc
            if not self._root.is_dir():
                raise ArchiveTransportError("Archive root is not a directory.")
            real = Path(os.path.realpath(self._root))

        self._check_overlap(real)
        self._root_real = real
        return real

    @contextmanager
    def _folder(self, parents: tuple[str, ...] = (), *, create: bool = False) -> Iterator[tuple[int, os.stat_result]]:
        root = self._ensure_root()
        flags = os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_PATH", os.O_RDONLY)
        fd = os.open(root.anchor, flags)
        try:
            try:
                # A real open of the last component activates an idle automount.
                for index, part in enumerate(root.parts[1:], 1):
                    mode = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW if index == len(root.parts) - 1 else flags
                    child = os.open(part, mode, dir_fd=fd)
                    os.close(fd)
                    fd = child
                identity = os.fstat(fd)
                if root != self._root.absolute() and Path(os.path.realpath(self._root)) != root:
                    raise ArchiveTransportError("The backup folder changed. Try again when it is available.")
            except OSError as exc:
                raise ArchiveTransportError("The backup folder is unavailable. Try again when it is back.") from exc
            for part in parents:
                if create:
                    with suppress(FileExistsError):
                        os.mkdir(part, 0o750, dir_fd=fd)
                try:
                    child = os.open(part, flags, dir_fd=fd)
                except NotADirectoryError as exc:
                    raise ArchiveTransportError("Archive object parent is not a plain directory.") from exc
                os.close(fd)
                fd = child
            yield fd, identity
        finally:
            os.close(fd)

    def _recheck(self, parents: tuple[str, ...], parent: int, identity: os.stat_result) -> None:
        try:
            with self._folder(parents) as (current, root):
                if os.path.samestat(root, identity) and os.path.sameopenfile(current, parent):
                    return
        except OSError as exc:
            raise ArchiveTransportError("The backup folder is unavailable. Try again when it is back.") from exc
        raise ArchiveTransportError("The backup folder changed. Try again when it is available.")

    def put(self, local_path: Path, name: str) -> StoredObject:
        self.before_mutation()
        parts = validate_object_name(name)
        with self._folder(parts[:-1], create=True) as (parent, identity):
            return self._publish(local_path, name, parent, identity)

    def _publish(self, local_path: Path, name: str, parent: int, identity: os.stat_result) -> StoredObject:
        final = self._ensure_root() / name
        partial = final.name + PARTIAL_SUFFIX
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_TRUNC
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        with _open_local_source(local_path) as (source, _size):
            descriptor = os.open(partial, flags, 0o600, dir_fd=parent)
            try:
                with os.fdopen(descriptor, "wb") as target:
                    size, sha = _copy_stream(source, target.write)
                    target.flush()
                    os.fsync(target.fileno())
                with open(partial, "rb", opener=lambda p, f: os.open(
                    p, f | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent,
                )) as readback:
                    back_size, back_sha = _hash_stream(readback, expected_size=size)
                _check_readback(self.provider, size, sha, back_size, back_sha)
                self.before_mutation()
                self._recheck(validate_object_name(name)[:-1], parent, identity)
                os.replace(partial, final.name, src_dir_fd=parent, dst_dir_fd=parent)
            except BaseException:
                try:
                    os.unlink(partial, dir_fd=parent)
                except FileNotFoundError:
                    pass
                raise
        stored = StoredObject(name=name, size=size, sha256=sha, verified=False)
        try:
            # Existence is not durability evidence: a previous job/target may
            # have left this hierarchy after a rejected or uncertain upload.
            # Re-establish every containing-directory barrier for each put,
            # from the filesystem root (or confined mount) through the leaf.
            boundary = Path(os.path.realpath(self._confine_to)) if self._confine_to is not None else Path(final.anchor)
            for directory in (*reversed(final.parent.parents), final.parent):
                if directory == boundary or boundary in directory.parents:
                    self._fsync_dir(directory)
        except OSError as exc:
            raise ArchivePublicationUncertainError(stored) from exc
        return StoredObject(name=name, size=size, sha256=sha, verified=True)

    @staticmethod
    def _fsync_dir(path: Path) -> None:
        # Content verification does not establish directory-entry durability.
        # There is no weaker-barrier mode: unsupported barriers also refuse
        # success, leaving the published bytes in place for operator inspection.
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def list(self, prefix: str = "") -> list[RemoteObject]:
        prefix = _validate_prefix(prefix)
        with self._folder() as (root, identity):
            results = self._list(root, prefix)
            self._recheck((), root, identity)
            return results

    def _list(self, root: int, prefix: str) -> list[RemoteObject]:
        results: list[RemoteObject] = []
        for directory, dirnames, filenames, parent in os.fwalk(".", dir_fd=root):
            dirnames.sort()
            for filename in sorted(filenames):
                relative = (Path(directory) / filename).as_posix()
                if not relative.startswith(prefix) or not _is_listable_name(relative):
                    continue
                metadata = os.lstat(filename, dir_fd=parent)
                if not stat.S_ISREG(metadata.st_mode):
                    continue
                results.append(
                    RemoteObject(
                        name=relative,
                        size=metadata.st_size,
                        modified=datetime.fromtimestamp(metadata.st_mtime, tz=timezone.utc),
                    )
                )
        return results

    def get(self, name: str, local_path: DownloadDestination, *, limit: int | None = None) -> tuple[int, str]:
        parts = validate_object_name(name)
        with self._folder(parts[:-1]) as (parent, identity), _open_local_source(Path(parts[-1]), directory=parent) as (source, _size):
            with _download_destination(local_path) as target:
                version = os.fstat(source.fileno())
                result = _copy_stream(source, target.write, limit)
                self._recheck(parts[:-1], parent, identity)
                self._read_files[name] = version
                return result

    def _delete(self, name: str, keepers: dict[str, tuple[int, str]]) -> bool:
        self.before_mutation()
        parts = validate_object_name(name)
        with suppress(FileNotFoundError), self._folder(parts[:-1]) as (parent, identity):
            if stat.S_ISDIR(os.lstat(parts[-1], dir_fd=parent).st_mode):
                raise ArchiveTransportError("Archive delete refuses to remove a directory.")
            self.before_mutation()
            # A remount between reads may have brought different copies into view.
            for keeper, expected in keepers.items():
                route = validate_object_name(keeper)
                if route[:-1] != parts[:-1]:
                    raise ArchiveTransportError("The kept copy is in another folder.")
                with _open_local_source(Path(route[-1]), directory=parent) as (source, _):
                    seen, current = self._read_files.get(keeper), os.fstat(source.fileno())
                    if (seen and os.path.samestat(seen, current) and seen.st_size == current.st_size
                            and seen.st_ctime_ns == current.st_ctime_ns and seen.st_mtime_ns == current.st_mtime_ns):
                        continue
                    if _hash_stream(source, expected_size=expected[0]) != expected:
                        raise ArchiveTransportError("The kept copy changed. Nothing was removed.")
                    self._read_files[keeper] = current
            self._recheck(parts[:-1], parent, identity)
            os.unlink(parts[-1], dir_fd=parent)
            return True
        return False

    def delete(self, name: str, *, keepers: dict[str, tuple[int, str]] | None = None) -> bool:
        try:
            return self._delete(name, keepers or {})
        except OSError as exc:
            if exc.errno in _STORAGE_GONE_ERRNOS:
                raise ConnectionError(f"{self.provider} archive location is unavailable.") from exc
            raise


# --------------------------------------------------------------------------
# FTP / FTPS
# --------------------------------------------------------------------------


def _ftp_modified(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class _FtpDownload:
    def __init__(self, target: BinaryIO, limit: int | None):
        self.target = target
        self.limit = limit
        self.digest = hashlib.sha256()
        self.size = 0

    def write(self, chunk: bytes) -> None:
        self.size += len(chunk)
        _check_download_limit(self.size, self.limit)
        self.digest.update(chunk)
        self.target.write(chunk)


def _ftp_connection_lost(exc: BaseException) -> bool:
    """True when the session is over, not when the server answered about one file.

    ``ftplib`` does no local file I/O for a command, so an ``OSError`` is the
    socket's. Reply 421 means that the server is closing the session.
    """
    return isinstance(exc, (OSError, EOFError)) or (isinstance(exc, ftplib.error_temp) and str(exc).startswith("421"))


class FtpTarget(_TargetBase):
    provider = "ftp"

    def __init__(
        self, ftp: ftplib.FTP, root: str, *, encrypted: bool, reconnect: Callable[[], ftplib.FTP] | None = None
    ) -> None:
        self._ftp = ftp
        self._root = root
        self._encrypted = encrypted
        self._reconnect = reconnect
        self._needs_reconnect = False
        self._known_dirs: set[str] = set()

    def _invalidate_connection(self) -> None:
        if self._reconnect is None:
            return
        self._needs_reconnect = True
        self._known_dirs.clear()
        with suppress(*ftplib.all_errors, OSError, AttributeError):
            self._ftp.close()

    def _ensure_connected(self) -> None:
        if not self._needs_reconnect or self._reconnect is None:
            return
        try:
            self._ftp = self._reconnect()
        except ftplib.all_errors as exc:
            raise ConnectionError(f"FTP archive reconnect failed: {describe_error(exc)}") from exc
        self._needs_reconnect = False

    @property
    def transport_encrypted(self) -> bool:
        return self._encrypted

    def _path(self, *parts: str) -> str:
        joined = posixpath.join(self._root, *parts) if parts else self._root
        return joined

    def _is_dir(self, path: str) -> bool:
        original = self._ftp.pwd()
        try:
            self._ftp.cwd(path)
        except ftplib.error_perm:
            return False
        self._ftp.cwd(original)
        return True

    def _ensure_dir(self, path: str) -> None:
        absolute = path.startswith("/")
        current = "/" if absolute else ""
        for part in [segment for segment in path.split("/") if segment]:
            current = posixpath.join(current, part) if current else part
            if current in self._known_dirs:
                continue
            try:
                self._ftp.mkd(current)
            except ftplib.error_perm as exc:
                # 550 usually means "exists"; anything else, or a path that is
                # not a directory afterwards, is a real error.
                if not self._is_dir(current):
                    raise ArchiveTransportError(
                        f"FTP archive could not create directory {current!r}: {describe_error(exc)}"
                    ) from exc
            self._known_dirs.add(current)

    def put(self, local_path: Path, name: str) -> StoredObject:
        self._ensure_connected()
        parts = validate_object_name(name)
        final = self._path(*parts)
        partial = final + PARTIAL_SUFFIX
        self._ensure_dir(posixpath.dirname(final))
        try:
            with _open_local_source(local_path) as (source, _size):
                reader = _HashingReader(source)
                self._ftp.storbinary(f"STOR {partial}", reader, blocksize=CHUNK_SIZE)
            size, sha = reader.size, reader.sha256.hexdigest()
            self._ftp.voidcmd("TYPE I")
            remote_size = self._ftp.size(partial)
            _check_readback("FTP", size, sha, int(remote_size if remote_size is not None else -1), None)
            # Never delete an existing object to make room: if the server
            # refuses RNTO onto an existing name, the upload fails instead.
            self._ftp.rename(partial, final)
        except BaseException:
            try:
                self._ftp.delete(partial)
            except ftplib.all_errors:
                logger.warning("FTP archive could not remove an incomplete upload.")
            raise
        # FTP offers size only; SHA-256 is the hash of the bytes sent.
        return StoredObject(name=name, size=size, sha256=sha, verified=True, upload_check="size")

    def list(self, prefix: str = "") -> list[RemoteObject]:
        self._ensure_connected()
        prefix = _validate_prefix(prefix)
        results: list[RemoteObject] = []
        try:
            self._walk("", results)
        except OSError:
            self._invalidate_connection()  # Its next reply could belong to the listing.
            raise
        return [item for item in results if item.name.startswith(prefix)]

    def _walk(self, relative: str, results: list[RemoteObject]) -> None:
        path = self._path(relative) if relative else self._root
        try:
            entries = list(self._ftp.mlsd(path, facts=["type", "size", "modify"]))
        except ftplib.error_perm as exc:
            if not relative and not self._is_dir(path):
                return
            raise ArchiveTransportError(f"FTP archive listing failed (MLSD required): {describe_error(exc)}") from exc
        for entry_name, facts in sorted(entries):
            kind = (facts.get("type") or "").lower()
            if kind in {"cdir", "pdir"} or entry_name in {".", ".."}:
                continue
            child = f"{relative}/{entry_name}" if relative else entry_name
            if kind == "dir":
                self._walk(child, results)
            elif kind == "file" and _is_listable_name(child):
                results.append(
                    RemoteObject(
                        name=child,
                        size=int(facts.get("size") or 0),
                        modified=_ftp_modified(facts.get("modify")),
                    )
                )

    def get(self, name: str, local_path: DownloadDestination, *, limit: int | None = None) -> tuple[int, str]:
        self._ensure_connected()
        path = self._path(*validate_object_name(name))
        with _download_destination(local_path) as target:
            download = _FtpDownload(target, limit)
            try:
                self._ftp.retrbinary(f"RETR {path}", download.write, blocksize=CHUNK_SIZE)
            except BaseException as exc:
                if (isinstance(exc, ftplib.error_perm) and str(exc).startswith("550") and not download.size
                        and not re.search(r"permi|denied|access|auth|allow|forbidden", str(exc), re.I) and self._confirmed_missing(path)):
                    raise FileNotFoundError(name) from exc
                # Any failure but a plain refusal may leave RETR's reply pending or the socket unusable.
                if not isinstance(exc, (ftplib.error_temp, ftplib.error_perm)) or _ftp_connection_lost(exc):
                    self._invalidate_connection()
                raise
        return download.size, download.digest.hexdigest()

    def delete(self, name: str) -> bool | None:
        self._ensure_connected()
        parts = validate_object_name(name)
        path = self._path(*parts)
        try:
            return self._delete(path)
        except (OSError, EOFError, ftplib.error_temp) as exc:
            if not _ftp_connection_lost(exc):
                raise
            self._invalidate_connection()
            raise ConnectionError("FTP archive connection was lost.") from exc

    def _delete(self, path: str) -> bool | None:
        try:
            self._ftp.delete(path)
        except ftplib.error_perm as exc:
            if not self._confirmed_missing(path):
                raise ArchiveTransportError(f"FTP archive delete failed: {describe_error(exc)}") from exc
            return False

    def _confirmed_missing(self, path: str) -> bool:
        """Only a complete listing of the parent that lacks the name proves that the object is gone."""
        parent, leaf = posixpath.split(path)
        try:
            return not any(entry == leaf for entry, _facts in self._ftp.mlsd(parent, facts=["type"]))
        except (*ftplib.all_errors, ValueError) as exc:
            if _ftp_connection_lost(exc):
                self._invalidate_connection()
                raise ConnectionError("FTP archive connection was lost.") from exc
            return False


class _BoundedListings:
    """For ftplib's classes: a listing without an end is a lost connection, and proves nothing about a file."""

    _listing: Any = None

    def ntransfercmd(self, *args: Any, **kwargs: Any) -> tuple[Any, int | None]:
        self._listing, size = super().ntransfercmd(*args, **kwargs)
        return self._listing, size

    def retrlines(self, cmd: str, callback: Callable[[str], Any] | None = None) -> str:
        count, end = 0, time.monotonic() + MAX_LISTING_SECONDS
        late = threading.Event()

        def cut() -> None:
            # A server that sends one byte at a time never finishes a line, so only closing the connection ends the read.
            late.set()
            for connection in (self._listing, getattr(self, "sock", None)):
                if connection is not None:
                    with suppress(OSError):
                        socket.socket.shutdown(connection, socket.SHUT_RDWR)

        def keep(line: str) -> None:
            nonlocal count
            count += 1
            if count > MAX_LISTING_LINES or time.monotonic() > end:
                raise ConnectionError("The FTP server's folder listing is too long.")
            (callback or print)(line)

        self._listing = None
        timer = threading.Timer(max(0, MAX_LISTING_SECONDS), cut)
        timer.daemon = True
        timer.start()
        try:
            reply = super().retrlines(cmd, keep)
        except Exception as exc:
            if late.is_set():
                raise ConnectionError("The FTP server's folder listing took too long.") from exc
            raise
        finally:
            timer.cancel()
            self._listing = None
        if late.is_set():
            raise ConnectionError("The FTP server's folder listing took too long.")
        return reply


@contextmanager
def _open_ftp(settings: ArchiveTargetSettings) -> Iterator[FtpTarget]:
    password = read_secret_file(settings.password_file, "FTP password") if settings.password_file else ""

    def connect() -> ftplib.FTP:
        if settings.use_tls:
            ftp: ftplib.FTP = type("FTP_TLS", (_BoundedListings, ftplib.FTP_TLS), {})(
                context=ssl.create_default_context(), timeout=settings.timeout_seconds)
        else:
            ftp = type("FTP", (_BoundedListings, ftplib.FTP), {})(timeout=settings.timeout_seconds)
        try:
            ftp.connect(settings.hostname, settings.effective_port or 21, timeout=settings.timeout_seconds)
            ftp.login(settings.username or "anonymous", password)
            if isinstance(ftp, ftplib.FTP_TLS):
                ftp.prot_p()
        except BaseException:
            ftp.close()
            raise
        return ftp

    root = "/".join(normalized_root_parts(settings.root))
    if settings.root.startswith("/"):
        root = "/" + root
    target = FtpTarget(connect(), root, encrypted=settings.use_tls, reconnect=connect)
    try:
        target._ensure_dir(root)
        yield target
    finally:
        if not target._needs_reconnect:
            try:
                target._ftp.quit()
            except (*ftplib.all_errors, OSError, AttributeError):
                target._ftp.close()


# --------------------------------------------------------------------------
# SFTP
# --------------------------------------------------------------------------


def _load_private_key(settings: ArchiveTargetSettings) -> paramiko.PKey | None:
    if not settings.private_key_file:
        return None
    key_text = read_secret_file(settings.private_key_file, "SFTP private key")
    passphrase = (
        read_secret_file(settings.private_key_passphrase_file, "SFTP private key passphrase")
        if settings.private_key_passphrase_file
        else None
    )
    for key_class in (paramiko.Ed25519Key, paramiko.ECDSAKey, paramiko.RSAKey):
        try:
            return key_class.from_private_key(io.StringIO(key_text), password=passphrase)
        except (paramiko.SSHException, ValueError):
            continue
    raise ArchiveConfigError("SFTP private key file is not a supported unencrypted or passphrase-protected key.")


def _sftp_host_key_policy(
    client: paramiko.SSHClient, settings: ArchiveTargetSettings, pin_file: Path | None,
) -> None:
    known_hosts = Path(settings.known_hosts_path)
    if settings.trust_on_first_use:
        from app.services.ssh_probe import AutoPinHostKeyPolicy

        # #816: the target's known_hosts_path is only read, and its keys win.
        # A first-seen key goes to the scheduler's own pin file, so a target
        # can never make the scheduler write to a file it names.
        if pin_file is None:
            raise ArchiveConfigError("SFTP trust-on-first-use needs the backup scheduler's own pin file.")
        if known_hosts.exists():
            client.load_system_host_keys(str(known_hosts))
        pin_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not pin_file.exists():
            pin_file.touch(mode=0o600)
        client.load_host_keys(str(pin_file))
        client.set_missing_host_key_policy(AutoPinHostKeyPolicy(str(pin_file)))
        return
    if not known_hosts.is_file():
        raise ArchiveConfigError(
            "SFTP archive known_hosts file does not exist; add the server key or enable "
            "trust-on-first-use for this target."
        )
    client.load_host_keys(str(known_hosts))
    client.set_missing_host_key_policy(paramiko.RejectPolicy())


def _is_missing(exc: OSError) -> bool:
    return isinstance(exc, FileNotFoundError) or getattr(exc, "errno", None) == errno.ENOENT


class SftpTarget(_TargetBase):
    provider = "sftp"

    def __init__(self, sftp: paramiko.SFTPClient, root: str) -> None:
        self._sftp = sftp
        self._root = root
        self._known_dirs: set[str] = set()

    @property
    def transport_encrypted(self) -> bool:
        return True

    def _path(self, *parts: str) -> str:
        return posixpath.join(self._root, *parts) if parts else self._root

    def _ensure_dir(self, path: str) -> None:
        absolute = path.startswith("/")
        current = "/" if absolute else ""
        for part in [segment for segment in path.split("/") if segment]:
            current = posixpath.join(current, part) if current else part
            if current in self._known_dirs:
                continue
            # lstat, never stat: a symlinked component could lead outside the
            # app-owned root, so only real directories are accepted.
            try:
                attributes = self._sftp.lstat(current)
            except OSError as exc:
                if not _is_missing(exc):
                    raise
                try:
                    self._sftp.mkdir(current)
                except OSError as mkdir_error:
                    # Lost a creation race, or a real error: re-check decides,
                    # and a still-missing directory surfaces the mkdir error.
                    try:
                        attributes = self._sftp.lstat(current)
                    except OSError:
                        raise mkdir_error from None
                else:
                    attributes = self._sftp.lstat(current)
            if not stat.S_ISDIR(attributes.st_mode or 0):
                raise ArchiveTransportError(f"SFTP archive path {current!r} is not a plain directory.")
            self._known_dirs.add(current)

    def put(self, local_path: Path, name: str) -> StoredObject:
        parts = validate_object_name(name)
        final = self._path(*parts)
        partial = final + PARTIAL_SUFFIX
        self._ensure_dir(posixpath.dirname(final))
        with _open_local_source(local_path) as (source, _size):
            try:
                with self._sftp.open(partial, "wb") as remote:
                    remote.set_pipelined(True)
                    size, sha = _copy_stream(source, remote.write)
                with self._sftp.open(partial, "rb") as readback:
                    readback.prefetch(size, max_concurrent_requests=SFTP_PREFETCH_MAX_REQUESTS)
                    back_size, back_sha = _hash_stream(readback, expected_size=size)
                _check_readback("SFTP", size, sha, back_size, back_sha)
                try:
                    self._sftp.posix_rename(partial, final)
                except OSError:
                    # Server without the posix-rename extension: plain rename,
                    # which refuses to overwrite. An existing object is never
                    # removed to make room.
                    self._sftp.rename(partial, final)
            except BaseException:
                try:
                    self._sftp.remove(partial)
                except (OSError, EOFError, paramiko.SSHException):
                    logger.warning("SFTP archive could not remove an incomplete upload.")
                raise
        return StoredObject(name=name, size=size, sha256=sha, verified=True)

    def list(self, prefix: str = "") -> list[RemoteObject]:
        prefix = _validate_prefix(prefix)
        results: list[RemoteObject] = []
        self._walk("", results)
        return [item for item in results if item.name.startswith(prefix)]

    def _walk(self, relative: str, results: list[RemoteObject]) -> None:
        path = self._path(relative) if relative else self._root
        try:
            entries = self._sftp.listdir_attr(path)
        except OSError as exc:
            if not relative and _is_missing(exc):
                return
            raise
        for entry in sorted(entries, key=lambda item: item.filename):
            child = f"{relative}/{entry.filename}" if relative else entry.filename
            mode = entry.st_mode or 0
            if stat.S_ISDIR(mode):
                self._walk(child, results)
            elif stat.S_ISREG(mode) and _is_listable_name(child):
                modified = (
                    datetime.fromtimestamp(entry.st_mtime, tz=timezone.utc) if entry.st_mtime is not None else None
                )
                results.append(RemoteObject(name=child, size=int(entry.st_size or 0), modified=modified))

    def get(self, name: str, local_path: DownloadDestination, *, limit: int | None = None) -> tuple[int, str]:
        path = self._path(*validate_object_name(name))
        with self._sftp.open(path, "rb") as remote, _download_destination(local_path) as target:
            return _copy_stream(remote, target.write, limit)

    def delete(self, name: str) -> bool | None:
        parts = validate_object_name(name)
        try:
            self._sftp.remove(self._path(*parts))
        except (OSError, EOFError, paramiko.SSHException) as exc:
            if self._connection_lost(exc):
                raise ConnectionError("SFTP archive connection was lost.") from exc
            if not _is_missing(exc):
                raise
            return False

    def _connection_lost(self, exc: BaseException) -> bool:
        if not isinstance(exc, OSError):
            return True
        if exc.errno is not None:
            return False
        # Paramiko raises a bare OSError both for a closed channel and for a
        # server's general "Failure" reply. Only the channel tells them apart.
        channel = self._sftp.get_channel()
        return channel is None or channel.closed or not channel.get_transport().is_active()


def _open_sftp_session(client: paramiko.SSHClient, timeout: float) -> paramiko.SFTPClient:
    """Open the SFTP subsystem with every wait bounded by ``timeout`` (#723).

    ``SSHClient.connect`` only bounds connect, banner and authentication.
    Paramiko waits for the subsystem reply without any limit, and an SFTP
    channel has no read timeout by default. A stalled server could then hold
    the shipping job forever. The channel timeout is set before the SFTP
    version handshake and stays set for every later request.
    """

    transport = client.get_transport()
    if transport is None or not transport.is_active():
        raise ArchiveTransportError("SFTP archive connection closed before the SFTP session opened.")
    channel = transport.open_session(timeout=timeout)
    channel.settimeout(timeout)
    timed_out = threading.Event()

    def close_quietly() -> None:
        try:
            channel.close()
        except (OSError, EOFError, paramiko.SSHException):
            pass

    def give_up() -> None:
        timed_out.set()
        close_quietly()  # wakes invoke_subsystem, which has no timeout of its own

    watchdog = threading.Timer(timeout, give_up)
    watchdog.daemon = True
    watchdog.start()
    try:
        channel.invoke_subsystem("sftp")
    except (paramiko.SSHException, OSError, EOFError):
        close_quietly()
        if timed_out.is_set():
            raise TimeoutError(f"SFTP subsystem did not start within {timeout:g} s.") from None
        raise
    finally:
        watchdog.cancel()
    if timed_out.is_set():
        close_quietly()
        raise TimeoutError(f"SFTP subsystem did not start within {timeout:g} s.")
    try:
        return paramiko.SFTPClient(channel)
    except BaseException:
        close_quietly()
        raise


@contextmanager
def _open_sftp(settings: ArchiveTargetSettings, pin_file: Path | None = None) -> Iterator[SftpTarget]:
    password = read_secret_file(settings.password_file, "SFTP password") if settings.password_file else None
    pkey = _load_private_key(settings)
    client = paramiko.SSHClient()
    try:
        _sftp_host_key_policy(client, settings, pin_file)
        client.connect(
            hostname=settings.hostname,
            port=settings.effective_port or 22,
            username=settings.username,
            password=password,
            pkey=pkey,
            look_for_keys=False,
            allow_agent=False,
            timeout=settings.timeout_seconds,
            banner_timeout=settings.timeout_seconds,
            auth_timeout=settings.timeout_seconds,
            channel_timeout=settings.timeout_seconds,
        )
        sftp = _open_sftp_session(client, settings.timeout_seconds)
        try:
            root = "/".join(normalized_root_parts(settings.root))
            if settings.root.startswith("/"):
                root = "/" + root
            target = SftpTarget(sftp, root)
            target._ensure_dir(root)
            yield target
        finally:
            sftp.close()
    finally:
        client.close()


# --------------------------------------------------------------------------
# SMB (smbprotocol direct client, no mount)
# --------------------------------------------------------------------------


def _import_smbclient() -> Any:
    try:
        import smbclient
    except ImportError as exc:
        raise DependencyMissingError(
            "SMB archive support requires the smbprotocol package; install smbprotocol to use this target."
        ) from exc
    return smbclient


# STATUS_NETWORK_NAME_DELETED, STATUS_USER_SESSION_DELETED, STATUS_NETWORK_SESSION_EXPIRED
_SMB_SESSION_GONE = frozenset({0xC00000C9, 0xC0000203, 0xC000035C})
# What a socket says of a connection that may never answer again, next to ConnectionError and TimeoutError.
_SOCKET_LOST = frozenset({
    errno.ETIMEDOUT, errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN, errno.ENETDOWN, errno.ENETRESET, errno.ENOTCONN,
})


class _SignedInConnections(dict[str, Any]):
    """The open connections of a cache for smbclient, which may not open another.

    Where it finds none, or a closed one, it connects again without the sign-in
    and the encryption. Here it finds only the first one, and a request on that
    fails once it is closed.
    """

    def get(self, key: str, default: Any = None) -> Any:
        if key not in self:
            raise ConnectionError("SMB archive connection was lost.")
        return SimpleNamespace(transport=SimpleNamespace(connected=True), session_table=self[key].session_table)


class SmbTarget(_TargetBase):
    provider = "smb"

    def __init__(
        self,
        client: Any,
        base: str,
        *,
        encrypted: bool,
        connection_cache: dict[str, Any] | None = None,
        port: int = 445,
        session: Any = None,
    ) -> None:
        self._client = client
        self._base = base
        self._encrypted = encrypted
        self._connection_cache: dict[str, Any] = {} if connection_cache is None else connection_cache
        self._port = port
        self._session = session

    @property
    def transport_encrypted(self) -> bool:
        return self._encrypted

    def _smb_kwargs(self) -> dict[str, Any]:
        return {"connection_cache": self._connection_cache, "port": self._port}

    def _path(self, *parts: str) -> str:
        return "\\".join((self._base, *parts)) if parts else self._base

    def _ensure_dir(self, path: str) -> None:
        kwargs = self._smb_kwargs()
        self._client.makedirs(path, exist_ok=True, **kwargs)
        if not stat.S_ISDIR(self._client.stat(path, **kwargs).st_mode):
            raise ArchiveTransportError("SMB archive path is not a directory.")

    def put(self, local_path: Path, name: str) -> StoredObject:
        parts = validate_object_name(name)
        final = self._path(*parts)
        partial = final + PARTIAL_SUFFIX
        kwargs = self._smb_kwargs()
        self._ensure_dir(self._path(*parts[:-1]))
        with _open_local_source(local_path) as (source, _size):
            try:
                with self._client.open_file(partial, mode="wb", **kwargs) as remote:
                    size, sha = _copy_stream(source, remote.write)
                with self._client.open_file(partial, mode="rb", **kwargs) as readback:
                    back_size, back_sha = _hash_stream(readback, expected_size=size)
                _check_readback("SMB", size, sha, back_size, back_sha)
                self._client.replace(partial, final, **kwargs)
            except BaseException as exc:
                removed = False
                if not (is_smb_reply_security_error(exc) or self._connection_lost(exc)):
                    with suppress(Exception):  # cleanup must not mask the error of the upload
                        kwargs["connection_cache"] = _SignedInConnections(self._connection_cache)
                        self._client.remove(partial, **kwargs)
                        removed = True
                if not removed:
                    logger.warning("SMB archive could not remove an incomplete upload.")
                raise
        return StoredObject(name=name, size=size, sha256=sha, verified=True)

    def list(self, prefix: str = "") -> list[RemoteObject]:
        prefix = _validate_prefix(prefix)
        results: list[RemoteObject] = []
        self._walk("", results)
        return [item for item in results if item.name.startswith(prefix)]

    def _walk(self, relative: str, results: list[RemoteObject]) -> None:
        path = self._path(*relative.split("/")) if relative else self._base
        kwargs = self._smb_kwargs()
        try:
            entries = sorted(self._client.scandir(path, **kwargs), key=lambda item: item.name)
        except OSError as exc:
            if not relative and _is_missing(exc):
                return
            raise
        for entry in entries:
            child = f"{relative}/{entry.name}" if relative else entry.name
            entry_path = getattr(entry, "path", None) or f"{path}\\{entry.name}"
            if entry.is_dir(follow_symlinks=False):
                self._walk(child, results)
            elif entry.is_file(follow_symlinks=False) and _is_listable_name(child):
                info = self._client.lstat(entry_path, **kwargs)
                if not stat.S_ISREG(info.st_mode):
                    continue
                results.append(
                    RemoteObject(
                        name=child,
                        size=int(info.st_size),
                        modified=datetime.fromtimestamp(info.st_mtime, tz=timezone.utc),
                    )
                )

    def get(self, name: str, local_path: DownloadDestination, *, limit: int | None = None) -> tuple[int, str]:
        path = self._path(*validate_object_name(name))
        with self._client.open_file(path, mode="rb", **self._smb_kwargs()) as remote, _download_destination(local_path) as target:
            return _copy_stream(remote, target.write, limit)

    def delete(self, name: str) -> bool | None:
        parts = validate_object_name(name)
        try:
            self._client.remove(self._path(*parts), **self._smb_kwargs())
        except Exception as exc:
            if is_smb_reply_security_error(exc):
                raise ArchiveTransportError(SMB_REPLY_SECURITY_DETAIL) from exc
            if self._connection_lost(exc):
                raise ConnectionError("SMB archive connection was lost.") from exc
            if not isinstance(exc, OSError) or not _is_missing(exc):
                raise
            return False

    def _connection_lost(self, exc: BaseException) -> bool:
        """True when the session this target signed in with is gone.

        smbclient then connects again by itself, but without the sign-in, so its
        error can be anything and says nothing about the file.
        """
        # smbprotocol passes on an error of the socket while it sends, and may not have closed the connection yet.
        if isinstance(exc, (ConnectionError, TimeoutError)) or getattr(exc, "ntstatus", None) in _SMB_SESSION_GONE:
            return True
        if isinstance(exc, OSError) and exc.errno in _SOCKET_LOST:
            return True
        transport = getattr(getattr(self._session, "connection", None), "transport", None)
        return transport is not None and not transport.connected


@contextmanager
def _open_smb(settings: ArchiveTargetSettings) -> Iterator[SmbTarget]:
    client = _import_smbclient()
    password = read_secret_file(settings.password_file, "SMB password") if settings.password_file else None
    username = settings.username or None
    if username and settings.domain and "\\" not in username and "@" not in username:
        username = f"{settings.domain}\\{username}"
    port = settings.effective_port or 445
    connection_cache: dict[str, Any] = {}
    try:
        session = client.register_session(
            settings.hostname,
            username=username,
            password=password,
            port=port,
            encrypt=True if settings.smb_encrypt else None,
            connection_timeout=settings.timeout_seconds,
            connection_cache=connection_cache,
        )
        base = "\\".join((f"\\\\{settings.hostname}\\{settings.share}", *normalized_root_parts(settings.root)))
        target = SmbTarget(
            client,
            base,
            encrypted=settings.smb_encrypt,
            connection_cache=connection_cache,
            port=port,
            session=session,
        )
        target._ensure_dir(base)
        yield target
    finally:
        try:
            client.delete_session(settings.hostname, port=port, connection_cache=connection_cache)
        except Exception:  # best-effort disconnect of this instance's private session cache
            logger.warning("SMB archive session could not be closed cleanly.")
        if connection_cache:
            reset = getattr(client, "reset_connection_cache", None)
            if callable(reset):
                try:
                    reset(fail_on_error=False, connection_cache=connection_cache)
                except Exception:
                    logger.warning("SMB archive connection cache could not be cleared cleanly.")
            else:
                connection_cache.clear()


# --------------------------------------------------------------------------
# NFS (mounted only for the duration of one block)
# --------------------------------------------------------------------------


def _run_mount_command(command: list[str], label: str) -> None:
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=MOUNT_COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise ArchiveTransportError(f"{label} timed out.") from exc
    if result.returncode != 0:
        # The command's own output names the server and export; it goes to the
        # local log only, never into shared status (#737).
        detail = " ".join((result.stderr or result.stdout or "").split())[:500]
        if detail:
            logger.warning("%s failed (exit code %s): %s", label, result.returncode, detail)
        raise ArchiveTransportError(f"{label} failed with exit code {result.returncode}.")


def _is_mounted(path: str) -> bool:
    return os.path.ismount(path)


def _nfs_mount_options(settings: ArchiveTargetSettings) -> str:
    options = [option.strip() for option in (settings.mount_options or "").split(",") if option.strip()]
    if settings.port:
        options.append(f"port={settings.port}")
    return ",".join(options)


def _unmount_nfs(umount_bin: str, mount_dir: str) -> None:
    """Unmount, retrying, then lazily; raise NfsUnmountError if still mounted.

    Only ever calls ``os.rmdir`` on the mount point, and only after the mount
    is confirmed gone. ``rmdir`` cannot recurse, so a mount that is somehow
    still present (or a non-empty directory) is left untouched.
    """

    last_error: Exception | None = None
    for attempt in range(NFS_UMOUNT_ATTEMPTS):
        try:
            _run_mount_command([umount_bin, mount_dir], "unmount NFS archive")
        except ArchiveTransportError as exc:
            last_error = exc
        if not _is_mounted(mount_dir):
            break
        if attempt + 1 < NFS_UMOUNT_ATTEMPTS:
            time.sleep(NFS_UMOUNT_RETRY_DELAY_SECONDS)
    else:
        try:
            _run_mount_command([umount_bin, "-l", mount_dir], "lazy unmount NFS archive")
        except ArchiveTransportError as exc:
            last_error = exc
    if _is_mounted(mount_dir):
        raise NfsUnmountError(
            f"NFS archive is still mounted at {mount_dir}; the mount point was left in place. "
            f"Last error: {last_error}"
        )
    try:
        os.rmdir(mount_dir)
    except OSError as exc:
        logger.warning("NFS archive mount point %s was left in place: %s", mount_dir, exc.strerror)


@contextmanager
def _open_nfs(settings: ArchiveTargetSettings) -> Iterator[LocalDirectoryTarget]:
    mount_bin = shutil.which("mount")
    umount_bin = shutil.which("umount")
    if not mount_bin or not umount_bin:
        raise DependencyMissingError("NFS archive support requires mount and umount (nfs-common) in the container.")
    parent = settings.mount_parent or None
    mount_dir = tempfile.mkdtemp(prefix="archive-nfs-", dir=parent)
    command = [mount_bin, "-t", "nfs"]
    options = _nfs_mount_options(settings)
    if options:
        command.extend(["-o", options])
    command.extend([f"{settings.hostname}:{settings.export_path}", mount_dir])
    try:
        _run_mount_command(command, "mount NFS archive")
    except BaseException as mount_error:
        # Fail closed: never fall back to writing into the local directory.
        # A mount that timed out or failed may still have attached; unmount
        # it so the export is not left mounted after the job.
        if _is_mounted(mount_dir):
            try:
                _unmount_nfs(umount_bin, mount_dir)
            except NfsUnmountError as unmount_error:
                mount_error.add_note(str(unmount_error))
                logger.error("%s", unmount_error)
        else:
            try:
                os.rmdir(mount_dir)
            except OSError:
                pass
        raise
    if not _is_mounted(mount_dir):
        # mount reported success but nothing is mounted: refuse to write locally.
        try:
            os.rmdir(mount_dir)
        except OSError:
            pass
        raise ArchiveTransportError("NFS archive mount did not appear; refusing to write to a local directory.")
    body_error: BaseException | None = None
    try:
        root = Path(mount_dir).joinpath(*normalized_root_parts(settings.root))
        yield LocalDirectoryTarget(
            root,
            provider="nfs",
            confine_to=Path(mount_dir),
            encrypted=_nfs_encrypted(settings),
        )
    except BaseException as exc:
        body_error = exc
        raise
    finally:
        try:
            _unmount_nfs(umount_bin, mount_dir)
        except NfsUnmountError as unmount_error:
            if body_error is None:
                raise
            body_error.add_note(str(unmount_error))
            logger.error("%s", unmount_error)


def _nfs_encrypted(settings: ArchiveTargetSettings) -> bool:
    return "sec=krb5p" in (settings.mount_options or "").split(",")


# --------------------------------------------------------------------------
# S3 and S3-compatible
# --------------------------------------------------------------------------


def _import_boto3() -> tuple[Any, Any, Any, tuple[type[BaseException], ...]]:
    try:
        import boto3
        import botocore.exceptions as botocore_exceptions
        from boto3.s3.transfer import TransferConfig
        from botocore.config import Config
    except ImportError as exc:
        raise DependencyMissingError(
            "S3 archive support requires the boto3 package; install boto3 to use this target."
        ) from exc
    connection_errors = (
        botocore_exceptions.EndpointConnectionError,
        botocore_exceptions.ConnectTimeoutError,
        botocore_exceptions.ReadTimeoutError,
        botocore_exceptions.ConnectionClosedError,
        botocore_exceptions.HTTPClientError,
        botocore_exceptions.IncompleteReadError,
        botocore_exceptions.ProxyConnectionError,
        botocore_exceptions.SSLError,
    )
    return boto3, TransferConfig, Config, connection_errors


def _s3_expected_etag(md5_parts: list[bytes], whole_md5: str, *, multipart: bool) -> str:
    # boto3 switches to multipart at the threshold, so a file of exactly one
    # part still gets the "<md5-of-md5s>-1" form.
    if not multipart:
        return whole_md5
    combined = hashlib.md5(b"".join(md5_parts), usedforsecurity=False).hexdigest()
    return f"{combined}-{len(md5_parts)}"


_S3_SIGNIN_ERROR_CODES = frozenset(
    {
        "InvalidAccessKeyId",
        "SignatureDoesNotMatch",
        "ExpiredToken",
        "ExpiredTokenException",
        "InvalidToken",
        "InvalidClientTokenId",
        "RequestTimeTooSkewed",
        "InvalidSecurity",
        "NotSignedUp",
    }
)
# The account or the bucket is unusable, so this is no answer about one object.
_S3_LOCATION_ERROR_CODES = frozenset({"AccountProblem", "AllAccessDisabled", "NoSuchBucket"})


class S3Target(_TargetBase):
    provider = "s3"

    def __init__(
        self,
        client: Any,
        bucket: str,
        prefix: str,
        *,
        transfer_config: Any,
        encrypted: bool,
        connection_errors: tuple[type[BaseException], ...],
    ) -> None:
        self._client = client
        self._bucket = bucket
        self._prefix = prefix
        self._transfer_config = transfer_config
        self._encrypted = encrypted
        self._connection_errors = connection_errors

    @property
    def transport_encrypted(self) -> bool:
        return self._encrypted

    def _key(self, name: str) -> str:
        return f"{self._prefix}/{name}"

    def put(self, local_path: Path, name: str) -> StoredObject:
        validate_object_name(name)
        key = self._key(name)
        with _open_local_source(local_path) as (source, _size):
            # First pass: SHA-256 (stored as metadata) and the MD5s S3 will
            # report as the ETag for our fixed part size.
            sha = hashlib.sha256()
            whole_md5 = hashlib.md5(usedforsecurity=False)
            part_md5s: list[bytes] = []
            size = 0
            multipart = os.fstat(source.fileno()).st_size >= S3_MULTIPART_THRESHOLD
            part = hashlib.md5(usedforsecurity=False)
            part_filled = 0
            while True:
                chunk = source.read(CHUNK_SIZE)
                if not chunk:
                    break
                sha.update(chunk)
                whole_md5.update(chunk)
                size += len(chunk)
                if multipart:
                    offset = 0
                    while offset < len(chunk):
                        take = min(S3_MULTIPART_CHUNKSIZE - part_filled, len(chunk) - offset)
                        part.update(chunk[offset : offset + take])
                        part_filled += take
                        offset += take
                        if part_filled == S3_MULTIPART_CHUNKSIZE:
                            part_md5s.append(part.digest())
                            part = hashlib.md5(usedforsecurity=False)
                            part_filled = 0
            if multipart and part_filled:
                part_md5s.append(part.digest())
            sha_hex = sha.hexdigest()
            source.seek(0)
            # boto3 streams a seekable file part by part (multipart above the
            # threshold); it never loads the whole file.
            self._client.upload_fileobj(
                source,
                self._bucket,
                key,
                ExtraArgs={"Metadata": {"sha256": sha_hex}},
                Config=self._transfer_config,
            )
        try:
            upload_check = self._verify(key, size, sha_hex, _s3_expected_etag(part_md5s, whole_md5.hexdigest(), multipart=multipart))
        except Exception:
            # Any readback failure (mismatch, timeout, reset) leaves an
            # uncatalogued object that grooming never sees, so remove it.
            self._delete_quietly(key)
            raise
        return StoredObject(name=name, size=size, sha256=sha_hex, verified=True, upload_check=upload_check)

    def _verify(self, key: str, size: int, sha_hex: str, expected_etag: str) -> str:
        """Check the stored object; return how: "provider_checksum" or "readback"."""

        head = self._client.head_object(Bucket=self._bucket, Key=key)
        remote_size = int(head.get("ContentLength", -1))
        _check_readback("S3", size, sha_hex, remote_size, None)
        stored_sha = (head.get("Metadata") or {}).get("sha256")
        if stored_sha is not None and stored_sha != sha_hex:
            raise ArchiveVerificationError("S3 archive stored SHA-256 metadata does not match the bytes sent.")
        etag = str(head.get("ETag") or "").strip('"')
        if etag and etag == expected_etag:
            # The provider's checksum matched; nothing was read back (#1202).
            return "provider_checksum"
        # ETag is not the MD5 we computed (for example SSE-KMS): stream the
        # object back and hash it; this never buffers the whole object.
        body = self._client.get_object(Bucket=self._bucket, Key=key)["Body"]
        try:
            back_size, back_sha = _hash_stream(body, expected_size=size)
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
        _check_readback("S3", size, sha_hex, back_size, back_sha)
        return "readback"

    def _delete_quietly(self, key: str) -> None:
        try:
            self._client.delete_object(Bucket=self._bucket, Key=key)
        except Exception:  # cleanup after a failed verify must not mask it
            logger.warning("S3 archive could not remove an unverified object.")

    def list(self, prefix: str = "") -> list[RemoteObject]:
        prefix = _validate_prefix(prefix)
        paginator = self._client.get_paginator("list_objects_v2")
        results: list[RemoteObject] = []
        root = self._prefix + "/"
        for page in paginator.paginate(Bucket=self._bucket, Prefix=root + prefix):
            for item in page.get("Contents", []) or []:
                key = str(item.get("Key") or "")
                if not key.startswith(root):
                    continue
                name = key[len(root) :]
                if not _is_listable_name(name):
                    continue
                modified = item.get("LastModified")
                if isinstance(modified, datetime) and modified.tzinfo is None:
                    modified = modified.replace(tzinfo=timezone.utc)
                results.append(
                    RemoteObject(
                        name=name,
                        size=int(item.get("Size") or 0),
                        modified=modified if isinstance(modified, datetime) else None,
                    )
                )
        return sorted(results, key=lambda item: item.name)

    def get(self, name: str, local_path: DownloadDestination, *, limit: int | None = None) -> tuple[int, str]:
        validate_object_name(name)
        with self._location_errors(read_key=self._key(name)):
            body = self._client.get_object(Bucket=self._bucket, Key=self._key(name))["Body"]
        try:
            with _download_destination(local_path) as target:
                return _copy_stream(body, target.write, limit)
        except self._connection_errors as exc:
            raise ConnectionError("S3 archive location is unavailable.") from exc
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()

    def delete(self, name: str) -> None:
        validate_object_name(name)
        with self._location_errors():
            self._client.delete_object(Bucket=self._bucket, Key=self._key(name))

    @contextmanager
    def _location_errors(self, *, read_key: str | None = None) -> Iterator[None]:
        """Report a failure of the whole location as a lost connection."""
        try:
            yield
        except self._connection_errors as exc:
            raise ConnectionError("S3 archive location is unavailable.") from exc
        except Exception as exc:
            error = (getattr(exc, "response", None) or {}).get("Error", {})
            code = error.get("Code")
            if (read_key is not None and code == "NoSuchKey" and error.get("Key", read_key) == read_key
                    and error.get("BucketName", self._bucket) == self._bucket):
                raise FileNotFoundError("S3 archive object is missing.") from exc
            if code in _S3_SIGNIN_ERROR_CODES:
                raise ConnectionError("S3 archive sign-in failed.") from exc
            if code in _S3_LOCATION_ERROR_CODES:
                raise ConnectionError("S3 archive account or bucket cannot be used.") from exc
            raise


@contextmanager
def _open_s3(settings: ArchiveTargetSettings) -> Iterator[S3Target]:
    boto3, transfer_config_class, botocore_config_class, connection_errors = _import_boto3()
    client_kwargs: dict[str, Any] = {
        "aws_access_key_id": read_secret_file(settings.access_key_id_file, "S3 access key id"),
        "aws_secret_access_key": read_secret_file(settings.secret_access_key_file, "S3 secret access key"),
        "config": botocore_config_class(
            connect_timeout=settings.timeout_seconds,
            read_timeout=settings.timeout_seconds,
            retries={"max_attempts": 3},
        ),
    }
    if settings.endpoint_url:
        client_kwargs["endpoint_url"] = settings.endpoint_url
    if settings.region:
        client_kwargs["region_name"] = settings.region
    client = boto3.client("s3", **client_kwargs)
    transfer_config = transfer_config_class(
        multipart_threshold=S3_MULTIPART_THRESHOLD,
        multipart_chunksize=S3_MULTIPART_CHUNKSIZE,
        use_threads=False,
    )
    try:
        yield S3Target(
            client,
            settings.bucket,
            "/".join(normalized_root_parts(settings.root)),
            transfer_config=transfer_config,
            encrypted=not (settings.endpoint_url or "").startswith("http://"),
            connection_errors=connection_errors,
        )
    finally:
        close = getattr(client, "close", None)
        if callable(close):
            close()


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


@contextmanager
def open_target(
    settings: ArchiveTargetSettings,
    *,
    local_archive_root: str | os.PathLike[str] | None = None,
    sftp_pin_file: str | os.PathLike[str] | None = None,
) -> Iterator[ArchiveTarget]:
    """Open one connection (or NFS mount) for the whole block and close it on exit.

    ``sftp_pin_file`` is where trust-on-first-use SFTP targets pin a new host
    key; it belongs to the scheduler, never to the target's settings.
    """

    provider = settings.provider
    if provider == "filesystem":
        yield LocalDirectoryTarget(
            Path(settings.root),
            local_archive_root=Path(local_archive_root) if local_archive_root is not None else None,
        )
    elif provider == "ftp":
        with _open_ftp(settings) as target:
            yield target
    elif provider == "sftp":
        with _open_sftp(settings, Path(sftp_pin_file) if sftp_pin_file is not None else None) as target:
            yield target
    elif provider == "smb":
        with _open_smb(settings) as target:
            yield target
    elif provider == "nfs":
        with _open_nfs(settings) as target:
            yield target
    elif provider == "s3":
        with _open_s3(settings) as target:
            yield target
    else:  # validated in settings; kept as a guard
        raise ArchiveConfigError(f"Unsupported archive provider: {provider!r}")


def transport_encrypted(settings: ArchiveTargetSettings) -> bool:
    """Whether a target's transport is encrypted, without connecting (for UI labels)."""

    provider = settings.provider
    if provider in {"filesystem", "sftp"}:
        return True
    if provider == "ftp":
        return settings.use_tls
    if provider == "smb":
        return settings.smb_encrypt
    if provider == "nfs":
        return _nfs_encrypted(settings)
    if provider == "s3":
        return not (settings.endpoint_url or "").startswith("http://")
    return False
