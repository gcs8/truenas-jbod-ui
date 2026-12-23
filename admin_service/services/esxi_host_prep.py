from __future__ import annotations

import csv
import errno
import io
import json
import logging
import os
import re
import shlex
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import islice
from pathlib import Path
from typing import Any, Callable, Iterator

from app.config import SSHConfig
from app.models.domain import ESXI_PACKAGE_TOKEN_PATTERN, ESXiHostPrepInstallRequest
from app.services.ssh_probe import (
    SSHCommandResult, SSHLocalFailure, SSHProbe, ssh_deadline, ssh_exception_result, ssh_failure_public_summary,
    ssh_failure_reason,
)


MAX_UPLOAD_BYTES = 512 * 1024 * 1024
MAX_PRUNE_ENTRIES = 1000
MAX_ACCOUNTING_ENTRIES = 1000
MAX_METADATA_BYTES = 16 * 1024
DEFAULT_MAX_STAGED_PACKAGES = 8
DEFAULT_MAX_STAGED_BYTES = 2 * 1024 * 1024 * 1024
STAGING_QUOTA_ERROR = "ESXi host-prep staging capacity is unavailable."
STAGING_UPLOAD_WORKSPACE_PREFIX = "truenas-jbod-ui-host-prep-upload-"
# The packages' own folder inside ADMIN_HOST_PREP_TEMP_DIR. Compose points TMPDIR at that
# directory too, so backups and unfinished uploads lie beside it and never count as packages.
PACKAGES_FOLDER = "esxi-packages"
# admin.js waits this long plus eight host timeouts for an install (ESXI_TRANSFER_TIMEOUT_MS).
MAX_TRANSFER_SECONDS = 15 * 60
# All verification commands together, or one host timeout if that is longer.
VERIFICATION_SECONDS = 120
ALLOWED_UPLOAD_EXTENSIONS: dict[str, str] = {
    ".zip": "component_bundle",
    ".vib": "vib",
}
PACKAGE_TOKEN_PATTERN = ESXI_PACKAGE_TOKEN_PATTERN
UPLOAD_FOLDER_PATTERN = re.compile(re.escape(STAGING_UPLOAD_WORKSPACE_PREFIX) + r"[0-9a-f]{32}-")
# Beside the package itself: the request body (route_support.py) and the package's metadata.
UPLOAD_FILENAMES = {"bundle.archive", "meta.json"}
logger = logging.getLogger(__name__)


class _PreUploadCleanupFailed(ValueError):
    """The previous remote temp file could not be removed; no upload was attempted."""


@dataclass(frozen=True)
class _OwnedStagedPackage:
    token: str
    filename: str
    created_at: datetime
    created_at_text: str
    extension: str
    install_mode: str
    directory_identity: tuple[int, int]
    metadata_identity: tuple[int, int]
    package_identity: tuple[int, int]
    size_bytes: int


@dataclass(frozen=True)
class HostPrepStageReservation:
    token: str
    max_bytes: int

    @property
    def workspace_prefix(self) -> str:
        return f"{STAGING_UPLOAD_WORKSPACE_PREFIX}{self.token}-"


class HostPrepStagingQuotaError(ValueError):
    pass


class HostPrepStagingLeftoverError(HostPrepStagingQuotaError):
    """Something in the package folder is not a complete package of this service, so it can't be counted."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ESXiHostPrepService:
    def __init__(
        self,
        staging_root: str,
        *,
        work_root: str | None = None,
        stale_ttl_seconds: int = 24 * 60 * 60,
        max_staged_packages: int = DEFAULT_MAX_STAGED_PACKAGES,
        max_staged_bytes: int = DEFAULT_MAX_STAGED_BYTES,
        probe_factory: Callable[[SSHConfig], SSHProbe] = SSHProbe,
    ) -> None:
        if not 1 <= max_staged_packages <= MAX_ACCOUNTING_ENTRIES:
            raise ValueError(
                f"max_staged_packages must be between 1 and {MAX_ACCOUNTING_ENTRIES}."
            )
        if max_staged_bytes < 1:
            raise ValueError("max_staged_bytes must be at least 1.")
        self._service_uid = os.geteuid()
        self.packages_path = Path(staging_root)
        # Where uploads are written until they are complete packages. On the same filesystem.
        self.work_root = Path(work_root) if work_root else self.packages_path
        try:
            self.staging_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            # Admin still loads. An upload tries again and gives the reason.
            logger.warning("Host-prep package folder was not created error_type=%s", type(exc).__name__)
        self.stale_ttl_seconds = stale_ttl_seconds
        self.max_staged_packages = max_staged_packages
        self.max_staged_bytes = max_staged_bytes
        self.probe_factory = probe_factory
        self._activity_lock = threading.RLock()
        self._active_tokens: dict[str, int] = {}
        self._pending_stage_reservations: dict[str, int] = {}
        self._staged_package_count = 0
        self._staged_bytes = 0
        self._adopt_earlier_packages()
        try:
            self._staged_package_count, self._staged_bytes = self._scan_staged_usage_locked()
        except HostPrepStagingQuotaError:
            # Admission rescans and remains closed until every entry is safely accountable.
            pass

    @property
    def staging_root(self) -> Path:
        """The package folder. Every operation asks here, so none follows a work folder that is a link."""
        if self.work_root != self.packages_path:
            try:
                mode = self.work_root.lstat().st_mode
            except FileNotFoundError:
                return self.packages_path  # Not created yet.
            if not stat.S_ISDIR(mode):
                raise NotADirectoryError(errno.ENOTDIR, (
                    f"{self.work_root} is {'a link' if stat.S_ISLNK(mode) else 'not a folder'}, and "
                    "ADMIN_HOST_PREP_TEMP_DIR needs the real path of a folder"
                ))
        return self.packages_path

    @staticmethod
    @contextmanager
    def _open_folder(path: str | Path, dir_fd: int | None = None) -> Iterator[tuple[int, os.stat_result]]:
        """A folder by descriptor. OSError for a link or anything else that is not a folder."""
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=dir_fd)
        try:
            yield descriptor, os.fstat(descriptor)
        finally:
            os.close(descriptor)

    def _is_own_file(self, info: os.stat_result, root_stat: os.stat_result) -> bool:
        return (
            stat.S_ISREG(info.st_mode)
            and info.st_dev == root_stat.st_dev
            and info.st_uid == self._service_uid
            and info.st_nlink == 1
        )

    def _adopt_earlier_packages(self) -> None:
        """Until v0.24.8 packages lay directly in the work folder. Move complete ones, leave the rest."""
        if self.work_root == self.packages_path:
            return
        try:
            with (self._open_folder(self.work_root) as (work_fd, work_stat),
                  self._open_folder(self.staging_root) as (packages_fd, _)):
                with os.scandir(work_fd) as entries:
                    names = [entry.name for entry in entries if PACKAGE_TOKEN_PATTERN.fullmatch(entry.name)]
                present = set(os.listdir(packages_fd))
                for name in names[:MAX_ACCOUNTING_ENTRIES]:
                    try:
                        if self._load_owned_package(work_fd, work_stat, name) is None:
                            continue
                        if name in present:
                            raise FileExistsError
                        os.rename(name, name, src_dir_fd=work_fd, dst_dir_fd=packages_fd)
                    except OSError as exc:
                        logger.warning("Host-prep package %s was not moved error_type=%s", name, type(exc).__name__)
        except OSError as exc:
            logger.warning("Host-prep packages were not moved error_type=%s", type(exc).__name__)

    def _remove_stale_uploads(self, cutoff: datetime, summary: dict[str, int | bool]) -> None:
        """Uploads that a stopped Admin left unfinished. The name proves that they are this service's own."""
        with self._open_folder(self.work_root) as (work_fd, work_stat):
            with os.scandir(work_fd) as entries:
                names = [entry.name for entry in entries if UPLOAD_FOLDER_PATTERN.match(entry.name)]
            if len(names) > MAX_PRUNE_ENTRIES:
                summary["limited"] = True
            for name in names[:MAX_PRUNE_ENTRIES]:
                with self._activity_lock:
                    try:
                        outcome = "skipped" if self._entry_has_pending_stage_reservation(name) else (
                            self._remove_stale_upload(work_fd, work_stat, name, cutoff)
                        )
                    except OSError:
                        outcome = "failed"
                summary[outcome] = int(summary[outcome]) + 1

    def _remove_stale_upload(self, work_fd: int, work_stat: os.stat_result, name: str, cutoff: datetime) -> str:
        with self._open_folder(name, dir_fd=work_fd) as (folder_fd, folder_stat):
            with os.scandir(folder_fd) as entries:
                # An upload has one file, a package that is being written has two.
                filenames = [entry.name for entry in islice(entries, 3)]
            files = {
                filename: os.stat(filename, dir_fd=folder_fd, follow_symlinks=False) for filename in filenames
            }
            if max(info.st_mtime for info in (folder_stat, *files.values())) > cutoff.timestamp():
                return "skipped"
            if (
                folder_stat.st_dev != work_stat.st_dev
                or folder_stat.st_uid != self._service_uid
                or len(files) > 2
                or not all(
                    (filename in UPLOAD_FILENAMES or Path(filename).suffix.lower() in ALLOWED_UPLOAD_EXTENSIONS)
                    and self._is_own_file(info, work_stat)
                    for filename, info in files.items()
                )
            ):
                return "failed"
            for filename in files:
                os.unlink(filename, dir_fd=folder_fd)
        os.rmdir(name, dir_fd=work_fd)
        return "removed"

    def prune_stale_packages(self, *, now: datetime | None = None) -> dict[str, int | bool]:
        summary: dict[str, int | bool] = {
            "removed": 0,
            "skipped": 0,
            "failed": 0,
            "limited": False,
        }
        if self.stale_ttl_seconds == 0:
            return summary
        current_time = now or utcnow()
        if current_time.tzinfo is None or current_time.utcoffset() is None:
            raise ValueError("Host-prep cleanup requires an aware current time.")
        cutoff = current_time - timedelta(seconds=self.stale_ttl_seconds)
        try:
            with self._open_folder(self.staging_root) as (root_fd, root_fstat), os.scandir(root_fd) as entries:
                for index, entry in enumerate(entries):
                    if index >= MAX_PRUNE_ENTRIES:
                        summary["limited"] = True
                        break
                    token = entry.name
                    with self._activity_lock:
                        if self._active_tokens.get(token, 0) > 0:
                            summary["skipped"] = int(summary["skipped"]) + 1
                            continue
                        try:
                            package = self._load_owned_package(
                                root_fd,
                                root_fstat,
                                token,
                            )
                        except OSError:
                            summary["failed"] = int(summary["failed"]) + 1
                            continue
                        if package is None or package.created_at > cutoff:
                            summary["skipped"] = int(summary["skipped"]) + 1
                            continue
                        try:
                            self._delete_owned_package(root_fd, root_fstat, package)
                        except OSError:
                            summary["failed"] = int(summary["failed"]) + 1
                        else:
                            summary["removed"] = int(summary["removed"]) + 1
        except OSError:
            summary["failed"] = int(summary["failed"]) + 1
        if self.work_root != self.packages_path:
            try:
                self._remove_stale_uploads(cutoff, summary)
            except OSError:
                summary["failed"] = max(1, int(summary["failed"]))  # A linked work folder is counted above.
        return summary

    def _load_owned_package(
        self,
        root_fd: int,
        root_stat: os.stat_result,
        token: str,
    ) -> _OwnedStagedPackage | None:
        if PACKAGE_TOKEN_PATTERN.fullmatch(token) is None:
            return None
        directory_lstat = os.stat(token, dir_fd=root_fd, follow_symlinks=False)
        if (
            not stat.S_ISDIR(directory_lstat.st_mode)
            or directory_lstat.st_dev != root_stat.st_dev
            or directory_lstat.st_uid != self._service_uid
        ):
            return None

        package_fd = os.open(
            token,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=root_fd,
        )
        try:
            directory_fstat = os.fstat(package_fd)
            directory_identity = (directory_lstat.st_dev, directory_lstat.st_ino)
            if (directory_fstat.st_dev, directory_fstat.st_ino) != directory_identity:
                return None

            entry_names: list[str] = []
            with os.scandir(package_fd) as entries:
                for index, entry in enumerate(entries):
                    if index >= 2:
                        return None
                    entry_names.append(entry.name)
            if len(entry_names) != 2 or "meta.json" not in entry_names:
                return None

            metadata_lstat = os.stat(
                "meta.json",
                dir_fd=package_fd,
                follow_symlinks=False,
            )
            if (
                not self._is_own_file(metadata_lstat, root_stat)
                or metadata_lstat.st_size > MAX_METADATA_BYTES
            ):
                return None
            metadata_fd = os.open(
                "meta.json",
                os.O_RDONLY
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=package_fd,
            )
            try:
                metadata_fstat = os.fstat(metadata_fd)
                metadata_identity = (metadata_lstat.st_dev, metadata_lstat.st_ino)
                if (metadata_fstat.st_dev, metadata_fstat.st_ino) != metadata_identity:
                    return None
                with os.fdopen(metadata_fd, "rb", closefd=True) as metadata_file:
                    metadata_fd = -1
                    raw_metadata = metadata_file.read(MAX_METADATA_BYTES + 1)
            finally:
                if metadata_fd >= 0:
                    os.close(metadata_fd)
            if len(raw_metadata) > MAX_METADATA_BYTES:
                return None
            try:
                metadata = json.loads(raw_metadata.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return None
            expected_keys = {
                "token",
                "filename",
                "extension",
                "install_mode",
                "size_bytes",
                "created_at",
            }
            if not isinstance(metadata, dict) or set(metadata) != expected_keys:
                return None
            filename = metadata["filename"]
            if not isinstance(filename, str):
                return None
            try:
                if self._sanitize_filename(filename) != filename:
                    return None
            except ValueError:
                return None
            extension = Path(filename).suffix.lower()
            install_mode = ALLOWED_UPLOAD_EXTENSIONS.get(extension)
            if (
                install_mode is None
                or metadata["token"] != token
                or metadata["extension"] != extension
                or metadata["install_mode"] != install_mode
                or type(metadata["size_bytes"]) is not int
                or type(metadata["created_at"]) is not str
                or set(entry_names) != {"meta.json", filename}
            ):
                return None

            package_lstat = os.stat(
                filename,
                dir_fd=package_fd,
                follow_symlinks=False,
            )
            if (
                not self._is_own_file(package_lstat, root_stat)
                or package_lstat.st_size != metadata["size_bytes"]
            ):
                return None
            package_identity = (package_lstat.st_dev, package_lstat.st_ino)
            file_fd = os.open(
                filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=package_fd,
            )
            try:
                opened = os.fstat(file_fd)
                if (opened.st_dev, opened.st_ino) != package_identity:
                    return None
            finally:
                os.close(file_fd)
            try:
                created_at = datetime.fromisoformat(metadata["created_at"])
            except ValueError:
                return None
            if created_at.tzinfo is None or created_at.utcoffset() is None:
                return None
            return _OwnedStagedPackage(
                token=token,
                filename=filename,
                created_at=created_at,
                created_at_text=metadata["created_at"],
                extension=extension,
                install_mode=install_mode,
                directory_identity=directory_identity,
                metadata_identity=metadata_identity,
                package_identity=package_identity,
                size_bytes=package_lstat.st_size,
            )
        finally:
            os.close(package_fd)

    def _remove_completed_package(self, token: str) -> str:
        with self._activity_lock:
            return self._remove_completed_package_locked(token)

    def _remove_completed_package_locked(self, token: str) -> str:
        root_fd: int | None = None
        try:
            root_lstat = self.staging_root.lstat()
            if not stat.S_ISDIR(root_lstat.st_mode):
                return "skipped"
            root_fd = os.open(
                self.staging_root,
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0),
            )
            root_fstat = os.fstat(root_fd)
            if (root_fstat.st_dev, root_fstat.st_ino) != (
                root_lstat.st_dev,
                root_lstat.st_ino,
            ):
                return "skipped"
            package = self._load_owned_package(
                root_fd,
                root_fstat,
                token,
            )
            if package is None:
                return "skipped"
            self._delete_owned_package(root_fd, root_fstat, package)
        except OSError:
            return "failed"
        finally:
            if root_fd is not None:
                os.close(root_fd)
        return "removed"

    @staticmethod
    def _delete_owned_package(
        root_fd: int,
        root_stat: os.stat_result,
        package: _OwnedStagedPackage,
    ) -> None:
        directory_lstat = os.stat(
            package.token,
            dir_fd=root_fd,
            follow_symlinks=False,
        )
        if (
            not stat.S_ISDIR(directory_lstat.st_mode)
            or (directory_lstat.st_dev, directory_lstat.st_ino)
            != package.directory_identity
            or directory_lstat.st_dev != root_stat.st_dev
        ):
            raise OSError("Host-prep package directory changed before cleanup.")
        package_fd = os.open(
            package.token,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=root_fd,
        )
        try:
            if (os.fstat(package_fd).st_dev, os.fstat(package_fd).st_ino) != package.directory_identity:
                raise OSError("Host-prep package directory changed before cleanup.")
            with os.scandir(package_fd) as entries:
                entry_names = {entry.name for entry in entries}
            if entry_names != {"meta.json", package.filename}:
                raise OSError("Host-prep package contents changed before cleanup.")
            metadata_lstat = os.stat(
                "meta.json",
                dir_fd=package_fd,
                follow_symlinks=False,
            )
            package_lstat = os.stat(
                package.filename,
                dir_fd=package_fd,
                follow_symlinks=False,
            )
            if (
                not stat.S_ISREG(metadata_lstat.st_mode)
                or (metadata_lstat.st_dev, metadata_lstat.st_ino)
                != package.metadata_identity
                or not stat.S_ISREG(package_lstat.st_mode)
                or (package_lstat.st_dev, package_lstat.st_ino)
                != package.package_identity
            ):
                raise OSError("Host-prep package contents changed before cleanup.")
            os.unlink(package.filename, dir_fd=package_fd)
            os.unlink("meta.json", dir_fd=package_fd)
        finally:
            os.close(package_fd)
        os.rmdir(package.token, dir_fd=root_fd)

    @contextmanager
    def _active_package(self, token: str) -> Iterator[None]:
        cleaned_token = str(token or "").strip()
        with self._activity_lock:
            if self._active_tokens.get(cleaned_token, 0) > 0:
                raise ValueError(
                    "The selected staged ESXi package is already being installed."
                )
            self._active_tokens[cleaned_token] = 1
        try:
            yield
        finally:
            with self._activity_lock:
                self._active_tokens.pop(cleaned_token, None)

    def list_staged_packages(self) -> list[dict[str, Any]]:
        try:
            root_lstat = self.staging_root.lstat()
        except OSError:
            return []
        if not stat.S_ISDIR(root_lstat.st_mode):
            return []
        packages: list[dict[str, Any]] = []
        for package_dir in self.staging_root.iterdir():
            package = self._load_package(package_dir)
            if package is not None:
                packages.append(package)
        packages.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
        return packages

    @contextmanager
    def reserve_stage_upload(
        self,
        declared_bytes: int | None,
    ) -> Iterator[HostPrepStageReservation]:
        if declared_bytes is None:
            reserved_bytes = MAX_UPLOAD_BYTES
        elif type(declared_bytes) is not int or not 0 <= declared_bytes <= MAX_UPLOAD_BYTES:
            raise ValueError(
                f"declared_bytes must be between 0 and {MAX_UPLOAD_BYTES}."
            )
        else:
            reserved_bytes = declared_bytes

        self.staging_root.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex
        with self._activity_lock:
            staged_count, staged_bytes = self._scan_staged_usage_locked()
            reserved_count = len(self._pending_stage_reservations)
            pending_bytes = sum(self._pending_stage_reservations.values())
            if (
                staged_count + reserved_count + 1 > self.max_staged_packages
                or staged_bytes + pending_bytes + reserved_bytes > self.max_staged_bytes
            ):
                raise HostPrepStagingQuotaError(STAGING_QUOTA_ERROR)
            self._pending_stage_reservations[token] = reserved_bytes
        reservation = HostPrepStageReservation(token=token, max_bytes=reserved_bytes)
        try:
            yield reservation
        finally:
            with self._activity_lock:
                self._pending_stage_reservations.pop(token, None)

    def stage_package(self, filename: str, content: bytes) -> dict[str, Any]:
        with self.reserve_stage_upload(len(content)) as reservation:
            return self.stage_reserved_package(reservation, filename, content)

    def stage_reserved_package(
        self,
        reservation: HostPrepStageReservation,
        filename: str,
        content: bytes,
    ) -> dict[str, Any]:
        safe_filename = self._sanitize_filename(filename)
        if not content:
            raise ValueError("The uploaded ESXi package was empty.")
        if len(content) > MAX_UPLOAD_BYTES:
            raise ValueError(
                f"The uploaded ESXi package is too large ({len(content)} bytes). "
                f"Keep it under {MAX_UPLOAD_BYTES} bytes for this first-pass admin upload flow."
            )
        extension = Path(safe_filename).suffix.lower()
        install_mode = ALLOWED_UPLOAD_EXTENSIONS.get(extension)
        if install_mode is None:
            raise ValueError("Only ESXi .zip offline bundles and .vib packages are supported here.")

        token = reservation.token
        with self._activity_lock:
            reserved_bytes = self._pending_stage_reservations.get(token)
            if (
                reserved_bytes is None
                or reserved_bytes != reservation.max_bytes
                or len(content) > reserved_bytes
            ):
                raise HostPrepStagingQuotaError(STAGING_QUOTA_ERROR)
            staged_count, staged_bytes = self._scan_staged_usage_locked()
            if (
                staged_count + len(self._pending_stage_reservations)
                > self.max_staged_packages
                or staged_bytes + sum(self._pending_stage_reservations.values())
                > self.max_staged_bytes
            ):
                raise HostPrepStagingQuotaError(STAGING_QUOTA_ERROR)

        package_dir = self.work_root / f"{reservation.workspace_prefix}package"
        try:
            package_dir.mkdir(parents=False, exist_ok=False)
            (package_dir / safe_filename).write_bytes(content)
            metadata = {
                "token": token,
                "filename": safe_filename,
                "extension": extension,
                "install_mode": install_mode,
                "size_bytes": len(content),
                "created_at": utcnow().isoformat(),
            }
            (package_dir / "meta.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
            # Only a complete package gets among the packages, also when Admin stops in between.
            package_dir = package_dir.rename(self.staging_root / token)
            loaded_package = self._load_package(package_dir)
            if loaded_package is None:
                raise OSError("The staged package could not be verified after writing.")
            return loaded_package
        except BaseException:
            self._cleanup_failed_stage(package_dir, package_dir / safe_filename, package_dir / "meta.json")
            raise

    def _entry_has_pending_stage_reservation(self, entry_name: str) -> bool:
        if entry_name in self._pending_stage_reservations:
            return True
        if not entry_name.startswith(STAGING_UPLOAD_WORKSPACE_PREFIX):
            return False
        remainder = entry_name[len(STAGING_UPLOAD_WORKSPACE_PREFIX) :]
        token, separator, _suffix = remainder.partition("-")
        return (
            bool(separator)
            and PACKAGE_TOKEN_PATTERN.fullmatch(token) is not None
            and token in self._pending_stage_reservations
        )

    def _scan_staged_usage_locked(self) -> tuple[int, int]:
        root_fd: int | None = None
        try:
            root_lstat = self.staging_root.lstat()
            if not stat.S_ISDIR(root_lstat.st_mode):
                raise HostPrepStagingQuotaError(STAGING_QUOTA_ERROR)
            root_fd = os.open(
                self.staging_root,
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0),
            )
            root_fstat = os.fstat(root_fd)
            if (root_fstat.st_dev, root_fstat.st_ino) != (
                root_lstat.st_dev,
                root_lstat.st_ino,
            ):
                raise HostPrepStagingQuotaError(STAGING_QUOTA_ERROR)
            package_count = 0
            staged_bytes = 0
            with os.scandir(root_fd) as entries:
                for index, entry in enumerate(entries):
                    if index >= MAX_ACCOUNTING_ENTRIES:
                        raise HostPrepStagingQuotaError(STAGING_QUOTA_ERROR)
                    if self._entry_has_pending_stage_reservation(entry.name):
                        continue
                    try:
                        package = self._load_owned_package(
                            root_fd,
                            root_fstat,
                            entry.name,
                        )
                    except OSError as exc:
                        raise HostPrepStagingQuotaError(STAGING_QUOTA_ERROR) from exc
                    if package is None:
                        raise HostPrepStagingLeftoverError(STAGING_QUOTA_ERROR)
                    package_count += 1
                    staged_bytes += package.size_bytes
            self._staged_package_count = package_count
            self._staged_bytes = staged_bytes
            return package_count, staged_bytes
        except HostPrepStagingQuotaError:
            raise
        except OSError as exc:
            raise HostPrepStagingQuotaError(STAGING_QUOTA_ERROR) from exc
        finally:
            if root_fd is not None:
                os.close(root_fd)

    def _cleanup_failed_stage(
        self,
        package_dir: Path,
        package_path: Path,
        metadata_path: Path,
    ) -> None:
        for path in (metadata_path, package_path):
            try:
                path_stat = path.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                return
            if (
                not stat.S_ISREG(path_stat.st_mode)
                or path_stat.st_uid != self._service_uid
                or path_stat.st_nlink != 1
            ):
                return
            try:
                path.unlink()
            except OSError:
                return
        try:
            package_dir.rmdir()
        except OSError:
            return

    def install_package(
        self,
        payload: ESXiHostPrepInstallRequest,
        *,
        known_hosts_path: str | None = None,
    ) -> dict[str, Any]:
        with self._active_package(payload.upload_token):
            try:
                return self._install_package(payload, known_hosts_path=known_hosts_path)
            finally:
                cleanup_outcome = self._remove_completed_package(payload.upload_token)
                if cleanup_outcome != "removed":
                    logger.warning(
                        "Host-prep completed-package cleanup did not remove the artifact "
                        "outcome=%s",
                        cleanup_outcome,
                    )

    def _install_package(
        self,
        payload: ESXiHostPrepInstallRequest,
        *,
        known_hosts_path: str | None = None,
    ) -> dict[str, Any]:
        package = self.get_staged_package(payload.upload_token)
        local_path = Path(str(package["staged_path"]))
        filename = str(package.get("filename") or local_path.name)
        ssh_config = SSHConfig(
            enabled=True,
            host=payload.host,
            port=payload.port,
            user=payload.user,
            key_path=payload.key_path or "",
            password=payload.password or "",
            known_hosts_path=known_hosts_path,
            strict_host_key_checking=payload.strict_host_key_checking,
            timeout_seconds=payload.timeout_seconds,
            commands=[],
        )
        remote_name = self._build_remote_filename(str(package["token"]), str(package["filename"]))
        remote_path = f"/tmp/{remote_name}"

        operation = "connect"
        try:
            with self.probe_factory(ssh_config).open_client() as client:
                operation = "pre_upload_cleanup"
                pre_upload_cleanup = self._run_remote_command(
                    client,
                    f"rm -f {shlex.quote(remote_path)}",
                    payload.timeout_seconds,
                )
                if not pre_upload_cleanup.ok:
                    raise _PreUploadCleanupFailed(
                        "Unable to clear the previous ESXi temp file before upload: "
                        f"{ssh_failure_public_summary(pre_upload_cleanup)}"
                    )
                remote_cleanup_required = False
                try:
                    operation = "upload_package"
                    with ssh_deadline(client, MAX_TRANSFER_SECONDS), client.open_sftp() as sftp:
                        remote_cleanup_required = True
                        sftp.put(str(local_path), remote_path)
                    operation = "install_package"
                    install_command = self._build_install_command(remote_path, str(package["extension"]))
                    install_result = self._run_remote_command(client, install_command, payload.timeout_seconds)
                    operation = "verify_package"
                    verification = self._run_verification_commands(client, payload.timeout_seconds)
                finally:
                    if remote_cleanup_required:
                        try:
                            cleanup_result = self._run_remote_command(
                                client,
                                f"rm -f {shlex.quote(remote_path)}",
                                payload.timeout_seconds,
                            )
                        except Exception as exc:
                            cleanup_result = ssh_exception_result("cleanup_package", exc)
                        if not cleanup_result.ok:
                            logger.warning("Host-prep remote cleanup did not complete: %s", ssh_failure_public_summary(cleanup_result))
                operation = "close_session"
        except _PreUploadCleanupFailed:
            raise
        except Exception as exc:
            failure = ssh_exception_result(operation, exc)
            detail = f"ESXi host preparation failed during {operation}: {ssh_failure_public_summary(failure)}."
            if operation == "upload_package":
                detail += " The previous temp file was cleared before upload, so this was not a simple existing-file conflict."
            elif isinstance(exc, TimeoutError) and operation != "connect":
                detail += (f" Timed out while installing or verifying {filename} on ESXi host {payload.host} "
                           f"after {payload.timeout_seconds} seconds. ESXi package apply plus post-install "
                           "verification can take longer on some hosts; retry with a larger host-prep timeout.")
            raise ValueError(detail) from None

        detail = self._build_install_detail(package, install_result, verification, payload.host)
        return {
            "ok": install_result.ok,
            "detail": detail,
            "package": package,
            "remote_path": remote_path,
            "install_result": self._serialize_command_result("install_package", install_result),
            "verification": verification,
            "cleanup_result": self._serialize_command_result("cleanup_package", cleanup_result),
        }

    def get_staged_package(self, token: str) -> dict[str, Any]:
        raw_token = str(token or "")
        cleaned_token = raw_token.strip()
        if not cleaned_token:
            raise ValueError("A staged ESXi package token is required.")
        if raw_token != cleaned_token or PACKAGE_TOKEN_PATTERN.fullmatch(cleaned_token) is None:
            raise ValueError("The selected staged ESXi package token is invalid.")
        package = self._load_package(self.packages_path / cleaned_token)
        if package is None:
            raise ValueError("The selected staged ESXi package could not be found in the admin temp area.")
        return package

    @staticmethod
    def _sanitize_filename(filename: str) -> str:
        base_name = Path(str(filename or "")).name.strip()
        if not base_name:
            raise ValueError("An ESXi package filename is required.")
        sanitized = re.sub(r"[^A-Za-z0-9._-]+", "-", base_name).strip("._-")
        if not sanitized:
            raise ValueError("The ESXi package filename did not contain any safe characters to keep.")
        return sanitized[:255]

    @staticmethod
    def _build_remote_filename(token: str, filename: str) -> str:
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", filename).strip("._-") or "package.bin"
        return f"truenas-jbod-ui-{token[:12]}-{safe_name}"[:255]

    @staticmethod
    def _build_install_command(remote_path: str, extension: str) -> str:
        quoted_path = shlex.quote(remote_path)
        if extension == ".zip":
            return f"esxcli software component apply -d {quoted_path}"
        if extension == ".vib":
            return f"esxcli software vib install -v {quoted_path} --no-sig-check"
        raise ValueError(f"Unsupported ESXi package type: {extension}")

    def _load_package(self, package_dir: Path) -> dict[str, Any] | None:
        if ".." in package_dir.parts:
            return None
        root_fd: int | None = None
        try:
            root_lstat = self.staging_root.lstat()
            if not stat.S_ISDIR(root_lstat.st_mode):
                return None
            parent_lstat = package_dir.parent.lstat()
            if (parent_lstat.st_dev, parent_lstat.st_ino) != (
                root_lstat.st_dev,
                root_lstat.st_ino,
            ):
                return None
            if package_dir.parent.resolve(strict=True) != self.staging_root.resolve(strict=True):
                return None
            root_fd = os.open(
                self.staging_root,
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0),
            )
            root_fstat = os.fstat(root_fd)
            if (root_fstat.st_dev, root_fstat.st_ino) != (
                root_lstat.st_dev,
                root_lstat.st_ino,
            ):
                return None
            package = self._load_owned_package(root_fd, root_fstat, package_dir.name)
            if package is None:
                return None
            return {
                "token": package.token,
                "filename": package.filename,
                "extension": package.extension,
                "install_mode": package.install_mode,
                "size_bytes": package.size_bytes,
                "created_at": package.created_at_text,
                "staged_path": str(self.staging_root / package.token / package.filename),
            }
        except OSError:
            return None
        finally:
            if root_fd is not None:
                os.close(root_fd)

    @staticmethod
    def _run_remote_command(client: Any, command: str, timeout_seconds: int) -> SSHCommandResult:
        # The names appear in the log only; the connection is the caller's.
        config = SSHConfig(enabled=True, host="the ESXi host", user="host-prep", timeout_seconds=max(1, int(timeout_seconds)))
        return SSHProbe(config).run_on_client(client, command, timeout_seconds)

    def _run_verification_commands(self, client: Any, timeout_seconds: int) -> dict[str, Any]:
        command_map = {
            "component_list": "esxcli --formatter=csv software component list",
            "vib_list": "esxcli --formatter=csv software vib list",
            # ESXi 7 installs /opt/lsi/storcli64; ESXi 8 installs /opt/storcli/bin and runs it only
            # through `esxcli storcli`, which appears after the post-install reboot.
            "storcli_paths": (
                "if [ -f /opt/lsi/storcli64/storcli64 ] && [ -x /opt/lsi/storcli64/storcli64 ]; then "
                "printf 'executable\\n'; "
                "elif [ -f /opt/storcli/bin/storcli64 ] && [ -x /opt/storcli/bin/storcli64 ]; then "
                "printf 'executable\\n'; "
                "elif [ -d /opt/lsi/storcli64 ] && [ -r /opt/lsi/storcli64 ] && [ -x /opt/lsi/storcli64 ]; then "
                "printf 'absent\\n'; else exit 1; fi"
            ),
            "storcli_show": "/opt/lsi/storcli64/storcli64 show J",
            "storcli_plugin_show": "esxcli storcli system show ctrlcount --json --nolog",
            "adapter_list": "esxcli storage core adapter list",
            "pcipassthru_list": "esxcli hardware pci pcipassthru list",
            "megaraid_pci": "lspci",
        }
        until = time.monotonic() + max(timeout_seconds, VERIFICATION_SECONDS)
        raw_results = {}
        for name, command in command_map.items():
            remaining = min(timeout_seconds, until - time.monotonic())
            raw_results[name] = self._run_remote_command(client, command, remaining) if remaining > 0 else (
                SSHCommandResult(command=command, ok=False, local_failure=SSHLocalFailure("timeout"))
            )

        def successful_stdout(name: str) -> str | None:
            result = raw_results[name]
            return result.stdout.strip() if result.ok and result.exit_code == 0 else None

        package_states = [
            self._package_listing_evidence(successful_stdout(name))
            for name in ("component_list", "vib_list")
        ]
        package_installed = self._combine_presence(package_states)
        executable_output = successful_stdout("storcli_paths")
        executable_available = {"executable": True, "absent": False}.get(executable_output)
        controller_count = next(
            (count for name in ("storcli_show", "storcli_plugin_show")
             if (count := self._extract_controller_count(successful_stdout(name) or "")) is not None),
            None,
        )
        installed = self._combine_presence([package_installed, executable_available])
        if controller_count is not None:
            installed = True
        megaraid_pci_addresses = self._extract_megaraid_pci_addresses(successful_stdout("megaraid_pci") or "")
        passthrough_enabled_addresses = self._extract_enabled_passthrough_addresses(
            successful_stdout("pcipassthru_list") or ""
        )
        megaraid_passthrough_addresses = [
            address for address in megaraid_pci_addresses if address in passthrough_enabled_addresses
        ]
        results = {name: self._serialize_command_result(name, result) for name, result in raw_results.items()}
        results["summary"] = {
            "storcli_installed": installed,
            "package_installed": package_installed,
            "executable_available": executable_available,
            "controller_count": controller_count,
            "controller_visible": bool(controller_count and controller_count > 0),
            "megaraid_pci_addresses": megaraid_pci_addresses,
            "passthrough_enabled_addresses": passthrough_enabled_addresses,
            "megaraid_passthrough_addresses": megaraid_passthrough_addresses,
            "detail": self._build_verification_detail(installed, controller_count, megaraid_passthrough_addresses),
        }
        return results

    @staticmethod
    def _combine_presence(states: list[bool | None]) -> bool | None:
        if any(state is True for state in states):
            return True
        return False if all(state is False for state in states) else None

    @staticmethod
    def _package_listing_evidence(output: str | None) -> bool | None:
        if output is None:
            return None
        try:
            reader = csv.DictReader(io.StringIO(output), strict=True)
            fields = reader.fieldnames
            if not fields or fields.count("Name") != 1 or len(set(fields)) != len(fields):
                return None
            names = []
            for row in reader:
                name = row.get("Name")
                if (None in row or any(value is None for value in row.values())
                        or not isinstance(name, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) is None):
                    return None
                names.append(name.lower())
        except (csv.Error, TypeError):
            return None
        # Match package names, never descriptions, shell errors or substrings.
        return any(re.fullmatch(r"(?:bcm-)?(?:vmware-)?storcli(?:64)?", name) for name in names)

    @staticmethod
    def _serialize_command_result(operation: str, result: SSHCommandResult) -> dict[str, Any]:
        return {
            "operation": operation,
            "ok": result.ok,
            "reason": None if result.ok else ssh_failure_reason(result),
            "exit_code": result.exit_code,
        }

    @staticmethod
    def _extract_controller_count(output: str) -> int | None:
        try:
            payload = json.loads(output)
        except ValueError:
            # Some supported StorCLI versions emit text despite the J argument.
            matches = [match for line in output.splitlines() if (
                match := re.fullmatch(r"(?:Number of Controllers|Controller Count)\s*=\s*([0-9]+)\s*", line))]
            return int(matches[0][1]) if len(matches) == 1 else None
        if not isinstance(payload, dict):
            return None
        controllers = payload.get("Controllers")
        if not isinstance(controllers, list) or not controllers:
            return None
        counts = []
        for controller in controllers:
            if not isinstance(controller, dict):
                return None
            status = controller.get("Command Status")
            data = controller.get("Response Data")
            if not isinstance(status, dict) or status.get("Status") != "Success" or not isinstance(data, dict):
                return None
            # `storcli show J` says "Number of Controllers"; ESXi 8's ctrlcount says "Controller Count".
            count = data.get("Number of Controllers", data.get("Controller Count"))
            if type(count) is not int or count < 0:
                return None
            counts.append(count)
        return counts[0] if len(set(counts)) == 1 else None

    @classmethod
    def _extract_megaraid_pci_addresses(cls, output: str) -> list[str]:
        addresses: list[str] = []
        for raw_line in output.splitlines():
            if "megaraid" not in raw_line.lower():
                continue
            match = re.search(r"(?im)^\s*([0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7])\b", raw_line)
            if not match:
                continue
            address = match.group(1).lower()
            if address not in addresses:
                addresses.append(address)
        return addresses

    @classmethod
    def _extract_enabled_passthrough_addresses(cls, output: str) -> list[str]:
        addresses: list[str] = []
        for raw_line in output.splitlines():
            match = re.search(
                r"(?im)^\s*([0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7])\s+true\b",
                raw_line,
            )
            if not match:
                continue
            address = match.group(1).lower()
            if address not in addresses:
                addresses.append(address)
        return addresses

    @classmethod
    def _build_verification_detail(
        cls,
        installed: bool | None,
        controller_count: int | None,
        megaraid_passthrough_addresses: list[str] | None = None,
    ) -> str:
        if controller_count and controller_count > 0:
            return f"StorCLI can see {controller_count} controller(s) on this ESXi host."
        if installed is True and controller_count == 0:
            detail = "StorCLI is present, but no compatible MegaRAID controller is currently visible to it on this ESXi host."
        elif installed is True:
            detail = "StorCLI package or executable evidence is present; controller visibility is unknown."
        elif installed is False:
            detail = "StorCLI verification found no supported package or executable; controller visibility is unknown."
        else:
            detail = "StorCLI installation and controller visibility could not be verified."
        if megaraid_passthrough_addresses:
            address_list = ", ".join(megaraid_passthrough_addresses)
            detail += (
                f" A Broadcom MegaRAID device is configured for PCI passthrough ({address_list}). "
                "ESXi will not bind that device to lsi_mr3 or expose it to StorCLI until passthrough "
                "is disabled and the host is rebooted."
            )
        return detail

    @classmethod
    def _build_install_detail(
        cls,
        package: dict[str, Any],
        install_result: SSHCommandResult,
        verification: dict[str, Any],
        target: str = "the host",
    ) -> str:
        filename = str(package.get("filename") or "package")
        if install_result.local_failure is not None:
            # The command was sent, but its result was never read: the host may still be working on it.
            listing = "vib" if package.get("extension") == ".vib" else "component"
            return (
                f"It is unknown whether {filename} was installed on {target} ({ssh_failure_public_summary(install_result)}). "
                f"The install can still be running there. Check `esxcli software {listing} list` on the host "
                "before you install it again."
            )
        if not install_result.ok:
            return f"Uploaded {filename}, but the ESXi install command failed: {ssh_failure_public_summary(install_result)}"
        verification_summary = verification.get("summary") if isinstance(verification, dict) else {}
        detail = (
            verification_summary.get("detail")
            if isinstance(verification_summary, dict)
            else None
        )
        # Match per line: the host controls this output, and `^\s*` under MULTILINE rescans it from every line.
        if any(re.fullmatch(r"\s*Reboot Required:\s*true\s*", line, re.IGNORECASE)
               for line in install_result.stdout.splitlines()):
            detail = (
                f"{detail or ''} ESXi says the host must reboot before the package takes effect. "
                "On ESXi 8 the `esxcli storcli` commands this app reads appear only after that reboot."
            ).strip()
        if detail:
            return f"Uploaded {filename} and completed the ESXi install command. {detail}"
        return f"Uploaded {filename} and completed the ESXi install command."
