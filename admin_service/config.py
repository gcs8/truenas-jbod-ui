from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, StrictInt, ValidationError

from app.config_errors import ConfigurationError, describe_validation_error
from app.env_values import annotation_is_text, parse_env_scalar
from app.read_ui_auth_config import AUTH_ENV_OVERRIDES, ReadUiAuthSettings, parse_auth_text
from app.secret_files import load_secret_environment_value


def _default_host_prep_temp_dir() -> str:
    temp_root = os.getenv("TMPDIR", "").strip() or "/tmp"
    return str(Path(temp_root) / "truenas-jbod-ui-host-prep")


class AdminSettings(ReadUiAuthSettings):
    # "managed": something else supplies the settings, so Admin must not change them (#1863).
    config_source: Literal["admin", "managed"] = "admin"
    app_name: str = "TrueNAS JBOD Admin Service"
    host: str = "0.0.0.0"
    port: int = 8002
    docker_socket_path: str = "/var/run/docker.sock"
    auto_stop_seconds: StrictInt = Field(default=0, ge=0)
    container_ui_name: str = "truenas-jbod-ui"
    container_history_name: str = "truenas-jbod-history"
    container_admin_name: str = "truenas-jbod-admin"
    container_control_timeout_seconds: int = 30
    container_ui_livez_url: str = "http://enclosure-ui:8000/livez"
    container_history_livez_url: str = "http://enclosure-history:8001/livez"
    container_admin_livez_url: str = "http://127.0.0.1:8002/livez"
    container_version_probe_timeout_seconds: float = 1.5
    allow_plaintext_backup_export: bool = False
    clean_backup_targets: list[Literal["ui", "history"]] = Field(
        default_factory=lambda: ["ui", "history"], min_length=1
    )
    host_prep_temp_dir: str = Field(default_factory=_default_host_prep_temp_dir)
    host_prep_stale_ttl_seconds: StrictInt = Field(default=24 * 60 * 60, ge=0)
    host_prep_max_packages: StrictInt = Field(default=8, ge=1, le=1000)
    host_prep_max_bytes: StrictInt = Field(default=2 * 1024 * 1024 * 1024, ge=1)

    @property
    def config_managed(self) -> bool:
        return self.config_source == "managed"


ENV_OVERRIDES: dict[str, str] = {
    "ADMIN_CONFIG_SOURCE": "config_source",
    "ADMIN_APP_NAME": "app_name",
    "ADMIN_HOST": "host",
    "ADMIN_PORT": "port",
    "ADMIN_DOCKER_SOCKET_PATH": "docker_socket_path",
    "ADMIN_AUTO_STOP_SECONDS": "auto_stop_seconds",
    "ADMIN_CONTAINER_UI_NAME": "container_ui_name",
    "ADMIN_CONTAINER_HISTORY_NAME": "container_history_name",
    "ADMIN_CONTAINER_ADMIN_NAME": "container_admin_name",
    "ADMIN_CONTAINER_CONTROL_TIMEOUT_SECONDS": "container_control_timeout_seconds",
    "ADMIN_CONTAINER_UI_LIVEZ_URL": "container_ui_livez_url",
    "ADMIN_CONTAINER_HISTORY_LIVEZ_URL": "container_history_livez_url",
    "ADMIN_CONTAINER_ADMIN_LIVEZ_URL": "container_admin_livez_url",
    "ADMIN_CONTAINER_VERSION_PROBE_TIMEOUT_SECONDS": "container_version_probe_timeout_seconds",
    **AUTH_ENV_OVERRIDES,
    "ADMIN_ALLOW_PLAINTEXT_BACKUP_EXPORT": "allow_plaintext_backup_export",
    "ADMIN_CLEAN_BACKUP_TARGETS_JSON": "clean_backup_targets",
    "ADMIN_HOST_PREP_TEMP_DIR": "host_prep_temp_dir",
    "ADMIN_HOST_PREP_STALE_TTL_SECONDS": "host_prep_stale_ttl_seconds",
    "ADMIN_HOST_PREP_MAX_PACKAGES": "host_prep_max_packages",
    "ADMIN_HOST_PREP_MAX_BYTES": "host_prep_max_bytes",
}
FILE_SECRET_ENV_OVERRIDES = frozenset({"ADMIN_AUTH_PASSWORD"})


# Blank keeps the default here, as in the other services. A blank number stops
# Admin instead, because it could switch off auto-stop without a word (#782).
BLANK_IS_DEFAULT_FIELDS = frozenset({
    "allow_plaintext_backup_export",
    "app_name",
    "clean_backup_targets",
    "config_source",
    "container_admin_livez_url",
    "container_admin_name",
    "container_history_livez_url",
    "container_history_name",
    "container_ui_livez_url",
    "container_ui_name",
    "host",
    "host_prep_temp_dir",
})


def _field_is_text(field_name: str) -> bool:
    return annotation_is_text(AdminSettings.model_fields[field_name].annotation)


@lru_cache
def get_admin_settings() -> AdminSettings:
    payload = AdminSettings().model_dump()
    for env_name, field_name in ENV_OVERRIDES.items():
        raw_value = (
            load_secret_environment_value(env_name)
            if env_name in FILE_SECRET_ENV_OVERRIDES
            else os.getenv(env_name)
        )
        if raw_value is None:
            continue
        if field_name in BLANK_IS_DEFAULT_FIELDS and not raw_value.strip():
            continue
        if env_name in AUTH_ENV_OVERRIDES:
            payload[field_name] = parse_auth_text(field_name, raw_value)
        elif _field_is_text(field_name):
            payload[field_name] = raw_value.strip()
        else:
            payload[field_name] = parse_env_scalar(raw_value)

    field_to_env = {field_name: env_name for env_name, field_name in ENV_OVERRIDES.items()}
    try:
        settings = AdminSettings.model_validate(payload)
    except ValidationError as exc:
        problems = describe_validation_error(
            exc,
            resolve_location=lambda location: (
                (field_to_env[str(location[0])], ".env") if str(location[0]) in field_to_env else None
            ),
            default_source=".env",
        )
        raise ConfigurationError(problems) from None
    Path("/tmp").mkdir(parents=True, exist_ok=True)
    Path(settings.host_prep_temp_dir).mkdir(parents=True, exist_ok=True)
    return settings
