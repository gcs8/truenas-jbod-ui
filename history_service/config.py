from __future__ import annotations

import ipaddress
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator, model_validator

from app.config_errors import ConfigurationError, describe_validation_error
from app.env_values import (
    DEFAULT_APP_GID,
    annotation_is_text,
    env_switch,
    env_text,
    env_whole_number,
    parse_env_scalar,
)
from app.http_auth import configured_origin_identity
from app.secret_files import load_secret_environment_value


SettingsT = TypeVar("SettingsT", bound=BaseModel)
DEFAULT_BACKUP_RETENTION_COUNT = 7
DEFAULT_BACKUP_INTERVAL_SECONDS = 86400
DEFAULT_FRESH_REQUEST_TIMEOUT_SECONDS = 120
MIN_FRESH_REQUEST_TIMEOUT_SECONDS = 60
MAX_FRESH_REQUEST_TIMEOUT_SECONDS = 900


def _history_runtime_root() -> Path:
    return Path(__file__).resolve().parents[1] / "history"


def _default_history_sqlite_path() -> str:
    return str(_history_runtime_root() / "history.db")


def _default_history_backup_dir() -> str:
    return str(_history_runtime_root() / "backups")


def _default_history_long_term_backup_dir() -> str:
    return str(Path(_default_history_backup_dir()) / "long-term")


class HistorySettings(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    app_name: str = "TrueNAS JBOD History Service"
    host: str = "0.0.0.0"
    port: int = 8001
    source_base_url: str = "http://enclosure-ui:8000"
    release_check_enabled: bool = True
    release_check_repo: str = "gcs8/truenas-jbod-ui"
    release_check_interval_seconds: int = 86400
    release_check_timeout_seconds: float = 5.0
    sqlite_path: str = Field(default_factory=_default_history_sqlite_path)
    segment_catalog_path: str | None = None
    permission_repair_enabled: bool = False
    shared_dir_mode: int = Field(default=0o770, ge=0, le=0o777)
    shared_file_mode: int = Field(default=0o660, ge=0, le=0o777)
    backup_dir: str = Field(default_factory=_default_history_backup_dir)
    # Default footprint: one daily copy kept for a week, plus the promoted
    # long-term copies below, so at most 14 database-sized files on disk.
    backup_retention_count: int = Field(default=DEFAULT_BACKUP_RETENTION_COUNT, ge=1, le=365)
    backup_interval_seconds: int = Field(default=DEFAULT_BACKUP_INTERVAL_SECONDS, ge=0)
    scheduled_backup_status_file: str | None = None
    # Secret-free receipt written by the long-running backup scheduler after a
    # FULL archive is catalogued as verified. The history sidecar uses it to
    # avoid writing a duplicate SQLite snapshot (#455).
    backup_archive_status_file: str | None = None
    segmented_backup_max_age_seconds: int = Field(default=36 * 3600, ge=1)
    long_term_backup_dir: str | None = Field(default_factory=_default_history_long_term_backup_dir)
    weekly_backup_retention_count: int = 4
    monthly_backup_retention_count: int = 3
    poll_interval_seconds: int = 300
    fast_interval_seconds: int = 300
    slow_interval_seconds: int = 3600
    readiness_busy_grace_seconds: int = Field(default=900, ge=1, le=86400)
    request_timeout_seconds: int = 45
    # Deadline for fresh SMART batches and forced inventory/storage-view reads
    # (#1168). A large CORE system can take over a minute to answer one; the
    # collector uses the larger of this and request_timeout_seconds, so an old
    # HISTORY_REQUEST_TIMEOUT_SECONDS=20 cannot cut fresh reads short.
    fresh_request_timeout_seconds: int = Field(
        default=DEFAULT_FRESH_REQUEST_TIMEOUT_SECONDS,
        ge=MIN_FRESH_REQUEST_TIMEOUT_SECONDS,
        le=MAX_FRESH_REQUEST_TIMEOUT_SECONDS,
    )
    failure_backoff_initial_seconds: int = 30
    failure_backoff_max_seconds: int = 900
    smart_batch_size: int = 24
    startup_grace_seconds: int = 20
    force_inventory_on_fast_collection: bool = False
    raw_metric_retention_days: int = Field(default=30, ge=0)
    event_retention_days: int = Field(default=365, ge=0)
    hourly_rollup_retention_days: int = Field(default=365, ge=0)
    daily_rollup_retention_days: int = Field(default=1825, ge=0)
    retention_interval_seconds: int = Field(default=3600, ge=1)
    # How long retention may wait for a usable backup before pruning anyway.
    retention_backup_skip_max_seconds: int = Field(default=86400, ge=0)
    retention_batch_size: int = Field(default=5000, ge=1)
    retention_max_batches_per_run: int = Field(default=20, ge=1)
    published_bind_address: str = "127.0.0.1"
    public_origin: str | None = None
    refresh_auth_mode: Literal["network", "token"] = "network"
    refresh_token: SecretStr | None = None
    full_refresh_cooldown_seconds: int = Field(default=900, ge=0, le=86400)

    @field_validator("refresh_token", mode="before")
    @classmethod
    def normalize_refresh_token(cls, value: Any) -> Any:
        if value is None or (isinstance(value, str) and not value):
            return None
        return value

    @field_validator("public_origin", mode="before")
    @classmethod
    def normalize_public_origin(cls, value: Any) -> str | None:
        normalized = str(value or "").strip()
        return normalized or None

    @field_validator(
        "segment_catalog_path",
        "scheduled_backup_status_file",
        "backup_archive_status_file",
        mode="before",
    )
    @classmethod
    def normalize_optional_segment_catalog_path(cls, value: Any) -> str | None:
        if value is None:
            return None
        normalized = str(value).strip()
        return normalized or None

    @model_validator(mode="after")
    def align_backup_paths(self) -> "HistorySettings":
        for label, mode in (
            ("shared directory", self.shared_dir_mode),
            ("shared file", self.shared_file_mode),
        ):
            if mode & 0o002:
                raise ValueError(f"History {label} mode must not be world-writable.")

        default_sqlite_path = _default_history_sqlite_path()
        default_backup_dir = _default_history_backup_dir()
        default_long_term_backup_dir = _default_history_long_term_backup_dir()

        if self.sqlite_path != default_sqlite_path and self.backup_dir == default_backup_dir:
            self.backup_dir = str(Path(self.sqlite_path).parent / "backups")

        if self.long_term_backup_dir and (
            (self.backup_dir != default_backup_dir and self.long_term_backup_dir == default_long_term_backup_dir)
            or (self.sqlite_path != default_sqlite_path and self.long_term_backup_dir == default_long_term_backup_dir)
        ):
            self.long_term_backup_dir = str(Path(self.backup_dir) / "long-term")

        bind_address = self.published_bind_address.strip().lower()
        try:
            loopback = bind_address == "localhost" or ipaddress.ip_address(bind_address).is_loopback
        except ValueError:
            loopback = False
        token = self.refresh_token.get_secret_value() if self.refresh_token is not None else ""
        if not loopback and self.refresh_auth_mode != "token":
            raise ValueError(
                "HISTORY_BIND_ADDRESS is not loopback. Set HISTORY_REFRESH_AUTH_MODE=token, "
                "HISTORY_REFRESH_TOKEN (or _FILE) and HISTORY_PUBLIC_ORIGIN, or set it back to 127.0.0.1."
            )
        if self.refresh_auth_mode == "token" and not token:
            raise ValueError(
                "HISTORY_REFRESH_AUTH_MODE=token needs a token. Set HISTORY_REFRESH_TOKEN "
                "(or HISTORY_REFRESH_TOKEN_FILE) to a non-empty value."
            )
        if not loopback and configured_origin_identity(self.public_origin) is None:
            raise ValueError(
                "HISTORY_BIND_ADDRESS is not loopback, so HISTORY_PUBLIC_ORIGIN must be set to the "
                "address the browser uses for history, for example http://192.0.2.10:8081."
            )
        if self.public_origin is not None and configured_origin_identity(self.public_origin) is None:
            raise ValueError(
                "HISTORY_PUBLIC_ORIGIN must be an absolute HTTP(S) origin such as "
                "http://192.0.2.10:8081, with no path."
            )

        return self


ENV_OVERRIDES: dict[str, str] = {
    "HISTORY_HOST": "host",
    "HISTORY_PORT": "port",
    "HISTORY_SOURCE_BASE_URL": "source_base_url",
    "RELEASE_CHECK_ENABLED": "release_check_enabled",
    "RELEASE_CHECK_REPO": "release_check_repo",
    "RELEASE_CHECK_INTERVAL_SECONDS": "release_check_interval_seconds",
    "RELEASE_CHECK_TIMEOUT_SECONDS": "release_check_timeout_seconds",
    "HISTORY_SQLITE_PATH": "sqlite_path",
    "HISTORY_SEGMENT_CATALOG_PATH": "segment_catalog_path",
    "HISTORY_PERMISSION_REPAIR_ENABLED": "permission_repair_enabled",
    "HISTORY_SHARED_DIR_MODE": "shared_dir_mode",
    "HISTORY_SHARED_FILE_MODE": "shared_file_mode",
    "HISTORY_BACKUP_DIR": "backup_dir",
    "HISTORY_BACKUP_RETENTION_COUNT": "backup_retention_count",
    "HISTORY_BACKUP_INTERVAL_SECONDS": "backup_interval_seconds",
    "SCHEDULED_BACKUP_STATUS_FILE": "scheduled_backup_status_file",
    "BACKUP_ARCHIVE_STATUS_FILE": "backup_archive_status_file",
    "HISTORY_SEGMENTED_BACKUP_MAX_AGE_SECONDS": "segmented_backup_max_age_seconds",
    "HISTORY_LONG_TERM_BACKUP_DIR": "long_term_backup_dir",
    "HISTORY_WEEKLY_BACKUP_RETENTION_COUNT": "weekly_backup_retention_count",
    "HISTORY_MONTHLY_BACKUP_RETENTION_COUNT": "monthly_backup_retention_count",
    "HISTORY_POLL_INTERVAL_SECONDS": "poll_interval_seconds",
    "HISTORY_FAST_INTERVAL_SECONDS": "fast_interval_seconds",
    "HISTORY_SLOW_INTERVAL_SECONDS": "slow_interval_seconds",
    "HISTORY_READINESS_BUSY_GRACE_SECONDS": "readiness_busy_grace_seconds",
    "HISTORY_REQUEST_TIMEOUT_SECONDS": "request_timeout_seconds",
    "HISTORY_FRESH_REQUEST_TIMEOUT_SECONDS": "fresh_request_timeout_seconds",
    "HISTORY_FAILURE_BACKOFF_INITIAL_SECONDS": "failure_backoff_initial_seconds",
    "HISTORY_FAILURE_BACKOFF_MAX_SECONDS": "failure_backoff_max_seconds",
    "HISTORY_SMART_BATCH_SIZE": "smart_batch_size",
    "HISTORY_STARTUP_GRACE_SECONDS": "startup_grace_seconds",
    "HISTORY_FORCE_INVENTORY_ON_FAST_COLLECTION": "force_inventory_on_fast_collection",
    "HISTORY_RAW_METRIC_RETENTION_DAYS": "raw_metric_retention_days",
    "HISTORY_EVENT_RETENTION_DAYS": "event_retention_days",
    "HISTORY_HOURLY_ROLLUP_RETENTION_DAYS": "hourly_rollup_retention_days",
    "HISTORY_DAILY_ROLLUP_RETENTION_DAYS": "daily_rollup_retention_days",
    "HISTORY_RETENTION_INTERVAL_SECONDS": "retention_interval_seconds",
    "HISTORY_RETENTION_BACKUP_SKIP_MAX_SECONDS": "retention_backup_skip_max_seconds",
    "HISTORY_RETENTION_BATCH_SIZE": "retention_batch_size",
    "HISTORY_RETENTION_MAX_BATCHES_PER_RUN": "retention_max_batches_per_run",
    "HISTORY_PUBLISHED_BIND_ADDRESS": "published_bind_address",
    "HISTORY_PUBLIC_ORIGIN": "public_origin",
    "HISTORY_REFRESH_AUTH_MODE": "refresh_auth_mode",
    "HISTORY_FULL_REFRESH_COOLDOWN_SECONDS": "full_refresh_cooldown_seconds",
}

# A blank value means "not set", as in the other services, except for these:
# blank turns the long-term copies off, Docker publishes a blank address on every
# interface, and a blank sign-in mode must not count as "no sign-in".
BLANK_HAS_A_MEANING = frozenset(
    {"HISTORY_LONG_TERM_BACKUP_DIR", "HISTORY_PUBLISHED_BIND_ADDRESS", "HISTORY_REFRESH_AUTH_MODE"}
)
PERMISSION_MODE_ENV_VARS = frozenset({"HISTORY_SHARED_DIR_MODE", "HISTORY_SHARED_FILE_MODE"})


def _parse_permission_mode(value: str) -> int:
    normalized = value.strip().lower()
    if normalized.startswith("0o"):
        normalized = normalized[2:]
    if not normalized or any(character not in "01234567" for character in normalized):
        raise ValueError("History permission modes must use octal digits.")
    return int(normalized, 8)


def _field_is_text(field_name: str) -> bool:
    return annotation_is_text(HistorySettings.model_fields[field_name].annotation)


@lru_cache
def get_history_settings() -> HistorySettings:
    payload = HistorySettings().model_dump()
    field_to_env = {field_name: env_name for env_name, field_name in ENV_OVERRIDES.items()}
    field_to_env["refresh_token"] = "HISTORY_REFRESH_TOKEN"
    for env_name, field_name in ENV_OVERRIDES.items():
        raw_value = os.getenv(env_name)
        if raw_value is None or (not raw_value.strip() and env_name not in BLANK_HAS_A_MEANING):
            continue
        if env_name in PERMISSION_MODE_ENV_VARS:
            try:
                payload[field_name] = _parse_permission_mode(raw_value)
            except ValueError:
                raise ConfigurationError(
                    [f"{env_name} in .env must be an octal mode such as 0770 and must not be world-writable."]
                ) from None
        elif _field_is_text(field_name):
            payload[field_name] = raw_value.strip()
        else:
            payload[field_name] = parse_env_scalar(raw_value)

    refresh_token = load_secret_environment_value("HISTORY_REFRESH_TOKEN")
    if refresh_token is not None:
        payload["refresh_token"] = refresh_token

    try:
        settings = HistorySettings.model_validate(payload)
    except ValidationError as exc:
        problems = describe_validation_error(
            exc,
            resolve_location=lambda location: (
                (field_to_env[str(location[0])], ".env") if str(location[0]) in field_to_env else None
            ),
            default_source=".env",
        )
        raise ConfigurationError(problems) from None
    # Keep required runtime-path creation inside the startup retry boundary,
    # but carry its new-entry obligations to the operation that publishes
    # backups. Long-term archive roots are intentionally prepared later by
    # _promote_long_term_backups(), inside its best-effort failure boundary.
    # Include the database parent: it can also be an ancestor of a backup root.
    from history_service.store import HistoryStore

    HistoryStore.prepare_backup_directory(Path(settings.sqlite_path).parent)
    HistoryStore.prepare_backup_directory(Path(settings.backup_dir))
    return settings


def load_scheduled_backup_settings(model: type[SettingsT]) -> SettingsT:
    """The one-shot backup job's settings (``ScheduledBackupSettings``), with the messages of the other services."""
    try:
        groups = json.loads(env_text("SCHEDULED_BACKUP_INCLUDED_GROUPS_JSON", "[]"))
    except ValueError:
        groups = None
    if not isinstance(groups, list):
        raise ConfigurationError(
            ['SCHEDULED_BACKUP_INCLUDED_GROUPS_JSON in .env must be a JSON list such as ["first", "second"].']
        )
    try:
        return model(
            enabled=env_switch("SCHEDULED_BACKUP_ENABLED", default=False),
            destination_dir=os.getenv("SCHEDULED_BACKUP_DIR"),
            status_file=os.getenv("SCHEDULED_BACKUP_STATUS_FILE"),
            retention_count=env_whole_number("SCHEDULED_BACKUP_RETENTION_COUNT", 0),
            included_groups=groups,
            passphrase_file=os.getenv("SCHEDULED_BACKUP_PASSPHRASE_FILE"),
            app_gid=env_whole_number("APP_GID", DEFAULT_APP_GID),
            archive_format=env_text("BACKUP_FULL_ARCHIVE_FORMAT", model.model_fields["archive_format"].default).lower(),
        )
    except ValidationError as exc:
        raise ConfigurationError(describe_validation_error(
            exc,
            resolve_location=lambda _: ("SCHEDULED_BACKUP_INCLUDED_GROUPS_JSON", ".env"),
            default_source=".env",
        )) from None
