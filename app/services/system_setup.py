from __future__ import annotations

import contextlib
import copy
import logging
import os
import re
import stat
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ValidationError

from app.compose_profiles import kubernetes_runtime
from app.config import (
    ENV_OVERRIDES,
    FILE_SECRET_ENV_OVERRIDES,
    HANodeConfig,
    PIN_NEEDS_HTTPS,
    PROXMOX_SAVED_TOKEN_PREFIX,
    PROXMOX_TOKEN_SECRET_PREFIX,
    Settings,
    SSHConfig,
    TrueNASConfig,
    StorageViewBindingConfig,
    StorageViewConfig,
    StorageViewLayoutOverridesConfig,
    StorageViewRenderConfig,
    SystemConfig,
    _derive_runtime_layout_paths,
    _normalize_system_id,
    apply_env_overrides,
    is_placeholder_known_hosts_path,
    known_hosts_placeholder_paths,
    normalize_text,
    proxmox_token_secret_path,
    validate_settings_document,
)
from app.models.domain import SystemSetupRequest, same_host, trim_optional_text
from app.secret_files import ReplacedDurabilityUncertainError, write_text_atomically
from app.services.atomic_write import temporary_path_for, write_atomically
from app.services.bootstrap_grants import normalize_ssh_host
from app.services.config_change_journal import record_config_change
from app.services.credential_authority import (
    api_credential_authority,
    bmc_credential_authority,
    same_credential_authorities,
    same_credential_authority,
    ssh_credential_authorities,
)
from app.services.proxmox_api import ReadFailure, read_token_secret
from app.services.external_ssh_keys import platform_key_binding
from app.services.parsers import CORE_ZPOOL_STATUS_BY_DEVICE_COMMAND
from app.services.sas_fabric import (
    CORE_DMIDECODE_SLOT_COMMAND,
    CORE_MPR_DMESG_EVENTS_COMMAND,
    CORE_MPR_SYSCTL_LOCATION_COMMAND,
    CORE_PCICONF_LV_COMMAND,
)


logger = logging.getLogger(__name__)

_CONFIG_WRITE_LOCK = threading.RLock()
PRESERVE_SECRET_SENTINEL = "__TRUENAS_JBOD_KEEP_EXISTING_VALUE__"
# A config without a nonempty `systems` list still monitors one implicit
# system, built by `_normalize_systems` in app/config.py from the top-level
# `truenas` and `ssh` sections and their .env overrides, under this id.
LEGACY_SYSTEM_ID = "default"
_LEGACY_SYSTEM_SECTIONS = frozenset({"truenas", "ssh"})
# Secrets the loader can take from the environment for the implicit system.
_LEGACY_SECRET_FIELDS = (
    ("truenas", "api_key"),
    ("truenas", "api_password"),
    ("ssh", "password"),
    ("ssh", "sudo_password"),
)
# A `systems` entry takes the same `truenas` and `ssh` models, but .env
# overrides apply only to the top level, so moving the system means writing
# the values in effect, secrets included, into config.yaml. The wiki section
# carries the details (blank variables, `_FILE` variables).
LEGACY_SYSTEM_MIGRATION_STEP = (
    "Save 'default' in System Setup first, or move it into a systems entry with id "
    "'default' in config.yaml with the values in effect; either way its API key and "
    "passwords are then stored in config.yaml. See \"Moving a single system into "
    "systems\" on the Advanced Configuration wiki page."
)
_LEGACY_SYSTEM_PREFIX = (
    "This config monitors one system ('default') from its legacy top-level truenas "
    "and ssh settings, and adding "
)
LEGACY_SYSTEM_MIGRATION_DETAIL = (
    _LEGACY_SYSTEM_PREFIX + "a system now would replace it. "
    + LEGACY_SYSTEM_MIGRATION_STEP + " Then add this one."
)
LEGACY_DEMO_MIGRATION_DETAIL = (
    _LEGACY_SYSTEM_PREFIX + "a demo now would replace it. "
    + LEGACY_SYSTEM_MIGRATION_STEP + " Then add the demo."
)
# Saving `default` copies a kept key or password whose value comes from the
# environment into config.yaml. When other accounts can read that file, the
# save says so once in the log (base name only, never the value) and on the page.
SECRET_FILE_READABLE_LOG = (
    "Saved a key or password from the environment into %s, which group or other "
    "accounts can read."
)
SECRET_FILE_READABLE_NOTE = (
    "config.yaml now holds a key or password that came from the environment, and "
    "accounts other than the file's owner can read it. Keep the file readable only "
    "by its owner and the app's own services."
)
LEGACY_SECTIONS_INVALID_DETAIL = (
    "The top-level truenas or ssh settings in config.yaml are not valid, so the "
    "'default' system cannot be saved from them."
)
LINUX_NVME_LIST_SUBSYS_COMMAND = (
    "/usr/sbin/nvme list-subsys -o json 2>/dev/null || "
    "/usr/bin/nvme list-subsys -o json 2>/dev/null || true"
)


def _api_endpoint_identity(platform: str | None, host: str | None) -> tuple[object, ...] | None:
    """Normalized (platform, endpoint) key for the middleware API of one host."""

    authority = api_credential_authority(
        platform=platform or "core",
        host=host,
        username="",
        verify_tls=False,
        tls_ca_bundle_path=None,
        tls_server_name=None,
    )
    if authority is None:
        return None
    return (authority.platform, authority.endpoint)


def resolve_preserved_secret(incoming: str | None, existing: str | None = None) -> str:
    if incoming == PRESERVE_SECRET_SENTINEL:
        if not existing:
            raise ValueError("The saved secret requested by this operation is unavailable.")
        return existing
    return incoming or ""


_PLATFORM_SETUP_REQUIREMENTS: dict[str, dict[str, object]] = {
    "core": {
        "summary": "Reads disks and pools through the TrueNAS API. Add SSH later for bay positions, bay lights, SMART details and SAS diagnostics.",
        "required": (
            "An API key from TrueNAS (Settings > API Keys).",
        ),
        "optional": (
            "An SSH login on the host for the extras above. This app can create one for you in step 3.",
        ),
        "guidance": "",
    },
    "scale": {
        "summary": "Reads disks and pools through the TrueNAS API. Add SSH for bay positions, bay lights and SMART details.",
        "required": (
            "An API key from TrueNAS (top-right user menu > API Keys).",
        ),
        "optional": (
            "An SSH login on the host for bay positions, bay lights and SMART details. Create the user in TrueNAS first, with a home under /mnt or /home. Step 3 then adds its key and permissions.",
            "nvme-cli on the host if you want NVMe details.",
        ),
        "guidance": "",
    },
    "linux": {
        "summary": "Reads disks over SSH. Bay positions come from a disk shelf (SES), a saved chassis layout, the management controller or a vendor tool, whichever this host has.",
        "required": (
            "An SSH login on the host. This app can create one for you in step 3.",
        ),
        "optional": (
            "A chassis layout or storage view so bays can be drawn.",
            "smartmontools for SMART details and sg3_utils for disk-shelf bay positions.",
        ),
        "guidance": "",
    },
    "proxmox": {
        "summary": "Reads each cluster member's local disks and SMART health. No bays or drive lights.",
        "required": (
            "The address of one cluster member, for example https://pve.example.test:8006.",
            "An API token (Datacenter > Permissions > API Tokens). Give its user and the token itself the PVEAuditor role on /.",
            "The certificate fingerprint. Pin this certificate in step 2 fills it in.",
        ),
        "optional": (),
        "guidance": "Add the cluster once. The disk list offers a separate view for each member.",
    },
    "quantastor": {
        "summary": "Reads storage systems and disks through the QuantaStor REST API. SSH to a node adds shared disk-shelf detail and SMART data.",
        "required": (
            "The QuantaStor web address plus an API user and password.",
        ),
        "optional": (
            "An SSH login on a node that can see the shared disk shelf, or on each HA node.",
        ),
        "guidance": "",
    },
    "esxi": {
        "summary": "VMware ESXi is host-managed and read-only here. The app reads inventory over SSH with ESXCLI and StorCLI; add BMC access for chassis and drive lights.",
        "required": (
            "An SSH login on the ESXi host (usually root).",
            "StorCLI or PercCLI installed on the host. After you save, step 3 can install it for you.",
        ),
        "optional": (
            "Management controller (BMC) access for chassis and drive lights.",
        ),
        "guidance": (
            "If StorCLI shows your controller as something other than /c0, change /c0 in the SSH commands "
            "(to /cN or /call) before saving. The same commands work on ESXi 7 and 8: on ESXi 8 the app runs "
            "them through esxcli storcli, which needs a host reboot after installing StorCLI."
        ),
    },
    "ipmi": {
        "summary": "Uses only the server's management controller (BMC / IPMI). Pick a chassis layout so empty bays can be drawn.",
        "required": (
            "The management controller's address, user name and password.",
            "A chassis layout that matches the front of the server.",
        ),
        "optional": (
            "An SSH login on the host, added later, for SMART details and bay positions.",
        ),
        "guidance": "",
    },
}


def setup_requirements_for_platform(platform: str) -> dict[str, object]:
    normalized = normalize_text(platform) or "core"
    payload = _PLATFORM_SETUP_REQUIREMENTS.get(normalized, _PLATFORM_SETUP_REQUIREMENTS["core"])
    return {
        "summary": str(payload.get("summary") or ""),
        "required": list(payload.get("required") or ()),
        "optional": list(payload.get("optional") or ()),
        "guidance": str(payload.get("guidance") or ""),
    }


def default_ssh_commands_for_platform(platform: str) -> list[str]:
    normalized = normalize_text(platform) or "core"
    if normalized == "core":
        return [
            "/sbin/glabel status",
            "/usr/local/sbin/zpool status -gP",
            CORE_ZPOOL_STATUS_BY_DEVICE_COMMAND,
            "gmultipath list",
            "sudo -n /sbin/camcontrol devlist -v",
            "sudo -n /usr/sbin/sesutil map",
            "sudo -n /usr/sbin/sesutil show",
            "sudo -n /usr/sbin/mprutil show adapters",
            "sudo -n /usr/sbin/mprutil show adapter",
            "sudo -n /usr/sbin/mprutil show devices",
            "sudo -n /usr/sbin/mprutil show enclosures",
            "sudo -n /usr/sbin/mprutil show expanders",
            "sudo -n /usr/sbin/mprutil show iocfacts",
            CORE_PCICONF_LV_COMMAND,
            CORE_MPR_SYSCTL_LOCATION_COMMAND,
            CORE_DMIDECODE_SLOT_COMMAND,
            CORE_MPR_DMESG_EVENTS_COMMAND,
        ]
    if normalized == "scale":
        return [
            "/usr/sbin/zpool status -gP",
            "/usr/bin/lsblk --json --bytes --output NAME,KNAME,PATH,TYPE,SIZE,MODEL,SERIAL,WWN,TRAN,HCTL,PKNAME,MOUNTPOINTS,FSTYPE,UUID,PARTUUID,LOG-SEC,PHY-SEC",
            "/usr/bin/lsscsi -g",
            "/usr/bin/lsscsi -g -t",
            LINUX_NVME_LIST_SUBSYS_COMMAND,
        ]
    if normalized == "linux":
        return [
            "/usr/bin/lsblk --json --bytes --output NAME,KNAME,PATH,TYPE,SIZE,MODEL,SERIAL,WWN,TRAN,HCTL,PKNAME,MOUNTPOINTS,FSTYPE,UUID,PARTUUID,LOG-SEC,PHY-SEC",
            "sudo -n /usr/sbin/mdadm --detail --scan",
            LINUX_NVME_LIST_SUBSYS_COMMAND,
            "/usr/bin/lsscsi -g -t",
        ]
    if normalized == "quantastor":
        return []
    if normalized == "esxi":
        return [
            "vmware -v",
            "esxcli system version get",
            "esxcli software vib list",
            "esxcli storage core adapter list",
            "esxcli storage core device list",
            "esxcli storage core path list",
            "esxcli storage filesystem list",
            "esxcli storage vmfs extent list",
            "esxcli storage san sas list",
            "/opt/lsi/storcli64/storcli64 /c0 show all J",
            "/opt/lsi/storcli64/storcli64 /c0/vall show all J",
            "/opt/lsi/storcli64/storcli64 /c0/eall/sall show all J",
        ]
    if normalized in {"ipmi", "proxmox"}:
        return []
    return list(SSHConfig().commands)


def saved_token_path(config_path: str | Path, runtime_path: str) -> Path:
    """Where Admin writes the Proxmox token that the other services read at ``runtime_path``."""
    return Path(config_path).parent / "ssh" / os.path.basename(runtime_path)


def saved_token_unusable(config_path: str | Path, runtime_path: str | None) -> bool:
    """True when the config names a token saved by Admin that the main UI can't use, as after a restore without it."""
    if not (runtime_path or "").startswith(PROXMOX_SAVED_TOKEN_PREFIX):
        return False
    path = saved_token_path(config_path, runtime_path or "")
    try:
        folder, info = path.parent.stat(), path.lstat()
    except OSError:
        return True
    if _main_ui_has_own_account():
        if not (_main_ui_may(folder, 0o1) and _main_ui_may(info, 0o4)):
            return True
        if stat.S_ISREG(info.st_mode) and info.st_size and not os.access(path, os.R_OK):
            return False  # Only the main UI can read it, so its content can't be checked here.
    try:
        read_token_secret(str(path))
    except ReadFailure:
        return True
    return False


def _main_ui_has_own_account() -> bool:
    """docker-compose.nonroot.yml runs Admin as 0:APP_GID and the main UI as APP_UID:APP_GID."""
    return os.name == "posix" and os.geteuid() == 0 and 0 < os.getegid() == int(os.getenv("APP_GID") or "10001")


def _main_ui_may(info: os.stat_result, bit: int) -> bool:
    uid, gid = int(os.getenv("APP_UID") or "10001"), int(os.getenv("APP_GID") or "10001")
    return bool(info.st_mode & (bit << 6 if info.st_uid == uid else bit << 3 if info.st_gid == gid else bit))


SECRET_REUSE_MISMATCH_DETAIL = (
    "You changed the host, user, or TLS settings, so the saved API key or password "
    "cannot be reused. Enter it again and save."
)


def _preserved_known_hosts_path(config_path: str | Path, raw_system: Any) -> str:
    derived = _derive_runtime_layout_paths(config_path)["known_hosts_path"]
    if not isinstance(raw_system, dict):
        return derived
    raw_ssh = raw_system.get("ssh")
    configured = raw_ssh.get("known_hosts_path") if isinstance(raw_ssh, dict) else None
    if is_placeholder_known_hosts_path(configured, known_hosts_placeholder_paths(config_path)):
        return derived
    return str(configured)


def new_system_known_hosts_path(settings: Settings) -> str | None:
    """The trust file a system gets once ``save_system`` has added it, for the steps before that."""
    return settings.loaded_known_hosts_path(_preserved_known_hosts_path(settings.config_file, None))


def _legacy_sections(
    config: dict[str, Any],
    *,
    with_environment: bool,
    applied: set[tuple[str, ...]] | None = None,
) -> dict[str, dict[str, Any]] | None:
    """Copies of the top-level `truenas` and `ssh` sections, or None if not mappings.

    With ``with_environment`` the .env overrides are applied by the loader's
    own rules (a blank override is unset; a `_FILE` variable's content wins),
    and ``applied`` receives the paths they set.
    """
    sections: dict[str, dict[str, Any]] = {}
    for section in _LEGACY_SYSTEM_SECTIONS:
        raw = config.get(section)
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            return None
        sections[section] = copy.deepcopy(raw)
    if with_environment:
        apply_env_overrides(sections, sections=_LEGACY_SYSTEM_SECTIONS, applied=applied)
    return sections


def _validated_legacy_sections(
    sections: dict[str, dict[str, Any]] | None,
) -> tuple[TrueNASConfig, SSHConfig] | None:
    if sections is None:
        return None
    try:
        return (
            TrueNASConfig.model_validate(sections["truenas"]),
            SSHConfig.model_validate(sections["ssh"]),
        )
    except ValidationError:
        return None


def legacy_system_configured(config: dict[str, Any]) -> bool:
    """True when `config` monitors the implicit legacy system and no saved list.

    Writing a `systems` list replaces that implicit system, so a save that
    starts the list from empty would stop monitoring it (#1227). The decision
    reads the effective top-level `truenas` and `ssh` settings the loader
    builds: the file sections with the .env overrides applied by the same
    rules (a blank override is unset), on the model defaults. The system is
    configured when a host is set for it, or when it holds a credential or has
    SSH enabled; the latter covers a system that inherits the default API host.
    Sections the loader could not validate count as configured.
    """
    if config.get("systems"):
        return False
    effective = _legacy_sections(config, with_environment=True)
    if effective is None:
        return True
    if any(
        normalize_text(str(effective[section].get("host") or ""))
        for section in _LEGACY_SYSTEM_SECTIONS
    ):
        return True
    validated = _validated_legacy_sections(effective)
    if validated is None:
        return True
    truenas, ssh = validated
    return bool(
        truenas.api_key
        or truenas.api_user
        or truenas.api_password
        or ssh.enabled
        or ssh.password
        or ssh.sudo_password
    )


def env_legacy_system_vars() -> list[str]:
    """Environment variable names that configure an implicit `default` system (#1972)."""
    applied: set[tuple[str, ...]] = set()
    effective = _legacy_sections({}, with_environment=True, applied=applied)
    if not applied or not legacy_system_configured({}):
        return []
    defining = {
        ("truenas", "host"), ("truenas", "api_key"), ("truenas", "api_user"), ("truenas", "api_password"),
        ("ssh", "host"), ("ssh", "password"), ("ssh", "sudo_password"),
    }
    if effective and effective["ssh"].get("enabled"):
        defining.add(("ssh", "enabled"))
    targets = applied & defining if effective and _validated_legacy_sections(effective) is not None else applied
    return sorted({
        f"{name}_FILE" if name in FILE_SECRET_ENV_OVERRIDES and os.getenv(f"{name}_FILE") is not None else name
        for name, target in ENV_OVERRIDES.items()
        if target in targets
    })


def legacy_delete_blocked_reason(raw_config: dict[str, Any], system_id: str) -> str | None:
    """Why Admin cannot delete `system_id` when `.env` supplies or would restore `default` (#1972)."""
    env_vars = env_legacy_system_vars()
    if not env_vars:
        return None
    normalized_id = _normalize_system_id(system_id, 1)
    raw_systems = list(raw_config.get("systems") or [])
    where, restart = (
        ("the container environment", "roll out the change")
        if kubernetes_runtime()
        else (".env", "recreate the container")
    )
    names = ", ".join(env_vars)
    if not raw_systems and normalized_id == LEGACY_SYSTEM_ID:
        return f"This system comes from {where} ({names}) and can't be deleted in Admin. Remove those settings in {where} and {restart}."
    if len(raw_systems) == 1 and isinstance(raw_systems[0], dict) and _normalize_system_id(raw_systems[0].get("id"), 1) == normalized_id:
        return f"Deleting the last system in config.yaml would bring back the system from {where} ({names}). Remove those settings in {where} and {restart} first."
    return None


def system_is_unconfigured_placeholder(settings: Settings, raw_config: dict[str, Any]) -> bool:
    """True when `settings.systems` only holds the untouched synthetic `default` entry."""
    if raw_config.get("systems") or legacy_system_configured(raw_config) or len(settings.systems) != 1:
        return False
    only = settings.systems[0]
    return (
        only.id == LEGACY_SYSTEM_ID
        and only.truenas.host == TrueNASConfig().host
        and not (only.truenas.api_key or only.truenas.api_user or only.truenas.api_password)
        and not (only.ssh.enabled or only.ssh.host or only.ssh.password or only.ssh.sudo_password)
        and not only.bmc.enabled
        and not only.storage_views
    )


@dataclass(frozen=True)
class _LegacySystem:
    """The implicit system as the loader builds it, for an edit of `default`."""

    system: SystemConfig
    # The effective raw `ssh` mapping, for the operator's trust-file choice.
    raw_system: dict[str, Any]
    # Secret fields whose value in effect an environment override set.
    environment_secrets: frozenset[tuple[str, str]]


def _effective_legacy_system(config: dict[str, Any]) -> _LegacySystem:
    applied: set[tuple[str, ...]] = set()
    effective = _legacy_sections(config, with_environment=True, applied=applied)
    validated = _validated_legacy_sections(effective)
    if effective is None or validated is None:
        # Never echo a validation error: it can quote a secret value.
        raise ValueError(LEGACY_SECTIONS_INVALID_DETAIL)
    truenas, ssh = validated
    environment_secrets = frozenset(field for field in _LEGACY_SECRET_FIELDS if field in applied)
    return _LegacySystem(
        system=SystemConfig(id=LEGACY_SYSTEM_ID, label="Primary", truenas=truenas, ssh=ssh),
        raw_system={"ssh": effective["ssh"]},
        environment_secrets=environment_secrets,
    )


_ModelT = TypeVar("_ModelT", bound=BaseModel)


def _kept_loaded_text(requested: str | None, saved: str | None) -> str | None:
    """``saved`` when ``requested`` is that value as the request trims it.

    The form and the request trim text inputs; the loader keeps strings
    exactly (a user name with spaces is sent as it is). A loaded value saved
    unchanged keeps its exact form; any other value is saved as sent.
    """

    if saved is not None and trim_optional_text(saved, max_length=1024) == requested:
        return saved
    return requested


def _resolve_saved_ssh_host(
    payload: SystemSetupRequest,
    existing_system: SystemConfig | None,
    *,
    preserving_ssh_secret: bool,
) -> str | None:
    saved_ssh_host = existing_system.ssh.host if existing_system is not None else None
    normalized_saved_ssh_host = normalize_ssh_host(saved_ssh_host)
    normalized_api_host = normalize_ssh_host(payload.truenas_host)
    normalized_payload_ssh_host = normalize_ssh_host(payload.ssh_host)
    if (
        preserving_ssh_secret
        and existing_system is not None
        and saved_ssh_host
        and _kept_loaded_text(payload.ssh_host, saved_ssh_host) == saved_ssh_host
    ):
        return saved_ssh_host

    if not payload.ssh_host and (
        payload.platform == "ipmi" or same_host(payload.truenas_host, payload.bmc_host)
    ):
        return ""

    raw_host = payload.ssh_host or payload.truenas_host
    defaulted_from_api_host = (
        not payload.ssh_host
        or (bool(payload.truenas_host) and payload.ssh_host == payload.truenas_host)
        or (
            bool(normalized_api_host)
            and normalized_payload_ssh_host == normalized_api_host
        )
    )
    if (
        payload.platform == "quantastor"
        and (payload.ha_enabled or payload.ha_nodes)
        and defaulted_from_api_host
    ):
        if (
            preserving_ssh_secret
            and existing_system is not None
            and normalized_saved_ssh_host
            and normalized_saved_ssh_host == normalized_api_host
        ):
            return normalized_saved_ssh_host
        if (
            any(normalize_text(node.host) for node in payload.ha_nodes)
            or (raw_host is not None and "://" in raw_host)
            or (payload.truenas_host is not None and "://" in payload.truenas_host)
            or (existing_system is not None and not saved_ssh_host)
        ):
            return ""

    resolved = raw_host
    if defaulted_from_api_host and resolved:
        normalized = normalize_ssh_host(resolved)
        if normalized and normalized != resolved.lower():
            resolved = normalized
    return _kept_loaded_text(resolved, saved_ssh_host) if existing_system is not None else resolved


def _apply_form_fields(model: _ModelT, updates: dict[str, Any]) -> _ModelT:
    """A validated copy of ``model`` with only ``updates`` changed.

    Fields not named in ``updates`` keep the saved value, so a field the
    setup form does not own survives a save (#1192).
    """

    model_type = type(model)
    unknown = set(updates) - set(model_type.model_fields)
    if unknown:
        raise RuntimeError(f"{model_type.__name__} has no field(s) {sorted(unknown)}")
    return model_type.model_validate({**model.model_dump(mode="python"), **updates})


class SystemSetupService:
    def __init__(self, config_path: str) -> None:
        self.config_path = Path(config_path)
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        # A page note from the last save_system call, or None.
        self.last_save_note: str | None = None

    def create_system(self, payload: SystemSetupRequest) -> SystemConfig:
        system, _ = self.save_system(payload)
        return system

    def delete_system(self, system_id: str) -> tuple[str, str | None]:
        normalized_system_id = _normalize_system_id(system_id, 1)
        with _CONFIG_WRITE_LOCK:
            config = self._load_config()
            if blocked := legacy_delete_blocked_reason(config, normalized_system_id):
                raise ValueError(blocked)
            raw_systems = list(config.get("systems") or [])
            existing_index = next(
                (
                    index
                    for index, item in enumerate(raw_systems)
                    if isinstance(item, dict)
                    and _normalize_system_id(item.get("id"), index + 1) == normalized_system_id
                ),
                None,
            )
            if existing_index is None:
                if not raw_systems and normalized_system_id == LEGACY_SYSTEM_ID and legacy_system_configured(config):
                    config["systems"] = []
                    for key in ("default_system_id", "truenas", "ssh"):
                        config.pop(key, None)
                    self._write_config(config)
                    record_config_change("system.delete", normalized_system_id)
                    return "Primary", None
                raise ValueError(f"System id '{normalized_system_id}' does not exist in the current config.")

            removed_system = SystemConfig.model_validate(raw_systems.pop(existing_index))
            config["systems"] = raw_systems

            current_default = normalize_text(str(config.get("default_system_id") or ""))
            next_default_id: str | None = current_default or None
            if current_default == normalized_system_id:
                if raw_systems:
                    fallback_ids = [
                        _normalize_system_id(item.get("id"), index + 1)
                        for index, item in enumerate(raw_systems)
                        if isinstance(item, dict)
                    ]
                    next_default_id = fallback_ids[0] if fallback_ids else None
                    config["default_system_id"] = next_default_id
                else:
                    config.pop("default_system_id", None)
                    next_default_id = None
            if not raw_systems:
                for key in ("default_system_id", "truenas", "ssh"):
                    config.pop(key, None)
                next_default_id = None

            self._write_config(config)
            self._remove_saved_token(removed_system)
            record_config_change("system.delete", normalized_system_id)
            return removed_system.label or removed_system.id, next_default_id

    @staticmethod
    def _clone_dialect_source(
        raw_systems: list[object],
        *,
        platform: str | None,
        endpoint: str | None,
        source_system_id: str | None,
    ) -> SystemConfig | None:
        """The saved system a new entry may inherit its API dialect from.

        The named source system wins whenever it still serves the endpoint
        being saved. Otherwise the saved entries for that endpoint only
        answer for the dialect when they agree with each other. Anything
        ambiguous returns None so the caller falls back to the config
        defaults and the dialect is established again on the next connect.
        """

        requested_endpoint = _api_endpoint_identity(platform, endpoint)
        if requested_endpoint is None:
            return None

        matches: list[tuple[str, dict]] = []
        for index, item in enumerate(raw_systems):
            if not isinstance(item, dict):
                continue
            raw_truenas = item.get("truenas")
            if not isinstance(raw_truenas, dict):
                continue
            candidate_endpoint = _api_endpoint_identity(
                raw_truenas.get("platform"),
                raw_truenas.get("host"),
            )
            if candidate_endpoint == requested_endpoint:
                matches.append((_normalize_system_id(item.get("id"), index + 1), item))
        if not matches:
            return None

        try:
            candidates = [
                (candidate_id, SystemConfig.model_validate(item))
                for candidate_id, item in matches
            ]
        except ValidationError:
            # A saved entry for this endpoint cannot be read, so nothing here
            # can be trusted to answer for the dialect.
            return None

        if source_system_id:
            for candidate_id, candidate in candidates:
                if candidate_id == source_system_id:
                    return candidate
            # The clone names a source system that does not serve this
            # endpoint; it cannot speak for the appliance being saved.

        transports = {
            (candidate.truenas.api_dialect, candidate.truenas.api_version)
            for _, candidate in candidates
        }
        if len(transports) != 1:
            return None
        return candidates[0][1]

    def save_system(self, payload: SystemSetupRequest) -> tuple[SystemConfig, bool]:
        self.last_save_note = None
        with _CONFIG_WRITE_LOCK:
            config = self._load_config()
            raw_systems = list(config.get("systems") or [])
            next_index = len(raw_systems) + 1
            system_id = _normalize_system_id(payload.system_id or payload.label, next_index)
            # Without a saved list the config monitors one implicit system
            # (#1227). Any add, under any id (`default` included), would
            # replace it, so refuse before writing. An edit of `default`
            # (replace_existing) starts from that system as the loader builds
            # it, so the fields the form does not own keep their values.
            legacy: _LegacySystem | None = None
            if not config.get("systems"):
                if system_id == LEGACY_SYSTEM_ID and payload.replace_existing:
                    legacy = _effective_legacy_system(config)
                elif legacy_system_configured(config):
                    raise ValueError(LEGACY_SYSTEM_MIGRATION_DETAIL)

            existing_index = next(
                (
                    index
                    for index, item in enumerate(raw_systems)
                    if isinstance(item, dict)
                    and _normalize_system_id(item.get("id"), index + 1) == system_id
                ),
                None,
            )
            if existing_index is not None and not payload.replace_existing:
                raise ValueError(f"System id '{system_id}' already exists in the current config.")

            existing_system = None
            copies_environment_secret = False
            if existing_index is not None:
                existing_system = SystemConfig.model_validate(raw_systems[existing_index])
            elif legacy is not None:
                existing_system = legacy.system
                # A kept secret takes the value in effect, so one that an
                # environment override set is copied into config.yaml.
                kept = {
                    ("truenas", "api_key"): payload.api_key,
                    ("truenas", "api_password"): payload.api_password,
                    ("ssh", "password"): payload.ssh_password,
                    ("ssh", "sudo_password"): payload.ssh_sudo_password,
                }
                copies_environment_secret = any(
                    kept[field] == PRESERVE_SECRET_SENTINEL
                    for field in legacy.environment_secrets
                )

            # Text the form loaded and sends back unchanged keeps its exact
            # form; the loader does not trim it, so neither does a save.
            def kept_text(requested: str | None, saved: str | None) -> str | None:
                return _kept_loaded_text(requested, saved) if existing_system is not None else requested

            truenas_host = kept_text(
                payload.truenas_host,
                existing_system.truenas.host if existing_system is not None else None,
            )
            api_user = kept_text(
                payload.api_user,
                existing_system.truenas.api_user if existing_system is not None else None,
            )
            ssh_user = kept_text(
                payload.ssh_user,
                existing_system.ssh.user if existing_system is not None else None,
            )

            # The setup form still has no dialect control, so a clone (a saved
            # system re-saved under a new id) has no `existing_system` to read.
            # The dialect must come from the system the clone was made FROM,
            # never from an unrelated entry that merely shares the endpoint:
            # two systems can point at one appliance with different dialects.
            # `clone_source_system_id` is that handle and nothing else is:
            # `ssh_commands_source_system_id` is only present while a redacted
            # command list is preserved, so it must stay out of this decision.
            dialect_source = existing_system
            if dialect_source is None:
                dialect_source = self._clone_dialect_source(
                    raw_systems,
                    platform=payload.platform,
                    endpoint=payload.truenas_host,
                    source_system_id=normalize_text(payload.clone_source_system_id),
                )

            # Only an explicit copy of this endpoint may inherit its pin. The
            # dialect fallback can pick an unrelated system at the same URL.
            source = existing_system
            if (source is None and dialect_source is not None and payload.clone_source_system_id
                    and dialect_source.id == payload.clone_source_system_id and dialect_source.truenas.tls_pin_leaf):
                source = dialect_source
            saved_tls_ca_bundle_path = source.truenas.tls_ca_bundle_path if source else None
            # None keeps the saved value; an empty string clears it (#2077).
            tls_ca_bundle_path = (
                kept_text(payload.tls_ca_bundle_path, saved_tls_ca_bundle_path) or None
                if payload.tls_ca_bundle_path is not None
                else saved_tls_ca_bundle_path
            )
            saved_tls_server_name = source.truenas.tls_server_name if source else None
            tls_server_name = (
                kept_text(payload.tls_server_name, saved_tls_server_name) or None
                if payload.tls_server_name is not None
                else saved_tls_server_name
            )
            # A new bundle means CA trust unless Admin explicitly accepted
            # a server certificate. Keep the pin on ordinary saves and copies.
            same_pin = source and source.truenas.tls_pin_leaf and tls_ca_bundle_path == saved_tls_ca_bundle_path
            tls_pin_leaf = bool(
                (same_pin or payload.tls_pin_leaf) and tls_ca_bundle_path and payload.verify_ssl
                and payload.platform in {"core", "scale", "quantastor"}
                and (source is None or source.truenas.platform == payload.platform)
                and not (truenas_host or "").lower().startswith("http://")
            )
            if tls_pin_leaf and "://" in (truenas_host or "") and urlsplit(truenas_host).scheme != "https":
                raise ValueError(PIN_NEEDS_HTTPS)
            preserving_ssh_secret = any(
                incoming == PRESERVE_SECRET_SENTINEL
                for incoming in (payload.ssh_password, payload.ssh_sudo_password)
            )
            ssh_host = _resolve_saved_ssh_host(
                payload,
                existing_system,
                preserving_ssh_secret=preserving_ssh_secret,
            )
            ssh_extra_hosts = (
                list(existing_system.ssh.extra_hosts)
                if existing_system is not None
                else list(payload.ssh_extra_hosts)
            )
            ssh_ha_hosts = [node.host for node in payload.ha_nodes]

            preserving_api_secret = any(
                incoming == PRESERVE_SECRET_SENTINEL
                for incoming in (payload.api_key, payload.api_password)
            )
            if preserving_api_secret:
                saved_authority = (
                    api_credential_authority(
                        platform=existing_system.truenas.platform,
                        host=existing_system.truenas.host,
                        username=existing_system.truenas.api_user,
                        verify_tls=existing_system.truenas.verify_ssl,
                        tls_ca_bundle_path=existing_system.truenas.tls_ca_bundle_path,
                        tls_server_name=existing_system.truenas.tls_server_name,
                    )
                    if existing_system is not None
                    else None
                )
                requested_authority = api_credential_authority(
                    platform=payload.platform,
                    host=truenas_host,
                    username=api_user,
                    verify_tls=payload.verify_ssl,
                    tls_ca_bundle_path=tls_ca_bundle_path,
                    tls_server_name=tls_server_name,
                )
                if (not same_credential_authority(requested_authority, saved_authority)
                        or existing_system is None or existing_system.truenas.tls_pin_leaf != tls_pin_leaf):
                    raise ValueError(SECRET_REUSE_MISMATCH_DETAIL)

            if preserving_ssh_secret:
                saved_ssh_hosts = (
                    [
                        existing_system.ssh.host,
                        *existing_system.ssh.extra_hosts,
                        *(node.host for node in existing_system.ssh.ha_nodes),
                    ]
                    if existing_system is not None
                    else []
                )
                requested_ssh_hosts = [ssh_host, *ssh_extra_hosts, *ssh_ha_hosts]
                both_ssh_hosts_blank = (
                    existing_system is not None
                    and not any(normalize_text(host) for host in saved_ssh_hosts)
                    and not any(normalize_text(host) for host in requested_ssh_hosts)
                )
                if both_ssh_hosts_blank:
                    unchanged_blank_ssh_scope = (
                        existing_system.truenas.platform.strip().lower() == payload.platform.strip().lower()
                        and int(existing_system.ssh.port) == int(payload.ssh_port)
                        and (existing_system.ssh.user or "").strip() == (ssh_user or "").strip()
                        and bool(existing_system.ssh.strict_host_key_checking)
                        == bool(payload.ssh_strict_host_key_checking)
                    )
                    if not unchanged_blank_ssh_scope:
                        raise ValueError(SECRET_REUSE_MISMATCH_DETAIL)
                else:
                    saved_authorities = (
                        ssh_credential_authorities(
                            platform=existing_system.truenas.platform,
                            hosts=saved_ssh_hosts,
                            reject_invalid_hosts=True,
                            port=existing_system.ssh.port,
                            username=existing_system.ssh.user,
                            strict_host_key_checking=existing_system.ssh.strict_host_key_checking,
                        )
                        if existing_system is not None
                        else frozenset()
                    )
                    requested_authorities = ssh_credential_authorities(
                        platform=payload.platform,
                        hosts=requested_ssh_hosts,
                        reject_invalid_hosts=True,
                        port=payload.ssh_port,
                        username=ssh_user,
                        strict_host_key_checking=payload.ssh_strict_host_key_checking,
                    )
                    if not same_credential_authorities(requested_authorities, saved_authorities):
                        raise ValueError(SECRET_REUSE_MISMATCH_DETAIL)

            if payload.bmc_password == PRESERVE_SECRET_SENTINEL:
                saved_authority = (
                    bmc_credential_authority(
                        platform=existing_system.truenas.platform,
                        host=existing_system.bmc.host,
                        username=existing_system.bmc.username,
                        verify_tls=existing_system.bmc.verify_ssl,
                    )
                    if existing_system is not None
                    else None
                )
                requested_authority = bmc_credential_authority(
                    platform=payload.platform,
                    host=payload.bmc_host,
                    username=payload.bmc_username,
                    verify_tls=payload.bmc_verify_ssl,
                )
                if not same_credential_authority(requested_authority, saved_authority):
                    raise ValueError(SECRET_REUSE_MISMATCH_DETAIL)

            def resolve_secret(incoming: str | None, existing: str | None = None) -> str:
                return resolve_preserved_secret(incoming, existing)

            ssh_enabled = bool(payload.ssh_enabled)
            existing_ssh_commands = list(existing_system.ssh.commands) if existing_system else []
            if payload.ssh_commands_action == "preserve":
                if payload.ssh_commands:
                    raise ValueError("A preserved SSH command list cannot include replacement commands.")
                source_system_id = normalize_text(payload.ssh_commands_source_system_id)
                source_index = next(
                    (
                        index
                        for index, item in enumerate(raw_systems)
                        if isinstance(item, dict)
                        and source_system_id
                        and _normalize_system_id(item.get("id"), index + 1) == source_system_id
                    ),
                    None,
                )
                if source_index is not None:
                    source_system = SystemConfig.model_validate(raw_systems[source_index])
                    ssh_commands = list(source_system.ssh.commands)
                elif legacy is not None and source_system_id == LEGACY_SYSTEM_ID:
                    # The loaded form keeps the implicit system's own list.
                    ssh_commands = list(legacy.system.ssh.commands)
                else:
                    raise ValueError("The saved SSH command list is unavailable.")
            elif payload.ssh_commands_action == "replace":
                ssh_commands = list(payload.ssh_commands)
            else:
                ssh_commands = (
                    payload.ssh_commands
                    or existing_ssh_commands
                    or default_ssh_commands_for_platform(payload.platform)
                )
            if payload.storage_views is None and existing_system is not None:
                storage_views = list(existing_system.storage_views)
            else:
                storage_views = [
                    StorageViewConfig(
                        id=storage_view.id or storage_view.label,
                        label=storage_view.label,
                        kind=storage_view.kind,
                        template_id=storage_view.template_id,
                        profile_id=storage_view.profile_id,
                        enabled=storage_view.enabled,
                        order=storage_view.order,
                        render=StorageViewRenderConfig(
                            show_in_main_ui=storage_view.render.show_in_main_ui,
                            show_in_admin_ui=storage_view.render.show_in_admin_ui,
                            default_collapsed=storage_view.render.default_collapsed,
                        ),
                        binding=StorageViewBindingConfig(
                            mode=storage_view.binding.mode,
                            target_system_id=storage_view.binding.target_system_id,
                            enclosure_ids=list(storage_view.binding.enclosure_ids),
                            pool_names=list(storage_view.binding.pool_names),
                            serials=list(storage_view.binding.serials),
                            pcie_addresses=list(storage_view.binding.pcie_addresses),
                            device_names=list(storage_view.binding.device_names),
                        ),
                        layout_overrides=(
                            StorageViewLayoutOverridesConfig(
                                slot_labels=dict(storage_view.layout_overrides.slot_labels),
                                slot_sizes=dict(storage_view.layout_overrides.slot_sizes),
                            )
                            if storage_view.layout_overrides is not None
                            else None
                        ),
                    )
                    for storage_view in (payload.storage_views or [])
                ]
            # Start from the saved, validated system and apply only the fields
            # the setup form owns (#1192). Every other saved field, such as
            # `truenas.max_concurrent_calls` (#1072) or a config-only field
            # added later, keeps its value instead of returning to the model
            # default. A new system starts from the model defaults.
            base = existing_system if existing_system is not None else SystemConfig()
            truenas_updates: dict[str, Any] = {
                "host": truenas_host,
                "api_key": resolve_secret(
                    payload.api_key,
                    existing_system.truenas.api_key if existing_system is not None else None,
                ),
                "api_user": api_user or "",
                "api_password": resolve_secret(
                    payload.api_password,
                    existing_system.truenas.api_password if existing_system is not None else None,
                ),
                "platform": payload.platform,
                "token_id": payload.token_id if payload.platform == "proxmox" else None,
                "token_secret_file": (
                    proxmox_token_secret_path(
                        truenas_host or "", payload.token_id, payload.tls_leaf_sha256,
                        prefix=PROXMOX_SAVED_TOKEN_PREFIX if payload.token_secret else PROXMOX_TOKEN_SECRET_PREFIX,
                    )
                    if payload.platform == "proxmox" else None
                ),
                "tls_leaf_sha256": payload.tls_leaf_sha256 if payload.platform == "proxmox" else None,
                "verify_ssl": payload.verify_ssl,
                "tls_ca_bundle_path": tls_ca_bundle_path,
                "tls_pin_leaf": tls_pin_leaf,
                "tls_server_name": tls_server_name,
                "enclosure_filter": kept_text(
                    payload.enclosure_filter,
                    existing_system.truenas.enclosure_filter if existing_system is not None else None,
                ),
            }
            ssh_updates: dict[str, Any] = {
                "enabled": ssh_enabled,
                "host": ssh_host or "",
                "ha_enabled": bool(payload.ha_enabled),
                "ha_nodes": [
                    HANodeConfig(
                        system_id=node.system_id,
                        label=node.label,
                        host=node.host or "",
                    )
                    for node in payload.ha_nodes
                ],
                "port": payload.ssh_port,
                "user": ssh_user or "",
                "key_path": kept_text(
                    payload.ssh_key_path,
                    existing_system.ssh.key_path if existing_system is not None else None,
                ) or "",
                "password": resolve_secret(
                    payload.ssh_password,
                    existing_system.ssh.password if existing_system is not None else None,
                ),
                "sudo_password": resolve_secret(
                    payload.ssh_sudo_password,
                    existing_system.ssh.sudo_password if existing_system is not None else None,
                ),
                # The request never chooses the trust file; a path the
                # operator set on this system in config.yaml is kept.
                "known_hosts_path": _preserved_known_hosts_path(
                    self.config_path,
                    raw_systems[existing_index]
                    if existing_index is not None
                    else (legacy.raw_system if legacy is not None else None),
                ),
                "strict_host_key_checking": payload.ssh_strict_host_key_checking,
                "commands": list(ssh_commands),
            }
            keep_key = False
            if existing_system is not None:
                # Keep the original binding on unrelated edits. A deliberate
                # change of key or Password only must retire a higher-priority id.
                saved = existing_system.ssh
                effective_path = saved.key_path
                if saved.key_id or "key_path" in saved.model_fields_set:
                    _, effective_path = platform_key_binding(
                        saved.key_id, saved.key_path, managed=self.config_path.parent / "ssh",
                    )
                keep_key = "ssh_key_path" not in payload.model_fields_set or payload.ssh_key_path == effective_path
                if keep_key:
                    ssh_updates["key_path"] = saved.key_path
            else:
                if "ssh_key_path" not in payload.model_fields_set and not (
                    os.getenv("KEY_LIBRARY_EXTERNAL_DIR", "").strip()
                    or os.getenv("KEY_LIBRARY_EXTERNAL_RUNTIME_DIR", "").strip()
                ):
                    ssh_updates["key_path"] = base.ssh.key_path
                # Only a new system takes these from the request; a re-save
                # keeps the saved values.
                truenas_updates["timeout_seconds"] = payload.timeout_seconds
                ssh_updates["timeout_seconds"] = payload.ssh_timeout_seconds
                ssh_updates["extra_hosts"] = ssh_extra_hosts
                if dialect_source is not None:
                    # The setup form does not carry the dialect yet, so a clone
                    # must not silently move a JSON-RPC host back onto DDP.
                    truenas_updates["api_dialect"] = dialect_source.truenas.api_dialect
                    truenas_updates["api_version"] = dialect_source.truenas.api_version
            if not keep_key:
                # Only an explicit platform path from the picker becomes a
                # durable id. Legacy guesses are confined to load time.
                key_id, _ = platform_key_binding(None, ssh_updates["key_path"])
                ssh_updates["key_id"] = key_id
            bmc_updates: dict[str, Any] = {
                "enabled": bool(payload.bmc_enabled),
                "host": payload.bmc_host or "",
                "username": payload.bmc_username or "",
                "password": resolve_secret(
                    payload.bmc_password,
                    existing_system.bmc.password if existing_system is not None else None,
                ),
                "verify_ssl": payload.bmc_verify_ssl,
                "timeout_seconds": payload.bmc_timeout_seconds,
            }
            system_updates: dict[str, Any] = {
                "id": system_id,
                "label": payload.label,
                "default_profile_id": payload.default_profile_id,
                "storage_views": storage_views,
                "truenas": _apply_form_fields(base.truenas, truenas_updates),
                "ssh": _apply_form_fields(base.ssh, ssh_updates),
                "bmc": _apply_form_fields(base.bmc, bmc_updates),
            }
            if "first_bmc_bay_number" in payload.model_fields_set:
                first = payload.first_bmc_bay_number
                if existing_system is not None and first != existing_system.first_bmc_bay_number:
                    raise ValueError("To change the first BMC bay number of an existing system, add it under a new ID.")
                if first is not None and payload.platform != "ipmi":
                    raise ValueError("First BMC bay number is only for BMC-only systems.")
                system_updates["first_bmc_bay_number"] = first
            if payload.auto_storage_views is not None:
                system_updates["auto_storage_views"] = payload.auto_storage_views
            if payload.view_order is not None:
                system_updates["view_order"] = list(payload.view_order)
            system = _apply_form_fields(base, system_updates)

            raw_system = system.model_dump(mode="python", exclude_none=True)
            # Password only sends an explicit blank (trimmed to None), not an
            # omitted field. Do not write a derived path alongside a new key id.
            if (keep_key and "key_path" not in base.ssh.model_fields_set) or (not keep_key and system.ssh.key_id):
                raw_system["ssh"].pop("key_path", None)
                system = SystemConfig.model_validate(raw_system)
            if system.auto_storage_views:
                # Only the non-default value is written to config.yaml.
                raw_system.pop("auto_storage_views", None)
            if existing_index is None:
                raw_systems.append(raw_system)
            else:
                raw_systems[existing_index] = raw_system
            config["systems"] = raw_systems
            if payload.make_default or not normalize_text(str(config.get("default_system_id") or "")):
                # A replacement BMC entry must not take over the implicit first-system default.
                config["default_system_id"] = (
                    _normalize_system_id(raw_systems[0].get("id"), 1)
                    if system.first_bmc_bay_number is not None and not payload.make_default else system_id
                )

            token_write: contextlib.AbstractContextManager[None] = contextlib.nullcontext()
            if payload.platform == "proxmox" and payload.token_secret:
                token_file = system.truenas.token_secret_file or ""
                if payload.token_secret != PRESERVE_SECRET_SENTINEL:
                    # Refuse an invalid save before it touches a token.
                    validate_settings_document(config, source=str(self.config_path))
                    token_write = self._saved_token(token_file, payload.token_secret)
                elif existing_system is None or existing_system.truenas.token_secret_file != token_file:
                    raise ValueError(SECRET_REUSE_MISMATCH_DETAIL)
                elif saved_token_unusable(self.config_path, token_file):
                    raise ValueError("The saved token secret is missing or can't be read. Enter it again and save.")
            with token_write:
                published_mode = self._write_config(config)
            if existing_system is not None and existing_system.truenas.token_secret_file != system.truenas.token_secret_file:
                self._remove_saved_token(existing_system)
            if copies_environment_secret and os.name == "posix" and published_mode & 0o044:
                # The copy neither refuses nor changes the mode: other services
                # may read this file under another account. It says so instead.
                logger.warning(SECRET_FILE_READABLE_LOG, self.config_path.name)
                self.last_save_note = SECRET_FILE_READABLE_NOTE
            record_config_change("system.save", system_id)
            return system, existing_system is not None

    @contextlib.contextmanager
    def _saved_token(self, runtime_path: str, secret: str) -> Iterator[None]:
        """Write the token, and bring the old one back if the config can't be written after it."""
        # Same folder, mode and backup group as the SSH keys that Admin creates.
        if not re.fullmatch(r"[!-~]{1,1022}", secret):
            raise ValueError("The token secret is too long, or has a space or an unusual character in it. Copy it again from Proxmox.")
        path = saved_token_path(self.config_path, runtime_path)
        previous = temporary_path_for(path)
        existed = os.path.lexists(path)
        try:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                if existed and not path.is_dir() and (
                        saved_token_unusable(self.config_path, runtime_path) or not os.access(path, os.R_OK)):
                    path.rename(previous)  # It may be unreadable, so it can't be copied.
                elif existed:
                    old = path.read_bytes()
                    write_atomically(previous, lambda handle: handle.write(old), binary=True, mode=0o640)
                write_atomically(path, lambda handle: handle.write(secret.encode("ascii")), binary=True, mode=0o640)
            except OSError as exc:
                raise ValueError(f"The token secret can't be written to {path.parent}, so nothing was saved. "
                                 "Check that Admin can write to that folder.") from exc
            yield
        except ReplacedDurabilityUncertainError:
            raise  # The new config is in place and needs the new token.
        except BaseException:
            if os.path.lexists(previous):
                previous.replace(path)
            elif not existed:
                path.unlink(missing_ok=True)
            raise
        finally:
            with contextlib.suppress(OSError):
                previous.unlink(missing_ok=True)

    def _remove_saved_token(self, system: SystemConfig) -> None:
        runtime_path = system.truenas.token_secret_file or ""
        if runtime_path.startswith(PROXMOX_SAVED_TOKEN_PREFIX):
            try:
                saved_token_path(self.config_path, runtime_path).unlink(missing_ok=True)
            except OSError:
                logger.warning("The token file of %s is no longer used but could not be deleted.", system.id)

    def _load_config(self) -> dict[str, Any]:
        if not self.config_path.exists():
            return {}

        with self.config_path.open("r", encoding="utf-8") as handle:
            loaded = yaml.safe_load(handle) or {}
        if not isinstance(loaded, dict):
            raise ValueError(f"Config file {self.config_path} must contain a YAML mapping.")
        return loaded

    def _write_config(self, payload: dict[str, Any]) -> int:
        validate_settings_document(payload, source=str(self.config_path))
        return write_text_atomically(
            self.config_path,
            yaml.safe_dump(
                payload,
                default_flow_style=False,
                sort_keys=False,
                allow_unicode=False,
            ),
        )
