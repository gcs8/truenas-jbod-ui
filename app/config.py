from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import re
import secrets
import stat
import tempfile
import threading
import types
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal, Union, get_args, get_origin
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, SecretStr, ValidationError, field_validator, model_validator

from app.config_errors import ConfigurationError, describe_validation_error, format_location
from app.env_values import LOG_LEVELS, annotation_is_text, env_is_set, env_text, parse_env_scalar, warn_once
from app.secret_files import load_secret_environment_value
from app.services.external_ssh_keys import platform_key_binding
from app.slot_layout import normalize_slot_layout, validate_slot_layout

logger = logging.getLogger(__name__)


def _standard_runtime_config_path() -> Path:
    return Path(__file__).resolve().parents[1] / "config" / "config.yaml"


def _derive_runtime_layout_paths(config_path: str | Path) -> dict[str, str]:
    resolved_config_path = Path(config_path)
    if resolved_config_path.parent.name.lower() == "config":
        runtime_root = resolved_config_path.parent.parent
        config_root = resolved_config_path.parent
        data_root = runtime_root / "data"
        log_root = runtime_root / "logs"
    else:
        runtime_root = resolved_config_path.parent
        config_root = runtime_root
        data_root = runtime_root
        log_root = runtime_root
    return {
        "config_file": str(resolved_config_path),
        "runtime_overrides_file": str(config_root / "runtime-overrides.yaml"),
        "profile_file": str(config_root / "profiles.yaml"),
        "mapping_file": str(data_root / "slot_mappings.json"),
        "sas_fabric_alias_file": str(data_root / "sas_fabric_aliases.json"),
        "slot_detail_cache_file": str(data_root / "slot_detail_cache.json"),
        "log_file": str(log_root / "app.log"),
        "known_hosts_path": str(data_root / "known_hosts"),
    }


def _default_config_file() -> str:
    return _derive_runtime_layout_paths(_standard_runtime_config_path())["config_file"]


def _default_profile_file() -> str:
    return _derive_runtime_layout_paths(_standard_runtime_config_path())["profile_file"]


def _default_runtime_overrides_file() -> str:
    return _derive_runtime_layout_paths(_standard_runtime_config_path())["runtime_overrides_file"]


def _default_mapping_file() -> str:
    return _derive_runtime_layout_paths(_standard_runtime_config_path())["mapping_file"]


def _default_sas_fabric_alias_file() -> str:
    return _derive_runtime_layout_paths(_standard_runtime_config_path())["sas_fabric_alias_file"]


def _default_slot_detail_cache_file() -> str:
    return _derive_runtime_layout_paths(_standard_runtime_config_path())["slot_detail_cache_file"]


def _default_log_file() -> str:
    return _derive_runtime_layout_paths(_standard_runtime_config_path())["log_file"]


def _default_known_hosts_path() -> str:
    return _derive_runtime_layout_paths(_standard_runtime_config_path())["known_hosts_path"]


def _legacy_container_layout_paths() -> dict[str, str]:
    return _derive_runtime_layout_paths(Path("/app/config/config.yaml"))


def known_hosts_placeholder_paths(config_path: str | Path) -> set[str]:
    """Known-hosts values that are not an operator choice for ``config_path``.

    The shipped default, the legacy container path and the path derived from
    this config file all mean "use ``<data>/known_hosts``"; admin saves write
    the derived value into each system, so it must not count as a choice.
    """
    return {
        _default_known_hosts_path(),
        _legacy_container_layout_paths()["known_hosts_path"],
        _derive_runtime_layout_paths(config_path)["known_hosts_path"],
    }


def is_placeholder_known_hosts_path(value: Any, placeholders: set[str]) -> bool:
    """True when ``value`` is unset, blank or one of ``placeholders``."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return True
    return value in placeholders


class AppConfig(BaseModel):
    public_origin: str | None = None
    refresh_interval_seconds: int = 30
    snapshot_cache_ttl_seconds: int = 10
    source_bundle_cache_ttl_seconds: int = 60
    cache_ttl_seconds: int = 10
    smart_cache_ttl_seconds: int = 300
    sg_ses_device_cache_ttl_seconds: int = 300
    release_check_enabled: bool = True
    release_check_repo: str = "gcs8/truenas-jbod-ui"
    release_check_interval_seconds: int = 86400
    release_check_timeout_seconds: float = 5.0
    startup_warm_cache_enabled: bool = False
    startup_warm_smart_enabled: bool = False
    ssh_connect_limit_per_120s: int = Field(default=4, ge=3, le=120)
    ssh_syn_retries: int = Field(default=2, ge=1, le=2)
    # None follows the retries: 1.5 or 2.5 seconds.
    ssh_connect_wait_seconds: float | None = Field(default=None, ge=1, le=30)
    smart_batch_max_concurrency: int = 12
    smart_prefetch_delay_ms: int = 120
    smart_prefetch_strategy: Literal["auto", "single", "chunked"] = "auto"
    smart_prefetch_single_threshold: int = 128
    smart_prefetch_chunk_size: int = 24
    smart_prefetch_batch_concurrency: int = 2
    export_history_concurrency: int = 12
    disk_inventory_sync_timeout_seconds: int = 180
    disk_inventory_sync_poll_interval_seconds: float = 2.0
    export_cache_ttl_seconds: int = 60
    export_cache_max_entries: int = 8
    export_cache_max_bytes: int = 32 * 1024 * 1024
    log_level: str = "INFO"
    debug: bool = False

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        # Logging consumers uppercase names, including Python's standard aliases.
        if value.upper() not in LOG_LEVELS:
            raise ValueError(f"must be one of {', '.join(LOG_LEVELS)}")
        return value


class PerfConfig(BaseModel):
    enabled: bool = False
    log_all_requests: bool = False
    slow_request_ms: int = 1000
    slow_stage_ms: int = 250


# The documented TrueNAS JSON-RPC endpoint paths: /api/current follows the
# appliance, /api/v25.10.0 pins one release. Anything else is refused rather
# than concatenated into a request URL.
TRUENAS_API_VERSION_PATTERN = re.compile(r"(current|v\d+\.\d+\.\d+)")


# #1072: TrueNAS middleware admits this many concurrent calls per connection
# before queueing (CORE 13 and SCALE: SoftHardSemaphore(10, 20)).
TRUENAS_MIDDLEWARE_SOFT_CALL_LIMIT = 10
# CORE 13 stalled its own internal alert checks during read bursts well below
# that limit, so the app keeps to fewer than half of it on CORE. SCALE's
# middleware has more worker capacity; it still stays under the soft limit.
CORE_DEFAULT_MAX_CONCURRENT_CALLS = 4
SCALE_DEFAULT_MAX_CONCURRENT_CALLS = 8

PROXMOX_DEFAULT_API_PORT = 8006
PROXMOX_TOKEN_SECRET_PREFIX = "/run/secrets/proxmox-v1-"
# Admin writes config/ssh, which every service already mounts read-only here (#1973).
PROXMOX_SAVED_TOKEN_PREFIX = "/run/ssh/proxmox-v1-"


def normalized_proxmox_endpoint(host: str) -> str:
    """Canonical scheme, host and effective port for a Proxmox API origin."""
    url = urlsplit(host)
    hostname = (url.hostname or "").lower().rstrip(".")
    authority_host = f"[{hostname}]" if ":" in hostname else hostname
    return f"{url.scheme.lower()}://{authority_host}:{url.port or PROXMOX_DEFAULT_API_PORT}"


def plain_fingerprint(value: str | None) -> str | None:
    """Certificate pages and openssl show capitals with colons. Keep one form (#1973)."""
    return value.strip().replace(":", "").lower() if isinstance(value, str) else value


def proxmox_token_secret_path(host: str, token_id: str | None, tls_leaf_sha256: str | None) -> str:
    """Stable, filesystem-safe path for one endpoint/token/pin credential binding."""
    tls_leaf_sha256 = plain_fingerprint(tls_leaf_sha256)
    binding = json.dumps(
        ["proxmox-token-binding-v1", normalized_proxmox_endpoint(host), token_id or "", tls_leaf_sha256 or ""],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")
    return PROXMOX_TOKEN_SECRET_PREFIX + hashlib.sha256(binding).hexdigest()


def new_proxmox_saved_token_path(host: str, token_id: str | None, tls_leaf_sha256: str | None) -> str:
    """A file name for one secret saved by Admin: the same binding, and a part that is never used again."""
    mounted = proxmox_token_secret_path(host, token_id, tls_leaf_sha256)
    return f"{mounted.replace(PROXMOX_TOKEN_SECRET_PREFIX, PROXMOX_SAVED_TOKEN_PREFIX)}-{secrets.token_hex(8)}"


def proxmox_token_bound(path: str | None, host: str, token_id: str | None, tls_leaf_sha256: str | None) -> bool:
    """Whether the token file, mounted or saved by Admin, belongs to this endpoint, token and pin."""
    mounted = proxmox_token_secret_path(host, token_id, tls_leaf_sha256)
    saved = mounted.replace(PROXMOX_TOKEN_SECRET_PREFIX, PROXMOX_SAVED_TOKEN_PREFIX)
    return path == mounted or bool(re.fullmatch(f"{saved}-[0-9a-f]{{16}}", path or ""))


PIN_NEEDS_HTTPS = "A pinned certificate needs an address that starts with https://. Change the address and save again."


class TrueNASConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    host: str = "https://truenas.local"
    api_key: str = ""
    api_user: str = ""
    api_password: str = ""
    platform: Literal["core", "scale", "linux", "quantastor", "esxi", "ipmi", "proxmox"] = "core"
    token_id: str | None = None
    token_secret_file: str | None = None
    tls_leaf_sha256: str | None = None
    # Wire protocol for the middleware websocket. "ddp" is the legacy
    # /websocket endpoint every CORE and SCALE release exposes; "jsonrpc" is
    # the JSON-RPC 2.0 API that SCALE 25.04+ documents as supported and that
    # CORE does not have. The default keeps existing hosts on DDP.
    api_dialect: Literal["ddp", "jsonrpc"] = "ddp"
    # Only the jsonrpc dialect reads this: "current" follows the appliance,
    # "v25.10.0" pins one documented API version.
    api_version: str = "current"
    verify_ssl: bool = False
    tls_ca_bundle_path: str | None = None
    tls_pin_leaf: bool = False
    tls_server_name: str | None = None
    timeout_seconds: int = 15
    enclosure_filter: str | None = None
    # #1072: the most middleware calls this app keeps in flight against one
    # appliance at once, shared by inventory refreshes, SMART grids, slot
    # drawers, LED actions and QA runs. Unset picks a per-platform default
    # (see effective_max_concurrent_calls). The TrueNAS middleware admits 10
    # concurrent calls per connection and rejects calls past 20
    # (SoftHardSemaphore(10, 20)), and its own internal alert checks share the
    # same middleware process, so the ceiling stays at that soft limit.
    max_concurrent_calls: int | None = Field(
        default=None, ge=1, le=TRUENAS_MIDDLEWARE_SOFT_CALL_LIMIT,
    )

    _plain_leaf_sha256 = field_validator("tls_leaf_sha256", mode="before")(plain_fingerprint)

    @model_validator(mode="after")
    def validate_leaf_pin(self) -> "TrueNASConfig":
        if self.tls_pin_leaf:
            url = urlsplit(self.host if "://" in self.host else f"https://{self.host}")
            if url.scheme != "https":
                raise ValueError(f"tls_pin_leaf: {PIN_NEEDS_HTTPS}")
            if (self.platform not in {"core", "scale", "quantastor"} or not self.verify_ssl
                    or not url.hostname or not (self.tls_ca_bundle_path or "").strip()):
                raise ValueError("tls_pin_leaf requires verified HTTPS and a tls_ca_bundle_path for CORE, SCALE or QuantaStor.")
        return self

    @model_validator(mode="after")
    def validate_proxmox_connection(self) -> "TrueNASConfig":
        if self.platform != "proxmox":
            return self
        url = urlsplit(self.host)
        if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
                or url.path not in ("", "/") or url.query or url.fragment or url.port == 0 or not self.verify_ssl):
            raise ValueError("Proxmox requires a verified HTTPS origin without a path or credentials.")
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+@[a-zA-Z0-9_.-]+![a-zA-Z0-9_.-]+", self.token_id or ""):
            raise ValueError("Proxmox requires a token ID in user@realm!token form.")
        if not re.fullmatch(r"[0-9a-f]{64}", self.tls_leaf_sha256 or ""):
            raise ValueError("Proxmox requires the SHA-256 fingerprint of its certificate.")
        # A form must never turn an arbitrary mounted file into an HTTP credential.
        if not proxmox_token_bound(self.token_secret_file, self.host, self.token_id, self.tls_leaf_sha256):
            raise ValueError(
                "Mount the token secret at the endpoint-bound /run/secrets/proxmox-v1-<binding sha256> path, "
                "or enter it in Admin."
            )
        if self.api_key or self.api_password or self.api_user:
            raise ValueError("Proxmox accepts only a token ID and mounted token secret.")
        return self

    @field_validator("max_concurrent_calls", mode="before")
    @classmethod
    def _validate_max_concurrent_calls(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("max_concurrent_calls must be a whole number")
        return value

    @field_validator("api_version", mode="after")
    @classmethod
    def _validate_api_version(cls, value: str) -> str:
        if not TRUENAS_API_VERSION_PATTERN.fullmatch(value):
            raise ValueError('api_version must be "current" or a pinned version such as "v25.10.0"')
        return value


def effective_max_concurrent_calls(config: TrueNASConfig) -> int:
    """The per-appliance middleware call limit for ``config``.

    This is the total for the whole app. Each service process takes only its
    role's share of it; see `role_max_concurrent_calls`.
    """
    if config.max_concurrent_calls is not None:
        return config.max_concurrent_calls
    if config.platform == "scale":
        return SCALE_DEFAULT_MAX_CONCURRENT_CALLS
    return CORE_DEFAULT_MAX_CONCURRENT_CALLS


# #1072: the read UI, history and admin services run as separate processes, and
# each keeps its own per-appliance limiter. Compose names each one's role in
# APP_SERVICE_ROLE so the configured limit is split between them instead of
# being granted to each in full. No role (a single-process dev run) keeps the
# whole limit.
SERVICE_ROLE_ENV = "APP_SERVICE_ROLE"
SERVICE_ROLES = ("ui", "history", "admin")


def split_max_concurrent_calls(total: int, role: str | None) -> int:
    """One service role's fixed share of an appliance's middleware call limit.

    The UI serves people waiting on a page, so it gets the rest after history
    and admin each take a quarter of ``total`` (at least one call). The shares
    add up to ``total`` from 3 upward: 4 is UI 2, history 1, admin 1, and 8 is
    UI 4, history 2, admin 2. Below 3 no role is ever left with no calls, so
    each gets 1. ``role=None`` returns ``total`` unchanged.
    """
    if type(total) is not int or not 1 <= total <= TRUENAS_MIDDLEWARE_SOFT_CALL_LIMIT:
        raise ValueError(f"total must be a whole number from 1 to {TRUENAS_MIDDLEWARE_SOFT_CALL_LIMIT}")
    if role is None:
        return total
    if role not in SERVICE_ROLES:
        raise ValueError(f"role must be one of {', '.join(SERVICE_ROLES)}")
    background = max(1, total // 4)
    if role == "ui":
        return max(1, total - 2 * background)
    return background


def current_service_role() -> str | None:
    """This process's service role from ``APP_SERVICE_ROLE``; blank means none."""
    raw = os.environ.get(SERVICE_ROLE_ENV, "").strip()
    if not raw:
        return None
    if raw not in SERVICE_ROLES:
        # The value itself is never echoed, as with every other setting error.
        raise ConfigurationError([
            f"{SERVICE_ROLE_ENV} in the environment must be one of {', '.join(SERVICE_ROLES)}, or blank."
        ])
    return raw


def role_max_concurrent_calls(config: TrueNASConfig) -> int:
    """This process's share of the appliance's middleware call limit."""
    return split_max_concurrent_calls(effective_max_concurrent_calls(config), current_service_role())


class HANodeConfig(BaseModel):
    system_id: str | None = None
    label: str | None = None
    host: str | None = None

    @field_validator("system_id", "label", "host", mode="before")
    @classmethod
    def _normalize_text_fields(cls, value: Any) -> str | None:
        normalized = normalize_value_text(value)
        return normalized or None


MAX_SSH_COMMAND_CHARS = 4096
MAX_SSH_COMMAND_WORDS = 256


class SSHConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    enabled: bool = False
    host: str = ""
    extra_hosts: list[str] = Field(default_factory=list)
    ha_enabled: bool = False
    ha_nodes: list[HANodeConfig] = Field(default_factory=list)
    port: int = 22
    user: str = ""
    key_id: str | None = None
    key_path: str = "/run/ssh/id_truenas"
    password: str = ""
    sudo_password: str = ""
    known_hosts_path: str | None = Field(default_factory=_default_known_hosts_path)
    strict_host_key_checking: bool = True
    timeout_seconds: int = 15
    commands: list[str] = Field(
        default_factory=lambda: [
            "glabel status",
            "zpool status -gP",
            "gmultipath list",
            "camcontrol devlist -v",
            "sesutil map",
            "sesutil show",
        ]
    )

    @field_validator("commands", mode="after")
    @classmethod
    def _bound_commands(cls, value: list[str]) -> list[str]:
        # Each configured command is split into words and normalized whenever
        # its output is parsed, so its size is bounded where it is loaded
        # (#1216). Splitting on whitespace never yields fewer words than the
        # shell-style split does.
        for command in value:
            if len(command) > MAX_SSH_COMMAND_CHARS:
                raise ValueError(f"An SSH command is longer than {MAX_SSH_COMMAND_CHARS} characters.")
            if len(command.split()) > MAX_SSH_COMMAND_WORDS:
                raise ValueError(f"An SSH command has more than {MAX_SSH_COMMAND_WORDS} words.")
        return value

    @field_validator("ha_nodes", mode="after")
    @classmethod
    def _normalize_ha_nodes(cls, value: list[HANodeConfig]) -> list[HANodeConfig]:
        normalized: list[HANodeConfig] = []
        seen: set[tuple[str | None, str | None, str | None]] = set()
        for node in value[:3]:
            if not (node.system_id or node.label or node.host):
                continue
            dedupe_key = (
                node.system_id,
                node.host,
                node.label if not node.system_id and not node.host else None,
            )
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            normalized.append(node)
        return normalized


class BMCConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    enabled: bool = False
    host: str = ""
    username: str = ""
    password: str = ""
    verify_ssl: bool = False
    timeout_seconds: int = 15

    @field_validator("host", "username", mode="before")
    @classmethod
    def _normalize_text_fields(cls, value: Any) -> str:
        return normalize_value_text(value) or ""

    @field_validator("password", mode="before")
    @classmethod
    def _normalize_secret_field(cls, value: Any) -> str:
        return str(value) if value is not None else ""


class EnclosureProfileConfig(BaseModel):
    id: str
    label: str
    eyebrow: str | None = None
    summary: str | None = None
    panel_title: str | None = None
    edge_label: str | None = None
    face_style: str = "generic"
    latch_edge: str = "bottom"
    bay_size: str | None = None
    rows: int = Field(ge=1, le=256)
    columns: int = Field(ge=1, le=256)
    slot_count: int | None = Field(default=None, ge=1, le=4096)
    slot_layout: list[list[int | None]] | None = None
    row_groups: list[int] = Field(default_factory=list)
    slot_hints: dict[int, list[str]] = Field(default_factory=dict)
    # Optional per-profile bay-label base. Some chassis silk-screens are
    # 1-based while their SES device slot numbers are 0-based (the Dell
    # MD1280 manual: "The physical enclosure enumerates hard drives starting
    # from 1" while secli/SES start at 0). None inherits layout.slot_number_base.
    slot_number_base: int | None = None
    # Optional per-model decoration inside a face family. The UniFi face
    # (`unifi-drive`) draws the touchscreen, ports, vents and print of each
    # model from it (#1068). None draws the family's plain face.
    face_variant: str | None = None
    # A layout whose bay order has not been checked on real hardware (#1068):
    # no slot hint or vendor slot number places a disk; only manual mappings
    # do, as on a generic chassis. Copies of such a profile keep the flag.
    manual_mapping_only: bool = False

    @field_validator("bay_size", mode="before")
    @classmethod
    def _normalize_bay_size(cls, value: Any) -> Any:
        if value in {None, ""}:
            return None
        if isinstance(value, (int, float)):
            normalized = f"{float(value):.1f}"
        else:
            normalized = str(value).strip()
        if normalized not in {"3.5", "2.5"}:
            raise ValueError("bay_size must be 3.5 or 2.5")
        return normalized

    @field_validator("slot_layout", mode="before")
    @classmethod
    def _normalize_slot_layout(cls, value: Any) -> list[list[int | None]] | None:
        return normalize_slot_layout(value)

    @model_validator(mode="after")
    def _validate_slot_layout(self) -> "EnclosureProfileConfig":
        self.slot_count = validate_slot_layout(
            self.slot_layout,
            rows=self.rows,
            columns=self.columns,
            slot_count=self.slot_count,
        )
        return self


StorageViewKind = Literal["ses_enclosure", "nvme_carrier", "boot_devices", "manual"]
StorageViewBindingMode = Literal["auto", "pool", "serial", "hybrid"]


class StorageViewRenderConfig(BaseModel):
    show_in_main_ui: bool = True
    show_in_admin_ui: bool = True
    default_collapsed: bool = False


class StorageViewBindingConfig(BaseModel):
    mode: StorageViewBindingMode = "auto"
    target_system_id: str | None = None
    enclosure_ids: list[str] = Field(default_factory=list)
    pool_names: list[str] = Field(default_factory=list)
    serials: list[str] = Field(default_factory=list)
    pcie_addresses: list[str] = Field(default_factory=list)
    device_names: list[str] = Field(default_factory=list)


class StorageViewLayoutOverridesConfig(BaseModel):
    slot_labels: dict[int, str] = Field(default_factory=dict)
    slot_sizes: dict[int, str] = Field(default_factory=dict)

    @field_validator("slot_labels", mode="before")
    @classmethod
    def _normalize_slot_labels(cls, value: Any) -> dict[int, str]:
        if value is None or value == "":
            return {}
        if not isinstance(value, dict):
            raise ValueError("slot_labels must be a mapping of slot numbers to labels")

        normalized: dict[int, str] = {}
        for raw_key, raw_label in value.items():
            try:
                slot_number = int(raw_key)
            except (TypeError, ValueError) as exc:
                raise ValueError("slot label keys must be integers") from exc
            if slot_number < 0:
                continue
            label = normalize_value_text(raw_label)
            if label:
                normalized[slot_number] = label[:128]
        return normalized

    @field_validator("slot_sizes", mode="before")
    @classmethod
    def _normalize_slot_sizes(cls, value: Any) -> dict[int, str]:
        if value is None or value == "":
            return {}
        if not isinstance(value, dict):
            raise ValueError("slot_sizes must be a mapping of slot numbers to M.2 lengths")

        allowed_sizes = {"2230", "2242", "2260", "2280", "22110"}
        normalized: dict[int, str] = {}
        for raw_key, raw_size in value.items():
            try:
                slot_number = int(raw_key)
            except (TypeError, ValueError) as exc:
                raise ValueError("slot size keys must be integers") from exc
            if slot_number < 0:
                continue
            size_label = normalize_value_text(raw_size)
            if size_label in allowed_sizes:
                normalized[slot_number] = size_label
        return normalized


class StorageViewConfig(BaseModel):
    id: str
    label: str
    kind: StorageViewKind
    template_id: str
    profile_id: str | None = None
    enabled: bool = True
    order: int = 10
    render: StorageViewRenderConfig = Field(default_factory=StorageViewRenderConfig)
    binding: StorageViewBindingConfig = Field(default_factory=StorageViewBindingConfig)
    layout_overrides: StorageViewLayoutOverridesConfig | None = None

    @field_validator("id", "label", "template_id", mode="before")
    @classmethod
    def _normalize_text_fields(cls, value: Any) -> str:
        normalized = normalize_value_text(value)
        return normalized or ""

    @field_validator("profile_id", mode="before")
    @classmethod
    def _normalize_optional_profile_id(cls, value: Any) -> str | None:
        return normalize_value_text(value)

    @field_validator("order", mode="before")
    @classmethod
    def _normalize_order(cls, value: Any) -> int:
        if value in {None, ""}:
            return 10
        try:
            return int(value)
        except (TypeError, ValueError):
            return 10

    @field_validator("binding", mode="after")
    @classmethod
    def _normalize_binding(cls, value: StorageViewBindingConfig) -> StorageViewBindingConfig:
        def _clean_list(values: list[str]) -> list[str]:
            cleaned: list[str] = []
            seen: set[str] = set()
            for item in values or []:
                normalized = normalize_value_text(item)
                if normalized and normalized not in seen:
                    seen.add(normalized)
                    cleaned.append(normalized)
            return cleaned

        return value.model_copy(
            update={
                "target_system_id": normalize_text(value.target_system_id),
                "enclosure_ids": _clean_list(value.enclosure_ids),
                "pool_names": _clean_list(value.pool_names),
                "serials": _clean_list(value.serials),
                "pcie_addresses": _clean_list(value.pcie_addresses),
                "device_names": _clean_list(value.device_names),
            }
        )


class LayoutConfig(BaseModel):
    slot_count: int = 60
    rows: int = 4
    columns: int = 15
    slot_number_base: int = 0
    api_slot_number_base: int = 1


class PathConfig(BaseModel):
    runtime_overrides_file: str = Field(default_factory=_default_runtime_overrides_file)
    mapping_file: str = Field(default_factory=_default_mapping_file)
    sas_fabric_alias_file: str = Field(default_factory=_default_sas_fabric_alias_file)
    log_file: str = Field(default_factory=_default_log_file)
    profile_file: str = Field(default_factory=_default_profile_file)
    slot_detail_cache_file: str = Field(default_factory=_default_slot_detail_cache_file)


class HistoryConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    service_url: str = ""
    timeout_seconds: int = 10
    refresh_token: SecretStr | None = None

    @field_validator("refresh_token", mode="before")
    @classmethod
    def normalize_refresh_token(cls, value: Any) -> Any:
        if value is None or (isinstance(value, str) and not value):
            return None
        return value


ADMIN_ADDRESSES = {"service_url": "Admin service address", "public_url": "Admin browser address"}


def _admin_address(value: Any) -> str:
    if value is None or isinstance(value, str) and not value.strip():
        return ""
    if isinstance(value, str):
        text = value.strip()
        try:
            url = urlsplit(text)
            if (url.scheme in {"http", "https"} and url.hostname and url.username is None
                    and url.port != 0 and not re.search(r"[\s\\\x00-\x1f\x7f]", text)
                    and re.fullmatch(r"(?:\[[^]]+\]|[\w.-]+)(?::[0-9]+)?", url.netloc)):
                return text
        except ValueError:
            pass
    raise ValueError("Use an HTTP or HTTPS address with a host and no username or password, or leave it blank.")


class AdminSurfaceConfig(BaseModel):
    service_url: str = ""
    public_url: str | None = None
    port: int = 8082
    timeout_seconds: float = 0.75
    _warnings: list[dict[str, str]] = PrivateAttr(default_factory=list)

    @property
    def address_warnings(self) -> list[dict[str, str]]:
        return self._warnings

    @model_validator(mode="wrap")
    @classmethod
    def read_addresses(cls, data: Any, handler: Any) -> AdminSurfaceConfig:
        if not isinstance(data, dict):
            return handler(data)
        values, warnings = dict(data), []
        for key, label in ADMIN_ADDRESSES.items():
            if key not in values or (key == "public_url" and values[key] is None):
                continue
            try:
                values[key] = _admin_address(values[key])
            except ValueError as exc:
                values.pop(key)
                env = f"ADMIN_{key.upper()}"
                where = f"{env} in .env" if env_is_set(env) else "Timing and Admin addresses"
                message = f"{label} (admin.{key}) was ignored. Check {where}. {exc}"
                warn_once(message)
                warnings.append({"code": "admin_address", "key": f"admin.{key}", "message": message})
        result = handler(values)
        result._warnings = warnings
        return result


class SystemConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    id: str = "default"
    label: str | None = None
    truenas: TrueNASConfig = Field(default_factory=TrueNASConfig)
    ssh: SSHConfig = Field(default_factory=SSHConfig)
    # Absent preserves the original, population-dependent IPMI drawing (#1959).
    first_bmc_bay_number: int | None = Field(default=None, strict=True, ge=0, le=65535)
    bmc: BMCConfig = Field(default_factory=BMCConfig)
    default_profile_id: str | None = None
    enclosure_profiles: dict[str, str] = Field(default_factory=dict)
    storage_views: list[StorageViewConfig] = Field(default_factory=list)
    # With no saved storage views, the app shows a generated Primary Chassis
    # (plus any platform extras) that follows the system's chassis layout.
    # False means the user deleted those views; none are generated (#953).
    auto_storage_views: bool = True
    view_order: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_proxmox_inventory_only(self) -> "SystemConfig":
        if self.truenas.platform == "proxmox" and (
            self.ssh.enabled or self.ssh.ha_enabled or self.ssh.ha_nodes or self.bmc.enabled
            or self.default_profile_id or self.enclosure_profiles or self.storage_views
        ):
            raise ValueError("Proxmox uses API-only member views without SSH, HA pairs, BMC or chassis layouts.")
        return self

    @field_validator("view_order", mode="before")
    @classmethod
    def _normalize_view_order(cls, value: Any) -> list[str]:
        if not isinstance(value, (list, tuple)):
            return []
        normalized: list[str] = []
        seen: set[str] = set()
        for raw_entry in value:
            entry = str(raw_entry or "").strip()
            prefix, separator, identifier = entry.partition(":")
            if separator != ":" or prefix not in {"enclosure", "view"}:
                continue
            identifier = identifier.strip()
            if not identifier:
                continue
            entry = f"{prefix}:{identifier[:512]}"
            if entry in seen:
                continue
            seen.add(entry)
            normalized.append(entry)
            if len(normalized) >= 128:
                break
        return normalized


class Settings(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    app: AppConfig = Field(default_factory=AppConfig)
    perf: PerfConfig = Field(default_factory=PerfConfig)
    truenas: TrueNASConfig = Field(default_factory=TrueNASConfig)
    ssh: SSHConfig = Field(default_factory=SSHConfig)
    history: HistoryConfig = Field(default_factory=HistoryConfig)
    admin: AdminSurfaceConfig = Field(default_factory=AdminSurfaceConfig)
    systems: list[SystemConfig] = Field(default_factory=list)
    default_system_id: str | None = None
    layout: LayoutConfig = Field(default_factory=LayoutConfig)
    paths: PathConfig = Field(default_factory=PathConfig)
    profiles: list[EnclosureProfileConfig] = Field(default_factory=list)
    config_file: str = Field(default_factory=_default_config_file)
    # ``ssh`` becomes the default system's section after loading; this stays the top-level file.
    _shared_known_hosts_path: str | None = PrivateAttr(default=None)

    @model_validator(mode="after")
    def remember_shared_known_hosts_path(self) -> "Settings":
        self._shared_known_hosts_path = self.ssh.known_hosts_path
        return self

    def loaded_known_hosts_path(self, saved: str | None) -> str | None:
        """The trust file the loader gives a system whose saved value is ``saved``."""
        if is_placeholder_known_hosts_path(saved, known_hosts_placeholder_paths(self.config_file)):
            return self._shared_known_hosts_path
        return saved

    @model_validator(mode="after")
    def validate_proxmox_token_secret_bindings(self) -> "Settings":
        bindings: set[str] = set()
        for system in self.systems:
            if system.truenas.platform != "proxmox":
                continue
            binding = system.truenas.token_secret_file
            if binding is None:
                raise ValueError("Proxmox token secret binding is missing.")
            binding = binding.split("-")[2]  # a mounted and a saved file for one binding collide too
            if binding in bindings:
                raise ValueError(
                    "Proxmox token secret binding collision: each configured system must have a unique secret path."
                )
            bindings.add(binding)
        return self


def validate_settings_document(payload: Mapping[str, Any], *, source: str) -> Settings:
    """Validate a complete settings document without echoing rejected values."""

    try:
        return Settings.model_validate(payload)
    except ValidationError as exc:
        raise ConfigurationError(
            describe_validation_error(
                exc,
                resolve_location=lambda _location: None,
                default_source=source,
            )
        ) from None


ENV_OVERRIDES: dict[str, tuple[str, ...]] = {
    "APP_PUBLIC_ORIGIN": ("app", "public_origin"),
    "APP_REFRESH_INTERVAL": ("app", "refresh_interval_seconds"),
    "APP_SNAPSHOT_CACHE_TTL_SECONDS": ("app", "snapshot_cache_ttl_seconds"),
    "APP_SOURCE_BUNDLE_CACHE_TTL_SECONDS": ("app", "source_bundle_cache_ttl_seconds"),
    "APP_CACHE_TTL": ("app", "cache_ttl_seconds"),
    "APP_SMART_CACHE_TTL_SECONDS": ("app", "smart_cache_ttl_seconds"),
    "APP_SG_SES_DEVICE_CACHE_TTL_SECONDS": ("app", "sg_ses_device_cache_ttl_seconds"),
    "RELEASE_CHECK_ENABLED": ("app", "release_check_enabled"),
    "RELEASE_CHECK_REPO": ("app", "release_check_repo"),
    "RELEASE_CHECK_INTERVAL_SECONDS": ("app", "release_check_interval_seconds"),
    "RELEASE_CHECK_TIMEOUT_SECONDS": ("app", "release_check_timeout_seconds"),
    "APP_STARTUP_WARM_CACHE_ENABLED": ("app", "startup_warm_cache_enabled"),
    "APP_STARTUP_WARM_SMART_ENABLED": ("app", "startup_warm_smart_enabled"),
    "APP_SSH_CONNECT_LIMIT_PER_120S": ("app", "ssh_connect_limit_per_120s"),
    "APP_SSH_SYN_RETRIES": ("app", "ssh_syn_retries"),
    "APP_SSH_CONNECT_WAIT_SECONDS": ("app", "ssh_connect_wait_seconds"),
    "APP_SMART_BATCH_MAX_CONCURRENCY": ("app", "smart_batch_max_concurrency"),
    "APP_SMART_PREFETCH_DELAY_MS": ("app", "smart_prefetch_delay_ms"),
    "APP_SMART_PREFETCH_STRATEGY": ("app", "smart_prefetch_strategy"),
    "APP_SMART_PREFETCH_SINGLE_THRESHOLD": ("app", "smart_prefetch_single_threshold"),
    "APP_SMART_PREFETCH_CHUNK_SIZE": ("app", "smart_prefetch_chunk_size"),
    "APP_SMART_PREFETCH_BATCH_CONCURRENCY": ("app", "smart_prefetch_batch_concurrency"),
    "APP_EXPORT_HISTORY_CONCURRENCY": ("app", "export_history_concurrency"),
    "APP_DISK_INVENTORY_SYNC_TIMEOUT_SECONDS": ("app", "disk_inventory_sync_timeout_seconds"),
    "APP_DISK_INVENTORY_SYNC_POLL_INTERVAL_SECONDS": ("app", "disk_inventory_sync_poll_interval_seconds"),
    "APP_EXPORT_CACHE_TTL_SECONDS": ("app", "export_cache_ttl_seconds"),
    "APP_EXPORT_CACHE_MAX_ENTRIES": ("app", "export_cache_max_entries"),
    "APP_EXPORT_CACHE_MAX_BYTES": ("app", "export_cache_max_bytes"),
    "APP_LOG_LEVEL": ("app", "log_level"),
    "APP_DEBUG": ("app", "debug"),
    "APP_CONFIG_PATH": ("config_file",),
    "PERF_TIMING_ENABLED": ("perf", "enabled"),
    "PERF_LOG_ALL_REQUESTS": ("perf", "log_all_requests"),
    "PERF_SLOW_REQUEST_MS": ("perf", "slow_request_ms"),
    "PERF_SLOW_STAGE_MS": ("perf", "slow_stage_ms"),
    "TRUENAS_HOST": ("truenas", "host"),
    "TRUENAS_API_KEY": ("truenas", "api_key"),
    "TRUENAS_API_USER": ("truenas", "api_user"),
    "TRUENAS_API_PASSWORD": ("truenas", "api_password"),
    "TRUENAS_PLATFORM": ("truenas", "platform"),
    "TRUENAS_API_DIALECT": ("truenas", "api_dialect"),
    "TRUENAS_API_VERSION": ("truenas", "api_version"),
    "TRUENAS_VERIFY_SSL": ("truenas", "verify_ssl"),
    "TRUENAS_TLS_CA_BUNDLE_PATH": ("truenas", "tls_ca_bundle_path"),
    "TRUENAS_TLS_SERVER_NAME": ("truenas", "tls_server_name"),
    "TRUENAS_TIMEOUT": ("truenas", "timeout_seconds"),
    "TRUENAS_ENCLOSURE_FILTER": ("truenas", "enclosure_filter"),
    "TRUENAS_MAX_CONCURRENT_CALLS": ("truenas", "max_concurrent_calls"),
    "SSH_ENABLED": ("ssh", "enabled"),
    "SSH_HOST": ("ssh", "host"),
    "SSH_EXTRA_HOSTS_JSON": ("ssh", "extra_hosts"),
    "SSH_PORT": ("ssh", "port"),
    "SSH_USER": ("ssh", "user"),
    "SSH_KEY_PATH": ("ssh", "key_path"),
    "SSH_KNOWN_HOSTS_PATH": ("ssh", "known_hosts_path"),
    "SSH_PASSWORD": ("ssh", "password"),
    "SSH_SUDO_PASSWORD": ("ssh", "sudo_password"),
    "SSH_STRICT_HOST_KEY_CHECKING": ("ssh", "strict_host_key_checking"),
    "SSH_TIMEOUT": ("ssh", "timeout_seconds"),
    "SSH_COMMANDS_JSON": ("ssh", "commands"),
    "HISTORY_BACKEND_URL": ("history", "service_url"),
    "HISTORY_BACKEND_TIMEOUT": ("history", "timeout_seconds"),
    "HISTORY_REFRESH_TOKEN": ("history", "refresh_token"),
    "ADMIN_SERVICE_URL": ("admin", "service_url"),
    "ADMIN_PUBLIC_URL": ("admin", "public_url"),
    "ADMIN_PORT": ("admin", "port"),
    "ADMIN_TIMEOUT_SECONDS": ("admin", "timeout_seconds"),
    "SYSTEM_DEFAULT_ID": ("default_system_id",),
    "LAYOUT_SLOT_COUNT": ("layout", "slot_count"),
    "LAYOUT_ROWS": ("layout", "rows"),
    "LAYOUT_COLUMNS": ("layout", "columns"),
    "LAYOUT_SLOT_NUMBER_BASE": ("layout", "slot_number_base"),
    "LAYOUT_API_SLOT_NUMBER_BASE": ("layout", "api_slot_number_base"),
    "PATH_MAPPING_FILE": ("paths", "mapping_file"),
    "PATH_SAS_FABRIC_ALIAS_FILE": ("paths", "sas_fabric_alias_file"),
    "PATH_LOG_FILE": ("paths", "log_file"),
    "PATH_PROFILE_FILE": ("paths", "profile_file"),
    "PATH_SLOT_DETAIL_CACHE_FILE": ("paths", "slot_detail_cache_file"),
}
FILE_SECRET_ENV_OVERRIDES = frozenset(
    {
        "TRUENAS_API_KEY",
        "TRUENAS_API_PASSWORD",
        "SSH_PASSWORD",
        "SSH_SUDO_PASSWORD",
        "HISTORY_REFRESH_TOKEN",
    }
)
EXACT_STRING_ENV_OVERRIDES = FILE_SECRET_ENV_OVERRIDES | {
    "TRUENAS_API_USER",
    "SSH_USER",
}


RUNTIME_BEHAVIOR_APP_FIELDS: dict[str, dict[str, Any]] = {
    "refresh_interval_seconds": {
        "label": "Page refresh",
        "description": "How often the page refreshes by default.",
        "env": ("APP_REFRESH_INTERVAL",),
        "minimum": 5,
        "maximum": 3600,
        "unit": "seconds",
    },
    "snapshot_cache_ttl_seconds": {
        "label": "Inventory reuse",
        "description": "How long a fetched inventory is reused before it is refreshed in the background.",
        "env": ("APP_SNAPSHOT_CACHE_TTL_SECONDS", "APP_CACHE_TTL"),
        "minimum": 0,
        "maximum": 3600,
        "unit": "seconds",
    },
    "source_bundle_cache_ttl_seconds": {
        "label": "Appliance query reuse",
        "description": "How long raw appliance API, SSH, and BMC answers are reused, on every platform.",
        "env": ("APP_SOURCE_BUNDLE_CACHE_TTL_SECONDS", "APP_CACHE_TTL"),
        "minimum": 0,
        "maximum": 3600,
        "unit": "seconds",
    },
    "smart_cache_ttl_seconds": {
        "label": "SMART reuse",
        "description": "How long per-disk SMART details are kept before re-reading.",
        "env": ("APP_SMART_CACHE_TTL_SECONDS",),
        "minimum": 0,
        "maximum": 86400,
        "unit": "seconds",
    },
    "sg_ses_device_cache_ttl_seconds": {
        "label": "Enclosure path reuse",
        "description": "How long a discovered enclosure device path is trusted before re-scanning.",
        "env": ("APP_SG_SES_DEVICE_CACHE_TTL_SECONDS",),
        "minimum": 0,
        "maximum": 86400,
        "unit": "seconds",
    },
}
RUNTIME_BEHAVIOR_LEGACY_APP_FIELDS: set[str] = {"cache_ttl_seconds"}


def _override_target_annotation(path: tuple[str, ...]) -> Any:
    model: Any = Settings
    annotation: Any = None
    for key in path:
        if not (isinstance(model, type) and issubclass(model, BaseModel)) or key not in model.model_fields:
            return None
        annotation = model.model_fields[key].annotation
        model = annotation
    return annotation


def _override_is_text(path: tuple[str, ...]) -> bool:
    return annotation_is_text(_override_target_annotation(path))


def _model_annotation(annotation: Any) -> type[BaseModel] | None:
    """Return the settings model behind ``annotation`` (``Model``, ``Model | None``, ``list[Model]``)."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    origin = get_origin(annotation)
    if origin is list:
        return _model_annotation(get_args(annotation)[0]) if get_args(annotation) else None
    if origin is Union or origin is types.UnionType:
        for member in get_args(annotation):
            if member is not type(None):
                nested = _model_annotation(member)
                if nested is not None:
                    return nested
    return None


def collect_unknown_config_keys(
    payload: Any,
    model: type[BaseModel] = Settings,
    *,
    prefix: str = "",
) -> list[str]:
    """List YAML keys that no settings model reads, as ``systems[0].truenas.bogus_field`` paths."""
    return [path for path, _suggestion in collect_unknown_config_key_suggestions(payload, model, prefix=prefix)]


def _closest_key(key: str, candidates: Any) -> str | None:
    matches = difflib.get_close_matches(key, sorted(str(candidate) for candidate in candidates), n=1, cutoff=0.6)
    return matches[0] if matches else None


# Keys the backup scheduler reads under ``backups:``. Listed here rather than
# imported from history_service/backup_archive so the main UI (and the public
# demo build) does not depend on the backup modules; tests.test_startup_config
# pins these sets to ConfigClassPolicy, FullClassPolicy and ArchiveTargetSettings.
_BACKUP_CLASS_KEYS = frozenset({"enabled", "local_keep", "remote_keep", "remote_max_age_days"})
BACKUPS_SECTION_KEYS: dict[str, frozenset[str]] = {
    "": frozenset({"config", "full", "targets"}),
    "config": _BACKUP_CLASS_KEYS | {"debounce_seconds", "max_delay_seconds"},
    "full": _BACKUP_CLASS_KEYS | {"schedule", "archive_format", "include_keys"},
    "targets": frozenset(
        {
            "target_id", "provider", "root", "hostname", "port", "username", "password_file",
            "timeout_seconds", "use_tls", "known_hosts_path", "trust_on_first_use",
            "private_key_file", "private_key_passphrase_file", "share", "domain", "smb_encrypt",
            "export_path", "mount_options", "mount_parent", "bucket", "region", "endpoint_url",
            "access_key_id_file", "secret_access_key_file",
            # Read by the policy loader itself, not the target settings.
            "label", "enabled",
        }
    ),
}


def _collect_unknown_backups_keys(payload: Any, prefix: str) -> list[tuple[str, str | None]]:
    # The scheduler sidecar rejects these keys when it loads its policy; the
    # main UI only reports them so a typo is visible without a hard failure.
    if not isinstance(payload, dict):
        return []
    schema = BACKUPS_SECTION_KEYS
    unknown: list[tuple[str, str | None]] = []

    def check(mapping: Any, allowed: frozenset[str], path_prefix: str) -> None:
        if not isinstance(mapping, dict):
            return
        for raw_key in mapping:
            key = str(raw_key)
            if key not in allowed:
                suggestion = _closest_key(key, allowed)
                unknown.append((f"{path_prefix}{key}", f"{path_prefix}{suggestion}" if suggestion else None))

    check(payload, schema[""], prefix)
    check(payload.get("config"), schema["config"], f"{prefix}config.")
    check(payload.get("full"), schema["full"], f"{prefix}full.")
    targets = payload.get("targets")
    if isinstance(targets, list):
        for index, item in enumerate(targets):
            check(item, schema["targets"], f"{prefix}targets[{index}].")
    return unknown


def collect_unknown_config_key_suggestions(
    payload: Any,
    model: type[BaseModel] = Settings,
    *,
    prefix: str = "",
) -> list[tuple[str, str | None]]:
    """Like :func:`collect_unknown_config_keys`, paired with the closest valid key path (or None)."""
    unknown: list[tuple[str, str | None]] = []
    if not isinstance(payload, dict):
        return unknown
    for raw_key, value in payload.items():
        key = str(raw_key)
        path = f"{prefix}{key}"
        field = model.model_fields.get(key)
        if field is None:
            if not prefix and model is Settings and key in SIDECAR_OWNED_CONFIG_KEYS:
                unknown.extend(_collect_unknown_backups_keys(value, prefix=f"{path}."))
                continue
            candidates = set(model.model_fields)
            if not prefix and model is Settings:
                candidates |= SIDECAR_OWNED_CONFIG_KEYS
            suggestion = _closest_key(key, candidates)
            unknown.append((path, f"{prefix}{suggestion}" if suggestion else None))
            continue
        nested_model = _model_annotation(field.annotation)
        if nested_model is None:
            continue
        if get_origin(field.annotation) is list:
            if isinstance(value, list):
                for index, item in enumerate(value):
                    unknown.extend(
                        collect_unknown_config_key_suggestions(item, nested_model, prefix=f"{path}[{index}].")
                    )
        else:
            unknown.extend(collect_unknown_config_key_suggestions(value, nested_model, prefix=f"{path}."))
    return unknown


# Top-level config.yaml sections read by a sidecar, not by these settings
# models: `backups` is the backup scheduler policy
# (history_service/backup_archive/policy.py).
SIDECAR_OWNED_CONFIG_KEYS = frozenset({"backups"})


# Keys an older config.yaml may still carry. The container always listens on
# port 8000; Docker Compose publishes it from APP_BIND_ADDRESS and APP_PORT in
# .env, so these keys never changed where the UI answers.
RETIRED_CONFIG_KEYS = frozenset({"app.host", "app.port"})


def _unknown_key_message(config_path: Path, key: str, suggestion: str | None = None) -> str:
    if key in RETIRED_CONFIG_KEYS:
        return (
            f"{config_path.name}: `{key}` is no longer used and is ignored; set the main UI port "
            f"with APP_PORT and its address with APP_BIND_ADDRESS in .env."
        )
    if key.startswith(tuple(f"{section}." for section in SIDECAR_OWNED_CONFIG_KEYS)):
        # The backup scheduler rejects its whole policy on an unknown key (it
        # does not ignore it); the main UI keeps running either way.
        hint = f" Did you mean `{suggestion}`?" if suggestion else ""
        return (
            f"{config_path.name}: unknown key `{key}`; the backup scheduler will not start "
            f"until it is fixed.{hint}"
        )
    if suggestion:
        return f"{config_path.name}: unknown key `{key}` is ignored; did you mean `{suggestion}`?"
    return f"{config_path.name}: unknown key `{key}` is ignored."


# Admin routes reload settings on many requests; warn about a config file's
# unknown or retired keys once per config generation (its parsed content), not
# on every reload (#1171). The admin banner still lists them on every read.
_CONFIG_KEY_WARNING_GENERATIONS: dict[str, str] = {}
_CONFIG_KEY_WARNING_GENERATIONS_LIMIT = 64
_CONFIG_KEY_WARNING_LOCK = threading.Lock()


def _config_generation(config_path: Path, unknown: list[tuple[str, str | None]]) -> str:
    """Identify one config generation without re-serializing the parsed YAML.

    The file's size and modification time mark an edit; the reported keys mark
    a different document read through the same path (an imported backup).
    Serializing the parsed document instead would expand YAML aliases.
    """
    try:
        stat = config_path.stat()
        file_marker = f"{stat.st_size}:{stat.st_mtime_ns}"
    except OSError:
        file_marker = "missing"
    digest = hashlib.sha256(file_marker.encode("utf-8"))
    for key, suggestion in unknown:
        digest.update(b"\0" + key.encode("utf-8", "backslashreplace"))
        digest.update(b"\1" + (suggestion or "").encode("utf-8", "backslashreplace"))
    return digest.hexdigest()


def _warn_unknown_config_keys_once(config_path: Path, yaml_config: Mapping[str, Any]) -> None:
    unknown = collect_unknown_config_key_suggestions(yaml_config)
    if not unknown:
        return
    generation = _config_generation(config_path, unknown)
    with _CONFIG_KEY_WARNING_LOCK:
        key = str(config_path)
        if _CONFIG_KEY_WARNING_GENERATIONS.get(key) == generation:
            return
        _CONFIG_KEY_WARNING_GENERATIONS.pop(key, None)
        _CONFIG_KEY_WARNING_GENERATIONS[key] = generation
        while len(_CONFIG_KEY_WARNING_GENERATIONS) > _CONFIG_KEY_WARNING_GENERATIONS_LIMIT:
            del _CONFIG_KEY_WARNING_GENERATIONS[next(iter(_CONFIG_KEY_WARNING_GENERATIONS))]
    for key, suggestion in unknown:
        logger.warning("%s", _unknown_key_message(config_path, key, suggestion))


def build_unknown_config_key_warnings(settings: Settings) -> list[dict[str, str]]:
    """Describe config file keys the app does not read, for the admin warning banner."""
    config_path = Path(settings.config_file)
    try:
        yaml_config = _load_yaml_config(config_path)
    except (OSError, ValueError, yaml.YAMLError):
        return []
    return [
        {
            "code": "unknown_config_key",
            "key": key,
            "message": _unknown_key_message(config_path, key, suggestion),
        }
        for key, suggestion in collect_unknown_config_key_suggestions(yaml_config)
    ]


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    # Copy nested mappings too: later in-place writes to the result (environment
    # overrides) must not leak back into the defaults they are compared against.
    merged = {key: _deep_merge(value, {}) if isinstance(value, dict) else value for key, value in base.items()}
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _set_path_value(target: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    cursor = target
    for key in path[:-1]:
        cursor = cursor.setdefault(key, {})
    cursor[path[-1]] = value


_YAML_SAFE_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def open_config_fd(name: str, flags: int) -> int:
    """Allow projected config links, but only read regular files."""
    fd = os.open(name, flags | getattr(os, "O_NONBLOCK", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("The configuration must be a regular file.")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _load_yaml_document(
    path: Path,
    read_yaml_file: Callable[[Path], bytes | None] | None = None,
    captured_files: Mapping[Path, bytes | None] | None = None,
) -> Any:
    absolute_path = path.absolute()
    if captured_files is not None and absolute_path in captured_files:
        content = captured_files[absolute_path]
        return None if content is None else (yaml.load(content.decode("utf-8"), Loader=_YAML_SAFE_LOADER) or {})
    if read_yaml_file is not None:
        content = read_yaml_file(path)
        return None if content is None else (yaml.load(content.decode("utf-8"), Loader=_YAML_SAFE_LOADER) or {})
    if not path.exists():
        return None
    with open(path, encoding="utf-8", opener=open_config_fd) as handle:
        return yaml.load(handle, Loader=_YAML_SAFE_LOADER) or {}


def _load_yaml_config(
    config_path: Path,
    read_yaml_file: Callable[[Path], bytes | None] | None = None,
    captured_files: Mapping[Path, bytes | None] | None = None,
) -> dict[str, Any]:
    loaded = _load_yaml_document(config_path, read_yaml_file, captured_files)
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError(f"Config file {config_path} must contain a YAML mapping.")
    return loaded


def _load_runtime_overrides_config(
    config_path: Path,
    read_yaml_file: Callable[[Path], bytes | None] | None = None,
    captured_files: Mapping[Path, bytes | None] | None = None,
) -> dict[str, Any]:
    loaded = _load_yaml_config(config_path, read_yaml_file, captured_files)
    overrides = {}
    addresses = loaded.get("admin")
    if isinstance(addresses, dict):
        overrides["admin"] = {k: addresses[k] for k in ADMIN_ADDRESSES if k in addresses}
    app_payload = loaded.get("app")
    if not isinstance(app_payload, dict):
        return overrides
    allowed_app_fields = set(RUNTIME_BEHAVIOR_APP_FIELDS) | RUNTIME_BEHAVIOR_LEGACY_APP_FIELDS
    filtered_app = {
        key: value
        for key, value in app_payload.items()
        if key in allowed_app_fields
    }
    if filtered_app:
        overrides["app"] = filtered_app
    return overrides


def _has_path(source: dict[str, Any], path: tuple[str, ...]) -> bool:
    cursor: Any = source
    for key in path:
        if not isinstance(cursor, dict) or key not in cursor:
            return False
        cursor = cursor[key]
    return True


def _explicit_app_field(source: dict[str, Any], field_name: str) -> bool:
    return _has_path(source, ("app", field_name))


def _apply_legacy_cache_ttl_compat(
    merged: dict[str, Any],
    yaml_config: dict[str, Any],
    runtime_overrides: dict[str, Any],
) -> None:
    app_payload = merged.setdefault("app", {})
    legacy_explicit = (
        _explicit_app_field(yaml_config, "cache_ttl_seconds")
        or _explicit_app_field(runtime_overrides, "cache_ttl_seconds")
        or env_is_set("APP_CACHE_TTL")
    )
    if not legacy_explicit:
        return

    legacy_value = app_payload.get("cache_ttl_seconds")
    if (
        not _explicit_app_field(yaml_config, "snapshot_cache_ttl_seconds")
        and not _explicit_app_field(runtime_overrides, "snapshot_cache_ttl_seconds")
        and not env_is_set("APP_SNAPSHOT_CACHE_TTL_SECONDS")
    ):
        app_payload["snapshot_cache_ttl_seconds"] = legacy_value
    if (
        not _explicit_app_field(yaml_config, "source_bundle_cache_ttl_seconds")
        and not _explicit_app_field(runtime_overrides, "source_bundle_cache_ttl_seconds")
        and not env_is_set("APP_SOURCE_BUNDLE_CACHE_TTL_SECONDS")
    ):
        app_payload["source_bundle_cache_ttl_seconds"] = legacy_value


def _runtime_behavior_env_owner(
    field_name: str,
    yaml_config: dict[str, Any] | None = None,
    runtime_overrides: dict[str, Any] | None = None,
) -> str | None:
    metadata = RUNTIME_BEHAVIOR_APP_FIELDS.get(field_name) or {}
    for env_name in metadata.get("env") or ():
        normalized_env_name = str(env_name)
        if not env_is_set(normalized_env_name):
            continue
        if (
            normalized_env_name == "APP_CACHE_TTL"
            and field_name in {"snapshot_cache_ttl_seconds", "source_bundle_cache_ttl_seconds"}
            and (
                _explicit_app_field(yaml_config or {}, field_name)
                or _explicit_app_field(runtime_overrides or {}, field_name)
            )
        ):
            continue
        return normalized_env_name
    return None


def _runtime_behavior_source_detail(
    *,
    field_name: str,
    yaml_config: dict[str, Any],
    runtime_overrides: dict[str, Any],
    env_name: str | None,
) -> str:
    if env_name:
        return env_name
    if _explicit_app_field(runtime_overrides, field_name):
        return "runtime-overrides.yaml"
    if _explicit_app_field(yaml_config, field_name):
        return "config.yaml"
    if field_name in {"snapshot_cache_ttl_seconds", "source_bundle_cache_ttl_seconds"} and _explicit_app_field(
        yaml_config,
        "cache_ttl_seconds",
    ):
        return "config.yaml cache_ttl_seconds"
    return "defaults"


def runtime_behavior_settings_payload(settings: Settings | None = None) -> dict[str, Any]:
    effective_settings = settings or get_settings()
    yaml_config = _load_yaml_config(Path(effective_settings.config_file))
    runtime_overrides_path = Path(effective_settings.paths.runtime_overrides_file)
    runtime_overrides = _load_runtime_overrides_config(runtime_overrides_path)
    fields: list[dict[str, Any]] = []
    for field_name, metadata in RUNTIME_BEHAVIOR_APP_FIELDS.items():
        env_name = _runtime_behavior_env_owner(field_name, yaml_config, runtime_overrides)
        value = getattr(effective_settings.app, field_name)
        owner = ".env" if env_name else "admin"
        fields.append(
            {
                "key": field_name,
                "label": metadata["label"],
                "description": metadata["description"],
                "value": value,
                "unit": metadata["unit"],
                "minimum": metadata["minimum"],
                "maximum": metadata["maximum"],
                "owner": owner,
                "source": _runtime_behavior_source_detail(
                    field_name=field_name,
                    yaml_config=yaml_config,
                    runtime_overrides=runtime_overrides,
                    env_name=env_name,
                ),
                "writable": owner == "admin",
            }
        )
    for key, label in ADMIN_ADDRESSES.items():
        env = f"ADMIN_{key.upper()}"
        locked = env_is_set(env)
        source = env if locked else ("runtime-overrides.yaml" if _has_path(runtime_overrides, ("admin", key))
                                     else "config.yaml" if _has_path(yaml_config, ("admin", key)) else "defaults")
        fields.append({
            "key": f"admin.{key}", "label": label, "type": "url", "writable": not locked, "source": source,
            "value": getattr(effective_settings.admin, key) or "", "owner": ".env" if locked else "admin",
            "description": "Address the main UI checks. ADMIN_SERVICE_URL in the main UI's environment wins." if key == "service_url"
            else "Where System Setup opens. ADMIN_PUBLIC_URL in the main UI's environment wins.",
        })
    return {
        "owner_labels": {
            "admin": "Admin",
            ".env": ".env",
        },
        "override_file": str(runtime_overrides_path),
        "fields": fields,
    }


_RUNTIME_OVERRIDE_LOCKS_GUARD = threading.Lock()
_RUNTIME_OVERRIDE_LOCKS: WeakValueDictionary[Path, Any] = WeakValueDictionary()


def _runtime_override_lock_key(path: Path) -> Path:
    # Resolve dot segments and relative roots without following the final
    # symlink. Atomic replacement may turn that symlink into a regular file;
    # the pathname must retain the same process-local transaction lock.
    return Path(os.path.abspath(os.fspath(path)))


def save_runtime_behavior_overrides(settings: Settings, values: dict[str, Any]) -> dict[str, Any]:
    """Serialize partial updates from this process through response construction.

    This is not a revision/conflict policy for stale full-form submissions.
    """
    if not isinstance(values, dict):
        raise ValueError("Runtime behavior settings payload must be a mapping.")

    runtime_overrides_path = Path(settings.paths.runtime_overrides_file)
    lock_key = _runtime_override_lock_key(runtime_overrides_path)
    with _RUNTIME_OVERRIDE_LOCKS_GUARD:
        lock = _RUNTIME_OVERRIDE_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.Lock()
            _RUNTIME_OVERRIDE_LOCKS[lock_key] = lock
    # Each waiting writer retains the lock, so weak entries cannot expire
    # while another writer is using or waiting for the same path.
    with lock:
        return _save_runtime_behavior_overrides(settings, values, runtime_overrides_path)


def _runtime_behavior_whole_seconds(raw_value: Any) -> int:
    """Convert one submitted timing value without truncating or coercing it.

    The admin form sends text; direct API callers can send JSON numbers. A
    fractional number or a boolean is rejected instead of becoming an int.
    """
    if isinstance(raw_value, bool):
        raise TypeError("Booleans are not timing values.")
    if isinstance(raw_value, int):
        return raw_value
    if isinstance(raw_value, float):
        if not raw_value.is_integer():
            raise ValueError("Timing values must not have a fractional part.")
        return int(raw_value)
    if isinstance(raw_value, str):
        return int(raw_value)
    raise TypeError("Timing values must be numbers or numeric text.")


def _save_runtime_behavior_overrides(
    settings: Settings, values: dict[str, Any], runtime_overrides_path: Path,
) -> dict[str, Any]:
    yaml_config = _load_yaml_config(Path(settings.config_file))
    runtime_overrides = _load_runtime_overrides_config(runtime_overrides_path)
    clean_values: dict[str, int] = {}
    for field_name, raw_value in values.items():
        key = field_name.removeprefix("admin.")
        if field_name.startswith("admin.") and key in ADMIN_ADDRESSES:
            if env_is_set(f"ADMIN_{key.upper()}"):
                raise ValueError(f"{ADMIN_ADDRESSES[key]} is set in the environment.")
            try:
                runtime_overrides.setdefault("admin", {})[key] = _admin_address(raw_value)
            except ValueError as exc:
                raise ValueError(f"{ADMIN_ADDRESSES[key]}: {exc}") from None
            continue
        metadata = RUNTIME_BEHAVIOR_APP_FIELDS.get(field_name)
        if metadata is None:
            raise ValueError(f"Unknown runtime behavior setting '{field_name}'.")
        env_name = _runtime_behavior_env_owner(field_name, yaml_config, runtime_overrides)
        if env_name:
            raise ValueError(f"{metadata['label']} is owned by .env ({env_name}) and cannot be saved from admin.")
        try:
            value = _runtime_behavior_whole_seconds(raw_value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{metadata['label']} must be a whole number of seconds.") from exc
        minimum = int(metadata["minimum"])
        maximum = int(metadata["maximum"])
        if value < minimum or value > maximum:
            raise ValueError(f"{metadata['label']} must be between {minimum} and {maximum} seconds.")
        clean_values[field_name] = value

    app_payload = runtime_overrides.setdefault("app", {})
    if not isinstance(app_payload, dict):
        raise ValueError(f"{runtime_overrides_path} must contain an 'app' mapping if it defines app overrides.")
    app_payload.update(clean_values)

    runtime_overrides_path.parent.mkdir(parents=True, exist_ok=True)
    # Replacement must retain the readers of an existing file, including a
    # private file owned by the UI rather than the admin writer. New files stay
    # owner-only so credentials cannot pass through a broader umask default.
    # Only POSIX has the UID/GID and permission-bit contract handled here.
    existing_metadata = None
    if os.name == "posix":
        try:
            existing_metadata = runtime_overrides_path.stat()
        except FileNotFoundError:
            pass
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n",
            dir=runtime_overrides_path.parent,
            prefix=f".{runtime_overrides_path.name}.", suffix=".tmp", delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            yaml.safe_dump(runtime_overrides, handle, sort_keys=False)
            handle.flush()
            if os.name == "posix":
                descriptor = handle.fileno()
                mode = 0o600
                if existing_metadata is not None:
                    staged_metadata = os.fstat(descriptor)
                    owner = (existing_metadata.st_uid, existing_metadata.st_gid)
                    if (staged_metadata.st_uid, staged_metadata.st_gid) != owner:
                        os.fchown(descriptor, *owner)
                    # YAML is data: preserve read/write permissions, never
                    # execute, set-ID or sticky bits. Do not widen private files.
                    mode = existing_metadata.st_mode & 0o666
                # Serialize and flush privately; admit final metadata before
                # replace so a permissions failure cannot publish or succeed.
                os.fchmod(descriptor, mode)
                os.fsync(descriptor)
        temp_path.replace(runtime_overrides_path)
        if os.name == "posix":
            try:
                directory = os.open(runtime_overrides_path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError as exc:
                raise OSError(
                    exc.errno,
                    "Runtime overrides replaced; directory durability is uncertain.",
                ) from exc
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    # Read back the file this transaction owns, not a pending restart-only
    # path or a shared cache that another path's writer can replace.
    loaded = load_settings(running_restart_only=settings)
    effective = with_running_restart_only_settings(settings, loaded)
    replace_settings(effective)
    return runtime_behavior_settings_payload(effective)


def _load_profile_yaml(
    profile_path: Path,
    read_yaml_file: Callable[[Path], bytes | None] | None = None,
    captured_files: Mapping[Path, bytes | None] | None = None,
) -> dict[str, Any]:
    loaded = _load_yaml_document(profile_path, read_yaml_file, captured_files)
    if loaded is None:
        return {}

    if isinstance(loaded, list):
        return {"profiles": loaded}
    if isinstance(loaded, dict):
        profiles = loaded.get("profiles", loaded)
        if isinstance(profiles, list):
            return {"profiles": profiles}

    raise ValueError(
        f"Profile file {profile_path} must contain a YAML list of profiles or a mapping with a 'profiles' list."
    )


def _apply_config_path_relative_defaults(
    merged: dict[str, Any],
    *,
    config_path: Path,
    defaults: dict[str, Any],
) -> dict[str, Any]:
    derived = _derive_runtime_layout_paths(config_path)
    legacy = _legacy_container_layout_paths()
    merged["config_file"] = derived["config_file"]

    merged_paths = merged.get("paths")
    if not isinstance(merged_paths, dict):
        # Preserve the invalid shape for Settings validation and its
        # source-aware ConfigurationError instead of indexing it here.
        return merged
    for key in (
        "mapping_file",
        "sas_fabric_alias_file",
        "log_file",
        "profile_file",
        "slot_detail_cache_file",
        "runtime_overrides_file",
    ):
        current = merged_paths.get(key)
        if key not in merged_paths or (
            isinstance(current, str) and current in {defaults["paths"][key], legacy[key]}
        ):
            merged_paths[key] = derived[key]

    # A known-hosts path the operator chose (config file, per system, or
    # SSH_KNOWN_HOSTS_PATH) is honoured, e.g. a host bind mount instead of the
    # data volume. Unset, default and legacy container values follow the
    # runtime layout; a system without its own choice follows the top level.
    placeholder_known_hosts_paths = {
        defaults["ssh"]["known_hosts_path"],
        *known_hosts_placeholder_paths(config_path),
    }
    merged_ssh = merged.setdefault("ssh", {})
    if is_placeholder_known_hosts_path(merged_ssh.get("known_hosts_path"), placeholder_known_hosts_paths):
        merged_ssh["known_hosts_path"] = derived["known_hosts_path"]

    for system_payload in merged.get("systems") or []:
        if not isinstance(system_payload, dict):
            continue
        ssh_payload = system_payload.setdefault("ssh", {})
        if not isinstance(ssh_payload, dict):
            continue
        if is_placeholder_known_hosts_path(ssh_payload.get("known_hosts_path"), placeholder_known_hosts_paths):
            ssh_payload["known_hosts_path"] = merged_ssh["known_hosts_path"]

    return merged


def _normalize_system_id(value: str | None, fallback_index: int) -> str:
    text = normalize_text(value)
    if not text:
        return f"system-{fallback_index}"
    normalized = re.sub(r"[^a-zA-Z0-9_-]+", "-", text.strip()).strip("-_").lower()
    return normalized or f"system-{fallback_index}"


def normalize_text(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None


def normalize_value_text(value: object) -> str | None:
    """`normalize_text` for any value: None stays None, anything else is str()-ed first."""
    return normalize_text(str(value)) if value is not None else None


def _normalize_storage_view_id(value: str | None, fallback_index: int) -> str:
    text = normalize_text(value)
    if not text:
        return f"storage-view-{fallback_index}"
    normalized = re.sub(r"[^a-zA-Z0-9_-]+", "-", text.strip()).strip("-_").lower()
    return normalized or f"storage-view-{fallback_index}"


def _normalize_storage_views(storage_views: list[StorageViewConfig] | None) -> list[StorageViewConfig]:
    normalized_views: list[StorageViewConfig] = []
    seen_ids: set[str] = set()
    for index, storage_view in enumerate(storage_views or [], start=1):
        storage_view_id = _normalize_storage_view_id(storage_view.id, index)
        if storage_view_id in seen_ids:
            suffix = 2
            while f"{storage_view_id}-{suffix}" in seen_ids:
                suffix += 1
            storage_view_id = f"{storage_view_id}-{suffix}"
        seen_ids.add(storage_view_id)
        normalized_views.append(
            storage_view.model_copy(
                update={
                    "id": storage_view_id,
                    "label": storage_view.label.strip(),
                    "template_id": normalize_text(storage_view.template_id) or "manual-4",
                    "profile_id": normalize_text(storage_view.profile_id),
                    "order": storage_view.order if isinstance(storage_view.order, int) else index * 10,
                }
            )
        )
    return sorted(normalized_views, key=lambda view: (view.order, view.label.lower(), view.id))


def _normalize_systems(settings: Settings) -> Settings:
    systems = list(settings.systems)
    if not systems:
        systems = [
            SystemConfig(
                id="default",
                label="Primary",
                truenas=settings.truenas,
                ssh=settings.ssh,
            )
        ]

    normalized_systems: list[SystemConfig] = []
    seen_ids: set[str] = set()
    for index, system in enumerate(systems, start=1):
        system_id = _normalize_system_id(system.id, index)
        if system_id in seen_ids:
            suffix = 2
            while f"{system_id}-{suffix}" in seen_ids:
                suffix += 1
            system_id = f"{system_id}-{suffix}"
        seen_ids.add(system_id)
        # Only saved reader settings migrate. Never reinterpret an Admin login
        # path or guess a platform key from SSHConfig's implicit default.
        key_id, path = platform_key_binding(
            system.ssh.key_id, system.ssh.key_path if "key_path" in system.ssh.model_fields_set else "",
            managed=Path(settings.config_file).parent / "ssh",
        )
        normalized_systems.append(
            system.model_copy(
                update={
                    "id": system_id,
                    "label": normalize_text(system.label) or system_id.replace("-", " ").title(),
                    "ssh": system.ssh.model_copy(
                        update={
                            **({"key_id": key_id, "key_path": path} if key_id else {}),
                            "extra_hosts": [
                                host
                                for host in (
                                    normalize_text(value)
                                    for value in (system.ssh.extra_hosts or [])
                                )
                                if host
                            ],
                        }
                    ),
                    "default_profile_id": normalize_text(system.default_profile_id),
                    "enclosure_profiles": {
                        str(key): str(value)
                        for key, value in (system.enclosure_profiles or {}).items()
                        if normalize_text(str(key)) and normalize_text(str(value))
                    },
                    "storage_views": _normalize_storage_views(system.storage_views),
                }
            )
        )

    default_system_id = normalize_text(settings.default_system_id)
    if not default_system_id or default_system_id not in seen_ids:
        default_system_id = normalized_systems[0].id

    default_system = next(
        (system for system in normalized_systems if system.id == default_system_id),
        normalized_systems[0],
    )
    return settings.model_copy(
        update={
            "systems": normalized_systems,
            "default_system_id": default_system.id,
            # Keep top-level configs aligned with the active default system so older
            # code paths and templates continue to behave sensibly.
            "truenas": default_system.truenas,
            "ssh": default_system.ssh,
        }
    )


# Settings that only take effect when the main UI process starts: values
# captured while the app object is built (docs routes, the
# public origin used by write checks, the perf middleware, the release-check
# task, start-up warm-up) and the file paths behind open log handlers and data
# stores. Everything else in config.yaml, runtime-overrides.yaml and
# profiles.yaml is applied by the running main UI when the file changes (#432).
# Sign-in (ADMIN_AUTH_MODE and its credentials) and every other .env value are
# process environment, so they also need a restart; they are not listed here
# because they are not config-file settings.
RESTART_ONLY_SETTINGS: tuple[tuple[str, ...], ...] = (
    ("app", "public_origin"),
    ("app", "debug"),
    ("app", "startup_warm_cache_enabled"),
    ("app", "startup_warm_smart_enabled"),
    ("app", "release_check_enabled"),
    ("app", "release_check_repo"),
    ("app", "release_check_interval_seconds"),
    ("app", "release_check_timeout_seconds"),
    ("perf",),
    ("paths",),
    ("config_file",),
)


def _settings_value(settings: Settings, path: tuple[str, ...]) -> Any:
    value: Any = settings
    for part in path:
        value = getattr(value, part)
    return value


def restart_only_changes(before: Settings, after: Settings) -> list[str]:
    """Dotted names of restart-only settings that differ between two loads."""
    return [
        ".".join(path)
        for path in RESTART_ONLY_SETTINGS
        if _settings_value(before, path) != _settings_value(after, path)
    ]


def with_running_restart_only_settings(running: Settings, loaded: Settings) -> Settings:
    """``loaded`` with every restart-only setting kept at its ``running`` value."""
    app_fields = {path[1] for path in RESTART_ONLY_SETTINGS if path[0] == "app" and len(path) == 2}
    return loaded.model_copy(
        update={
            "app": loaded.app.model_copy(
                update={field: getattr(running.app, field) for field in app_fields}
            ),
            "perf": running.perf,
            "paths": running.paths,
            "config_file": running.config_file,
        }
    )


def config_watch_paths(settings: Settings) -> tuple[Path, ...]:
    """The files the main UI watches for changes: config, runtime overrides, profiles."""
    return (
        Path(settings.config_file),
        Path(settings.paths.runtime_overrides_file),
        Path(settings.paths.profile_file),
    )


_SETTINGS_LOCK = threading.RLock()
_cached_settings: Settings | None = None


def get_settings() -> Settings:
    """The loaded settings, read from disk once and then reused.

    ``get_settings.cache_clear()`` forces the next call to read the files
    again, as with the ``lru_cache`` this replaces. ``replace_settings``
    installs settings that were already loaded and validated elsewhere (the
    main UI's config reloader), so no caller ever sees a half-loaded value.
    """
    cached = _cached_settings
    if cached is not None:
        return cached
    with _SETTINGS_LOCK:
        if _cached_settings is None:
            _store_settings(load_settings())
        return _cached_settings  # type: ignore[return-value]


def _store_settings(settings: Settings | None) -> None:
    global _cached_settings
    _cached_settings = settings


def _clear_settings_cache() -> None:
    with _SETTINGS_LOCK:
        _store_settings(None)


def replace_settings(settings: Settings) -> None:
    with _SETTINGS_LOCK:
        _store_settings(settings)


get_settings.cache_clear = _clear_settings_cache  # type: ignore[attr-defined]


def apply_env_overrides(
    merged: dict[str, Any],
    *,
    sections: frozenset[str] | None = None,
    applied: set[tuple[str, ...]] | None = None,
) -> None:
    """Apply the .env overrides to ``merged`` in place, as ``load_settings`` does.

    ``sections`` limits the overrides to those whose target starts with one of
    these top-level keys; the parsing and blank rules are the same either way.
    ``applied`` receives the target path of every override that set a value.
    """
    for env_name, target_path in ENV_OVERRIDES.items():
        if sections is not None and target_path[0] not in sections:
            continue
        raw_value = (
            load_secret_environment_value(env_name)
            if env_name in FILE_SECRET_ENV_OVERRIDES
            else os.getenv(env_name)
        )
        if raw_value is None:
            continue
        if env_name in EXACT_STRING_ENV_OVERRIDES:
            # A blank ``KEY=`` line copied from .env.example is unset, like
            # every other key; a ``<KEY>_FILE`` secret is still used exactly.
            if not raw_value.strip() and os.getenv(f"{env_name}_FILE") is None:
                continue
            parsed_value = raw_value
        elif not raw_value.strip():
            continue
        elif _override_is_text(target_path):
            parsed_value = raw_value.strip()
        else:
            parsed_value = parse_env_scalar(raw_value)
        _set_path_value(merged, target_path, parsed_value)
        if applied is not None:
            applied.add(target_path)


def load_settings(
    *,
    running_restart_only: Settings | None = None,
    create_directories: bool = True,
    read_yaml_file: Callable[[Path], bytes | None] | None = None,
    captured_files: Mapping[Path, bytes | None] | None = None,
) -> Settings:
    """Read and validate config.yaml, runtime-overrides.yaml, profiles.yaml and .env.

    During live reload, dependent override and profile content stays on the running
    restart-only path. The pending path is still validated and reported as a
    restart-only change, but its content is not combined with the old process's
    open stores and paths.

    Read-only callers can disable directory creation and supply an admitted
    YAML reader (bytes, or None for a missing file). A scheduled config export
    can also supply its hashed documents; captured paths take precedence,
    including authoritative absence, while uncaptured paths use the admitted
    reader. All settings parsing and merging remains shared, and these controls
    do not change the process cache.
    Secret-file environment overrides retain their own bounded reader.
    """
    defaults = Settings().model_dump()
    # Let SSHConfig supply its runtime fallback on legacy single-system installs.
    # Admin needs model_fields_set to distinguish it from an explicit choice.
    defaults["ssh"].pop("key_path")
    config_path = Path(env_text("APP_CONFIG_PATH", defaults["config_file"]))
    yaml_config = _load_yaml_config(config_path, read_yaml_file, captured_files)
    merged = _deep_merge(defaults, yaml_config)
    raw_paths = merged.get("paths")
    configured_overrides_path = (
        raw_paths.get("runtime_overrides_file")
        if isinstance(raw_paths, dict)
        else defaults["paths"]["runtime_overrides_file"]
    )
    if not isinstance(configured_overrides_path, str):
        configured_overrides_path = defaults["paths"]["runtime_overrides_file"]
    if configured_overrides_path in {
        defaults["paths"]["runtime_overrides_file"],
        _legacy_container_layout_paths()["runtime_overrides_file"],
    }:
        configured_overrides_path = _derive_runtime_layout_paths(config_path)["runtime_overrides_file"]
    runtime_overrides_path = Path(
        running_restart_only.paths.runtime_overrides_file
        if running_restart_only is not None
        else configured_overrides_path
    )
    runtime_overrides = _load_runtime_overrides_config(
        runtime_overrides_path, read_yaml_file, captured_files
    )
    if running_restart_only is not None and Path(configured_overrides_path) != runtime_overrides_path:
        try:
            pending_runtime_overrides = _load_runtime_overrides_config(
                Path(configured_overrides_path), read_yaml_file, captured_files
            )
            Settings.model_validate(_deep_merge(defaults, pending_runtime_overrides))
        except (OSError, yaml.YAMLError, ValueError, ValidationError) as exc:
            raise ConfigurationError(
                [
                    f"paths.runtime_overrides_file in {config_path}: "
                    f"the new runtime override file is invalid ({type(exc).__name__})."
                ]
            ) from None

    _warn_unknown_config_keys_once(config_path, yaml_config)
    merged = _deep_merge(merged, runtime_overrides)

    apply_env_overrides(merged)
    _apply_legacy_cache_ttl_compat(merged, yaml_config, runtime_overrides)

    merged = _apply_config_path_relative_defaults(
        merged,
        config_path=config_path,
        defaults=defaults,
    )

    current_paths = merged.get("paths")
    configured_profile_path = (
        current_paths.get("profile_file", defaults["paths"]["profile_file"])
        if isinstance(current_paths, dict)
        else defaults["paths"]["profile_file"]
    )
    profile_path = Path(
        running_restart_only.paths.profile_file
        if running_restart_only is not None
        else configured_profile_path
    )
    # Only a list can be merged with file profiles. Any other shape is left
    # as-is so validation reports it as a configuration error.
    inline_raw = merged.get("profiles") or []
    inline_profiles = list(inline_raw) if isinstance(inline_raw, list) else None
    if inline_profiles is not None:
        profile_config = _load_profile_yaml(profile_path, read_yaml_file, captured_files)
        merged["profiles"] = [*inline_profiles, *(profile_config.get("profiles") or [])]
    # A pending restart-only profile path never supplies live profiles, but
    # the next start will read it. Refuse the edit now if that file would
    # stop the restart, instead of accepting it as "restart required".
    pending_profile_path = Path(configured_profile_path)
    pending_profiles: list[Any] | None = None
    if (
        running_restart_only is not None
        and pending_profile_path != profile_path
        and inline_profiles is not None
    ):
        try:
            pending_config = _load_profile_yaml(
                pending_profile_path, read_yaml_file, captured_files
            )
        except (OSError, yaml.YAMLError, ValueError) as exc:
            raise ConfigurationError(
                [f"paths.profile_file in {config_path}: the new profile file cannot be loaded ({type(exc).__name__})."]
            ) from None
        pending_profiles = [*inline_profiles, *(pending_config.get("profiles") or [])]

    env_by_target = {target_path: env_name for env_name, target_path in ENV_OVERRIDES.items()}

    def resolve_location(location: tuple[int | str, ...]) -> tuple[str, str]:
        parts = tuple(str(part) for part in location)
        env_name = env_by_target.get(parts)
        if env_name is not None and env_is_set(env_name):
            return env_name, ".env"
        source = runtime_overrides_path if _has_path(runtime_overrides, parts) else config_path
        return format_location(location), str(source)

    try:
        validated = Settings.model_validate(merged)
        if pending_profiles is not None:
            Settings.model_validate({**merged, "profiles": pending_profiles})
    except ValidationError as exc:
        raise ConfigurationError(
            describe_validation_error(exc, resolve_location=resolve_location, default_source=str(config_path))
        ) from None
    settings = _normalize_systems(validated)
    if create_directories:
        Path(settings.paths.mapping_file).parent.mkdir(parents=True, exist_ok=True)
        Path(settings.paths.sas_fabric_alias_file).parent.mkdir(parents=True, exist_ok=True)
        Path(settings.paths.log_file).parent.mkdir(parents=True, exist_ok=True)
        Path(settings.paths.profile_file).parent.mkdir(parents=True, exist_ok=True)
        Path(settings.paths.slot_detail_cache_file).parent.mkdir(parents=True, exist_ok=True)
    return settings
