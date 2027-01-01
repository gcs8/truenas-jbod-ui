from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, model_validator

from app.compose_profiles import kubernetes_runtime, mode_without_fs_group
from history_service.backup_capacity import require_space

_ARCHIVE_PREFIX = "jbod-scheduled-backup-"
_ARCHIVE_SUFFIX = ".tar.zst.enc"
# FULL backups default to tar.zst in the TJBENC02 envelope (#397). Set
# BACKUP_FULL_ARCHIVE_FORMAT=7z for archives older app versions and plain
# 7-Zip can open.
DEFAULT_FULL_ARCHIVE_FORMAT = "tar.zst"
FULL_ARCHIVE_FORMAT_ENV = "BACKUP_FULL_ARCHIVE_FORMAT"
_FULL_ARCHIVE_FORMATS = ("7z", "tar.zst")
_ARCHIVE_NAME = re.compile(
    r"^jbod-scheduled-backup-(?P<timestamp>[0-9]{8}T[0-9]{6}Z)-"
    r"(?P<nonce>[0-9a-f]{8})(?:\.7z|\.tar\.zst\.enc)$"
)
_MAX_PASSPHRASE_BYTES = 512
_MAX_STATUS_BYTES = 64 * 1024
_MAX_FILES_BYTES = 4 * 1024 * 1024
FILES_SCHEMA_VERSION = 1
_COPY_CHUNK_BYTES = 1024 * 1024
_STATUS_SCHEMA_VERSION = 1
_SHARED_STATUS_DIRECTORY_MODE = 0o2750
_SHARED_STATUS_FILE_MODE = 0o640
logger = logging.getLogger(__name__)
_STATUS_FIELDS = {
    "schema_version",
    "enabled",
    "included_groups",
    "success_count",
    "failure_count",
    "last_attempt_at",
    "last_success_at",
    "last_failure_at",
    "last_size_bytes",
    "last_sha256",
    "last_artifact_name",
    "last_absent_groups",
    "last_retention_removed",
    "last_error_code",
}


def validate_scheduled_backup_status(
    payload: dict[str, Any],
    *,
    expected_groups: tuple[str, ...] | None = None,
) -> None:
    if set(payload) != _STATUS_FIELDS:
        raise ValueError("Scheduled backup status is invalid.")
    if payload.get("schema_version") != _STATUS_SCHEMA_VERSION or payload.get("enabled") is not True:
        raise ValueError("Scheduled backup status is invalid.")
    included_groups = payload.get("included_groups")
    if (
        not isinstance(included_groups, list)
        or not included_groups
        or any(not isinstance(group, str) or not group for group in included_groups)
        or len(included_groups) != len(set(included_groups))
        or (expected_groups is not None and set(included_groups) != set(expected_groups))
    ):
        raise ValueError("Scheduled backup status is invalid.")
    for key in ("success_count", "failure_count", "last_retention_removed"):
        value = payload.get(key)
        if type(value) is not int or value < 0:
            raise ValueError("Scheduled backup status is invalid.")
    success_count = payload["success_count"]
    size_bytes = payload.get("last_size_bytes")
    if size_bytes is not None and (type(size_bytes) is not int or size_bytes < 0):
        raise ValueError("Scheduled backup status is invalid.")
    for key in ("last_attempt_at", "last_success_at", "last_failure_at"):
        value = payload.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError("Scheduled backup status is invalid.")  # noqa: TRY004
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("Scheduled backup status is invalid.") from exc
        if parsed.tzinfo is None:
            raise ValueError("Scheduled backup status is invalid.")
    digest = payload.get("last_sha256")
    if digest is not None and (
        not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
    ):
        raise ValueError("Scheduled backup status is invalid.")
    artifact_name = payload.get("last_artifact_name")
    if artifact_name is not None and (
        not isinstance(artifact_name, str) or _ARCHIVE_NAME.fullmatch(artifact_name) is None
    ):
        raise ValueError("Scheduled backup status is invalid.")
    success_evidence = (
        payload.get("last_success_at"),
        size_bytes,
        digest,
        artifact_name,
    )
    has_success_evidence = any(value is not None for value in success_evidence)
    if success_count == 0 and has_success_evidence:
        raise ValueError("Scheduled backup status is invalid.")
    if has_success_evidence and (
        success_evidence[0] is None
        or type(size_bytes) is not int
        or size_bytes <= 0
        or digest is None
        or artifact_name is None
    ):
        raise ValueError("Scheduled backup status is invalid.")
    absent_groups = payload.get("last_absent_groups")
    if (
        not isinstance(absent_groups, list)
        or any(not isinstance(group, str) for group in absent_groups)
        or len(absent_groups) != len(set(absent_groups))
        or not set(absent_groups).issubset(included_groups)
    ):
        raise ValueError("Scheduled backup status is invalid.")
    error_code = payload.get("last_error_code")
    if error_code is not None and (
        not isinstance(error_code, str)
        or re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,127}", error_code) is None
    ):
        raise ValueError("Scheduled backup status is invalid.")


def _read_json_object(path: str | Path, limit: int) -> dict[str, Any] | None:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    # Do not wait for a writer before fstat can reject a nonregular file.
    flags |= getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(Path(path), flags)
    except OSError:
        return None
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or mode_without_fs_group(metadata) & 0o022
            or metadata.st_size > limit
        ):
            return None
        with os.fdopen(os.dup(descriptor), "rb") as stream:
            content = stream.read(limit + 1)
        if len(content) > limit:
            return None
    except OSError:
        return None  # A read can fail even after the file opened.
    finally:
        os.close(descriptor)
    try:
        payload = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def files_path(status_file: str | Path) -> Path:
    """A second file, because app versions that are already installed refuse a status file with new fields."""
    path = Path(status_file)
    return path.with_name(f"{path.stem}-files.json")


def files_problem(payload: dict[str, Any]) -> dict[str, str] | None:
    found = payload.get("problem")
    if isinstance(found, dict) and all(isinstance(found.get(key), str) for key in ("error", "what_to_do")):
        return found
    return None


def cleanup_problem(status_file: str | Path, status: dict[str, Any] | None) -> str | None:
    """Why the one-shot job's last clean-up failed, "" if it did not, or None if that is not known.

    The backup scheduler writes the same status file but not this one. After a switch
    to it, the newest backup is not listed here and the old answer no longer counts.
    """
    payload = _read_json_object(files_path(status_file), _MAX_FILES_BYTES) or {}
    archives = payload.get("archives")
    if payload.get("schema_version") != FILES_SCHEMA_VERSION or not isinstance(archives, dict):
        return None
    if (status or {}).get("last_artifact_name") not in archives:
        return None
    found = files_problem(payload)
    return f"{found['error'].rstrip('.')}. {found['what_to_do']}" if found else ""


def read_scheduled_backup_status(path: str | Path) -> dict[str, Any] | None:
    payload = _read_json_object(path, _MAX_STATUS_BYTES)
    if payload is None:
        return None
    try:
        validate_scheduled_backup_status(payload)
    except ValueError:
        return None
    return payload


class ScheduledBackupSettings(BaseModel):
    enabled: bool = False
    destination_dir: str | None = None
    status_file: str | None = None
    retention_count: int = 0
    included_groups: list[str] = Field(default_factory=list)
    passphrase_file: str | None = None
    app_gid: int | None = None
    archive_format: str = DEFAULT_FULL_ARCHIVE_FORMAT

    @model_validator(mode="after")
    def validate_enabled_settings(self) -> ScheduledBackupSettings:
        if self.archive_format not in _FULL_ARCHIVE_FORMATS:
            raise ValueError(f"{FULL_ARCHIVE_FORMAT_ENV} in .env must be one of {', '.join(_FULL_ARCHIVE_FORMATS)}.")
        if not self.enabled:
            return self
        if not str(self.destination_dir or "").strip():
            raise ValueError("SCHEDULED_BACKUP_DIR in .env must be set when SCHEDULED_BACKUP_ENABLED is true.")
        if not str(self.status_file or "").strip():
            raise ValueError("SCHEDULED_BACKUP_STATUS_FILE in .env must be set when SCHEDULED_BACKUP_ENABLED is true.")
        if self.retention_count <= 0:
            raise ValueError("SCHEDULED_BACKUP_RETENTION_COUNT in .env must be 1 or more.")
        groups = [str(group).strip() for group in self.included_groups if str(group).strip()]
        if not groups:
            raise ValueError("SCHEDULED_BACKUP_INCLUDED_GROUPS_JSON in .env must name at least one group.")
        if len(groups) != len(set(groups)):
            raise ValueError("SCHEDULED_BACKUP_INCLUDED_GROUPS_JSON in .env must name each group once.")
        if not str(self.passphrase_file or "").strip():
            raise ValueError("SCHEDULED_BACKUP_PASSPHRASE_FILE in .env must be set when SCHEDULED_BACKUP_ENABLED is true.")
        if type(self.app_gid) is not int or self.app_gid <= 0:
            raise ValueError("APP_GID in .env must be a positive whole number.")
        self.destination_dir = str(self.destination_dir).strip()
        self.status_file = str(self.status_file).strip()
        self.included_groups = groups
        self.passphrase_file = str(self.passphrase_file).strip()
        return self

class ScheduledBackupRunner:
    def __init__(
        self,
        backup_service: Any,
        *,
        destination_dir: str | Path,
        status_file: str | Path,
        passphrase_file: str | Path,
        included_groups: list[str] | tuple[str, ...],
        retention_count: int,
        app_gid: int,
        clock: Callable[[], datetime] | None = None,
        apply_retention: bool = True,
        rotation: Callable[..., Any] | None = None,
        archive_format: str = DEFAULT_FULL_ARCHIVE_FORMAT,
        before_write: Callable[[str], None] | None = None,
        before_publish: Callable[[Path, Path], None] | None = None,
        count_contents: Callable[[Any], frozenset[str] | None] | None = None,
    ) -> None:
        self.backup_service = backup_service
        self.destination_dir = Path(destination_dir)
        self.status_file = Path(status_file)
        self.passphrase_file = Path(passphrase_file)
        self.included_groups = tuple(included_groups)
        self.retention_count = int(retention_count)
        self.app_gid = int(app_gid)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        # The backup scheduler sidecar grooms through the artifact catalog and
        # lifecycle manager instead, so it turns the filename-pattern pruning off.
        self.apply_retention = bool(apply_retention)
        self.archive_format = archive_format
        self.last_manifest: dict[str, Any] | None = None
        self.last_contents: frozenset[str] | None = None
        self.last_history_started_at: str | None = None
        self.before_write = before_write
        self.before_publish = before_publish
        self._count_contents = count_contents
        # Passed in, because the main UI imports this module only to read the status.
        if self.apply_retention and rotation is None:
            raise ValueError("Scheduled backup retention needs the one-shot rotation.")
        self._rotation_factory = rotation
        self._rotation: Any = None

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @staticmethod
    def _ensure_private_directory(path: Path, *, label: str) -> None:
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
        metadata = path.lstat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or path.is_symlink()
            or mode_without_fs_group(metadata) & 0o022
        ):
            raise ValueError(f"Scheduled backup {label} must be a private directory.")

    @staticmethod
    def _ensure_shared_status_directory(path: Path, *, app_gid: int) -> os.stat_result:
        try:
            metadata = path.lstat()
        except OSError as exc:
            raise ValueError(
                "Scheduled backup shared status directory must be pre-created."
            ) from exc
        process_groups = {os.getegid(), *os.getgroups()}
        if kubernetes_runtime():
            # The volume belongs to root there, and fsGroup decides its group and mode.
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or mode_without_fs_group(metadata) & 0o022
                or metadata.st_gid not in process_groups
            ):
                raise ValueError(
                    "The folder for the backup status must be on a volume that belongs to the pod's fsGroup."
                )
            return metadata
        if (
            type(app_gid) is not int
            or app_gid <= 0
            or not stat.S_ISDIR(metadata.st_mode)
            or path.is_symlink()
            or stat.S_IMODE(metadata.st_mode) != _SHARED_STATUS_DIRECTORY_MODE
            or metadata.st_uid != os.geteuid()
            or metadata.st_gid != app_gid
            or app_gid not in process_groups
        ):
            raise ValueError(
                "Scheduled backup shared status directory must be owned by the backup "
                "user, use an accessible application group, and have mode 2750."
            )
        return metadata

    def _ensure_directories(self) -> None:
        self._ensure_private_directory(self.destination_dir, label="destination")
        self._ensure_shared_status_directory(self.status_file.parent, app_gid=self.app_gid)

    def _read_passphrase(self) -> str:
        return self.read_passphrase(self.passphrase_file)

    @staticmethod
    def read_passphrase(path: Path) -> str:
        # A file in a Kubernetes Secret volume is always a link.
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | (0 if kubernetes_runtime() else getattr(os, "O_NOFOLLOW", 0))
        try:
            descriptor = os.open(path, flags)
        except OSError as exc:
            raise ValueError("Scheduled backup passphrase must be a private regular file.") from exc
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or mode_without_fs_group(metadata) & 0o077:
                raise ValueError("Scheduled backup passphrase must be a private regular file.")
            content = os.read(descriptor, _MAX_PASSPHRASE_BYTES + 1)
            if len(content) > _MAX_PASSPHRASE_BYTES or os.read(descriptor, 1):
                raise ValueError("Scheduled backup passphrase file exceeds its size limit.")
        finally:
            os.close(descriptor)
        try:
            passphrase = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("Scheduled backup passphrase file must contain UTF-8 text.") from exc
        if passphrase.endswith("\r\n"):
            passphrase = passphrase[:-2]
        elif passphrase.endswith("\n"):
            passphrase = passphrase[:-1]
        if "\x00" in passphrase:
            raise ValueError("Scheduled backup passphrase contains invalid characters.")
        if "\r" in passphrase or "\n" in passphrase:
            raise ValueError("Scheduled backup passphrase has ambiguous newline content.")
        if not passphrase:
            raise ValueError("Scheduled backup passphrase file must not be empty.")
        return passphrase

    def _validate_scope(self) -> None:
        if self.retention_count <= 0:
            raise ValueError("Scheduled backup retention count must be positive.")
        if not self.included_groups or len(self.included_groups) != len(set(self.included_groups)):
            raise ValueError("Scheduled backup included groups must be explicit and unique.")
        self.backup_service.validate_scheduled_backup_scope(list(self.included_groups))

    def _validate_inputs(self) -> str:
        self._validate_scope()
        return self._read_passphrase()

    def validate_configuration(self) -> str:
        self._ensure_directories()
        return self._validate_inputs()

    @contextmanager
    def _destination_lock(self) -> Iterator[None]:
        lock_path = self.destination_dir / ".scheduled-backup.lock"
        flags = (
            os.O_RDWR
            | os.O_CREAT
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        try:
            descriptor = os.open(lock_path, flags, 0o600)
        except OSError as exc:
            raise RuntimeError("Scheduled backup lock could not be opened.") from exc
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or mode_without_fs_group(metadata) & 0o077:
                raise RuntimeError("Scheduled backup lock is not private.")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Scheduled backup is already running.") from exc
            yield
        finally:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)

    def _default_status(self) -> dict[str, Any]:
        return {
            "schema_version": _STATUS_SCHEMA_VERSION,
            "enabled": True,
            "included_groups": list(self.included_groups),
            "success_count": 0,
            "failure_count": 0,
            "last_attempt_at": None,
            "last_success_at": None,
            "last_failure_at": None,
            "last_size_bytes": None,
            "last_sha256": None,
            "last_artifact_name": None,
            "last_absent_groups": [],
            "last_retention_removed": 0,
            "last_error_code": None,
        }

    def _validate_status(self, payload: dict[str, Any]) -> None:
        validate_scheduled_backup_status(payload)

    def _reconcile_status_groups(self, status: dict[str, Any]) -> bool:
        previous_groups = tuple(status["included_groups"])
        if previous_groups == self.included_groups:
            return False
        status["included_groups"] = list(self.included_groups)
        if set(previous_groups) == set(self.included_groups):
            logger.info(
                "Scheduled backup included-group order changed; retaining compatible success "
                "evidence: previous_groups=%s included_groups=%s",
                list(previous_groups),
                list(self.included_groups),
            )
            return False
        status.update(
            {
                "last_success_at": None,
                "last_size_bytes": None,
                "last_sha256": None,
                "last_artifact_name": None,
                "last_absent_groups": [],
                "last_retention_removed": 0,
            }
        )
        logger.info(
            "Scheduled backup included-group scope changed; clearing incompatible success "
            "evidence: previous_groups=%s included_groups=%s",
            list(previous_groups),
            list(self.included_groups),
        )
        return True

    def _read_status(self) -> dict[str, Any]:
        if not self.status_file.exists():
            return self._default_status()
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(self.status_file, flags)
        except OSError as exc:
            raise ValueError("Scheduled backup status could not be read.") from exc
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > _MAX_STATUS_BYTES:
                raise ValueError("Scheduled backup status is invalid.")
            content = os.read(descriptor, _MAX_STATUS_BYTES + 1)
        finally:
            os.close(descriptor)
        try:
            payload = json.loads(content)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Scheduled backup status is invalid.") from exc
        if not isinstance(payload, dict):
            raise ValueError(  # noqa: TRY004 - keep all status rejections generic
                "Scheduled backup status is invalid."
            )
        self._validate_status(payload)
        return payload

    def _write_status(self, status: dict[str, Any]) -> None:
        self._write_shared(self.status_file, status, _MAX_STATUS_BYTES)

    def _open_rotation(self) -> Any:
        assert self._rotation_factory is not None
        path = files_path(self.status_file)
        return self._rotation_factory(
            self.backup_service, self.destination_dir, self.retention_count, self._owned_archive,
            load=lambda: _read_json_object(path, _MAX_FILES_BYTES),
            save=lambda payload: self._write_shared(path, payload, _MAX_FILES_BYTES),
        )

    def _write_shared(self, path: Path, status: dict[str, Any], limit: int) -> None:
        content = (json.dumps(status, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        if len(content) > limit:
            raise ValueError("Scheduled backup status exceeds its size limit.")
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        descriptor: int | None = None
        try:
            descriptor = os.open(
                temporary,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0),
                _SHARED_STATUS_FILE_MODE,
            )
            os.fchmod(descriptor, _SHARED_STATUS_FILE_MODE)
            status_directory = self._ensure_shared_status_directory(
                self.status_file.parent,
                app_gid=self.app_gid,
            )
            temporary_metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(temporary_metadata.st_mode)
                or temporary_metadata.st_uid != os.geteuid()
                or temporary_metadata.st_gid != status_directory.st_gid
                or stat.S_IMODE(temporary_metadata.st_mode) != _SHARED_STATUS_FILE_MODE
            ):
                raise RuntimeError("Scheduled backup status ownership could not be established.")
            with os.fdopen(descriptor, "wb") as stream:
                descriptor = None
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            directory_descriptor = os.open(
                self.status_file.parent,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
            )
            try:
                os.fsync(directory_descriptor)
            finally:
                os.close(directory_descriptor)
        finally:
            if descriptor is not None:
                os.close(descriptor)
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _owned_archive(path: Path) -> bool:
        try:
            metadata = path.lstat()
        except OSError:
            return False
        return stat.S_ISREG(metadata.st_mode) and _ARCHIVE_NAME.fullmatch(path.name) is not None

    def _publish(
        self,
        source: Path,
        target: Path,
        *,
        passphrase: str,
    ) -> tuple[int, str, list[str]]:
        require_space(target.parent, source.stat().st_size, "Scheduled backup")
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        if self.before_write is not None:
            self.before_write(temporary.name)
        descriptor: int | None = None
        identity_mismatch = False
        try:
            descriptor = os.open(
                temporary,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            with source.open("rb") as input_stream, os.fdopen(descriptor, "wb") as output_stream:
                descriptor = None
                shutil.copyfileobj(input_stream, output_stream, length=_COPY_CHUNK_BYTES)
                output_stream.flush()
                os.fsync(output_stream.fileno())
            preflight = self.backup_service.preflight_scheduled_bundle_file(
                temporary,
                passphrase=passphrase,
                expected_groups=list(self.included_groups),
            )
            contents = preflight.get("contents") if isinstance(preflight, dict) else None
            self.last_contents = frozenset(contents) if isinstance(contents, list) else None
            self.last_history_started_at = preflight.get("history_started_at") if isinstance(preflight, dict) else None
            source_metadata = temporary.lstat()
            # Scheduler ownership must be durable before the final name exists.
            # The standalone runner keeps its existing retention/status contract.
            if self._rotation is not None:
                self._rotation.remember(target.name, source_metadata.st_size, preflight)
            if self.before_publish is not None:
                self.before_publish(temporary, target)
            os.link(temporary, target, follow_symlinks=False)
            target_descriptor: int | None = None
            try:
                target_descriptor = os.open(
                    target,
                    os.O_RDONLY
                    | getattr(os, "O_CLOEXEC", 0)
                    | getattr(os, "O_NOFOLLOW", 0),
                )
                target_metadata = os.fstat(target_descriptor)
                if (
                    not stat.S_ISREG(target_metadata.st_mode)
                    or (target_metadata.st_dev, target_metadata.st_ino)
                    != (source_metadata.st_dev, source_metadata.st_ino)
                ):
                    identity_mismatch = True
                    raise RuntimeError("Scheduled backup publication identity changed.")
                digest = hashlib.sha256()
                while chunk := os.read(target_descriptor, _COPY_CHUNK_BYTES):
                    digest.update(chunk)
                size_bytes = target_metadata.st_size

                directory_descriptor = os.open(
                    self.destination_dir,
                    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
                )
                try:
                    os.fsync(directory_descriptor)
                finally:
                    os.close(directory_descriptor)

                linked_metadata = target.lstat()
                descriptor_metadata = os.fstat(target_descriptor)
                if (
                    not stat.S_ISREG(linked_metadata.st_mode)
                    or (linked_metadata.st_dev, linked_metadata.st_ino)
                    != (source_metadata.st_dev, source_metadata.st_ino)
                    or (descriptor_metadata.st_dev, descriptor_metadata.st_ino)
                    != (source_metadata.st_dev, source_metadata.st_ino)
                    or descriptor_metadata.st_nlink != 2
                ):
                    identity_mismatch = True
                    raise RuntimeError("Scheduled backup publication identity changed.")

                temporary.unlink()
                directory_descriptor = os.open(
                    self.destination_dir,
                    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
                )
                try:
                    os.fsync(directory_descriptor)
                finally:
                    os.close(directory_descriptor)

                published_metadata = target.lstat()
                descriptor_metadata = os.fstat(target_descriptor)
                if (
                    not stat.S_ISREG(published_metadata.st_mode)
                    or (published_metadata.st_dev, published_metadata.st_ino)
                    != (source_metadata.st_dev, source_metadata.st_ino)
                    or (descriptor_metadata.st_dev, descriptor_metadata.st_ino)
                    != (source_metadata.st_dev, source_metadata.st_ino)
                    or descriptor_metadata.st_nlink != 1
                ):
                    identity_mismatch = True
                    raise RuntimeError("Scheduled backup publication identity changed.")
            except OSError as exc:
                identity_mismatch = True
                raise RuntimeError("Scheduled backup publication identity changed.") from exc
            finally:
                if target_descriptor is not None:
                    os.close(target_descriptor)
            absent_groups = preflight.get("absent_groups", []) if isinstance(preflight, dict) else []
            return size_bytes, digest.hexdigest(), list(absent_groups)
        finally:
            if descriptor is not None:
                os.close(descriptor)
            if not identity_mismatch:
                temporary.unlink(missing_ok=True)

    def save_copy(self, name: str) -> Path | None:
        """One checked backup outside the schedule, which no clean-up deletes. None if there is nothing to back up."""
        self._ensure_private_directory(self.destination_dir, label="destination")
        passphrase = self._validate_inputs()
        artifact = self.backup_service.export_scheduled_bundle_to_file(
            passphrase=passphrase, included_paths=list(self.included_groups), archive_format=self.archive_format,
        )
        try:
            if not artifact.manifest["files"]:
                return None
            target = self.destination_dir / f"{name}{'.7z' if artifact.filename.endswith('.7z') else _ARCHIVE_SUFFIX}"
            try:
                self._publish(artifact.path, target, passphrase=passphrase)
            except FileExistsError as exc:
                raise ValueError(f"{target} already exists and is never overwritten. Nothing was changed. Run the same command again.") from exc
            return target
        finally:
            artifact.cleanup()

    def _status_absent_groups(self, absent_groups: list[str], filename: str) -> list[str]:
        absent = list(absent_groups)
        history_counts = getattr(self._rotation, "history_counts", None)
        if (
            "history_db" in self.included_groups
            and "history_db" not in absent
            and (
                (self.last_contents is not None and "history_db" not in self.last_contents)
                or (callable(history_counts) and not history_counts(filename))
            )
        ):
            absent.append("history_db")
        return absent

    def run_once(self) -> dict[str, Any]:
        self._ensure_shared_status_directory(self.status_file.parent, app_gid=self.app_gid)
        attempted_at = self._now()
        check_disk = getattr(self._rotation_factory, "require_disk", None) if self.apply_retention else None
        if check_disk:
            try:
                check_disk(self.status_file, self.destination_dir)
            except ConnectionError as exc:
                status = self._read_status()
                status.update(last_attempt_at=attempted_at.isoformat(), last_failure_at=attempted_at.isoformat(),
                              failure_count=status["failure_count"] + 1, last_error_code=type(exc).__name__)
                self._write_status(status)
                raise
        self._ensure_private_directory(self.destination_dir, label="destination")
        artifact = None
        with self._destination_lock():
            status = self._read_status()
            status["last_attempt_at"] = attempted_at.isoformat()
            try:
                self._validate_scope()
                self._rotation = self._open_rotation() if self.apply_retention else None
                scope_changed = self._reconcile_status_groups(status)
                if scope_changed:
                    self._write_status(status)
                passphrase = self._read_passphrase()
                artifact = self.backup_service.export_scheduled_bundle_to_file(
                    passphrase=passphrase,
                    included_paths=list(self.included_groups),
                    archive_format=self.archive_format,
                )
                if check_disk:
                    check_disk(self.status_file, self.destination_dir)
                archive_suffix = ".7z" if artifact.filename.endswith(".7z") else _ARCHIVE_SUFFIX
                filename = (
                    f"{_ARCHIVE_PREFIX}{attempted_at.strftime('%Y%m%dT%H%M%SZ')}-"
                    f"{uuid.uuid4().hex[:8]}{archive_suffix}"
                )
                size_bytes, digest, absent_groups = self._publish(
                    artifact.path,
                    self.destination_dir / filename,
                    passphrase=passphrase,
                )
                manifest = getattr(artifact, "manifest", None)
                self.last_manifest = manifest if isinstance(manifest, dict) else None
                if self._count_contents is not None:
                    self.last_contents = self._count_contents(self)
                status.update({
                    "success_count": int(status.get("success_count") or 0) + 1,
                    "last_success_at": attempted_at.isoformat(),
                    "last_size_bytes": size_bytes,
                    "last_sha256": digest,
                    "last_artifact_name": filename,
                    "last_absent_groups": self._status_absent_groups(absent_groups, filename),
                    "last_retention_removed": 0,
                    "last_error_code": None,
                })
                # Reading older archives can take minutes, so the new backup is on record first.
                self._write_status(status)
                if self._rotation is not None:
                    status["last_retention_removed"] = self._rotation.run(
                        passphrase, filename, size_bytes, digest, attempted_at
                    )
                    status["last_absent_groups"] = self._status_absent_groups(absent_groups, filename)
                    try:
                        self._write_status(status)
                    except (OSError, ValueError) as exc:
                        logger.error(
                            "The new backup is fine and on record, but the status file could not be updated "
                            "after deleting older backups (%s).", type(exc).__name__,
                        )
                return status
            except Exception as exc:
                status.update(
                    {
                        "failure_count": int(status.get("failure_count") or 0) + 1,
                        "last_failure_at": attempted_at.isoformat(),
                        "last_error_code": type(exc).__name__,
                    }
                )
                self._write_status(status)
                raise
            finally:
                if artifact is not None:
                    artifact.cleanup()
