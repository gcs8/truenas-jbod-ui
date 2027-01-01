from __future__ import annotations

import json
import re
import shlex
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, DecimalException  # noqa: F401 - kept importable from parsers
from typing import Any

from app.config import normalize_text  # noqa: F401 - re-exported for parser callers
from app.config import normalize_value_text  # noqa: F401 - kept importable from parsers
from app.services.core_expander_counters import smp_output_key
from app.services.ses_merge_index import ShelfIdentityIndex
from app.services.ses_page_refusal import SESPageRefusal
from app.services.placement_index import AMBIGUOUS, UNIQUE, PlacementIndex
from app.services.ses_presence import (
    DescriptorPresence, Presence, SOURCE_STRENGTH as SES_EVIDENCE_SOURCE_STRENGTH, reduce_presence,
)
from app.services.parsers_smart import (  # noqa: F401 - re-exported; callers import these from parsers
    HEX_VALUE_REGEX,
    HEX_IDENTIFIER_ERROR_SPLIT_REGEX,
    normalize_hex_identifier,
    format_hex_identifier,
    _coerce_non_negative_int,
    _json_text,
    _reported_object,
    _reported,
    _reported_text,
    _positive_int,
    _load_json_object,
    _BYTE_COUNTER_LIMIT,
    _SCSI_GIGABYTES_LIMIT,
    _bounded_byte_count,
    _nvme_data_units_to_bytes,
    _scsi_gigabytes_processed_to_bytes,
    _annualize_bytes,
    _NVME_KELVIN_LIMIT,
    _CELSIUS_MIN,
    _CELSIUS_MAX,
    _json_celsius,
    _kelvin_to_celsius,
    _reported_kelvin,
    _format_nvme_version,
    _NVME_EUI64_REGEX,
    _NVME_NGUID_REGEX,
    _format_nvme_eui64,
    _format_nvme_nguid,
    _ata_attributes_unreadable,
    _ATA_RAW_STRING_REGEX,
    _ata_raw_count,
    _iter_ata_attribute_entries,
    _extract_ata_attribute_raw_value,
    _extract_ata_attribute_entry,
    _ATA_UNIT_SCALES,
    _ATA_UNIT_NAME_REGEX,
    _ATA_UNIT_LIKE_REGEX,
    _ATA_SECTOR_UNIT,
    _ata_attribute_unit_bytes,
    _ata_attribute_raw_value_to_bytes,
    _iter_ata_device_stat_entries,
    _ata_device_stats_unreadable,
    _extract_ata_device_stat_int,
    _extract_ata_device_stat_bytes,
    _parse_enabled_disabled,
    SMARTCTL_CACHE_TOGGLE_PREFIXES,
    SMART_SUMMARY_UNREAD_MESSAGE,
    _finalize_summary,
    _NVME_HEALTH_FIELDS,
    _derived_unread,
    _extract_smartctl_traffic_and_wear,
    _SMART_LATEST_TEST_FIELDS,
    _SCSI_SELF_TEST_INDEX_REGEX,
    _reported_test_text,
    _extract_smartctl_latest_test,
    _reported_sas_address,
    _extract_smartctl_sas_phy,
    _select_sas_phy,
    SMART_SAS_PORT_ROW_CAP,
    SMART_SATA_PHY_EVENT_CAP,
    _SMART_ROW_CONFLICT,
    _SMART_ROW_MISSING,
    _BoundedIdentityRows,
    SMART_COUNTER_METADATA_MAX_CHARS,
    _smart_counter_metadata,
    _sas_port_row,
    _extract_smartctl_sas_ports,
    _SAS_PORT_TEXT_LABELS,
    _extract_smartctl_sas_ports_text,
    _sata_phy_event_row,
    _extract_smartctl_sata_phy_events,
    _extract_smartctl_sata_phy_text,
    _smartctl_threshold_celsius,
    _SMARTCTL_THRESHOLD_NOT_AVAILABLE,
    _reported_threshold,
    _extract_smartctl_temperature_thresholds,
    _SMARTCTL_TEMPERATURE_FIELDS,
    _reported_namespace_eui64,
    _reported_cache_flag,
    parse_smartctl_summary,
    parse_nvme_smart_log_summary,
    parse_nvme_id_ctrl_summary,
    parse_nvme_id_ns_summary,
    _SATA_CURRENT_LINK_RATE_PATTERN,
    parse_smartctl_text_enrichment,
)
from app.services.parsers_storcli import (  # noqa: F401 - re-exported; callers import these from parsers
    _coerce_int_like,
    _storcli_controller_id,
    _parse_storcli_controllers,
    _parse_storcli_json,
    parse_storcli_controller_info,
    _storcli_slot_key,
    _parse_storcli_eid_slot,
    _extract_storcli_drive_path,
    _flatten_storcli_detail,
    _first_detail_value,
    _collect_storcli_drive_details,
    _collect_storcli_physical_drive_rows,
    _parse_storcli_physical_drive_response,
    parse_storcli_physical_drives,
    _storcli_census_blocks,
    storcli_physical_drive_list_complete,
    _collect_storcli_virtual_drive_details,
    _collect_storcli_virtual_drive_rows,
    _STORCLI_PD_SECTION_HEADING_PATTERN,
    _STORCLI_PD_SECTION_VD_PATTERN,
    _collect_storcli_pd_sections,
    _parse_storcli_virtual_drive_response,
    parse_storcli_virtual_drives,
)
from app.services.profile_registry import (
    DELL_MD1280_PROFILE_ID,
    SCALE_SSG_FRONT_24_PROFILE_ID,
    SCALE_SSG_REAR_12_PROFILE_ID,
    dell_md1280_drawer_slot_layout,
)


DEVICE_REGEX = re.compile(
    r"(?P<device>"
    # Never inside a longer word: SES status 0x05000da0 names no disk.
    r"(?<![A-Za-z0-9])(?:/dev/)?(?:(?:da|ada|sd|nvd)\d+|nvme\d+(?:n\d+)?|multipath/disk[0-9A-Za-z-]+)(?:p\d+)?"
    r"|(?<![A-Za-z0-9_./:-])(?:/dev/(?-i:(?!sd(?:card|ram)(?![A-Za-z]))sd[a-z]+\d*)|(?-i:(?!sd(?:card|ram)(?![A-Za-z]))sd[a-z]{1,3}\d*))(?![A-Za-z0-9_/-]|[:.][A-Za-z0-9])"
    r")",
    re.IGNORECASE,
)
# Same token set as DEVICE_REGEX, but the device may not start inside a longer
# name and allows 4+-letter Linux `sd[a-z]+` disk names (e.g. `sdaaaa`). Used
# for identity normalization, structured device fields, and whole zpool leaves:
# without the leading guard the FreeBSD `da<N>` alternative matches inside
# `sda1` and turns it into `da1`. Free-text scanners keep DEVICE_REGEX.
DEVICE_NAME_REGEX = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?P<device>"
    r"(?:/dev/)?(?:(?:da|ada|sd|nvd)\d+|nvme\d+(?:n\d+)?|multipath/disk[0-9A-Za-z-]+)(?:p\d+)?"
    r"|(?<![A-Za-z0-9_./:-])(?:/dev/)?(?-i:(?!sd(?:card|ram)(?![A-Za-z]))sd[a-z]+\d*)(?![A-Za-z0-9_/-]|[:.][A-Za-z0-9])"
    r")",
    re.IGNORECASE,
)
GPTID_REGEX = re.compile(r"(?P<gptid>(?:/dev/)?gptid/[A-Za-z0-9\-_.]+)", re.IGNORECASE)
# GEOM label namespaces. A path under one of these names a label, never a
# device: a GPTID's hex or a diskid's serial can contain `da<N>`, and reading a
# device out of it attributes another disk's label to that bay (#1059).
GEOM_LABEL_NAMESPACES = (
    "gptid/", "gpt/", "diskid/", "label/", "ufsid/", "ufs/", "msdosfs/", "ntfs/", "ext2fs/", "iso9660/",
)
# Linux persistent device path namespaces (`disk/by-id/...`, `mapper/...`, etc.).
# Substrings inside a persistent path (for example `.sda.` in a SCSI by-id
# symlink) must never be extracted as a bare Linux device node.
PERSISTENT_DEVICE_NAMESPACES = (
    "disk/", "mapper/", "md/", "zvol/",
)
ALL_ZERO_ID_REGEX = re.compile(r"(?:0x|naa\.)?0+", re.IGNORECASE)
GUID_REGEX = re.compile(r"^[0-9]{16,}$")
SLOT_REGEX = re.compile(r"(?:slot|bay|element)\D{0,4}(?P<slot>\d{1,3})", re.IGNORECASE)
# Profiles support at most 4096 bays, and SES may report two descriptors for a
# dual-path bay. Reject untrusted pages rather than return partial geometry when
# the 8192-element or 4 MiB text ceiling is exceeded. A physical bay needs only
# a small handful of path aliases; retain at most 16 names per slot.
MAX_SES_ELEMENTS = 2 * 4096
MAX_SES_OUTPUT_CHARS = 4 * 1024 * 1024
MAX_SES_DEVICE_NAMES_PER_SLOT = 16
MAX_SES_DEVICE_NAME_LENGTH = 128
MAX_SES_AES_DESCRIPTORS = MAX_SES_ELEMENTS


@dataclass(slots=True)
class GlabelInfo:
    gptid_to_device: dict[str, str] = field(default_factory=dict)
    device_to_gptid: dict[str, str] = field(default_factory=dict)
    # Every GPT label on each provider, in `glabel status` order. A provider can
    # carry one label per partition (swap and ZFS), and `device_to_gptid` keeps
    # only the last one listed.
    device_to_gptids: dict[str, list[str]] = field(default_factory=dict)


@dataclass(slots=True)
class ZpoolMember:
    pool_name: str
    vdev_class: str
    vdev_name: str | None
    topology_label: str | None
    health: str | None
    raw_name: str
    raw_path: str | None


@dataclass(slots=True)
class ParsedSSHData:
    glabel: GlabelInfo = field(default_factory=GlabelInfo)
    zpool_members: dict[str, ZpoolMember] = field(default_factory=dict)
    # `zpool status -LP` members keyed by device and partition name. They only
    # answer pool and vdev for a bay; the device node is not a stable identity.
    zpool_device_members: dict[str, ZpoolMember] = field(default_factory=dict)
    # Each pool's ` state:` line from `zpool status`, keyed by pool name.
    zpool_pool_states: dict[str, str] = field(default_factory=dict)
    multipath_info: dict[str, "MultipathInfo"] = field(default_factory=dict)
    gmultipath_read: bool = False
    camcontrol_devlist_read: bool = False
    ses_slot_to_device: dict[int, str] = field(default_factory=dict)
    camcontrol_models: dict[str, str] = field(default_factory=dict)
    camcontrol_controllers: dict[str, str] = field(default_factory=dict)
    camcontrol_peer_devices: dict[str, Sequence[str]] = field(default_factory=dict)
    ses_slot_candidates: dict[int, dict[str, Any]] = field(default_factory=dict)
    ses_selected_meta: dict[str, str | None] = field(default_factory=dict)
    ses_enclosures: list["SESMapEnclosure"] = field(default_factory=list)
    linux_blockdevices: list[dict[str, Any]] = field(default_factory=list)
    linux_scsi_devices: list["LinuxScsiDevice"] = field(default_factory=list)
    linux_mdadm_arrays: dict[str, "LinuxMdArray"] = field(default_factory=dict)
    linux_nvme_subsystems: dict[str, dict[str, str | None]] = field(default_factory=dict)
    ubntstorage_disks: list[dict[str, Any]] = field(default_factory=list)
    ubntstorage_spaces: list[dict[str, Any]] = field(default_factory=list)
    unifi_led_states: dict[int, bool] = field(default_factory=dict)
    esxi_storage_adapters: list[dict[str, Any]] = field(default_factory=list)
    esxi_storage_devices: list[dict[str, Any]] = field(default_factory=list)
    esxi_storage_paths: list[dict[str, Any]] = field(default_factory=list)
    esxi_filesystems: list[dict[str, Any]] = field(default_factory=list)
    esxi_vmfs_extents: list[dict[str, Any]] = field(default_factory=list)
    esxi_sas_adapters: list[dict[str, Any]] = field(default_factory=list)
    esxi_storcli_controller: dict[str, Any] = field(default_factory=dict)
    esxi_storcli_virtual_drives: list[dict[str, Any]] = field(default_factory=list)
    esxi_storcli_physical_drives: list[dict[str, Any]] = field(default_factory=list)
    # Each answered `/eall/sall` listing: whether its reply was a whole drive census.
    esxi_storcli_drive_lists: dict[str, bool] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    # SES pages a reader refused because they exceed the page budget (#1308).
    ses_page_refusals: list["SESPageRefusal"] = field(default_factory=list)
    # Of a combined read: configured nodes that could not be read, and nodes without enclosure data (#1985).
    ses_unread_nodes: list[str] = field(default_factory=list)
    ses_notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class LinuxMdArray:
    device_path: str
    name: str | None = None
    uuid: str | None = None
    metadata: str | None = None


@dataclass(slots=True)
class LinuxScsiDevice:
    hctl: str
    device_type: str | None = None
    vendor: str | None = None
    model: str | None = None
    revision: str | None = None
    block_device: str | None = None
    sg_device: str | None = None
    transport: str | None = None
    transport_address: str | None = None


@dataclass(slots=True)
class SESMapSlot:
    slot_number: int
    element_id: int | None = None
    ses_device: str | None = None
    control_targets: list[dict[str, Any]] = field(default_factory=list)
    status: str | None = None
    description: str | None = None
    slot_number_source: str | None = None
    slot_number_warning: str | None = None
    reported_slot_number: int | None = None
    slot_number_degraded: bool = False
    device_names: list[str] = field(default_factory=list)
    _device_name_keys: set[str] = field(default_factory=set, repr=False, compare=False)
    _device_name_index_ready: bool = field(default=False, repr=False, compare=False)
    identify_active: bool = False
    serial: str | None = None
    model: str | None = None
    size_text: str | None = None
    present: bool | None = None
    presence_source: str | None = None
    presence_conflict: bool = False
    # None means the ordinary decision also applies without a SAS address.
    _without_address: Presence | None = field(default=None, repr=False, compare=False)
    device_names_source: str | None = None
    sas_address: str | None = None
    sas_address_source: str | None = None
    sas_address_conflict: bool = False
    attached_sas_address: str | None = None
    sas_device_type: str | None = None
    transport_protocol: str | None = None
    phy_identifier: str | None = None
    target_port_protocol: str | None = None
    predicted_failure: bool | None = None
    disabled: bool | None = None
    hot_spare: bool | None = None
    swapped: bool | None = None
    do_not_remove: bool | None = None
    fault_sensed: bool | None = None
    fault_requested: bool | None = None
    sas_address_degraded: bool = False
    # Set when the record that supplied this slot reported no device path, so
    # an enclosure path from another merged record cannot complete it.
    ses_device_unreported: bool = field(default=False, compare=False)


@dataclass(slots=True)
class SESMapEnclosure:
    ses_device: str | None = None
    ses_devices: list[str] = field(default_factory=list)
    enclosure_id: str | None = None
    enclosure_name: str | None = None
    enclosure_label: str | None = None
    profile_id: str | None = None
    layout_rows: int | None = None
    layout_columns: int | None = None
    slot_layout: list[list[int | None]] | None = None
    slots: dict[int, SESMapSlot] = field(default_factory=dict)
    unmapped_slots: list[SESMapSlot] = field(default_factory=list)
    _unmapped_slot_index: dict[tuple[str, int], SESMapSlot] = field(
        default_factory=dict,
        repr=False,
        compare=False,
    )
    _unmapped_slot_index_ready: bool = field(default=False, repr=False, compare=False)
    # Kernel enclosure-driver bindings that found no bay keyed by a device slot
    # number, counted by contributing SES path.
    unplaced_sysfs_bindings_by_ses_device: dict[str, int] = field(default_factory=dict)
    ssh_host: str | None = None


@dataclass(slots=True)
class MultipathConsumer:
    device_name: str
    state: str | None = None
    mode: str | None = None
    controller_label: str | None = None


@dataclass(slots=True)
class MultipathInfo:
    name: str
    device_name: str
    uuid: str | None = None
    mode: str | None = None
    state: str | None = None
    provider_state: str | None = None
    consumers: list[MultipathConsumer] = field(default_factory=list)


class CamcontrolPeers(Sequence[str]):
    """The other aliases a CAM row lists for one device, read from the row.

    Every alias on a row shares one group record instead of holding its own
    list of the others, so a row with N aliases costs N, not N squared (#1216).
    It reads and compares like the list it replaces.
    """

    __slots__ = ("_group", "_key")

    def __init__(self, group: tuple[tuple[str, str], ...], key: str) -> None:
        self._group = group  # (alias, lower-case alias) in row order
        self._key = key

    def __iter__(self) -> Iterator[str]:
        return (alias for alias, lowered in self._group if lowered != self._key)

    def __len__(self) -> int:
        return sum(1 for _alias, lowered in self._group if lowered != self._key)

    def __getitem__(self, index):  # noqa: ANN001, ANN204
        return list(self)[index]

    def __eq__(self, other: object) -> bool:
        if isinstance(other, (CamcontrolPeers, list, tuple)):
            return list(self) == list(other)
        return NotImplemented

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return repr(list(self))


@dataclass(slots=True)
class CamcontrolInfo:
    models: dict[str, str] = field(default_factory=dict)
    controllers: dict[str, str] = field(default_factory=dict)
    peer_devices: dict[str, Sequence[str]] = field(default_factory=dict)
    # CAM target per device, recorded only under a known controller line. The
    # number is controller-local: the same target on another HBA is another
    # device.
    targets: dict[str, str] = field(default_factory=dict)
    # Every address per device, as the kernel log prints it: controller:bus:target:lun.
    addresses: dict[str, set[str]] = field(default_factory=dict)




def normalize_device_name(value: str | None) -> str | None:
    if not value:
        return None
    if is_geom_label_path(value) or is_persistent_device_path(value):
        return value.strip().removeprefix("/dev/")
    match = DEVICE_NAME_REGEX.search(value)
    if not match:
        return value.strip().removeprefix("/dev/")
    normalized = match.group("device").removeprefix("/dev/")
    if len(normalized) > 2 and normalized[:2].lower() == "sd" and normalized[2].isalpha():
        return normalized
    return re.sub(r"(p\d+)$", "", normalized, flags=re.IGNORECASE)


def is_geom_label_path(value: str | None) -> bool:
    """Whether a value names a GEOM label (`gptid/...`, `diskid/...`), not a device."""
    if not value:
        return False
    return value.strip().removeprefix("/dev/").lower().startswith(GEOM_LABEL_NAMESPACES)


def is_persistent_device_path(value: str | None) -> bool:
    """Whether a value names a persistent path (`disk/by-id/...`, `mapper/...`), not a bare node."""
    if not value:
        return False
    return value.strip().removeprefix("/dev/").lower().startswith(PERSISTENT_DEVICE_NAMESPACES)


def normalize_gptid(value: str | None) -> str | None:
    if not value:
        return None
    match = GPTID_REGEX.search(value)
    if not match:
        return value.strip().removeprefix("/dev/")
    return match.group("gptid").removeprefix("/dev/")


def normalize_lookup_keys(value: str | None) -> set[str]:
    if not value:
        return set()

    stripped = value.strip().removeprefix("/dev/")
    if ALL_ZERO_ID_REGEX.fullmatch(stripped):
        return set()  # Two disks without an ID are not one disk.
    keys = {stripped.lower()}

    device = normalize_device_name(value)
    if device:
        keys.add(device.lower())

    gptid = normalize_gptid(value)
    if gptid:
        keys.add(gptid.lower())

    return keys


def extract_nvme_controller_name(value: str | None) -> str | None:
    if not value:
        return None
    match = re.search(r"(?P<controller>nvme\d+)(?:n\d+)?", value.strip(), re.IGNORECASE)
    if not match:
        return None
    return match.group("controller").lower()


def shift_hex_identifier(value: str | None, delta: int) -> str | None:
    normalized = normalize_hex_identifier(value)
    if normalized is None:
        return None
    shifted = int(normalized, 16) + delta
    if shifted < 0:
        return None
    return f"{shifted:x}"


def format_bytes(size_bytes: int | None) -> str | None:
    if size_bytes in {None, 0}:
        return None

    binary_text = _format_scaled_size(size_bytes, 1024, ["B", "KiB", "MiB", "GiB", "TiB", "PiB"])
    if size_bytes < 10**9:
        return binary_text

    decimal_text = _format_scaled_size(size_bytes, 1000, ["B", "KB", "MB", "GB", "TB", "PB"])
    if decimal_text == binary_text:
        return binary_text
    return f"{binary_text} ({decimal_text})"


def _format_scaled_size(size_bytes: int, base: int, suffixes: list[str]) -> str:
    size = float(size_bytes)
    for suffix in suffixes:
        if size < base or suffix == suffixes[-1]:
            return f"{size:.1f} {suffix}" if suffix != "B" else f"{int(size)} B"
        size /= base
    return f"{int(size_bytes)} B"


def parse_glabel_status(output: str) -> GlabelInfo:
    """Parse `glabel status` rows of `Name  Status  Components`.

    The label is the first column and the provider is the last. The device must
    come from the Components column itself: scanning the whole row used to read
    `da<N>` out of the label's own hex and key the label under that bare disk,
    so a bay borrowed another geom's GPTID and that geom lost it (#1059). A label
    listed on more than one partition is ambiguous and keyed under none.
    """
    rows: list[tuple[str, str, str]] = []
    partitions_by_label: dict[str, set[str]] = {}
    for line in output.splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        label = fields[0].removeprefix("/dev/")
        component = fields[-1].removeprefix("/dev/")
        if not GPTID_REGEX.fullmatch(label) or not DEVICE_NAME_REGEX.match(component):
            continue
        device = normalize_device_name(component)
        if not device:
            continue
        rows.append((label, component.lower(), device))
        partitions_by_label.setdefault(label.lower(), set()).add(component.lower())

    info = GlabelInfo()
    # A set beside each list, so a provider with many labels is not rescanned
    # for every row (#1216).
    listed_labels: dict[str, set[str]] = {}
    for gptid, _component, device in rows:
        if len(partitions_by_label[gptid.lower()]) > 1:
            continue
        info.gptid_to_device[gptid.lower()] = device
        info.device_to_gptid[device.lower()] = gptid
        labels = info.device_to_gptids.setdefault(device.lower(), [])
        listed = listed_labels.setdefault(device.lower(), set())
        if gptid not in listed:
            listed.add(gptid)
            labels.append(gptid)
    return info


_CAMCONTROL_DEVICE_LINE_PATTERN = re.compile(
    r"<(?P<model>[^>]+)>.*?target\s+(?P<target>\S+)\s+lun\s+(?P<lun>\S+)\s+\((?P<devices>[^)]+)\)"
)


def _match_camcontrol_device_line(line: str) -> re.Match[str] | None:
    """`_CAMCONTROL_DEVICE_LINE_PATTERN.search(line)` with work linear in the line.

    An unanchored search retried the lazy scan for "target" from every "<", and
    the device list from every "(" with no ")" after it (#1216). Only the first
    "<" that has a model before its ">" can start the leftmost match: a later
    one closes at the same or a later ">", so its search sees a subset of the
    same text. The match must also end at or before the last ")". So one match
    at that "<", confined to that end, finds the same match.
    """

    start = line.find("<")
    while start >= 0:
        model_end = line.find(">", start + 1)
        if model_end < 0:
            return None
        if model_end > start + 1:
            return _CAMCONTROL_DEVICE_LINE_PATTERN.match(line, start, line.rfind(")") + 1)
        start = line.find("<", model_end + 1)
    return None


def bay_peer_devices(
    raw_slot_status: dict[str, Any],
    own_lookup_keys: set[str],
    devices_by_key: dict[str, Any],
    owner: Any,
) -> list[str]:
    """Other unclaimed paths SES lists beside this disk's own path (#902).

    CAM model/target/LUN similarity across controllers is not bay evidence.
    Callers supply their current disk owners so another disk cannot lend a path.
    """
    names = raw_slot_status.get("device_names")
    if not own_lookup_keys or not isinstance(names, list):
        return []
    listed = list(dict.fromkeys(filter(None, (normalize_device_name(name) for name in names if isinstance(name, str)))))
    if not any(name.lower() in own_lookup_keys for name in listed):
        return []
    return [
        peer for peer in listed
        if peer.lower() not in own_lookup_keys and devices_by_key.get(peer.lower(), owner) is owner
    ]


def parse_camcontrol_devlist(output: str) -> CamcontrolInfo:
    info = CamcontrolInfo()
    current_controller: str | None = None
    device_rows: list[list[str]] = []
    conflicting_targets: set[str] = set()

    for line in output.splitlines():
        bus_match = re.match(r"^(?:scbus|umass-sim)\d+\s+on\s+(?P<controller>\S+)\s+bus\s+(?P<bus>\d+):", line.strip(), re.IGNORECASE)
        if bus_match:
            current_controller = normalize_text(bus_match.group("controller"))
            bus = bus_match.group("bus")
            continue

        match = _match_camcontrol_device_line(line)
        if not match:
            continue

        model = match.group("model").strip()
        parsed_devices: list[str] = []
        for device in match.group("devices").split(","):
            if not DEVICE_REGEX.search(device.strip()):
                continue
            normalized = normalize_device_name(device)
            if normalized:
                parsed_devices.append(normalized)
                info.models[normalized.lower()] = model
                if current_controller:
                    info.controllers[normalized.lower()] = current_controller
                    target = match.group("target")
                    key = normalized.lower()
                    info.addresses.setdefault(key, set()).add(f"{current_controller}:{bus}:{target}:{match.group('lun')}")
                    # A device listed with two targets has no usable identity.
                    if key not in conflicting_targets:
                        if target.isdigit() and info.targets.get(key, target) == target:
                            info.targets[key] = target
                        else:
                            info.targets.pop(key, None)
                            conflicting_targets.add(key)
        if parsed_devices:
            device_rows.append(parsed_devices)

    # Only aliases explicitly listed on one CAM row describe the same device.
    # Model/target/LUN repeats across HBAs do not establish disk identity.
    for devices in device_rows:
        group = tuple((device, device.lower()) for device in dict.fromkeys(devices))
        # A device has peers when the row names at least one other device.
        if len({lowered for _device, lowered in group}) < 2:
            continue
        for _device, lowered in group:
            info.peer_devices[lowered] = CamcontrolPeers(group, lowered)
    return info


def parse_gmultipath_list(output: str) -> dict[str, MultipathInfo]:
    multipaths: dict[str, MultipathInfo] = {}
    current: MultipathInfo | None = None
    current_consumer: MultipathConsumer | None = None
    section: str | None = None

    for raw_line in output.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped:
            continue

        if stripped.startswith("Geom name:"):
            name = normalize_text(stripped.split(":", 1)[1]) or "unknown"
            current = MultipathInfo(name=name, device_name=f"multipath/{name}")
            multipaths[current.device_name.lower()] = current
            multipaths[name.lower()] = current
            current_consumer = None
            section = None
            continue

        if current is None:
            continue

        if stripped == "Providers:":
            section = "providers"
            current_consumer = None
            continue

        if stripped == "Consumers:":
            section = "consumers"
            current_consumer = None
            continue

        if section == "providers":
            provider_match = re.match(r"^\d+\.\s+Name:\s+(?P<device>\S+)", stripped)
            if provider_match:
                device_name = normalize_device_name(provider_match.group("device"))
                if device_name:
                    current.device_name = device_name
                    multipaths[current.device_name.lower()] = current
                continue

            # Only indented provider state lines belong to the Providers block.
            # Unindented "State:" / "Mode:" lines that follow Consumers are the
            # top-level multipath summary and need to fall through below.
            if line != stripped and stripped.startswith("State:"):
                current.provider_state = normalize_text(stripped.split(":", 1)[1])
                continue

            if line == stripped:
                section = None

        if section == "consumers":
            consumer_match = re.match(r"^\d+\.\s+Name:\s+(?P<device>\S+)", stripped)
            if consumer_match:
                device_name = normalize_device_name(consumer_match.group("device")) or consumer_match.group("device")
                current_consumer = MultipathConsumer(device_name=device_name)
                current.consumers.append(current_consumer)
                continue

            if current_consumer and line != stripped and stripped.startswith("State:"):
                current_consumer.state = normalize_text(stripped.split(":", 1)[1])
                continue

            if current_consumer and line != stripped and stripped.startswith("Mode:"):
                current_consumer.mode = normalize_text(stripped.split(":", 1)[1])
                continue

            if line == stripped:
                section = None
                current_consumer = None

        if section is not None:
            continue

        if stripped.startswith("UUID:"):
            current.uuid = normalize_text(stripped.split(":", 1)[1])
            continue

        if stripped.startswith("Mode:"):
            current.mode = normalize_text(stripped.split(":", 1)[1])
            continue

        if stripped.startswith("State:"):
            current.state = normalize_text(stripped.split(":", 1)[1])

    return {key: value for key, value in multipaths.items() if key.startswith("multipath/")}


def _ses_evidence_strength(source: str | None) -> int:
    return SES_EVIDENCE_SOURCE_STRENGTH.get(source, 0)


def _device_name_sort_key(name: str) -> tuple[str, str]:
    natural_name = re.sub(r"\d+", lambda match: match.group(0).zfill(20), name.casefold())
    return natural_name, name


def _bounded_ses_device_names(names: Iterator[str] | list[str]) -> list[str]:
    selected: list[str] = []
    seen: set[str] = set()
    for name in names:
        if not name or len(name) > MAX_SES_DEVICE_NAME_LENGTH or name in seen:
            continue
        if len(selected) >= MAX_SES_DEVICE_NAMES_PER_SLOT:
            if _device_name_sort_key(name) >= _device_name_sort_key(selected[-1]):
                continue
            seen.remove(selected.pop())
        selected.append(name)
        seen.add(name)
        selected.sort(key=_device_name_sort_key)
    return selected


def _replace_ses_device_names(slot: SESMapSlot, names: Iterator[str] | list[str]) -> None:
    selected = _bounded_ses_device_names(names)
    slot.device_names = selected
    slot._device_name_keys = set(selected)
    slot._device_name_index_ready = True


def _ensure_ses_device_name_index(slot: SESMapSlot) -> None:
    if slot._device_name_index_ready:
        return
    _replace_ses_device_names(slot, slot.device_names)


def _add_ses_device_name(slot: SESMapSlot, name: str) -> None:
    _ensure_ses_device_name_index(slot)
    if not name or name in slot._device_name_keys:
        return
    if len(slot.device_names) >= MAX_SES_DEVICE_NAMES_PER_SLOT:
        if _device_name_sort_key(name) >= _device_name_sort_key(slot.device_names[-1]):
            return
        removed = slot.device_names.pop()
        slot._device_name_keys.remove(removed)
    slot.device_names.append(name)
    slot._device_name_keys.add(name)
    slot.device_names.sort(key=_device_name_sort_key)


def _ses_input_exceeds_bounds(
    output: str, element_line: str | Callable[[str], bool]
) -> tuple[str, int, int] | None:
    """Count element headers line by line, the way the parsers read them.

    Returns None within budget, else (reason, count, limit): "characters" with
    the text length, or "elements" with the page's whole element count. The
    count runs to the end only below the text ceiling, so it stays linear.

    A pattern is matched against each stripped line, never the whole output: a
    `^\\s*` that can cross line breaks rescans every run of blank lines, which
    made this pre-count quadratic on small malformed output (#1216).
    """

    if len(output) > MAX_SES_OUTPUT_CHARS:
        return "characters", len(output), MAX_SES_OUTPUT_CHARS
    if isinstance(element_line, str):
        element_line_pattern = re.compile(element_line, re.IGNORECASE)

        def is_element_line(line: str) -> bool:
            return element_line_pattern.match(line) is not None
    else:
        is_element_line = element_line
    element_count = 0
    for raw_line in output.splitlines():
        stripped = raw_line.strip()
        if not stripped or not is_element_line(stripped):
            continue
        element_count += 1
    if element_count > MAX_SES_ELEMENTS:
        return "elements", element_count, MAX_SES_ELEMENTS
    return None


def _sg_ses_page_refusal(
    output: str,
    element_line: str | Callable[[str], bool],
    page: str,
    command: str | None,
) -> SESPageRefusal | None:
    exceeded = _ses_input_exceeds_bounds(output, element_line)
    if exceeded is None:
        return None
    reason, count, limit = exceeded
    return SESPageRefusal(page, reason, count, limit, _extract_sg_ses_device(command))


# `sesutil map` prints a bay's four SES status bytes after the status name, for
# example "OK (0x11 0x00 0x00 0x00)". Bytes 0, 2 and 3 carry the same flags in
# Device Slot and Array Device Slot elements. Byte 1 is HOT SPARE only in an
# Array Device Slot; in a Device Slot it is the slot address. SES-3 r13d 7.2.3
# table 72, 7.3.2 table 80 and 7.3.3 table 83.
SES_STATUS_BYTES_REGEX = re.compile(
    r"\((0x[0-9a-f]{2})\s+(0x[0-9a-f]{2})\s+(0x[0-9a-f]{2})\s+(0x[0-9a-f]{2})\)\s*$",
    re.IGNORECASE,
)


def _apply_ses_status_bytes(slot: SESMapSlot, status: str | None, element_type: str | None) -> None:
    # The byte suffix is at most 39 characters; only that tail is searched.
    match = SES_STATUS_BYTES_REGEX.search((status or "").rstrip()[-40:])
    if not match:
        return
    common, byte1, byte2, byte3 = (int(value, 16) for value in match.groups())
    flags = {
        "predicted_failure": bool(common & 0x40),
        "disabled": bool(common & 0x20),
        "swapped": bool(common & 0x10),
        "do_not_remove": bool(byte2 & 0x40),
        "fault_sensed": bool(byte3 & 0x40),
        "fault_requested": bool(byte3 & 0x20),
    }
    if re.match(r"array\b", normalize_text(element_type) or "", re.IGNORECASE):
        flags["hot_spare"] = bool(byte1 & 0x20)
    for attribute, value in flags.items():
        # A second path to the same bay can only add a flag, never clear one.
        setattr(slot, attribute, bool(getattr(slot, attribute)) or value)


def _is_ses_device_slot_type(value: str | None) -> bool:
    element_type = normalize_text(value)
    return bool(
        element_type
        and re.fullmatch(r"(?:Array\s+)?device slot", element_type, re.IGNORECASE)
    )


def _apply_ses_presence_evidence(
    slot: SESMapSlot,
    present: bool | None,
    source: str | None,
    *,
    conflict: bool = False,
    without_address: Presence | None = None,
) -> None:
    current = (slot.present, slot.presence_source, slot.presence_conflict)
    incoming = (present, source, conflict)
    if slot._without_address is not None or without_address is not None:
        slot._without_address = reduce_presence(slot._without_address or current, without_address or incoming)
    slot.present, slot.presence_source, slot.presence_conflict = reduce_presence(current, incoming)
    if slot.present is False and _ses_evidence_strength(slot.presence_source) > _ses_evidence_strength(slot.device_names_source):
        _replace_ses_device_names(slot, [])
        slot.device_names_source = None


def _apply_resolved_ses_descriptor_presence(
    slot: SESMapSlot | None, evidence: DescriptorPresence, source: str,
) -> None:
    if slot is not None and evidence.present is not None:
        independent = (evidence.without_address, source if evidence.without_address is not None else None, False)
        _apply_ses_presence_evidence(slot, evidence.present, source, without_address=independent)


def _apply_ses_device_name_evidence(
    slot: SESMapSlot,
    device_names: list[str],
    source: str | None,
) -> None:
    names = _bounded_ses_device_names(iter(device_names))
    if not names:
        return
    existing_strength = _ses_evidence_strength(slot.device_names_source)
    incoming_strength = _ses_evidence_strength(source)
    if slot.present is False and _ses_evidence_strength(slot.presence_source) > incoming_strength:
        return
    if not slot.device_names or incoming_strength > existing_strength:
        _replace_ses_device_names(slot, names)
        slot.device_names_source = source
        return
    if incoming_strength == existing_strength:
        for name in names:
            _add_ses_device_name(slot, name)
        slot.device_names_source = slot.device_names_source or source


def _apply_ses_sas_address_evidence(
    slot: SESMapSlot,
    address: str | None,
    source: str | None,
    *,
    conflict: bool = False,
) -> None:
    if address is None and not conflict:
        return
    existing_strength = _ses_evidence_strength(slot.sas_address_source)
    incoming_strength = _ses_evidence_strength(source)
    if slot.sas_address_source is None or incoming_strength > existing_strength:
        slot.sas_address = address
        slot.sas_address_source = source
        slot.sas_address_conflict = conflict
        return
    if incoming_strength < existing_strength:
        return
    if slot.sas_address_conflict or conflict:
        slot.sas_address = None
        slot.sas_address_conflict = True
        slot.sas_address_source = slot.sas_address_source or source
        return
    if slot.sas_address is None:
        slot.sas_address = address
    elif address is not None and slot.sas_address != address:
        if slot.sas_address == "0":
            slot.sas_address = address
        elif address != "0":
            slot.sas_address = None
            slot.sas_address_conflict = True
    slot.sas_address_source = slot.sas_address_source or source


def _merge_ses_slot_evidence(existing: SESMapSlot, slot: SESMapSlot, target_indexes: dict | None = None) -> None:
    source_strength = {
        None: 0,
        "ses_element_id_fallback": 1,
        "ses_element_index_invalid_descriptor": 1,
        "ses_description": 2,
        "ses_device_slot_number": 3,
    }
    existing_strength = source_strength.get(existing.slot_number_source, 0)
    incoming_strength = source_strength.get(slot.slot_number_source, 0)
    if incoming_strength > existing_strength:
        existing.slot_number = slot.slot_number
        existing.slot_number_source = slot.slot_number_source
        existing.slot_number_warning = slot.slot_number_warning
        existing.reported_slot_number = slot.reported_slot_number
        existing.slot_number_degraded = slot.slot_number_degraded
        existing.description = slot.description or existing.description
        if slot.element_id is not None:
            # Path and element are one coordinate: take both from the record
            # that supplied the element, never one from each (#1319).
            existing.element_id = slot.element_id
            existing.ses_device = slot.ses_device
            existing.ses_device_unreported = slot.ses_device_unreported
    else:
        if incoming_strength == existing_strength:
            existing.slot_number_warning = (
                existing.slot_number_warning or slot.slot_number_warning
            )
            existing.reported_slot_number = (
                existing.reported_slot_number
                if existing.reported_slot_number is not None
                else slot.reported_slot_number
            )
            existing.slot_number_degraded = (
                existing.slot_number_degraded or slot.slot_number_degraded
            )

    # The accumulator lives only for this fold. A stronger coordinate moves
    # its targets to the front; each bay can increase rank only three times.
    stronger = incoming_strength > existing_strength
    if target_indexes is None or stronger or id(existing) not in target_indexes:
        targets = (slot.control_targets + existing.control_targets if stronger
                   else existing.control_targets + slot.control_targets)
        by_pair = {}
        existing.control_targets = _add_control_targets([], by_pair, targets)
        if target_indexes is not None:
            target_indexes[id(existing)] = by_pair
    else:
        _add_control_targets(existing.control_targets, target_indexes[id(existing)], slot.control_targets)

    _apply_ses_presence_evidence(
        existing,
        slot.present,
        slot.presence_source,
        conflict=slot.presence_conflict,
        without_address=slot._without_address,
    )
    _apply_ses_device_name_evidence(
        existing,
        slot.device_names,
        slot.device_names_source,
    )
    _apply_ses_sas_address_evidence(
        existing,
        slot.sas_address,
        slot.sas_address_source,
        conflict=slot.sas_address_conflict,
    )
    existing.identify_active = existing.identify_active or slot.identify_active
    existing.status = existing.status or slot.status
    existing.description = existing.description or slot.description
    if existing.element_id is None and slot.element_id is not None:
        existing.element_id = slot.element_id
        existing.ses_device = slot.ses_device
        existing.ses_device_unreported = slot.ses_device_unreported
    elif existing.element_id is None and existing.ses_device is None:
        existing.ses_device = slot.ses_device
        existing.ses_device_unreported = slot.ses_device_unreported
    existing.serial = existing.serial or slot.serial
    existing.model = existing.model or slot.model
    existing.size_text = existing.size_text or slot.size_text
    existing.sas_address_degraded = existing.sas_address_degraded or slot.sas_address_degraded
    existing.attached_sas_address = existing.attached_sas_address or slot.attached_sas_address
    existing.sas_device_type = existing.sas_device_type or slot.sas_device_type
    existing.transport_protocol = existing.transport_protocol or slot.transport_protocol
    existing.phy_identifier = existing.phy_identifier or slot.phy_identifier
    existing.target_port_protocol = existing.target_port_protocol or slot.target_port_protocol
    for attribute in (
        "predicted_failure",
        "disabled",
        "hot_spare",
        "swapped",
        "do_not_remove",
        "fault_sensed",
        "fault_requested",
    ):
        existing_value = getattr(existing, attribute)
        slot_value = getattr(slot, attribute)
        if existing_value is None:
            setattr(existing, attribute, slot_value)
        elif slot_value is not None:
            setattr(existing, attribute, bool(existing_value or slot_value))



def _unmapped_slot_key(
    enclosure: SESMapEnclosure,
    slot: SESMapSlot,
) -> tuple[str, int] | None:
    if slot.element_id is None:
        return None
    return _ses_slot_coordinate(slot, enclosure)[0] or "", slot.element_id


def _ensure_unmapped_slot_index(enclosure: SESMapEnclosure) -> None:
    if enclosure._unmapped_slot_index_ready:
        return
    for slot in enclosure.unmapped_slots:
        key = _unmapped_slot_key(enclosure, slot)
        if key is not None:
            enclosure._unmapped_slot_index.setdefault(key, slot)
    enclosure._unmapped_slot_index_ready = True


def _record_unmapped_ses_slot(
    enclosure: SESMapEnclosure,
    slot: SESMapSlot,
    target_indexes: dict | None = None,
) -> SESMapSlot:
    key = _unmapped_slot_key(enclosure, slot)
    if key is None:
        return slot
    _ensure_unmapped_slot_index(enclosure)
    existing = enclosure._unmapped_slot_index.get(key)
    if existing is None:
        enclosure.unmapped_slots.append(slot)
        enclosure._unmapped_slot_index[key] = slot
        return slot
    if existing is not slot:
        _merge_ses_slot_evidence(existing, slot, target_indexes)
    return existing


def _demote_repeated_ses_slot_number(
    enclosure: SESMapEnclosure,
    slot: SESMapSlot,
    reported_slot_number: int,
) -> SESMapSlot:
    slot.slot_number = -1
    slot.reported_slot_number = reported_slot_number
    slot.slot_number_source = "ses_device_slot_number"
    slot.slot_number_degraded = True
    slot.slot_number_warning = (
        f"SES reports device slot number {reported_slot_number} for multiple distinct "
        f"elements; preserving element {slot.element_id} as unmapped SES evidence."
    )
    slot.control_targets = [
        {
            "ses_device": slot.ses_device or enclosure.ses_device,
            "ses_element_id": slot.element_id,
            "ses_slot_number": None,
        }
    ]
    return _record_unmapped_ses_slot(enclosure, slot)


def _stage_ses_device_slot_evidence(
    evidence: list[SESMapSlot],
    enclosure: SESMapEnclosure,
    slot: SESMapSlot,
    reported_slot_number: int,
) -> SESMapSlot:
    slot.slot_number = reported_slot_number
    slot.reported_slot_number = reported_slot_number
    slot.slot_number_source = "ses_device_slot_number"
    slot.control_targets = _merge_control_targets(
        slot.control_targets,
        [
            {
                "ses_device": slot.ses_device or enclosure.ses_device,
                "ses_element_id": slot.element_id,
                "ses_slot_number": reported_slot_number,
            }
        ],
    )
    evidence.append(slot)
    return slot


def _finalize_ses_device_slot_evidence(
    enclosure: SESMapEnclosure,
    evidence: list[SESMapSlot],
) -> None:
    grouped: dict[int, list[SESMapSlot]] = {}
    for slot in evidence:
        if slot.reported_slot_number is not None:
            grouped.setdefault(slot.reported_slot_number, []).append(slot)

    for reported_slot_number, slots in grouped.items():
        distinct_elements = {slot.element_id for slot in slots}
        if len(distinct_elements) > 2:
            for slot in slots:
                _demote_repeated_ses_slot_number(
                    enclosure,
                    slot,
                    reported_slot_number,
                )
            continue

        for slot in slots:
            existing = enclosure.slots.get(reported_slot_number)
            if (
                existing is not None
                and existing.sas_address not in (None, "0")
                and slot.sas_address not in (None, "0")
                and existing.sas_address != slot.sas_address
            ):
                # Two descriptors for one bay are a supported dual-path shape.
                # Keep the first nonzero path address; a later path must not
                # overwrite it.
                slot.sas_address = None
                slot.sas_address_source = None
            if (
                existing is not None
                and existing.sas_device_type
                and "no sas device attached" in existing.sas_device_type.lower()
                and slot.sas_device_type
                and "no sas device attached" not in slot.sas_device_type.lower()
            ):
                existing.sas_device_type = slot.sas_device_type
            _record_ses_slot(
                enclosure,
                slot,
                reported_slot_number=reported_slot_number,
                source="ses_device_slot_number",
            )


def _finalize_ses_invalid_descriptor_evidence(
    enclosure: SESMapEnclosure,
    invalid_descriptors: list[SESMapSlot],
    device_slot_evidence: list[SESMapSlot],
) -> None:
    if not invalid_descriptors:
        return

    offsets = {
        slot.reported_slot_number - slot.element_id
        for slot in device_slot_evidence
        if slot.reported_slot_number is not None and slot.element_id is not None
    }
    translated_slots: dict[int, int] = {}
    translated_slot_numbers: set[int] = set()
    if len(offsets) == 1:
        offset = next(iter(offsets))
        occupied_slots = {
            slot.reported_slot_number
            for slot in device_slot_evidence
            if slot.reported_slot_number is not None
        }
        for slot in invalid_descriptors:
            if slot.element_id is None:
                translated_slots.clear()
                break
            translated_slot = slot.element_id + offset
            if (
                translated_slot < 0
                or translated_slot in occupied_slots
                or translated_slot in translated_slot_numbers
            ):
                translated_slots.clear()
                break
            translated_slots[slot.element_id] = translated_slot
            translated_slot_numbers.add(translated_slot)

    translation_is_valid = len(translated_slots) == len(invalid_descriptors)
    for slot in invalid_descriptors:
        if translation_is_valid and slot.element_id is not None:
            translated_slot = translated_slots[slot.element_id]
            _record_ses_slot(
                enclosure,
                slot,
                reported_slot_number=translated_slot,
                source="ses_element_index_invalid_descriptor",
                warning=(
                    f"SES AES element {slot.element_id} is flagged invalid; mapped to device slot "
                    f"{translated_slot} using the consistent offset reported by valid descriptors."
                ),
            )
            continue
        _record_ses_slot(
            enclosure,
            slot,
            reported_slot_number=None,
            source="ses_element_index_invalid_descriptor",
            warning=(
                f"SES AES element {slot.element_id} is flagged invalid; no consistent "
                "element-to-device-slot offset is available, preserving it as unmapped SES evidence."
            ),
        )


def _ses_control_slot_number(slot: SESMapSlot, ses_device: str | None) -> int | None:
    # Display ordinals, SG descriptor labels and inferred invalid-AES bays
    # are not --dev-slot-num coordinates. CORE retains typed element control.
    if slot.slot_number_source == "ses_element_id_fallback" or (
        ses_device and ses_device.startswith("/dev/sg")
        and slot.slot_number_source in {"ses_description", "ses_element_index_invalid_descriptor"}
    ):
        return None
    return slot.slot_number


def _ses_slot_coordinate(
    slot: SESMapSlot,
    enclosure: SESMapEnclosure,
) -> tuple[str | None, int | None]:
    """Return the slot's (path, element) pair, or neither half.

    A slot without its own path takes its enclosure's, unless the record that
    supplied it reported none: then the enclosure's path belongs to another
    record and the pair is withheld (#1319).
    """
    if slot.ses_device:
        return slot.ses_device, slot.element_id
    if slot.ses_device_unreported and enclosure.ses_device:
        return None, None
    return enclosure.ses_device, slot.element_id


def _bind_ses_slot_paths(enclosure: SESMapEnclosure, target: SESMapEnclosure) -> None:
    """Keep each pathless slot on its own record's path when merged into target.

    A record with a path other than the target's pins it on the slot; a record
    with no path marks the slot so the target's path never completes it.
    """
    for slot in [*enclosure.slots.values(), *enclosure.unmapped_slots]:
        if slot.ses_device or slot.ses_device_unreported:
            continue
        if not enclosure.ses_device:
            slot.ses_device_unreported = True
        elif enclosure.ses_device != target.ses_device:
            slot.ses_device = enclosure.ses_device


def _ses_control_host(slot: SESMapSlot, enclosure: SESMapEnclosure) -> str | None:
    device = slot.ses_device or enclosure.ses_device
    for target in slot.control_targets:
        if target.get("ses_device") == device and target.get("ssh_host"):
            return normalize_text(target.get("ssh_host"))
    return enclosure.ssh_host


def _record_ses_slot(
    enclosure: SESMapEnclosure,
    slot: SESMapSlot,
    *,
    reported_slot_number: int | None,
    source: str,
    warning: str | None = None,
) -> SESMapSlot:
    """
    Record slot evidence on the enclosure and return the canonical slot object.

    Callers that keep accumulating parsed detail lines (device names, SAS
    addresses, LED state) MUST continue on the returned object: when the slot
    number was already recorded by an earlier element, the incoming object is
    merged into the stored one and would otherwise be an orphan that silently
    swallows the remaining detail lines.
    """
    if reported_slot_number is None:
        if slot.element_id is None:
            return slot
        slot.slot_number = -1
        slot.slot_number_source = source
        slot.slot_number_warning = warning
        slot.control_targets = _merge_control_targets(
            slot.control_targets,
            [
                {
                    "ses_device": slot.ses_device or enclosure.ses_device,
                    "ses_element_id": slot.element_id,
                    "ses_slot_number": None,
                }
            ],
        )
        return _record_unmapped_ses_slot(enclosure, slot)

    slot.slot_number = reported_slot_number
    slot.slot_number_source = source
    slot.slot_number_warning = warning
    slot.control_targets = _merge_control_targets(
        slot.control_targets,
        [
            {
                "ses_device": slot.ses_device or enclosure.ses_device,
                "ses_element_id": slot.element_id,
                "ses_slot_number": _ses_control_slot_number(slot, slot.ses_device or enclosure.ses_device),
            }
        ],
    )
    existing = enclosure.slots.get(reported_slot_number)
    if existing is None or existing is slot:
        enclosure.slots[reported_slot_number] = slot
        return slot
    _merge_ses_slot_evidence(existing, slot)
    return existing


def _record_sg_ses_aes_fallback_slot(enclosure: SESMapEnclosure, slot: SESMapSlot | None) -> None:
    if (
        slot is None
        or slot.slot_number >= 0
        or slot.element_id is None
        or slot.slot_number_degraded
    ):
        return
    slot.description = slot.description or f"SES element {slot.element_id}"
    _record_ses_slot(
        enclosure,
        slot,
        reported_slot_number=None,
        source="ses_element_id_fallback",
        warning=(
            f"SES AES did not report a device slot number for element {slot.element_id}; "
            "preserving it as unmapped SES element evidence."
        ),
    )


def parse_sesutil_map(output: str) -> list[SESMapEnclosure]:
    """
    Parse `sesutil map` output into enclosure/slot records.

    This format is the most useful one we have seen on TrueNAS CORE for JBOD slot
    mapping because it includes both `Description: SlotNN` and `Device Names: daX`.
    """

    if _ses_input_exceeds_bounds(output, r"^\s*Element\s+\d+,\s+Type:"):
        return []

    enclosures: list[SESMapEnclosure] = []
    current_enclosure: SESMapEnclosure | None = None
    current_slot: SESMapSlot | None = None
    current_element_type: str | None = None
    in_extra_status = False
    descriptor_presence_evidence = DescriptorPresence()

    for raw_line in output.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped:
            continue

        ses_match = re.match(r"^(ses\d+):\s*$", stripped)
        if ses_match:
            _apply_resolved_ses_descriptor_presence(
                current_slot,
                descriptor_presence_evidence,
                "sesutil_map",
            )
            current_enclosure = SESMapEnclosure(ses_device=f"/dev/{ses_match.group(1)}")
            enclosures.append(current_enclosure)
            current_slot = None
            in_extra_status = False
            descriptor_presence_evidence = DescriptorPresence()
            continue

        if current_enclosure is None:
            continue

        if stripped.startswith("Enclosure Name:"):
            current_enclosure.enclosure_name = normalize_text(stripped.split(":", 1)[1])
            continue

        if stripped.startswith("Enclosure ID:"):
            current_enclosure.enclosure_id = normalize_text(stripped.split(":", 1)[1])
            continue

        element_match = re.match(r"Element\s+(?P<element>\d+),\s+Type:\s+(?P<type>.+)$", stripped)
        if element_match:
            _apply_resolved_ses_descriptor_presence(
                current_slot,
                descriptor_presence_evidence,
                "sesutil_map",
            )
            current_slot = None
            current_element_type = element_match.group("type")
            in_extra_status = False
            descriptor_presence_evidence = DescriptorPresence()
            if _is_ses_device_slot_type(element_match.group("type")):
                current_slot = SESMapSlot(
                    slot_number=-1,
                    element_id=int(element_match.group("element")),
                    ses_device=current_enclosure.ses_device,
                )
                continue

        if current_slot is None:
            continue

        if stripped.startswith("Status:"):
            current_slot.status = normalize_text(stripped.split(":", 1)[1])
            _apply_ses_status_bytes(current_slot, current_slot.status, current_element_type)
            if current_slot.status:
                lowered = current_slot.status.lower()
                if "not installed" in lowered or "absent" in lowered:
                    descriptor_presence_evidence.append(False)
                elif "ok" in lowered or "ready" in lowered:
                    descriptor_presence_evidence.append(True)
            continue

        if stripped.startswith("Description:"):
            description = normalize_text(stripped.split(":", 1)[1])
            current_slot.description = description
            slot_match = SLOT_REGEX.search(description or "")
            if slot_match:
                current_slot = _record_ses_slot(
                    current_enclosure,
                    current_slot,
                    reported_slot_number=int(slot_match.group("slot")),
                    source="ses_description",
                )
            else:
                current_slot = _record_ses_slot(
                    current_enclosure,
                    current_slot,
                    reported_slot_number=None,
                    source="ses_element_id_fallback",
                    warning=(
                        f"SES parser found an unrecognized SES slot description {description!r}; preserving element "
                        f"{current_slot.element_id} as unmapped SES evidence."
                    ),
                )
            continue

        if stripped.startswith("Device Names:"):
            names = [
                item.strip()
                for item in stripped.split(":", 1)[1].split(",", MAX_SES_DEVICE_NAMES_PER_SLOT)
            ]
            descriptor_device_names = [
                item for item in names if item and not item.startswith("pass")
            ]
            _apply_ses_device_name_evidence(
                current_slot,
                descriptor_device_names,
                "sesutil_map",
            )
            if descriptor_device_names:
                descriptor_presence_evidence.append(True)
            continue

        if stripped.startswith("Extra status:"):
            in_extra_status = True
            continue

        if in_extra_status and "LED=locate" in stripped:
            current_slot.identify_active = True

    _apply_resolved_ses_descriptor_presence(
        current_slot,
        descriptor_presence_evidence,
        "sesutil_map",
    )
    parsed = [item for item in enclosures if item.slots or item.unmapped_slots]
    for enclosure in parsed:
        _apply_inferred_ses_profile(enclosure)
    return parsed


def parse_sesutil_show_enclosures(output: str) -> list[SESMapEnclosure]:
    """
    Parse `sesutil show` output into enclosure/slot records.

    Compared with `sesutil map`, this format carries friendlier serial/model/size
    hints, so we use it as a fallback parser and as a metadata overlay when both
    commands are available.
    """

    if _ses_input_exceeds_bounds(
        output,
        r"^\s*(?:slot|bay|element)\D{0,4}\d{1,3}(?:\s|$)",
    ):
        return []

    enclosures: list[SESMapEnclosure] = []
    current_enclosure: SESMapEnclosure | None = None

    for raw_line in output.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped:
            continue

        header_match = re.match(r"^(ses\d+):\s+<(?P<name>[^>]+)>;\s+ID:\s+(?P<id>\S+)", stripped)
        if header_match:
            current_enclosure = SESMapEnclosure(
                ses_device=f"/dev/{header_match.group(1)}",
                enclosure_id=normalize_text(header_match.group("id")),
                enclosure_name=normalize_text(header_match.group("name")),
            )
            enclosures.append(current_enclosure)
            continue

        if current_enclosure is None or stripped.startswith("Desc"):
            continue

        if stripped.startswith(("Temperatures:", "Voltages:")):
            continue

        columns = re.split(r"\s{2,}", stripped, maxsplit=4)
        if len(columns) < 5:
            continue

        slot_match = SLOT_REGEX.search(columns[0])
        if not slot_match:
            continue

        slot_number = int(slot_match.group("slot"))
        device_name = normalize_device_name(columns[1] if columns[1] != "-" else None)
        device_names = _bounded_ses_device_names([device_name] if device_name else [])
        model = normalize_text(columns[2]) if columns[2] != "-" else None
        serial = normalize_text(columns[3]) if columns[3] != "-" else None
        status_text = normalize_text(columns[4]) or "Unknown"
        status_lower = status_text.lower()
        # A device name is presence and "Not installed" is absence. A row with
        # neither reports nothing about occupancy, so it stays unknown (#1218).
        if "not installed" in status_lower:
            present: bool | None = False
        elif device_names:
            present = True
        else:
            present = None

        current_enclosure.slots[slot_number] = SESMapSlot(
            slot_number=slot_number,
            ses_device=current_enclosure.ses_device,
            status=status_text,
            description=normalize_text(columns[0]),
            device_names=device_names,
            device_names_source="sesutil_show" if device_names else None,
            identify_active="led=locate" in status_lower or "identify" in status_lower,
            serial=serial,
            model=model,
            size_text=None if "not installed" in status_lower else normalize_text(status_text.split(",", 1)[0]),
            present=present,
            presence_source="sesutil_show" if present is not None else None,
        )

    parsed = [item for item in enclosures if item.slots]
    for enclosure in parsed:
        _apply_inferred_ses_profile(enclosure)
    return parsed


SG_SES_COMMON_FIELD_PREFIXES = {
    "Primary enclosure logical identifier": ("enclosure_id", ":", "hex_text"),
    "Transport protocol:": ("transport_protocol", ":", "text"),
    "attached SAS address:": ("attached_sas_address", ":", "hex"),
    "target port for:": ("target_port_protocol", ":", "text"),
    "phy identifier:": ("phy_identifier", ":", "text"),
}


def _parse_sg_ses_common_field(line: str) -> tuple[str, str | None] | None:
    for prefix, (attribute, separator, normalizer) in SG_SES_COMMON_FIELD_PREFIXES.items():
        if not line.startswith(prefix):
            continue
        value = line.split(separator, 1)[1]
        if normalizer == "hex":
            return attribute, normalize_hex_identifier(value)
        return attribute, normalize_text(value)
    return None


class _SGSESSlotConnections:
    """Select one connection's fields together within an ``sg_ses`` slot descriptor."""

    def __init__(self) -> None:
        self._best_rank = (-1, -1)
        self._best: dict[str, str | None] = {}
        self._current: dict[str, str | None] = {}
        self._seen: set[str] = set()

    def _flush(self) -> None:
        if not self._seen:
            return
        address = self._current.get("attached_sas_address")
        device_type = (self._current.get("sas_device_type") or "").lower()
        sas_address = self._current.get("sas_address")
        unused = "no sas device attached" in device_type or (not device_type and sas_address == "0")
        addr_rank = 2 if address not in (None, "0") else (1 if address == "0" else 0)
        rank = (0 if unused else 1, addr_rank)
        if rank > self._best_rank:
            self._best_rank = rank
            self._best = dict(self._current)
        self._current.clear()
        self._seen.clear()

    def _record(self, field_name: str, value: str | None = None) -> None:
        if (
            (field_name == "sas_device_type" and self._seen)
            or field_name in self._seen
            or (field_name == "attached_sas_address" and {"sas_address", "phy_identifier"} <= self._seen)
        ):
            self._flush()
        self._seen.add(field_name)
        self._current[field_name] = value

    def apply_line(
        self, slot: SESMapSlot, stripped: str, common_field: tuple[str, str | None] | None,
        presence: DescriptorPresence, source: str,
    ) -> bool:
        if stripped.startswith("phy index:"):
            self._flush()
            return True
        if common_field is not None:
            attribute, value = common_field
            if attribute == "transport_protocol":
                slot.transport_protocol = value
            else:
                self._record(attribute, value)
            return True
        if stripped.startswith("SAS device type:"):
            sas_device_type = normalize_text(stripped.split(":", 1)[1])
            self._record("sas_device_type", sas_device_type)
            if sas_device_type:
                present = "no sas device attached" not in sas_device_type.lower()
                absent = bool(slot.sas_device_type and "no sas device attached" in slot.sas_device_type.lower())
                if not slot.sas_device_type or (absent and present):
                    slot.sas_device_type = sas_device_type
                presence.append(present)
            return True
        if stripped.startswith("SAS address:"):
            sas_address = normalize_hex_identifier(stripped.split(":", 1)[1])
            self._record("sas_address", sas_address)
            if sas_address:
                _apply_ses_sas_address_evidence(slot, sas_address, source)
                presence.append_address(sas_address != "0")
            return True
        return False

    def finish(self, slot: SESMapSlot | None, presence: DescriptorPresence, source: str) -> None:
        self._flush()
        if slot is not None and self._best_rank >= (0, 0):
            slot.attached_sas_address = self._best.get("attached_sas_address")
            slot.target_port_protocol = self._best.get("target_port_protocol")
            slot.phy_identifier = self._best.get("phy_identifier")
        _apply_resolved_ses_descriptor_presence(slot, presence, source)
        self._best_rank = (-1, -1)
        self._best.clear()


def parse_sg_ses_aes(output: str, command: str | None = None) -> SESMapEnclosure | SESPageRefusal | None:
    """
    Parse `sg_ses -p aes /dev/sgN` output into an enclosure/slot record.

    On Linux/TrueNAS SCALE, the AES page is the first practical slot source we
    have found for these Supermicro shelves. It exposes per-slot SAS addresses
    and element indices, which is enough to build a slot map even before we have
    prettier enclosure APIs available.
    """

    refusal = _sg_ses_page_refusal(output, r"^\s*Element index:\s*\d+", "aes", command)
    if refusal is not None:
        return refusal

    ses_device = _extract_sg_ses_device(command)
    enclosure = SESMapEnclosure(
        ses_device=ses_device,
        enclosure_name=_extract_sg_ses_enclosure_name(output),
    )
    current_slot: SESMapSlot | None = None
    in_array_slots = False
    descriptor_count = 0
    device_slot_evidence: list[SESMapSlot] = []
    descriptor_presence_evidence = DescriptorPresence()
    connections = _SGSESSlotConnections()
    invalid_descriptor_evidence: list[SESMapSlot] = []

    for raw_line in output.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped:
            continue

        common_field = _parse_sg_ses_common_field(stripped)
        if common_field is not None and common_field[0] == "enclosure_id":
            enclosure.enclosure_id = common_field[1]
            continue

        if stripped.startswith("Element type:"):
            connections.finish(current_slot, descriptor_presence_evidence, "sg_ses_aes")
            _record_sg_ses_aes_fallback_slot(enclosure, current_slot)
            element_type = stripped.split(":", 1)[1].split(",", 1)[0]
            in_array_slots = _is_ses_device_slot_type(element_type)
            current_slot = None
            descriptor_presence_evidence = DescriptorPresence()
            continue

        if not in_array_slots:
            continue

        element_match = re.match(
            r"Element index:\s*(?P<element>\d+)(?:\s+eiioe=(?P<eiioe>\d+))?",
            stripped,
            re.IGNORECASE,
        )
        if element_match:
            connections.finish(current_slot, descriptor_presence_evidence, "sg_ses_aes")
            descriptor_count += 1
            if descriptor_count > MAX_SES_AES_DESCRIPTORS:
                return SESPageRefusal("aes", "elements", descriptor_count, MAX_SES_AES_DESCRIPTORS, ses_device)
            _record_sg_ses_aes_fallback_slot(enclosure, current_slot)
            descriptor_presence_evidence = DescriptorPresence()
            raw_element_id = int(element_match.group("element"))
            eiioe = int(element_match.group("eiioe") or 0)
            element_id = raw_element_id - 1 if eiioe == 1 else raw_element_id
            if element_id < 0:
                current_slot = None
                continue
            current_slot = SESMapSlot(
                slot_number=-1,
                element_id=element_id,
                ses_device=ses_device,
            )
            continue

        if current_slot is None:
            continue

        if stripped.startswith("flagged as invalid"):
            # SES sets the INVALID bit on additional-element descriptors that
            # carry no valid device data. A Dell EN-8435A shelf does this for
            # every empty bay, so the descriptor has no device
            # slot number at all. Keep it out of the device-slot keyed map
            # until the complete AES page proves one consistent translation
            # from element indexes to device slot numbers.
            current_slot.description = f"Element {current_slot.element_id} (invalid AES descriptor)"
            descriptor_presence_evidence.append(False)
            connections.finish(current_slot, descriptor_presence_evidence, "sg_ses_aes")
            descriptor_presence_evidence = DescriptorPresence()
            invalid_descriptor_evidence.append(current_slot)
            current_slot = None
            continue

        if connections.apply_line(current_slot, stripped, common_field, descriptor_presence_evidence, "sg_ses_aes"):
            continue

        slot_match = re.search(r"device slot number:\s*(?P<slot>\d+)", stripped, re.IGNORECASE)
        if slot_match:
            reported_slot_number = int(slot_match.group("slot"))
            current_slot.description = f"Slot {reported_slot_number:02d}"
            current_slot = _stage_ses_device_slot_evidence(
                device_slot_evidence,
                enclosure,
                current_slot,
                reported_slot_number,
            )
            continue

    connections.finish(current_slot, descriptor_presence_evidence, "sg_ses_aes")
    _record_sg_ses_aes_fallback_slot(enclosure, current_slot)
    _finalize_ses_device_slot_evidence(enclosure, device_slot_evidence)
    _finalize_ses_invalid_descriptor_evidence(
        enclosure,
        invalid_descriptor_evidence,
        device_slot_evidence,
    )
    if not enclosure.slots and not enclosure.unmapped_slots:
        return None

    _apply_inferred_ses_profile(enclosure)
    return enclosure


def parse_sg_ses_enclosure_status(
    output: str, command: str | None = None
) -> SESMapEnclosure | SESPageRefusal | None:
    """
    Parse `sg_ses -p ec /dev/sgN` output into slot status/identify metadata.

    The AES page tells us which SAS address belongs to which slot. The
    Enclosure Status page is what lets us track whether an identify LED is
    currently asserted on a given slot after a refresh.
    """

    refusal = _sg_ses_page_refusal(output, r"^\s*Element\s+\d+\s+descriptor:", "ec", command)
    if refusal is not None:
        return refusal

    ses_device = _extract_sg_ses_device(command)
    enclosure = SESMapEnclosure(
        ses_device=ses_device,
        enclosure_name=_extract_sg_ses_enclosure_name(output),
    )
    current_slot: SESMapSlot | None = None
    in_array_slots = False

    for raw_line in output.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped:
            continue

        if stripped.startswith("Primary enclosure logical identifier"):
            enclosure.enclosure_id = normalize_text(stripped.split(":", 1)[1])
            continue

        if stripped.startswith("Element type:"):
            element_type = stripped.split(":", 1)[1].split(",", 1)[0]
            in_array_slots = _is_ses_device_slot_type(element_type)
            current_slot = None
            continue

        if not in_array_slots:
            continue

        if stripped.startswith("Overall descriptor:"):
            current_slot = None
            continue

        element_match = re.match(r"Element\s+(?P<slot>\d+)\s+descriptor:", stripped)
        if element_match:
            slot_number = int(element_match.group("slot"))
            current_slot = SESMapSlot(
                slot_number=slot_number,
                element_id=slot_number,
                ses_device=ses_device,
                description=f"Slot {slot_number:02d}",
                slot_number_source="ses_element_id_fallback",
                slot_number_warning=(
                    f"SES EC element {slot_number} has no verified device slot number; "
                    "using element order for status geometry only, not LED control."
                ),
                control_targets=[
                    {
                        "ses_device": ses_device,
                        "ses_element_id": slot_number,
                        "ses_slot_number": None,
                    }
                ],
            )
            enclosure.slots[slot_number] = current_slot
            continue

        if current_slot is None:
            continue

        if stripped.startswith("Predicted failure=") and "status:" in stripped:
            # Shared with the join parser so the presence semantics of SES
            # status codes cannot drift between the two pages again.
            _apply_sg_ses_status_line(current_slot, stripped, source="sg_ses_ec")
            continue

        ident_match = re.search(r"\bIdent=(?P<ident>[01])\b", stripped)
        if ident_match:
            current_slot.identify_active = ident_match.group("ident") == "1"
            continue

        _apply_sg_ses_flags(current_slot, stripped)

    if not enclosure.slots:
        return None

    _apply_inferred_ses_profile(enclosure)
    return enclosure


SG_SES_JOIN_ELEMENT_TYPE_LABEL = "element type:"


def _skip_sg_ses_whitespace(line: str, index: int) -> int:
    while index < len(line) and line[index].isspace():
        index += 1
    return index


def _scan_sg_ses_signed_decimal(line: str, index: int) -> int | None:
    if index < len(line) and line[index] == "-":
        index += 1
    digits_start = index
    while index < len(line) and line[index].isdecimal():
        index += 1
    return index if index > digits_start else None


def _match_sg_ses_join_element_header(
    line: str,
    *,
    require_type: bool = True,
) -> tuple[str | None, str, str, str] | None:
    """Recognize `<descriptor> [<subenclosure>,<element>] Element type: <type>`.

    `line` is already stripped. The regex this replaces paired a lazy
    descriptor with a whitespace run, so a long run of spaces was rescanned
    from every position (#1216). This scan reads each character a bounded
    number of times and keeps the same rules: the first bracket that starts the
    line or follows whitespace and completes a header wins, and the descriptor
    is everything before it. Returns (descriptor, subenclosure, element, type),
    or None. With `require_type=False` the type may be missing.
    """

    bracket = line.find("[")
    while bracket >= 0:
        if bracket == 0 or line[bracket - 1].isspace():
            subenclosure_end = _scan_sg_ses_signed_decimal(line, bracket + 1)
            element_end = None
            if subenclosure_end is not None and line.startswith(",", subenclosure_end):
                element_end = _scan_sg_ses_signed_decimal(line, subenclosure_end + 1)
            if element_end is not None and line.startswith("]", element_end):
                label_start = _skip_sg_ses_whitespace(line, element_end + 1)
                label_end = label_start + len(SG_SES_JOIN_ELEMENT_TYPE_LABEL)
                if (
                    label_start > element_end + 1
                    and line[label_start:label_end].lower() == SG_SES_JOIN_ELEMENT_TYPE_LABEL
                ):
                    type_start = _skip_sg_ses_whitespace(line, label_end)
                    if not require_type or (label_end < type_start < len(line)):
                        return (
                            line[:bracket].rstrip() if bracket else None,
                            line[bracket + 1 : subenclosure_end],
                            line[subenclosure_end + 1 : element_end],
                            line[type_start:].rstrip(),
                        )
        bracket = line.find("[", bracket + 1)
    return None


def _is_sg_ses_join_element_header(line: str) -> bool:
    return _match_sg_ses_join_element_header(line) is not None


def _starts_with_sg_ses_slot_bracket(lowered: str) -> bool:
    """`slot<digits><whitespace>[` at the start of a lowercased line, scanned once."""

    if not lowered.startswith("slot"):
        return False
    digits_end = 4
    while digits_end < len(lowered) and lowered[digits_end].isdecimal():
        digits_end += 1
    bracket = _skip_sg_ses_whitespace(lowered, digits_end)
    return digits_end > 4 and bracket > digits_end and lowered.startswith("[", bracket)


def parse_sg_ses_join_filter(output: str, command: str | None = None) -> SESMapEnclosure | SESPageRefusal | None:
    """
    Parse `sg_ses --join --filter /dev/sgN` output into slot metadata.

    The joined text view is more stable than relying on separate page snippets
    for operator-facing evidence: it carries status, AES detail, transport,
    device slot number, and SAS addresses in one SG3 report. We still merge it
    through the same SESMapEnclosure model so AES/EC-only hosts keep working.
    """

    refusal = _sg_ses_page_refusal(output, _is_sg_ses_join_element_header, "join", command)
    if refusal is not None:
        return refusal

    ses_device = _extract_sg_ses_device(command)
    enclosure = SESMapEnclosure(
        ses_device=ses_device,
        enclosure_name=_extract_sg_ses_enclosure_name(output),
    )
    current_slot: SESMapSlot | None = None
    descriptor_slot_number: int | None = None
    device_slot_evidence: list[SESMapSlot] = []
    descriptor_presence_evidence = DescriptorPresence()
    connections = _SGSESSlotConnections()

    for raw_line in output.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue

        common_field = _parse_sg_ses_common_field(stripped)
        if common_field is not None and common_field[0] == "enclosure_id":
            enclosure.enclosure_id = common_field[1]
            continue

        element_header_match = _match_sg_ses_join_element_header(stripped)
        if element_header_match:
            connections.finish(current_slot, descriptor_presence_evidence, "sg_ses_join")
            if current_slot is not None and descriptor_slot_number is not None:
                _record_ses_slot(
                    enclosure,
                    current_slot,
                    reported_slot_number=descriptor_slot_number,
                    source="ses_description",
                )
            current_slot = None
            descriptor_slot_number = None
            descriptor_presence_evidence = DescriptorPresence()
            header_descriptor, _subenclosure, header_element, header_type = element_header_match
            element_type = normalize_text(header_type) or ""
            if not _is_ses_device_slot_type(element_type):
                continue
            element_id = int(header_element)
            if element_id < 0:
                continue
            descriptor = normalize_text(header_descriptor)
            descriptor_match = re.search(r"\bSlot(?P<slot>\d+)\b", descriptor or "", re.IGNORECASE)
            if descriptor_match:
                descriptor_slot_number = int(descriptor_match.group("slot"))
            current_slot = SESMapSlot(
                slot_number=-1,
                element_id=element_id,
                ses_device=ses_device,
                description=descriptor,
            )
            continue

        if current_slot is None:
            continue

        if stripped.startswith("Predicted failure=") and "status:" in stripped:
            status_presence = _apply_sg_ses_status_line(
                current_slot,
                stripped,
                source="sg_ses_join",
                apply_presence=False,
            )
            if status_presence is not None:
                descriptor_presence_evidence.append(status_presence)
            continue

        ident_match = re.search(r"\bIdent=(?P<ident>[01])\b", stripped)
        if ident_match:
            current_slot.identify_active = ident_match.group("ident") == "1"
            continue

        _apply_sg_ses_flags(current_slot, stripped)
        if connections.apply_line(current_slot, stripped, common_field, descriptor_presence_evidence, "sg_ses_join"):
            continue

        slot_number_match = re.search(r"device slot number:\s*(?P<slot>\d+)", stripped, re.IGNORECASE)
        if slot_number_match:
            reported_slot_number = int(slot_number_match.group("slot"))
            current_slot.description = f"Slot {reported_slot_number:02d}"
            current_slot = _stage_ses_device_slot_evidence(
                device_slot_evidence,
                enclosure,
                current_slot,
                reported_slot_number,
            )
            descriptor_slot_number = None
            continue

    connections.finish(current_slot, descriptor_presence_evidence, "sg_ses_join")
    if current_slot is not None and descriptor_slot_number is not None:
        _record_ses_slot(
            enclosure,
            current_slot,
            reported_slot_number=descriptor_slot_number,
            source="ses_description",
        )
    _finalize_ses_device_slot_evidence(enclosure, device_slot_evidence)

    if not enclosure.slots and not enclosure.unmapped_slots:
        return None

    _apply_inferred_ses_profile(enclosure)
    return enclosure


_SG_SES_FLAG_ABSENT = object()


def _sg_ses_flag_value(line: str, field_name: str) -> object:
    """Read one comma-separated ``Field=value`` flag from an sg_ses line.

    Only a whole value of ``0`` or ``1`` is a flag (#1275). Any other value of
    a present field (``10``, ``1x``, ``1.``, empty) is unknown, ``None``. A
    field the line does not carry returns ``_SG_SES_FLAG_ABSENT`` so the caller
    leaves what an earlier line recorded.
    """
    match = re.search(
        rf"(?:^|,)\s*{re.escape(field_name)}=(?P<value>[^,]*)", line
    )
    if match is None:
        return _SG_SES_FLAG_ABSENT
    value = match.group("value").strip()
    if value == "1":
        return True
    if value == "0":
        return False
    return None


def _apply_sg_ses_flags(slot: SESMapSlot, line: str) -> None:
    """Read every flag the line carries; sg_ses spreads them over several lines."""
    if "=" not in line:
        return
    for field_name, attribute in (
        ("Predicted failure", "predicted_failure"),
        ("Disabled", "disabled"),
        ("Swap", "swapped"),
        ("Hot spare", "hot_spare"),
        ("Do not remove", "do_not_remove"),
        ("Fault sensed", "fault_sensed"),
        ("Fault reqstd", "fault_requested"),
    ):
        value = _sg_ses_flag_value(line, field_name)
        if value is not _SG_SES_FLAG_ABSENT:
            setattr(slot, attribute, value)


def _apply_sg_ses_status_line(
    slot: SESMapSlot,
    line: str,
    *,
    source: str,
    apply_presence: bool = True,
) -> bool | None:
    slot.status = normalize_text(line.split("status:", 1)[1])
    presence: bool | None = None
    if slot.status:
        lowered = slot.status.lower()
        if "not installed" in lowered or "absent" in lowered:
            presence = False
        elif lowered.startswith("ok") or "installed" in lowered or "ready" in lowered:
            presence = True
        # Condition codes such as Critical/Noncritical/Unknown/Unsupported say
        # nothing about occupancy by themselves. Some shelves (Dell EN-8435A)
        # latch Critical onto every EMPTY bay (documented minimum-drive-count rule),
        # so treating "anything but not installed" as present invented drives.
        # Those statuses leave presence undecided for stronger evidence.
    _apply_sg_ses_flags(slot, line)
    if apply_presence:
        _apply_ses_presence_evidence(slot, presence, source)
    return presence


def _extract_sg_ses_enclosure_name(output: str) -> str | None:
    candidate: str | None = None
    stop_prefixes = (
        "primary enclosure logical identifier",
        "additional element status diagnostic page",
        "enclosure status diagnostic page",
    )
    ignored_prefixes = ("warning:", "notice:", "error:", "sg_ses:")

    in_config = primary = False
    for raw_line in output.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        lowered = stripped.lower()
        if lowered == "configuration diagnostic page:":
            in_config = True
            primary = False
            continue
        if (
            lowered.startswith(stop_prefixes)
            or lowered.startswith(("element type:", "element index:", "overall descriptor:"))
            or _starts_with_sg_ses_slot_bracket(lowered)
            or _match_sg_ses_join_element_header(stripped, require_type=False) is not None
        ):
            break
        if in_config:
            if lowered.startswith("subenclosure identifier:"):
                primary = lowered.partition(":")[2].split()[:1] == ["0"]
            elif primary and stripped.startswith("enclosure vendor:"):
                vendor, _, rest = stripped.removeprefix("enclosure vendor:").partition("product:")
                product, _, revision = rest.partition("rev:")
                if vendor.strip() and product.strip():
                    return " ".join((vendor + " " + product + " " + revision).split())
            continue
        # Keep the first inquiry, but let an explicit primary descriptor win.
        if candidate is not None or len(stripped) > 64 or lowered.startswith(ignored_prefixes):
            continue
        columns = re.split(r"\s{2,}", stripped)
        if len(columns) == 1:
            columns = stripped.split()
            if len(columns) != 3 or not any(c.isdigit() for c in columns[-1]):
                continue
        if len(columns) not in (2, 3):
            continue
        vendor, product = columns[:2]
        if len(vendor) > 8 or len(product) > 16 or not stripped.isascii():
            continue
        if not re.fullmatch(r"[\w][\w .&+-]*", vendor) or not any(c.isalpha() for c in vendor):
            continue
        if len(columns) == 3:
            if not re.fullmatch(r"[\w.-]{1,4}", columns[2]):
                continue
        elif stripped != f"{vendor:8}  {product}":
            # Without a revision, require the sg_ses vendor column's padding.
            continue
        candidate = normalize_text(" ".join(columns))

    return candidate


def parse_sesutil_map_enclosure_ids(output: str) -> dict[str, str | None]:
    """Map each `sesN:` block in plain `sesutil map` output to its Enclosure ID line."""
    observed: dict[str, str | None] = {}
    current: str | None = None
    for raw_line in output.splitlines():
        stripped = raw_line.strip()
        ses_match = re.match(r"^(ses\d+):\s*$", stripped)
        if ses_match:
            current = f"/dev/{ses_match.group(1)}"
            observed.setdefault(current, None)
            continue
        if current is not None and stripped.startswith("Enclosure ID:") and observed[current] is None:
            observed[current] = normalize_text(stripped.split(":", 1)[1])
    return observed


def parse_sg_ses_enclosure_logical_id(output: str) -> str | None:
    """The enclosure logical identifier an `sg_ses` page reports, normalized as discovery does."""
    for raw_line in output.splitlines():
        common_field = _parse_sg_ses_common_field(raw_line.strip())
        if common_field is not None and common_field[0] == "enclosure_id":
            return common_field[1]
    return None


def _extract_sg_ses_device(command: str | None) -> str | None:
    if not command:
        return None
    match = re.search(r"(/dev/sg\d+)", command)
    return normalize_text(match.group(1)) if match else None


def _infer_ses_slot_count(enclosure: SESMapEnclosure) -> int:
    if not enclosure.slots:
        return 0
    slot_numbers = sorted(enclosure.slots)
    slot_base = 0 if slot_numbers[0] == 0 else 1
    return slot_numbers[-1] - slot_base + 1


def _apply_inferred_ses_profile(enclosure: SESMapEnclosure) -> None:
    slot_count = _infer_ses_slot_count(enclosure)
    if slot_count == 0 and enclosure.unmapped_slots:
        enclosure.enclosure_label = enclosure.enclosure_label or "Unmapped SES Evidence"
        return
    (
        enclosure.profile_id,
        inferred_label,
        enclosure.layout_rows,
        enclosure.layout_columns,
        enclosure.slot_layout,
    ) = _infer_scale_enclosure_profile(
        enclosure,
        slot_count,
    )
    if enclosure.profile_id or slot_count not in {30, 60}:
        enclosure.enclosure_label = inferred_label


def _infer_scale_enclosure_profile(
    enclosure: SESMapEnclosure,
    slot_count: int,
) -> tuple[str | None, str | None, int | None, int | None, list[list[int | None]] | None]:
    name = (enclosure.enclosure_name or "").lower()

    if "sas3x40" in name:
        # Front 24-bay CryoStorage chassis view: 4 columns across, 6 rows tall.
        # The operator-facing front view counts each column bottom-to-top, so
        # slot 0 sits at the bottom of column 1 and slot 5 sits at the top.
        # Each vertical 6-slot column corresponds to one front vdev.
        return (
            SCALE_SSG_FRONT_24_PROFILE_ID,
            "Front 24 Bay",
            6,
            4,
            [
                [5, 11, 17, 23],
                [4, 10, 16, 22],
                [3, 9, 15, 21],
                [2, 8, 14, 20],
                [1, 7, 13, 19],
                [0, 6, 12, 18],
            ],
        )
    if "sas3x28" in name:
        # Rear 12-bay view: 4 columns across, 3 rows tall, matching the rear
        # backplane numbering diagrams and the operator's front-view notes.
        return (
            SCALE_SSG_REAR_12_PROFILE_ID,
            "Rear 12 Bay",
            3,
            4,
            [
                [2, 5, 8, 11],
                [1, 4, 7, 10],
                [0, 3, 6, 9],
            ],
        )
    if "en-8435" in name:
        # Dell EN-8435A enclosure module = MD1280, the Xyratex 5U84 platform.
        # Two pull-out drawers of 3x14 stacked in the chassis;
        # SES element index is the 0-based bay number and chassis labels are
        # 1-based. Verified against the Dell manuals: bays 1-42 are the top
        # drawer and 43-84 the bottom drawer (deployment manual Figure 6),
        # rendered as two three-row bands with each front row at the
        # drawer-pull edge.
        return (
            DELL_MD1280_PROFILE_ID,
            "Dell MD1280 84 Bay",
            6,
            14,
            dell_md1280_drawer_slot_layout(),
        )
    if slot_count == 60:
        return None, "60 Bay Shelf", 4, 15, None
    if slot_count == 30:
        return None, "30 Bay Shelf", 3, 10, None

    rows = max(1, min(4, slot_count))
    columns = max(1, (slot_count + rows - 1) // rows)
    return None, f"{slot_count} Bay SES", rows, columns, None


def _ses_enclosures_share_identity(first: SESMapEnclosure, second: SESMapEnclosure) -> bool:
    if first.enclosure_id and second.enclosure_id:
        return first.enclosure_id == second.enclosure_id
    if first.ssh_host == second.ssh_host:
        return bool(first.ses_device and first.ses_device == second.ses_device)
    return not _bay_identities(first).isdisjoint(_bay_identities(second))


def _bay_identities(enclosure: SESMapEnclosure) -> set[tuple[int, str, str]]:
    # A zero, repeated or degraded address, or an explicitly empty bay, is
    # not an identity anchor. Host-local names never qualify across hosts.
    bays = [(slot, normalize_hex_identifier(slot.sas_address), normalize_hex_identifier(slot.attached_sas_address))
            for slot in enclosure.slots.values()]
    counts = Counter(address for _, address, _ in bays)
    return {(slot.slot_number, address, attached) for slot, address, attached in bays
            if address and address != "0" and counts[address] == 1 and attached and attached != "0"
            and slot.present is not False and not slot.sas_address_conflict and not slot.sas_address_degraded}


def _tag_control_targets_with_reported_shelf(enclosure: SESMapEnclosure) -> None:
    """Record, on each control target, the shelf ID its own SES device reported.

    Only a single-device record (one parsed SES page) tags its targets, and only
    targets on that device, so a target never takes an ID another device
    printed when records are merged later. The locate session reads the device
    again and acts only if it still reports this ID (#926).
    """
    enclosure_id = normalize_text(enclosure.enclosure_id)
    devices = {enclosure.ses_device, *enclosure.ses_devices} - {None}
    if not enclosure_id or len(devices) != 1:
        return
    (device,) = devices
    for slot in [*enclosure.slots.values(), *enclosure.unmapped_slots]:
        for target in slot.control_targets:
            if (
                isinstance(target, dict)
                and normalize_text(target.get("ses_device")) == device
                and not normalize_text(target.get("enclosure_id"))
            ):
                target["enclosure_id"] = enclosure_id


def _merge_ses_enclosures(enclosures: list[SESMapEnclosure]) -> list[SESMapEnclosure]:
    for enclosure in enclosures:
        _tag_control_targets_with_reported_shelf(enclosure)
    merged: dict[str, SESMapEnclosure] = {}
    shelf_index = ShelfIdentityIndex()
    device_sets: dict[str, set[str]] = {}
    target_indexes: dict = {}
    slot_evidence: dict[str, list[tuple[SESMapSlot, str | None]]] = {}
    enclosure_ids: dict[str, str] = {}
    ses_device_keys: dict[tuple[str | None, str], str] = {}
    candidate_positions: dict[str, int] = {}

    for enclosure in enclosures:
        key = enclosure_ids.get(enclosure.enclosure_id) if enclosure.enclosure_id else None
        if key is None and enclosure.ses_device:
            key = ses_device_keys.get((enclosure.ssh_host, enclosure.ses_device))
            if key is not None and (
                enclosure.enclosure_id and merged[key].enclosure_id
                and enclosure.enclosure_id != merged[key].enclosure_id
            ):
                key = None
        anchors = _bay_identities(enclosure) if key is None else ()
        if key is None and enclosure.ssh_host:
            key = shelf_index.earliest(enclosure.ssh_host, enclosure.enclosure_id, anchors)
        if key is None:
            key = enclosure.enclosure_id or enclosure.ses_device or enclosure.enclosure_name or f"unknown-{len(merged)}"
            if key in merged:
                key = f"{key}@{enclosure.ssh_host or 'local'}:{len(merged)}"
            ses_devices = list(enclosure.ses_devices)
            if enclosure.ses_device and enclosure.ses_device not in ses_devices:
                ses_devices.append(enclosure.ses_device)
            merged[key] = SESMapEnclosure(
                ses_device=enclosure.ses_device,
                ssh_host=enclosure.ssh_host,
                ses_devices=ses_devices,
                enclosure_id=enclosure.enclosure_id,
                enclosure_name=enclosure.enclosure_name,
                enclosure_label=enclosure.enclosure_label,
                profile_id=enclosure.profile_id,
                layout_rows=enclosure.layout_rows,
                layout_columns=enclosure.layout_columns,
                slot_layout=enclosure.slot_layout,
                slots={},
            )
            slot_evidence[key] = []
            device_sets[key] = set(ses_devices)
            candidate_positions[key] = shelf_index.add(key, enclosure.ssh_host, enclosure.enclosure_id, anchors)
        target = merged[key]
        target.enclosure_id = target.enclosure_id or enclosure.enclosure_id
        target.enclosure_name = target.enclosure_name or enclosure.enclosure_name
        target.ses_device = target.ses_device or enclosure.ses_device
        _bind_ses_slot_paths(enclosure, target)
        for ses_device in [*enclosure.ses_devices, enclosure.ses_device]:
            if ses_device and ses_device not in device_sets[key]:
                target.ses_devices.append(ses_device)
                device_sets[key].add(ses_device)
        for ses_device, count in enclosure.unplaced_sysfs_bindings_by_ses_device.items():
            target.unplaced_sysfs_bindings_by_ses_device[ses_device] = (
                target.unplaced_sysfs_bindings_by_ses_device.get(ses_device, 0) + count
            )
        target.enclosure_label = target.enclosure_label or enclosure.enclosure_label
        target.profile_id = target.profile_id or enclosure.profile_id
        target.layout_rows = target.layout_rows or enclosure.layout_rows
        target.layout_columns = target.layout_columns or enclosure.layout_columns
        target.slot_layout = target.slot_layout or enclosure.slot_layout
        if target.enclosure_id:
            enclosure_ids.setdefault(target.enclosure_id, key)
            shelf_index.identified.add(candidate_positions[key])
        if enclosure.ses_device:
            ses_device_keys.setdefault((enclosure.ssh_host, enclosure.ses_device), key)
        slot_evidence[key].extend((slot, enclosure.ssh_host) for slot in enclosure.slots.values())

        for slot in enclosure.unmapped_slots:
            _record_unmapped_ses_slot(target, slot, target_indexes)

    for key, target in merged.items():
        slots_by_element: list[SESMapSlot] = []
        element_positions: dict[tuple[str | None, str, int], int] = {}
        for slot, ssh_host in slot_evidence[key]:
            ses_device = _ses_slot_coordinate(slot, target)[0] or ""
            identity = (
                (ssh_host, ses_device, slot.element_id)
                if slot.element_id is not None
                else None
            )
            if identity is None or identity not in element_positions:
                if identity is not None:
                    element_positions[identity] = len(slots_by_element)
                slots_by_element.append(slot)
                continue
            _merge_ses_slot_evidence(slots_by_element[element_positions[identity]], slot, target_indexes)

        for slot in slots_by_element:
            existing = target.slots.get(slot.slot_number)
            if existing is None:
                target.slots[slot.slot_number] = slot
                continue
            # Independent SES paths can expose the same physical bay.
            _merge_ses_slot_evidence(existing, slot, target_indexes)

    return list(merged.values())


def parse_enclosure_sysfs_map(output: str) -> dict[str, dict[int, list[str]]]:
    """
    Parse the Linux enclosure-driver slot map probe into per-sg slot hints.

    Each line is pipe-separated:

        <enclosure scsi id>|<sg name>|<slot attr>|<component name>|<block devices>

    The kernel `ses` module binds disks to enclosure components for SAS and
    SATA alike, so this evidence keeps slot mapping working when AES pages
    cannot provide per-bay SAS addresses (issue #119: expanders that report
    one shared SAS address for every SATA bay). The component `slot` attribute
    carries the SES device slot number; component names are only trusted as a
    fallback when they are purely numeric, because they can also be free-form
    element descriptor text.
    """

    mapping: dict[str, dict[int, list[str]]] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or "|" not in line:
            continue
        parts = line.split("|", 4)
        if len(parts) != 5:
            continue
        _enclosure_id, sg_field, slot_field, component_field, devices_field = (
            part.strip() for part in parts
        )
        sg_tokens = sg_field.split()
        sg_name = sg_tokens[0] if sg_tokens else ""
        if not re.fullmatch(r"sg\d+", sg_name):
            continue
        slot_number: int | None = None
        if re.fullmatch(r"-?\d+", slot_field):
            slot_number = int(slot_field)
        if slot_number is None or slot_number < 0:
            if re.fullmatch(r"\d+", component_field):
                slot_number = int(component_field)
            else:
                continue
        devices = _bounded_ses_device_names(
            normalized
            for token in devices_field.split()
            if (normalized := normalize_device_name(token))
        )
        if not devices:
            continue
        slots = mapping.setdefault(sg_name, {})
        existing = slots.get(slot_number, [])
        slots[slot_number] = _bounded_ses_device_names(
            device
            for device_names in (existing, devices)
            for device in device_names
        )
    return mapping


# Slot-number provenance that carries a bay number the kernel enclosure
# driver's `slot` attribute can be joined against: the AES/join `device slot
# number`. EC `Element N descriptor` indexes and the invalid-AES-descriptor
# element-index fallback are element coordinates, which differ from the
# device slot number on shelves that number bays from 1. `SlotNN` descriptor
# text (`ses_description`) is excluded until a checked-in capture shows it
# equals the device slot number.
SYSFS_JOINABLE_SLOT_NUMBER_SOURCES = frozenset({"ses_device_slot_number"})


def _apply_enclosure_sysfs_device_names(
    enclosures: list[SESMapEnclosure],
    sysfs_slots: dict[str, dict[int, list[str]]],
) -> None:
    """
    Attach kernel enclosure-driver device bindings to merged SES slots.

    Must run after `_merge_ses_enclosures` so each bay is one record keyed by
    its strongest slot number, and only bays whose number came from a device
    slot number source take a hint (issue #276: keying the sysfs `slot`
    attribute onto EC element indexes showed bay N holding bay N+k's disk and
    turned empty bays present). EC-only enclosures therefore get no device
    names from sysfs rather than a neighbour's; each binding dropped that way
    is counted against its SES path so merged evidence retains warning
    attribution.
    """
    for enclosure in enclosures:
        ses_devices = enclosure.ses_devices or ([enclosure.ses_device] if enclosure.ses_device else [])
        for ses_device in ses_devices:
            sg_name = ses_device.rsplit("/", 1)[-1]
            slot_hints = sysfs_slots.get(sg_name)
            if not slot_hints:
                continue
            for slot_number, device_names in slot_hints.items():
                slot = enclosure.slots.get(slot_number)
                if slot is None or slot.slot_number_source not in SYSFS_JOINABLE_SLOT_NUMBER_SOURCES:
                    enclosure.unplaced_sysfs_bindings_by_ses_device[ses_device] = (
                        enclosure.unplaced_sysfs_bindings_by_ses_device.get(ses_device, 0) + 1
                    )
                    continue
                _apply_ses_presence_evidence(slot, True, "enclosure_sysfs")
                _apply_ses_device_name_evidence(slot, device_names, "enclosure_sysfs")


def _flag_degraded_ses_sas_addresses(enclosure: SESMapEnclosure) -> None:
    """
    Disable per-bay SAS matching when AES repeats one address across bays.

    Some expanders fill every Array-device AES descriptor with their own SAS
    address instead of a per-bay device address (issue #119: an 84-bay shelf
    reporting the expander address for all SATA bays). Matching disks against
    that shared value can only produce wrong slots, so the shared address is
    demoted to display evidence and slot presence is re-derived from the
    remaining SES signals instead of the address value.
    """

    all_slots = [*enclosure.slots.values(), *enclosure.unmapped_slots]
    counts: dict[str, int] = {}
    for slot in all_slots:
        if slot.sas_address and slot.sas_address != "0":
            counts[slot.sas_address] = counts.get(slot.sas_address, 0) + 1
    shared_addresses = {address for address, count in counts.items() if count > 1}
    if not shared_addresses:
        return
    for slot in all_slots:
        if slot.sas_address in shared_addresses:
            slot.sas_address_degraded = True
            slot.present, slot.presence_source, slot.presence_conflict = _degraded_slot_presence(slot)


def _degraded_slot_presence(slot: SESMapSlot) -> Presence:
    # The reduced non-address observations contain their original sources,
    # including sysfs names and the EC status displaced by an AES address.
    return slot._without_address or (slot.present, slot.presence_source, slot.presence_conflict)


def _enclosure_sort_key(item: SESMapEnclosure) -> tuple[int, str, str, str, str, str]:
    label = item.enclosure_label or item.enclosure_name or ""
    lowered_label = label.casefold()
    priority = 2
    if "front" in lowered_label:
        priority = 0
    elif "rear" in lowered_label:
        priority = 1
    natural_device, ses_device = _device_name_sort_key(item.ses_device or "")

    return (
        priority,
        lowered_label,
        natural_device,
        ses_device,
        item.enclosure_id or "",
        item.enclosure_name or "",
    )


def is_ahci_sgpio_enclosure(enclosure: SESMapEnclosure) -> bool:
    """The motherboard's onboard SATA ports, reported as an SES enclosure."""
    haystack = " ".join(filter(None, [enclosure.enclosure_name, enclosure.enclosure_label])).lower()
    return "ahci sgpio" in haystack


def _named_front_or_rear(enclosures: list[SESMapEnclosure]) -> list[SESMapEnclosure]:
    return [
        item
        for item in enclosures
        if item.enclosure_name and ("front" in item.enclosure_name.lower() or "rear" in item.enclosure_name.lower())
    ]


def _stack_enclosures(enclosures: list[SESMapEnclosure], slot_count: int) -> list[SESMapEnclosure]:
    ordered = sorted(enclosures, key=_enclosure_sort_key)
    selected: list[SESMapEnclosure] = []
    capacity = 0
    for enclosure in ordered:
        selected.append(enclosure)
        capacity += _infer_ses_slot_count(enclosure)
        if slot_count and capacity >= slot_count:
            break
    return selected or ordered[:1]


def _pick_preferred_enclosures(
    enclosures: list[SESMapEnclosure],
    slot_count: int,
    *,
    explicit_selection: bool = False,
) -> list[SESMapEnclosure]:
    if not enclosures:
        return []
    if explicit_selection:
        # The caller named these enclosures; draw them in shelf order.
        return _stack_enclosures(_named_front_or_rear(enclosures) or enclosures, slot_count)

    # Stack only enclosures that read as parts of one shelf, such as the two
    # 30-bay SES groups of a 60-bay top-loader: no layout of their own and not
    # the onboard SATA ports. A backplane with its own layout and the AHCI
    # SGPIO pseudo-enclosure stay separate views (#948).
    shelves = [item for item in enclosures if not is_ahci_sgpio_enclosure(item)]
    if not shelves:
        return _stack_enclosures(enclosures, slot_count)
    parts = [item for item in shelves if not item.profile_id]
    halves = [item for item in parts if _reads_front_or_rear(item)]
    # Retain the established two-30-bay front/rear contract. Two front
    # shelves, missing IDs, or multiple possible pairs do not prove a stack.
    if (
        len(halves) == 2
        and all(item.enclosure_id and _infer_ses_slot_count(item) == 30 for item in halves)
        and {_enclosure_sort_key(item)[0] for item in halves} == {0, 1}
    ):
        stacked = _stack_enclosures(halves, slot_count)
        if len(stacked) > 1:
            return stacked

    # A model name is not physical identity (#990). Matching logical IDs
    # already merge redundant paths above; otherwise choose one shelf.
    views = [[item] for item in shelves]
    return min(
        views,
        key=lambda view: (
            _enclosure_sort_key(view[0])[0],
            -sum(_infer_ses_slot_count(item) for item in view),
            _enclosure_sort_key(view[0]),
        ),
    )


def _reads_front_or_rear(enclosure: SESMapEnclosure) -> bool:
    text = " ".join(filter(None, [enclosure.enclosure_name, enclosure.enclosure_label])).lower()
    return "front" in text or "rear" in text


def _merge_control_targets(
    base: list[dict[str, Any]],
    overlay: list[dict[str, Any]],
    *,
    strict: bool = True,
) -> list[dict[str, Any]]:
    return _add_control_targets([], {}, base + overlay, strict=strict)


def _add_control_targets(
    merged: list[dict[str, Any]],
    by_pair: dict[tuple[Any, ...], dict[str, Any]],
    items: list[dict[str, Any]],
    *,
    strict: bool = True,
) -> list[dict[str, Any]]:
    conflicting: set[tuple[Any, ...]] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        ssh_host = normalize_text(item.get("ssh_host"))
        ses_device = normalize_text(item.get("ses_device"))
        ses_element_id = item.get("ses_element_id")
        normalized_element_id = (
            ses_element_id if not strict or isinstance(ses_element_id, int) else None
        )
        pair = (ssh_host, ses_device, normalized_element_id)
        if strict and (not pair[1] or pair[2] is None):
            continue
        # The shelf the device reported when this target was discovered. The
        # locate session reads the device again and acts only if it still
        # reports this shelf (#926).
        enclosure_id = normalize_text(item.get("enclosure_id"))
        existing = by_pair.get(pair)
        if existing is not None:
            if enclosure_id and pair not in conflicting:
                if existing.get("enclosure_id") is None:
                    existing["enclosure_id"] = enclosure_id
                elif existing["enclosure_id"] != enclosure_id:
                    # One device element seen with two shelves: trust neither.
                    existing.pop("enclosure_id", None)
                    conflicting.add(pair)
            continue
        payload = {
            "ses_device": pair[1],
            "ses_element_id": pair[2],
            "ses_slot_number": item.get("ses_slot_number")
            if isinstance(item.get("ses_slot_number"), int)
            else None,
        }
        if pair[0]:
            payload["ssh_host"] = pair[0]
        if enclosure_id:
            payload["enclosure_id"] = enclosure_id
        by_pair[pair] = payload
        merged.append(payload)
    return merged


def _ses_candidate_presence(slot: SESMapSlot) -> bool | None:
    """Occupancy for an inventory candidate: decided evidence or unknown.

    A truncated AES descriptor or a condition-only Enclosure Status record
    leaves the bay undecided. That stays ``None`` so inventory does not read
    it as a live empty report (#1218). Only device names are positive
    evidence and only an explicit not-installed status is absence.
    """

    if slot.present is not None:
        return slot.present
    if "not installed" in (slot.status or "").lower():
        return False
    if slot.device_names:
        return True
    return None


def _merge_candidate_presence(
    target: dict[str, Any],
    incoming: dict[str, Any],
) -> None:
    incoming_present = incoming.get("present")
    if not isinstance(incoming_present, bool):
        return
    incoming_source = normalize_text(incoming.get("presence_source"))
    existing_present = target.get("present")
    target["present"], target["presence_source"], target["presence_conflict"] = reduce_presence(
        (existing_present if isinstance(existing_present, bool) else None,
         normalize_text(target.get("presence_source")), bool(target.get("presence_conflict"))),
        (incoming_present, incoming_source, bool(incoming.get("presence_conflict"))),
    )
    if target["present"] is False and _ses_evidence_strength(target["presence_source"]) > _ses_evidence_strength(
        normalize_text(target.get("device_names_source"))
    ):
        target["device_names"] = []
        target["device_names_source"] = None
        target["device_hint"] = None


def _merge_candidate_device_names(
    target: dict[str, Any],
    incoming: dict[str, Any],
) -> None:
    incoming_names = incoming.get("device_names")
    incoming_names = incoming_names if isinstance(incoming_names, list) else []
    incoming_hint = normalize_device_name(incoming.get("device_hint"))
    names = _bounded_ses_device_names(
        iter(
            [name for name in incoming_names if isinstance(name, str) and name]
            + ([incoming_hint] if incoming_hint else [])
        )
    )
    if not names:
        return
    incoming_source = normalize_text(incoming.get("device_names_source"))
    incoming_strength = _ses_evidence_strength(incoming_source)
    if target.get("present") is False and _ses_evidence_strength(
        normalize_text(target.get("presence_source"))
    ) > incoming_strength:
        return
    existing_names = target.get("device_names")
    existing_names = existing_names if isinstance(existing_names, list) else []
    existing_hint = normalize_device_name(target.get("device_hint"))
    if existing_hint and existing_hint not in existing_names:
        existing_names = [*existing_names, existing_hint]
    existing_names = _bounded_ses_device_names(iter(existing_names))
    existing_source = normalize_text(target.get("device_names_source"))
    existing_strength = _ses_evidence_strength(existing_source)
    if not existing_names or incoming_strength > existing_strength:
        target["device_names"] = names
        target["device_names_source"] = incoming_source
        target["device_hint"] = names[0]
    elif incoming_strength == existing_strength:
        merged_names = _bounded_ses_device_names(iter(existing_names + names))
        target["device_names"] = merged_names
        target["device_names_source"] = existing_source or incoming_source
        target["device_hint"] = merged_names[0]


def _merge_candidate_sas_address(
    target: dict[str, Any],
    incoming: dict[str, Any],
) -> None:
    address = normalize_hex_identifier(incoming.get("sas_address_hint"))
    incoming_conflict = bool(incoming.get("sas_address_conflict"))
    if address is None and not incoming_conflict:
        return
    source = normalize_text(incoming.get("sas_address_source"))
    slot = SESMapSlot(
        slot_number=-1,
        sas_address=normalize_hex_identifier(target.get("sas_address_hint")),
        sas_address_source=normalize_text(target.get("sas_address_source")),
        sas_address_conflict=bool(target.get("sas_address_conflict")),
    )
    _apply_ses_sas_address_evidence(
        slot,
        address,
        source,
        conflict=incoming_conflict,
    )
    target["sas_address_hint"] = slot.sas_address
    target["sas_address_source"] = slot.sas_address_source
    target["sas_address_conflict"] = slot.sas_address_conflict


def merge_slot_candidate_maps(
    base: dict[int, dict[str, Any]],
    overlay: dict[int, dict[str, Any]],
    target_index: dict[int, dict[tuple[Any, ...], dict[str, Any]]] | None = None,
) -> dict[int, dict[str, Any]]:
    # With `target_index` (empty with an empty base at first), base is merged
    # in place and its targets stay indexed, so no merge redoes earlier ones.
    merged = base if target_index is not None else {slot: dict(payload) for slot, payload in base.items()}

    for slot, payload in overlay.items():
        target = merged.setdefault(slot, {})
        _merge_candidate_presence(target, payload)
        _merge_candidate_device_names(target, payload)
        _merge_candidate_sas_address(target, payload)
        for key, value in payload.items():
            if key in {
                "present",
                "presence_source",
                "presence_conflict",
                "device_names",
                "device_names_source",
                "device_hint",
                "sas_address_hint",
                "sas_address_source",
                "sas_address_conflict",
            }:
                continue
            if key == "ses_targets":
                existing = target.get(key, [])
                if isinstance(existing, list) and isinstance(value, list):
                    combined = (
                        _add_control_targets(existing, target_index.setdefault(slot, {}), value, strict=False)
                        if target_index is not None
                        else _merge_control_targets(existing, value, strict=False)
                    )
                    if combined:
                        target[key] = combined
                continue
            if key == "identify_active":
                existing = target.get(key)
                if isinstance(existing, bool) and isinstance(value, bool):
                    target[key] = existing or value
                    continue
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            if isinstance(value, (list, dict)) and not value:
                continue
            target[key] = value

    return merged


def merge_enclosure_meta(
    base: dict[str, Any],
    overlay: dict[str, Any],
) -> dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        merged[key] = value
    return merged


def build_slot_candidates_from_ses_enclosures(
    enclosures: list[SESMapEnclosure],
    slot_count: int,
    enclosure_filter: str | None,
    selected_enclosure_id: str | None = None,
    *,
    enclosures_are_merged: bool = False,
) -> tuple[dict[int, dict[str, Any]], dict[str, Any]]:
    """
    Convert parsed SES maps into the app's 0-based slot view.

    The established two-30-slot Front/Rear pattern stacks into one 60-slot
    shelf view. Otherwise a shared model name is not physical identity:
    distinct or missing logical IDs stay separate by default. Duplicate paths
    to the same enclosure ID merge bays, not bay ranges. Explicitly selected
    combined IDs retain their existing stacking behavior.
    """
    merged_enclosures = enclosures if enclosures_are_merged else _merge_ses_enclosures(enclosures)
    selected_ids = {
        item
        for item in (
            normalize_text(value)
            for value in (selected_enclosure_id.split("+") if selected_enclosure_id else [])
        )
        if item
    }
    filter_text = enclosure_filter.lower() if enclosure_filter else None

    filtered = []
    for enclosure in merged_enclosures:
        if selected_ids:
            if enclosure.enclosure_id in selected_ids:
                filtered.append(enclosure)
            continue

        haystack = " ".join(filter(None, [enclosure.enclosure_id or "", enclosure.enclosure_name or ""])).lower()
        if filter_text and filter_text not in haystack:
            continue
        filtered.append(enclosure)

    ordered = _pick_preferred_enclosures(filtered, slot_count, explicit_selection=bool(selected_ids))

    candidates: dict[int, dict[str, Any]] = {}
    labels: list[str] = []
    unmapped_ses_elements: list[dict[str, Any]] = []
    unmapped_warnings: list[str] = []
    offset = 0
    for enclosure in ordered:
        slot_numbers = sorted(enclosure.slots.keys())
        if not slot_numbers and not enclosure.unmapped_slots:
            continue
        labels.append(enclosure.enclosure_name or enclosure.enclosure_id or "SES enclosure")
        degraded_slot_count = sum(
            1
            for slot in [*enclosure.slots.values(), *enclosure.unmapped_slots]
            if slot.sas_address_degraded
        )
        if degraded_slot_count:
            degraded_label = (
                enclosure.enclosure_label
                or enclosure.enclosure_name
                or enclosure.enclosure_id
                or "SES enclosure"
            )
            unmapped_warnings.append(
                f"{degraded_label}: SES AES reports shared SAS addresses across "
                f"{degraded_slot_count} bays (observed with SATA drives behind some expanders), "
                "so SAS-address slot matching is disabled for those bays. Slot mapping uses "
                "Linux enclosure-driver evidence when available."
            )
        for ses_device in sorted(
            enclosure.unplaced_sysfs_bindings_by_ses_device,
            key=_device_name_sort_key,
        ):
            unplaced_count = enclosure.unplaced_sysfs_bindings_by_ses_device[ses_device]
            unmapped_warnings.append(
                f"Kernel enclosure bindings for {ses_device} could not be placed: "
                f"SES reported no device slot numbers for {unplaced_count} bound "
                f"device{'s' if unplaced_count != 1 else ''}."
            )
        if slot_numbers:
            min_slot = slot_numbers[0]
            max_slot = slot_numbers[-1]
            slot_base = 0 if min_slot == 0 else 1
            for slot_number, slot in sorted(enclosure.slots.items()):
                combined_slot = offset + slot_number - slot_base
                if combined_slot < 0 or combined_slot >= slot_count:
                    continue

                # Keep display labels separate from control coordinates in
                # both the target list and the inventory metadata fallback.
                ses_device, ses_element_id = _ses_slot_coordinate(slot, enclosure)
                control_slot_number = _ses_control_slot_number(slot, ses_device)
                candidates[combined_slot] = {
                    "status": slot.status,
                    "descriptor": slot.description,
                    "slot_number_source": slot.slot_number_source,
                    "slot_number_warning": slot.slot_number_warning,
                    "value": slot.status,
                    "device_hint": slot.device_names[0] if slot.device_names else None,
                    "device_names": slot.device_names,
                    "device_names_source": slot.device_names_source,
                    "identify_active": slot.identify_active,
                    "serial_hint": slot.serial,
                    "model_hint": slot.model,
                    "reported_size": slot.size_text,
                    "present": _ses_candidate_presence(slot),
                    "presence_source": slot.presence_source,
                    "presence_conflict": slot.presence_conflict,
                    "enclosure_id": enclosure.enclosure_id,
                    "enclosure_label": enclosure.enclosure_label,
                    "enclosure_name": enclosure.enclosure_name,
                    "ses_device": ses_device,
                    "ses_element_id": ses_element_id,
                    "ses_slot_number": control_slot_number,
                    "sas_address_hint": None if slot.sas_address_degraded else slot.sas_address,
                    "sas_address_source": slot.sas_address_source,
                    "sas_address_conflict": slot.sas_address_conflict,
                    "shared_sas_address": slot.sas_address if slot.sas_address_degraded else None,
                    "sas_address_degraded": slot.sas_address_degraded,
                    "attached_sas_address": slot.attached_sas_address,
                    "sas_device_type": slot.sas_device_type,
                    "transport_protocol": slot.transport_protocol,
                    "phy_identifier": slot.phy_identifier,
                    "target_port_protocol": slot.target_port_protocol,
                    "ses_predicted_failure": slot.predicted_failure,
                    "ses_disabled": slot.disabled,
                    "ses_hot_spare": slot.hot_spare,
                    "ses_swapped": slot.swapped,
                    "ses_do_not_remove": slot.do_not_remove,
                    "ses_fault_sensed": slot.fault_sensed,
                    "ses_fault_requested": slot.fault_requested,
                    "ses_targets": _merge_control_targets(
                        slot.control_targets,
                        [
                            {
                                "ses_device": ses_device,
                                "ses_element_id": ses_element_id,
                                "ses_slot_number": control_slot_number,
                                "ssh_host": _ses_control_host(slot, enclosure),
                            }
                        ],
                    ),
                }
            offset += max_slot - slot_base + 1

        for slot in enclosure.unmapped_slots:
            warning = slot.slot_number_warning or (
                f"SES element {slot.element_id} has no verified physical slot number."
            )
            unmapped_warnings.append(warning)
            ses_device, ses_element_id = _ses_slot_coordinate(slot, enclosure)
            unmapped_ses_elements.append({
                "status": slot.status,
                "descriptor": slot.description,
                "slot_number_source": slot.slot_number_source,
                "slot_number_warning": warning,
                "reported_slot_number": slot.reported_slot_number,
                "slot_number_degraded": slot.slot_number_degraded,
                "device_names": slot.device_names,
                "enclosure_id": enclosure.enclosure_id,
                "enclosure_label": enclosure.enclosure_label,
                "enclosure_name": enclosure.enclosure_name,
                "ses_device": ses_device,
                "ses_element_id": ses_element_id,
                "ses_slot_number": None,
                "sas_address_hint": None if slot.sas_address_degraded else slot.sas_address,
                "shared_sas_address": slot.sas_address if slot.sas_address_degraded else None,
                "sas_address_degraded": slot.sas_address_degraded,
                "attached_sas_address": slot.attached_sas_address,
                "ses_targets": _merge_control_targets(
                    slot.control_targets,
                    [
                        {
                            "ses_device": ses_device,
                            "ses_element_id": ses_element_id,
                            "ses_slot_number": None,
                            "ssh_host": _ses_control_host(slot, enclosure),
                        }
                    ],
                ),
            })

    return candidates, {
        "id": "+".join(filter(None, [item.enclosure_id for item in ordered])) or None,
        "label": " + ".join(
            filter(None, [item.enclosure_label or item.enclosure_name or item.enclosure_id for item in ordered])
        )
        if ordered
        else None,
        "name": ordered[0].enclosure_name if len(ordered) == 1 else "SES Combined View" if ordered else None,
        "unmapped_ses_elements": unmapped_ses_elements,
        "warnings": list(dict.fromkeys(unmapped_warnings)),
    }


def _flatten_candidates(payload: Any, ancestry: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], dict[str, Any]]]:
    candidates: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    if isinstance(payload, dict):
        candidates.append((ancestry, payload))
        for key, value in payload.items():
            candidates.extend(_flatten_candidates(value, ancestry + (str(key),)))
    elif isinstance(payload, list):
        for index, value in enumerate(payload):
            candidates.extend(_flatten_candidates(value, ancestry + (str(index),)))

    return candidates


def _extract_slot_number(candidate: dict[str, Any]) -> int | None:
    explicit_keys = ("slot", "slot_number", "slotNumber", "index", "number")
    for key in explicit_keys:
        value = candidate.get(key)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)

    for key in ("name", "descriptor", "label", "original", "value"):
        text = candidate.get(key)
        if not isinstance(text, str):
            continue
        match = SLOT_REGEX.search(text)
        if match:
            return int(match.group("slot"))

    return None


def extract_enclosure_slot_count(enclosure: dict[str, Any], api_slot_number_base: int) -> int | None:
    """Return how many drive bays one `enclosure.query` row reports, or None."""

    declared = 0
    for key in ("front_slots", "rear_slots", "top_slots", "internal_slots"):
        value = enclosure.get(key)
        if isinstance(value, int) and value > 0:
            declared += value
    if declared:
        return declared

    drive_slots: set[int] = set()
    other_slots: set[int] = set()
    for ancestry, candidate in _flatten_candidates(enclosure):
        raw_slot = _extract_slot_number(candidate)
        if raw_slot is None:
            continue
        slot = raw_slot - api_slot_number_base
        if slot < 0:
            continue
        group_text = " ".join([*ancestry, str(candidate.get("name") or "")]).lower()
        if any(keyword in group_text for keyword in ("array device", "drive", "disk", "slot")) or any(
            key in candidate for key in ("dev", "device")
        ):
            drive_slots.add(slot)
        else:
            other_slots.add(slot)
    slots = drive_slots or other_slots
    if not slots:
        return None
    return max(slots) + 1


def extract_enclosure_slot_candidates(
    enclosures: list[dict[str, Any]],
    enclosure_filter: str | None,
    slot_count: int,
    api_slot_number_base: int,
    selected_enclosure_id: str | None = None,
) -> tuple[dict[int, dict[str, Any]], dict[str, str | None]]:
    """
    Extract slot metadata from `enclosure.query` defensively.

    TrueNAS enclosure payloads vary between platforms and generations. This helper
    purposely searches for slot-looking records instead of trusting one exact shape.
    When the API shape changes, this is the main function to adjust.
    """

    selected_meta: dict[str, str | None] = {"id": None, "label": None, "name": None}
    scored: dict[int, tuple[int, dict[str, Any]]] = {}
    filter_text = enclosure_filter.lower() if enclosure_filter else None
    selected_ids = {
        item
        for item in (
            normalize_text(value)
            for value in (selected_enclosure_id.split("+") if selected_enclosure_id else [])
        )
        if item
    }

    for enclosure in enclosures:
        enclosure_id = str(enclosure.get("id") or "")
        enclosure_name = str(enclosure.get("name") or "")
        enclosure_label = str(enclosure.get("label") or "")
        haystack = " ".join([enclosure_id, enclosure_name, enclosure_label]).lower()
        if selected_ids:
            if enclosure_id not in selected_ids:
                continue
        elif filter_text and filter_text not in haystack:
            continue

        if selected_meta["id"] is None:
            selected_meta = {
                "id": enclosure_id or None,
                "label": enclosure_label or None,
                "name": enclosure_name or None,
            }
        elif selected_meta["id"] != enclosure_id:
            # First pass intentionally targets a single enclosure. Once selected,
            # ignore later candidates so slot data doesn't get merged across shelves.
            continue

        for ancestry, candidate in _flatten_candidates(enclosure):
            raw_slot = _extract_slot_number(candidate)
            if raw_slot is None:
                continue

            slot = raw_slot - api_slot_number_base
            if slot < 0 or slot >= slot_count:
                continue

            ancestry_text = " ".join(ancestry).lower()
            score = 1
            if any(keyword in ancestry_text for keyword in ("drive", "slot", "array", "element")):
                score += 3
            if any(key in candidate for key in ("dev", "device", "status", "value")):
                score += 2
            if candidate.get("descriptor") or candidate.get("name"):
                score += 1

            existing = scored.get(slot)
            if existing and existing[0] > score:
                continue

            device_hint = None
            for key in ("dev", "device", "original", "value_raw", "value"):
                value = candidate.get(key)
                if not isinstance(value, str):
                    continue
                stripped = value.strip()
                if (
                    stripped
                    and not any(ch.isspace() for ch in stripped)
                    and (is_geom_label_path(stripped) or is_persistent_device_path(stripped))
                ):
                    device_hint = normalize_device_name(stripped)
                    break
                if key in ("dev", "device") and DEVICE_NAME_REGEX.fullmatch(stripped):
                    device_hint = normalize_device_name(stripped)
                    break
                matched = DEVICE_REGEX.search(value)
                if matched:
                    device_hint = normalize_device_name(matched.group(0))
                    break

            if existing and existing[0] == score:
                if device_hint is None or device_hint in {row["device_hint"] for row in existing[1].get("disputed", [existing[1]])}:
                    continue
            new = (
                score,
                {
                    "status": candidate.get("status"),
                    "descriptor": candidate.get("descriptor") or candidate.get("name"),
                    "value": candidate.get("value"),
                    "value_raw": candidate.get("value_raw"),
                    "device_hint": device_hint,
                    "ancestry": list(ancestry),
                    "enclosure_id": enclosure_id,
                },
            )
            if existing and existing[0] == score and ("disputed" in existing[1] or existing[1]["device_hint"]):
                # Two names for one bay. Until they prove to be one disk, it holds neither for sure, and is not empty.
                held = existing[1]
                rows = [*held.get("disputed", [dict(held)]), new[1]]
                held.update({key: None for key in ("status", "value", "value_raw", "device_hint") if held[key] != new[1][key]}, disputed=rows)
                continue
            scored[slot] = new

    return {slot: payload for slot, (_, payload) in scored.items()}, selected_meta


class _ZpoolMemberClaims:
    def __init__(self) -> None:
        self._claims: PlacementIndex[None] = PlacementIndex()
        self._members: dict[str, ZpoolMember] = {}

    @staticmethod
    def _display_order(member: ZpoolMember) -> tuple[bool, bool, str]:
        # One row can be displayed. Prefer the spare inventory, then its
        # INUSE report; use the pool name to break a shared spare tie.
        return member.vdev_class != "spare", member.health != "INUSE", member.pool_name

    def add(self, member: ZpoolMember, disk: str | None, *aliases: str | None) -> None:
        leaf = member.raw_name.removeprefix("/dev/")
        # A replacing vdev can list da3/old beside the new da3. Neither a
        # derived alias nor an API disk field identifies today's da3 as old.
        if leaf.endswith("/old"):
            keys = {leaf.lower()}
        else:
            keys = {key for alias in aliases for key in normalize_lookup_keys(alias)}
        # A spare may belong to multiple pools. Without API disk identity,
        # a path is evidence local to the reporting pool, not a shared disk.
        owner = disk.removeprefix("/dev/") if disk else (member.pool_name, leaf)
        for key in keys:
            self._claims.add("disk", key, owner, None)
            if member.vdev_class != "spare":
                self._claims.add("nonspare_pool", key, member.pool_name, None)
            previous = self._members.get(key)
            if previous is None or self._display_order(member) <= self._display_order(previous):
                self._members[key] = member

    def unique(self) -> dict[str, ZpoolMember]:
        return {
            key: member for key, member in self._members.items()
            if self._claims.resolve("disk", (key,)).state == UNIQUE
            and self._claims.resolve("nonspare_pool", (key,)).state != AMBIGUOUS
        }


def parse_zpool_status(output: str) -> dict[str, ZpoolMember]:
    members = _ZpoolMemberClaims()
    current_pool: str | None = None
    current_class = "data"
    in_config = False
    stack: list[dict[str, Any]] = []
    class_names = {
        "logs": "log",
        "log": "log",
        "cache": "cache",
        "spares": "spare",
        "spare": "spare",
        "special": "special",
        "dedup": "dedup",
        "data": "data",
    }

    for raw_line in output.splitlines():
        line = raw_line.rstrip().expandtabs(8)
        stripped = line.strip()

        if stripped.startswith("pool:"):
            current_pool = stripped.split(":", 1)[1].strip()
            current_class = "data"
            in_config = False
            stack = []
            continue

        if stripped == "config:":
            in_config = True
            stack = []
            continue

        if not in_config:
            continue

        if not stripped or stripped.startswith("NAME") or stripped.startswith("errors:"):
            if stripped.startswith("errors:"):
                in_config = False
            continue

        indent = len(line) - len(line.lstrip(" "))
        parts = stripped.split()
        name = parts[0]
        health = parts[1] if len(parts) > 1 else None

        if len(parts) == 1 and name.lower().rstrip(":") in class_names:
            current_class = class_names[name.lower().rstrip(":")]
            stack = [{"indent": indent, "name": name, "kind": "class"}]
            continue

        while stack and indent <= stack[-1]["indent"]:
            stack.pop()

        kind = "node"
        if current_pool and name == current_pool:
            kind = "pool"
        stack.append({"indent": indent, "name": name, "kind": kind})

        if kind == "pool" or current_pool is None:
            continue

        is_leaf = bool(
            DEVICE_REGEX.search(name)
            or DEVICE_NAME_REGEX.fullmatch(name.removesuffix("/old"))
            or GPTID_REGEX.search(name)
            or name.startswith("/dev/")
            or GUID_REGEX.match(name)
        )
        if not is_leaf:
            continue

        ancestors = [
            entry["name"]
            for entry in stack[:-1]
            if entry["kind"] == "node" and entry["name"] not in class_names and entry["name"] != current_pool
        ]
        group_path = _normalize_vdev_path_for_grouping(current_class, ancestors)
        vdev_name = group_path[0] if group_path else None
        topology_label = _compose_topology_label(current_pool, group_path, current_class)
        member = ZpoolMember(
            pool_name=current_pool,
            vdev_class=current_class,
            vdev_name=vdev_name,
            topology_label=topology_label,
            health=health,
            raw_name=name,
            raw_path=name if name.startswith("/dev/") else None,
        )
        members.add(member, name, name)

    return members.unique()


def parse_zpool_pool_states(output: str) -> dict[str, str]:
    """Read each pool's ` state:` line from `zpool status` output."""
    states: dict[str, str] = {}
    current_pool: str | None = None
    for raw_line in output.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("pool:"):
            current_pool = normalize_text(stripped.split(":", 1)[1])
            continue
        if current_pool and stripped.startswith("state:"):
            state = normalize_text(stripped.split(":", 1)[1])
            if state:
                states.setdefault(current_pool, state.upper())
    return states


def parse_zpool_status_by_device(output: str) -> dict[str, ZpoolMember]:
    """Parse `zpool status -LP`, whose config block is indented with a tab."""
    # Tabs are expanded so nesting depth, and with it the vdev, survives.
    return parse_zpool_status(output.expandtabs(8))


def parse_pool_query_topology(pools: list[dict[str, Any]]) -> dict[str, ZpoolMember]:
    """
    Build disk-to-topology mappings directly from `pool.query`.

    This gives API-only mode useful pool/vdev information even when SSH is disabled.
    It does not solve physical slot mapping on its own, but it makes manual mapping
    and calibration much more informative on systems where `enclosure.query` is empty.
    """

    members = _ZpoolMemberClaims()
    class_names = {
        "data": "data",
        "cache": "cache",
        "log": "log",
        "logs": "log",
        "special": "special",
        "spare": "spare",
        "spares": "spare",
        "dedup": "dedup",
    }

    def walk(
        pool_name: str,
        vdev_class: str,
        node: dict[str, Any],
        ancestors: list[str],
        current_label: str | None,
    ) -> None:
        node_type = str(node.get("type") or "").upper()
        path = node.get("path")
        device = node.get("device")
        disk = node.get("disk")
        guid = node.get("guid")
        health = normalize_text(node.get("status"))
        children = node.get("children") if isinstance(node.get("children"), list) else []
        current_path = list(ancestors)
        if current_label:
            current_path.append(current_label)

        if node_type == "DISK" or (not children and any((path, device, disk, guid))):
            group_path = _normalize_vdev_path_for_grouping(vdev_class, current_path)
            vdev_name = group_path[0] if group_path else None
            topology_label = _compose_topology_label(pool_name, group_path, vdev_class)
            member = ZpoolMember(
                pool_name=pool_name,
                vdev_class=vdev_class,
                vdev_name=vdev_name,
                topology_label=topology_label,
                health=health,
                raw_name=str(path or device or disk or guid or ""),
                raw_path=path,
            )
            guid_key = str(guid) if guid is not None else None
            members.add(member, disk, path, device, disk, guid_key)
            return

        for child in children:
            if isinstance(child, dict):
                walk(
                    pool_name,
                    vdev_class,
                    child,
                    current_path,
                    _derive_nested_vdev_label(child),
                )

    for pool in pools:
        pool_name = normalize_text(pool.get("name")) or "unknown"
        topology = pool.get("topology") if isinstance(pool.get("topology"), dict) else {}
        composite_vdev_index = 0
        for raw_class, nodes in topology.items():
            vdev_class = class_names.get(str(raw_class).lower(), str(raw_class).lower())
            if not isinstance(nodes, list):
                continue
            for class_index, node in enumerate(nodes):
                if isinstance(node, dict):
                    node_type = str(node.get("type") or "").upper()
                    children = node.get("children") if isinstance(node.get("children"), list) else []
                    is_composite = bool(children) and node_type not in {"DISK", "FILE", "ROOT"}
                    top_level_label = _derive_top_level_vdev_label(
                        vdev_class=vdev_class,
                        node=node,
                        class_index=class_index,
                        composite_index=composite_vdev_index if is_composite else None,
                    )
                    walk(pool_name, vdev_class, node, [], top_level_label)
                    if is_composite:
                        composite_vdev_index += 1

    return members.unique()


def parse_smart_test_results(results: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    parsed: dict[str, dict[str, Any]] = {}

    for item in results:
        disk_name = normalize_device_name(item.get("disk"))
        tests = item.get("tests")
        if not disk_name or not isinstance(tests, list) or not tests:
            continue

        latest = tests[0] if isinstance(tests[0], dict) else None
        if not latest:
            continue

        parsed[disk_name.lower()] = {
            "description": normalize_text(latest.get("description")),
            "status": normalize_text(latest.get("status")),
            "status_verbose": normalize_text(latest.get("status_verbose")),
            "lifetime": latest.get("lifetime") if isinstance(latest.get("lifetime"), int) else None,
            "current_test": item.get("current_test"),
        }

    return parsed


def _compose_topology_label(pool_name: str, vdev_path: list[str], vdev_class: str | None) -> str | None:
    parts = [pool_name]
    parts.extend(item for item in vdev_path if item)
    if vdev_class:
        parts.append(vdev_class)
    return " > ".join(parts) if parts else None


def _normalize_vdev_path_for_grouping(vdev_class: str | None, vdev_path: list[str]) -> list[str]:
    if vdev_class == "spare":
        return ["spares"]
    return [item for item in vdev_path if item]


def _derive_top_level_vdev_label(
    vdev_class: str,
    node: dict[str, Any],
    class_index: int,
    composite_index: int | None,
) -> str:
    explicit = normalize_text(node.get("name") or node.get("vdev_name") or node.get("label"))
    if explicit:
        return explicit

    node_type = str(node.get("type") or "").lower()
    children = node.get("children") if isinstance(node.get("children"), list) else []
    if children and node_type and node_type not in {"disk", "file", "root"}:
        ordinal = composite_index if composite_index is not None else class_index
        return f"{node_type}-{ordinal}"
    if node_type and node_type not in {"", "disk", "file", "root"}:
        return f"{node_type}-{class_index}"
    return f"{vdev_class}-{class_index}"


def _derive_nested_vdev_label(node: dict[str, Any]) -> str | None:
    explicit = normalize_text(node.get("name") or node.get("vdev_name") or node.get("label"))
    if explicit:
        return explicit

    node_type = str(node.get("type") or "").lower()
    if node_type and node_type not in {"", "disk", "file", "root"}:
        return node_type
    return None


SIMPLE_SSH_COMMAND_PREFIXES = {
    ("glabel", ("status",)): "glabel status",
    ("gmultipath", ("list",)): "gmultipath list",
    ("sesutil", ("map",)): "sesutil map",
    ("sesutil", ("show",)): "sesutil show",
    ("mdadm", ("--detail", "--scan")): "mdadm --detail --scan",
    ("ubntstorage", ("disk", "inspect")): "ubntstorage disk inspect",
    ("ubntstorage", ("space", "inspect")): "ubntstorage space inspect",
}
CASEFOLDED_SSH_COMMAND_PREFIXES = {
    ("esxcli", ("storage", "core", "adapter", "list")): "esxcli storage core adapter list",
    ("esxcli", ("storage", "core", "device", "list")): "esxcli storage core device list",
    ("esxcli", ("storage", "core", "path", "list")): "esxcli storage core path list",
    ("esxcli", ("storage", "filesystem", "list")): "esxcli storage filesystem list",
    ("esxcli", ("storage", "vmfs", "extent", "list")): "esxcli storage vmfs extent list",
    ("esxcli", ("storage", "san", "sas", "list")): "esxcli storage san sas list",
    ("esxcli", ("hardware", "pci", "pcipassthru", "list")): "esxcli hardware pci pcipassthru list",
}
TRAILING_CASEFOLDED_SSH_COMMAND_PREFIXES = {
    ("nvme", ("list-subsys", "-o", "json")): "nvme list-subsys -o json",
    ("nvme", ("list", "-o", "json")): "nvme list -o json",
}
SIMPLE_SSH_EXECUTABLES = {"lspci": "lspci"}
# ESXi 8 runs StorCLI only through its esxcli plugin (`esxcli storcli ...`); ESXi 7
# runs the binary. Both print the same JSON, so both forms share one parser key.
ESXI_STORCLI_BINARY = "/opt/lsi/storcli64/storcli64"
ESXCLI_STORCLI_SCOPES = {
    "controller": ("", ()),
    "virtualdrive": ("/vall", ("vid",)),
    "physicaldrive": ("/eall/sall", ("eid", "sid")),
}
ESXCLI_STORCLI_SHORT_OPTIONS = {"-i": "id", "-v": "vid", "-e": "eid", "-s": "sid"}


def _esxcli_storcli_key(args: list[str]) -> str | None:
    """`esxcli storcli <noun> show all --id=N [--vid/--eid/--sid=all] --json` -> `storcli /cN<scope> show all J`."""
    if len(args) < 4 or args[0] != "storcli" or args[2:4] != ["show", "all"] or args[1] not in ESXCLI_STORCLI_SCOPES:
        return None
    scope, selectors = ESXCLI_STORCLI_SCOPES[args[1]]
    options: dict[str, str] = {}
    tokens = iter(args[4:])
    for token in tokens:
        if token in {"--json", "--nolog"}:
            options[token[2:]] = ""
            continue
        # `--id=0`, `--id 0`, `-i=0` and `-i 0` are all valid esxcli forms.
        flag, has_value, value = token.partition("=")
        name = ESXCLI_STORCLI_SHORT_OPTIONS.get(flag, flag.lstrip("-"))
        options[name] = value if has_value else next(tokens, "")
    controller = options.get("id", "").lower()
    if "json" not in options or not re.fullmatch(r"\d+|all", controller) or any(
        options.get(selector, "").lower() != "all" for selector in selectors
    ):
        return None
    return f"storcli /c{controller}{scope} show all J"


def esxi_storcli_fallback_command(command: str) -> str | None:
    """The same StorCLI read in the other ESXi form (esxcli plugin <-> binary), or None if `command` is not one."""
    match = re.fullmatch(r"storcli /c(\d+|all)(/vall|/eall/sall)? show all J", canonicalize_ssh_command(command))
    if not match:
        return None
    controller, scope = match.group(1), match.group(2) or ""
    if command.split()[0].rsplit("/", 1)[-1] == "esxcli":
        return f"{ESXI_STORCLI_BINARY} /c{controller}{scope} show all J"
    noun, selectors = next((noun, names) for noun, (at, names) in ESXCLI_STORCLI_SCOPES.items() if at == scope)
    # Broadcom's ESXi 8 readme lists plugin options alphabetically; emit them in that order.
    options = sorted([f"--id={controller}", *(f"--{name}=all" for name in selectors), "--json", "--nolog"])
    return " ".join(["esxcli storcli", noun, "show all", *options])


def _lookup_simple_ssh_command(executable: str, args: list[str]) -> str | None:
    for (candidate, prefix), canonical in SIMPLE_SSH_COMMAND_PREFIXES.items():
        if executable == candidate and tuple(args[: len(prefix)]) == prefix:
            return canonical
    lowered_args = tuple(arg.lower() for arg in args)
    for (candidate, prefix), canonical in CASEFOLDED_SSH_COMMAND_PREFIXES.items():
        if executable == candidate and lowered_args[: len(prefix)] == prefix:
            return canonical
    for (candidate, prefix), canonical in TRAILING_CASEFOLDED_SSH_COMMAND_PREFIXES.items():
        actual_prefix = tuple(args[: len(prefix)])
        if (
            executable == candidate
            and actual_prefix[:-1] == prefix[:-1]
            and bool(actual_prefix)
            and actual_prefix[-1].lower() == prefix[-1]
        ):
            return canonical
    return SIMPLE_SSH_EXECUTABLES.get(executable)


# Platforms that find their SES devices on every refresh (`sg_ses -p aes` on
# each /dev/sg*), so a saved read of one fixed /dev/sgN adds nothing and goes
# stale when sg numbers move after a reboot or disk change.
SG_SES_DISCOVERY_PLATFORMS = frozenset({"scale", "quantastor"})


def is_fixed_device_sg_ses_read(command: str) -> bool:
    """True for a saved `sg_ses` page read (aes, ec or join) of one /dev/sgN."""
    canonical = canonicalize_ssh_command(command)
    return canonical.startswith(("sg_ses aes /dev/sg", "sg_ses ec /dev/sg", "sg_ses join /dev/sg"))


def fixed_device_sg_ses_reads(platform: str | None, commands: list[str]) -> list[str]:
    """Saved commands the app skips on `platform` because device discovery covers them."""
    if (normalize_text(platform) or "") not in SG_SES_DISCOVERY_PLATFORMS:
        return []
    return [command for command in commands if is_fixed_device_sg_ses_read(command)]


def fixed_device_sg_ses_note(count: int) -> str:
    noun = "command reads" if count == 1 else "commands read"
    them = "it" if count == 1 else "them"
    return (
        f"{count} saved SSH {noun} SES pages from a fixed /dev/sgN device. This system finds its "
        f"enclosure devices on every refresh and sg numbers can change after a reboot, so the app skips "
        f"{them}. Remove {them} from the system's SSH command list."
    )


def canonicalize_ssh_command(command: str) -> str:
    """
    Normalize SSH command strings into stable parser keys.

    The app lets operators override SSH commands for least-privilege setups.
    In practice that often means using absolute paths and `sudo -n` prefixes,
    for example:

    - `/sbin/glabel status`
    - `/usr/local/sbin/zpool status -gP`
    - `sudo -n /usr/sbin/sesutil show`

    Parser lookups should not depend on the exact transport string, so we strip
    wrappers and reduce the command to the subcommand shape we care about.
    """

    from app.services.linux_sas_transport_read import SAS_TRANSPORT_COMMAND, SAS_TRANSPORT_KEY
    if command in {SAS_TRANSPORT_COMMAND, SAS_TRANSPORT_KEY}:
        return SAS_TRANSPORT_KEY
    smp_key = smp_output_key(command)
    if smp_key:
        return smp_key
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()

    if not tokens:
        return command.strip()

    # Step over `sudo` and its options with an index and slice once: popping
    # the front of the list moved every later word each time (#1216).
    start = 0
    while start < len(tokens) and tokens[start] == "sudo":
        start += 1
        while start < len(tokens) and tokens[start].startswith("-"):
            start += 1
    tokens = tokens[start:]

    if not tokens:
        return command.strip()

    executable = tokens[0].rsplit("/", 1)[-1].lower()
    args = tokens[1:]
    simple_command = _lookup_simple_ssh_command(executable, args)
    if simple_command:
        return simple_command
    if executable == "esxcli" and (storcli_key := _esxcli_storcli_key(args)):
        return storcli_key
    if executable == "zpool" and args[:1] == ["status"]:
        if "-gP" in args[1:]:
            return "zpool status -gP"
        flags = {flag for arg in args[1:] if arg.startswith("-") and not arg.startswith("--") for flag in arg[1:]}
        # `-L` names each member by its real device node, the only form an
        # SSH-only bay can join on (#948).
        return "zpool status -LP" if {"L", "P"} <= flags and "g" not in flags else "zpool status"
    if executable == "camcontrol" and args[:1] == ["devlist"]:
        return "camcontrol devlist -v" if "-v" in args[1:] else "camcontrol devlist"

    if executable == "pciconf" and "-lv" in [arg.lower() for arg in args]:
        return "pciconf -lv"
    if executable == "dmidecode":
        lowered_args = [arg.lower() for arg in args]
        if ("-t" in lowered_args or "--type" in lowered_args) and any(token in lowered_args for token in {"slot", "9"}):
            return "dmidecode slot"
    unescaped_command = command.replace("\\.", ".")
    if executable == "sysctl" and "dev.mpr" in unescaped_command and (
        "%location" in command or "%parent" in command or "%(location|parent)" in command
    ):
        return "mpr sysctl pci locations"
    if (
        ("dmesg" in command.lower() or "/var/log/messages" in command.lower())
        and re.search(r"\bmpr\d*\b", command, flags=re.IGNORECASE)
    ):
        return "dmesg mpr events"

    if executable == "mprutil":
        lowered_args = [arg.lower() for arg in args]
        if len(lowered_args) >= 2 and lowered_args[0] == "show":
            subcommand = lowered_args[1]
            if subcommand in {"adapter", "adapters", "all", "devices", "enclosures", "expanders", "iocfacts"}:
                return f"mprutil show {subcommand}"
        if len(lowered_args) >= 4 and lowered_args[0] == "-u" and lowered_args[2] == "show":
            unit = lowered_args[1]
            subcommand = lowered_args[3]
            if unit.isdigit() and subcommand in {"adapter", "all", "devices", "enclosures", "expanders", "iocfacts"}:
                return f"mprutil -u {unit} show {subcommand}"
    if executable == "sg_ses":
        target_device = next((arg for arg in reversed(args) if arg.startswith("/dev/sg")), None)
        config_pages = {"cf", "1", "0x1", "0x01"}
        if target_device and any(
            (arg in {"-p", "--page"} and index + 1 < len(args) and args[index + 1].lower() in config_pages)
            or (arg.startswith("--page=") and arg[7:].lower() in config_pages)
            for index, arg in enumerate(args)
        ):
            return f"sg_ses cf {target_device}"
        has_aes_page = False
        has_ec_page = False
        lowered_args = [arg.lower() for arg in args]
        if "--join" in lowered_args and "--filter" in lowered_args and target_device:
            return f"sg_ses join {target_device}"
        for index, arg in enumerate(args):
            if arg == "-p" and index + 1 < len(args) and args[index + 1].lower() == "aes":
                has_aes_page = True
                continue
            if arg == "-p" and index + 1 < len(args) and args[index + 1].lower() == "ec":
                has_ec_page = True
                continue
            if arg.lower() == "aes":
                has_aes_page = True
                continue
            if arg.lower() == "ec":
                has_ec_page = True
                continue
        if has_aes_page and target_device:
            return f"sg_ses aes {target_device}"
        if has_ec_page and target_device:
            return f"sg_ses ec {target_device}"
    if executable == "lsblk":
        normalized_args = {arg.lower() for arg in args}
        if (
            "-oj" in normalized_args
            or "-jo" in normalized_args
            or "--json" in normalized_args
            or "-j" in normalized_args
            or ("-o" in normalized_args and "-j" in normalized_args)
            or ("--output" in normalized_args and "--json" in normalized_args)
        ):
            return "lsblk -OJ"
    if executable == "lsscsi":
        normalized_args = {arg.lower() for arg in args}
        if "-g" in normalized_args and ("-t" in normalized_args or "--transport" in normalized_args):
            return "lsscsi -g -t"
        if "-g" in normalized_args:
            return "lsscsi -g"

    if executable in {"storcli", "storcli64"}:
        normalized_args = [arg for arg in args if arg]
        has_json = any(arg.lower() == "j" for arg in normalized_args)
        lowered_storcli_args = [arg.lower() for arg in normalized_args]
        if has_json and len(lowered_storcli_args) >= 4 and lowered_storcli_args[1:3] == ["show", "all"]:
            target = lowered_storcli_args[0]
            if re.match(r"^/(?:c\d+|call)(?:/(?:vall|eall/sall))?$", target):
                return f"storcli {target} show all J"
    if "/sys/kernel/debug/gpio" in command:
        return "gpio debug"
    if "/sys/class/enclosure" in command:
        return "enclosure sysfs map"

    return " ".join([executable] + args).strip()


def parse_lsblk_json(output: str) -> list[dict[str, Any]]:
    try:
        payload = json.loads(output)
    except json.JSONDecodeError:
        return []
    blockdevices = payload.get("blockdevices") if isinstance(payload, dict) else None
    if not isinstance(blockdevices, list):
        return []
    return [item for item in blockdevices if isinstance(item, dict)]


_LSSCSI_TRANSPORT_PATTERN = re.compile(r"\b(?P<transport>[A-Za-z0-9_+-]+):(?P<address>\S+)")
_LSSCSI_TRANSPORT_RUN_PATTERN = re.compile(r"[A-Za-z0-9_+-]+")
_WORD_BOUNDARY_PATTERN = re.compile(r"\b")


def _search_lsscsi_transport(detail: str) -> re.Match[str] | None:
    """`_LSSCSI_TRANSPORT_PATTERN.search(detail)` with work linear in the text.

    The unanchored search started again at every word boundary inside a run of
    transport characters with no colon after it (`a-a-a-...`), and each start
    read the rest of the run (#1216). Every start inside one run ends at the
    same run end, so it succeeds or fails with the first start the word
    boundary allows. One match there per run finds the same match.
    """

    for run in _LSSCSI_TRANSPORT_RUN_PATTERN.finditer(detail):
        if detail[run.end() : run.end() + 1] != ":":
            continue
        boundary = _WORD_BOUNDARY_PATTERN.search(detail, run.start(), run.end())
        if boundary is None or boundary.start() >= run.end():
            continue
        match = _LSSCSI_TRANSPORT_PATTERN.match(detail, boundary.start())
        if match:
            return match
    return None


def parse_lsscsi_devices(output: str, *, transport: bool = False) -> list[LinuxScsiDevice]:
    devices: list[LinuxScsiDevice] = []
    line_pattern = re.compile(r"^\[(?P<hctl>[^\]]+)\]\s+(?P<type>\S+)\s+(?P<body>.*)$")
    dev_pattern = re.compile(r"(?P<device>/dev/\S+)")

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = line_pattern.match(line)
        if not match:
            continue

        hctl = normalize_text(match.group("hctl"))
        if not hctl:
            continue
        device_type = normalize_text(match.group("type"))
        body = match.group("body").strip()
        device_paths = dev_pattern.findall(body)
        block_device = next((path for path in device_paths if not re.match(r"^/dev/sg\d+$", path)), None)
        sg_device = next((path for path in reversed(device_paths) if re.match(r"^/dev/sg\d+$", path)), None)
        detail = re.sub(r"(?<!\S)-(?!\S)", " ", dev_pattern.sub("", body)).strip()

        parsed = LinuxScsiDevice(
            hctl=hctl,
            device_type=device_type,
            block_device=normalize_text(block_device),
            sg_device=normalize_text(sg_device),
        )

        if transport:
            transport_match = _search_lsscsi_transport(detail)
            if transport_match:
                parsed.transport = normalize_text(transport_match.group("transport").lower())
                parsed.transport_address = normalize_text(transport_match.group("address").rstrip(",;"))
            devices.append(parsed)
            continue

        parts = detail.split()
        if parts:
            parsed.vendor = normalize_text(parts[0])
        if len(parts) > 1:
            parsed.revision = normalize_text(parts[-1])
        if len(parts) > 2:
            parsed.model = normalize_text(" ".join(parts[1:-1]))
        devices.append(parsed)

    return devices


def merge_linux_scsi_devices(*device_lists: list[LinuxScsiDevice]) -> list[LinuxScsiDevice]:
    merged: dict[str, LinuxScsiDevice] = {}
    for devices in device_lists:
        for device in devices:
            key = (
                normalize_text(device.hctl)
                or normalize_text(device.block_device)
                or normalize_text(device.sg_device)
                or f"unknown-{len(merged)}"
            )
            existing = merged.get(key)
            if existing is None:
                merged[key] = LinuxScsiDevice(
                    hctl=device.hctl,
                    device_type=device.device_type,
                    vendor=device.vendor,
                    model=device.model,
                    revision=device.revision,
                    block_device=device.block_device,
                    sg_device=device.sg_device,
                    transport=device.transport,
                    transport_address=device.transport_address,
                )
                continue
            existing.device_type = existing.device_type or device.device_type
            existing.vendor = existing.vendor or device.vendor
            existing.model = existing.model or device.model
            existing.revision = existing.revision or device.revision
            existing.block_device = existing.block_device or device.block_device
            existing.sg_device = existing.sg_device or device.sg_device
            existing.transport = existing.transport or device.transport
            existing.transport_address = existing.transport_address or device.transport_address
    return list(merged.values())


def parse_ubntstorage_json(output: str) -> list[dict[str, Any]]:
    try:
        payload = json.loads(output)
    except json.JSONDecodeError:
        return []

    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]

    if isinstance(payload, dict):
        for key in ("items", "data", "disks", "spaces", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]

    return []


_UNIFI_GPIO_LINE_HEAD_PATTERN = re.compile(r"gpio-\d+\s+\(", re.IGNORECASE)
_UNIFI_GPIO_LINE_PATTERN = re.compile(
    r"gpio-\d+\s+\(.*\|hdd@(?P<slot>\d+)\s+\)\s+(?P<direction>out|in)\s+(?P<state>hi|lo|\?)",
    re.IGNORECASE,
)


def parse_unifi_gpio_debug(output: str) -> dict[int, bool]:
    slot_states: dict[int, bool] = {}
    for raw_line in output.splitlines():
        # Only the first `gpio-N (` can start the leftmost match: a later one
        # opens after it, so its greedy scan for "|hdd@" sees a subset of the
        # same text. One match there, instead of a search that rescanned the
        # rest of the line from every `gpio-N (` (#1216).
        head = _UNIFI_GPIO_LINE_HEAD_PATTERN.search(raw_line)
        match = _UNIFI_GPIO_LINE_PATTERN.match(raw_line, head.start()) if head else None
        if not match:
            continue
        if match.group("direction").lower() != "out":
            continue
        slot = int(match.group("slot"))
        state = match.group("state").lower()
        if state not in {"hi", "lo"}:
            continue
        # The UniFi UNVR GPIO dump exposes multiple hdd@N lines per slot.
        # The last writable output line is the one that toggles during fault/locate.
        slot_states[slot] = state == "hi"
    return slot_states


def _normalize_table_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")


def parse_esxcli_key_value_sections(output: str) -> list[dict[str, Any]]:
    sections: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw_line in output.splitlines():
        if not raw_line.strip():
            continue
        if not raw_line[:1].isspace():
            current = {"id": raw_line.strip()}
            sections.append(current)
            continue
        if current is None or ":" not in raw_line:
            continue
        key, value = raw_line.split(":", 1)
        normalized_key = _normalize_table_key(key)
        if normalized_key:
            current[normalized_key] = value.strip()
    return sections


def parse_esxcli_table(output: str) -> list[dict[str, Any]]:
    lines = [line.rstrip() for line in output.splitlines() if line.strip()]
    if len(lines) < 2:
        return []

    header_index = next(
        (
            index
            for index, line in enumerate(lines[:-1])
            if re.search(r"\s{2,}", line)
            and set(lines[index + 1].strip()) <= {"-", " "}
        ),
        None,
    )
    if header_index is None:
        return []

    headers = [_normalize_table_key(item) for item in re.split(r"\s{2,}", lines[header_index].strip())]
    rows: list[dict[str, Any]] = []
    for line in lines[header_index + 2:]:
        values = re.split(r"\s{2,}", line.strip(), maxsplit=max(0, len(headers) - 1))
        if len(values) < len(headers):
            continue
        rows.append({header: values[index].strip() for index, header in enumerate(headers) if header})
    return rows


def parse_esxcli_smart_get(output: str, logical_block_size: int | None = None) -> dict[str, Any]:
    values: dict[str, str] = {}
    for raw_line in output.splitlines():
        line = raw_line.rstrip()
        if not line or line.startswith("Parameter") or set(line.strip()) <= {"-", " "}:
            continue
        parts = re.split(r"\s{2,}", line.strip())
        if len(parts) < 2:
            continue
        values[parts[0].strip().lower()] = parts[1].strip()

    def as_int(label: str) -> int | None:
        return _coerce_int_like(values.get(label))

    bytes_read = None
    bytes_written = None
    if isinstance(logical_block_size, int) and logical_block_size > 0:
        read_sectors = as_int("read sectors tot count")
        write_sectors = as_int("write sectors tot count")
        if read_sectors is not None:
            bytes_read = read_sectors * logical_block_size
        if write_sectors is not None:
            bytes_written = write_sectors * logical_block_size

    health_status = normalize_text(values.get("health status"))
    temperature_c = as_int("drive temperature")
    power_cycle_count = as_int("power cycle count")
    read_error_count = as_int("read error count")
    write_error_count = as_int("write error count")
    message = (
        "ESXi returned host SMART counters for this local physical device via "
        "`esxcli storage core device smart get`."
    )
    return _finalize_summary(
        {
            "smart_health_status": health_status,
            "temperature_c": temperature_c,
            "power_cycle_count": power_cycle_count,
            "bytes_read": bytes_read,
            "bytes_written": bytes_written,
            "read_error_count": read_error_count,
            "write_error_count": write_error_count,
        },
        message,
        available_message=message,
    )


def parse_mdadm_detail_scan(output: str) -> dict[str, LinuxMdArray]:
    arrays: dict[str, LinuxMdArray] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line.startswith("ARRAY "):
            continue
        match = re.match(
            r"^ARRAY\s+(?P<device>\S+)(?:\s+metadata=(?P<metadata>\S+))?(?:\s+name=(?P<name>\S+))?(?:\s+UUID=(?P<uuid>\S+))?",
            line,
        )
        if not match:
            continue
        device_path = normalize_text(match.group("device"))
        if not device_path:
            continue
        array = LinuxMdArray(
            device_path=device_path,
            name=normalize_text(match.group("name")),
            uuid=normalize_text(match.group("uuid")),
            metadata=normalize_text(match.group("metadata")),
        )
        arrays[device_path.lower()] = array
        arrays[device_path.rsplit("/", 1)[-1].lower()] = array
    return arrays


def parse_nvme_list_subsys_json(output: str) -> dict[str, dict[str, str | None]]:
    try:
        payload = json.loads(output)
    except json.JSONDecodeError:
        return {}

    subsystems = payload.get("Subsystems") if isinstance(payload, dict) else None
    if not isinstance(subsystems, list):
        return {}

    controllers: dict[str, dict[str, str | None]] = {}
    for subsystem in subsystems:
        if not isinstance(subsystem, dict):
            continue
        nqn = normalize_text(subsystem.get("NQN"))
        paths = subsystem.get("Paths") if isinstance(subsystem.get("Paths"), list) else []
        for path in paths:
            if not isinstance(path, dict):
                continue
            controller_name = normalize_text(path.get("Name"))
            if not controller_name:
                continue
            controllers[controller_name.lower()] = {
                "controller_name": controller_name.lower(),
                "transport": normalize_text(path.get("Transport")),
                "address": normalize_text(path.get("Address")),
                "state": normalize_text(path.get("State")),
                "nqn": nqn,
            }
    return controllers


# Read-only pool members by real device node; runs without sudo on CORE 13.
CORE_ZPOOL_STATUS_BY_DEVICE_COMMAND = "/usr/local/sbin/zpool status -LP"
CORE_ZPOOL_STATUS_BY_DEVICE_OPTIONAL_COMMAND = f"{CORE_ZPOOL_STATUS_BY_DEVICE_COMMAND} 2>/dev/null || true"

SSH_OUTPUT_PARSERS = {
    "glabel status": ("glabel", parse_glabel_status),
    "zpool status -gP": ("zpool_members", parse_zpool_status),
    "zpool status -LP": ("zpool_device_members", parse_zpool_status_by_device),
    "lsblk -OJ": ("linux_blockdevices", parse_lsblk_json),
    "mdadm --detail --scan": ("linux_mdadm_arrays", parse_mdadm_detail_scan),
    "nvme list-subsys -o json": ("linux_nvme_subsystems", parse_nvme_list_subsys_json),
    "ubntstorage disk inspect": ("ubntstorage_disks", parse_ubntstorage_json),
    "ubntstorage space inspect": ("ubntstorage_spaces", parse_ubntstorage_json),
    "gpio debug": ("unifi_led_states", parse_unifi_gpio_debug),
    "esxcli storage core adapter list": ("esxi_storage_adapters", parse_esxcli_table),
    "esxcli storage core device list": ("esxi_storage_devices", parse_esxcli_key_value_sections),
    "esxcli storage core path list": ("esxi_storage_paths", parse_esxcli_key_value_sections),
    "esxcli storage filesystem list": ("esxi_filesystems", parse_esxcli_table),
    "esxcli storage vmfs extent list": ("esxi_vmfs_extents", parse_esxcli_table),
    "esxcli storage san sas list": ("esxi_sas_adapters", parse_esxcli_key_value_sections),
    "gmultipath list": ("multipath_info", parse_gmultipath_list),
}


def _record_ses_page_refusal(parsed: ParsedSSHData, refusal: SESPageRefusal) -> None:
    parsed.ses_page_refusals.append(refusal)
    parsed.warnings.append(refusal.describe())


def parse_ssh_outputs(
    outputs: dict[str, str],
    slot_count: int,
    enclosure_filter: str | None,
    selected_enclosure_id: str | None = None,
    *,
    enclosure_sysfs_slots: dict[str, dict[int, list[str]]] | None = None,
) -> ParsedSSHData:
    """Parse one set of SSH command outputs.

    `enclosure_sysfs_slots` is the already parsed host enclosure sysfs map, for
    a caller that applies one host map to several devices' outputs; it is used
    instead of any `enclosure sysfs map` output in `outputs`.
    """
    parsed = ParsedSSHData()
    normalized_outputs: dict[str, str] = {}

    for command, output in outputs.items():
        normalized_outputs[canonicalize_ssh_command(command)] = output

    # The collector supplies only successful command results; an empty reply is still a read.
    parsed.gmultipath_read = "gmultipath list" in normalized_outputs
    parsed.camcontrol_devlist_read = "camcontrol devlist" in normalized_outputs or "camcontrol devlist -v" in normalized_outputs
    for command_key, (attribute, parser) in SSH_OUTPUT_PARSERS.items():
        output = normalized_outputs.get(command_key)
        if output:
            setattr(parsed, attribute, parser(output))

    for command_key in ("zpool status -gP", "zpool status -LP"):
        for pool_name, state in parse_zpool_pool_states(normalized_outputs.get(command_key) or "").items():
            parsed.zpool_pool_states.setdefault(pool_name, state)

    lsscsi_devices: list[LinuxScsiDevice] = []
    if normalized_outputs.get("lsscsi -g"):
        lsscsi_devices.extend(parse_lsscsi_devices(normalized_outputs["lsscsi -g"]))
    if normalized_outputs.get("lsscsi -g -t"):
        lsscsi_devices = merge_linux_scsi_devices(
            lsscsi_devices,
            parse_lsscsi_devices(normalized_outputs["lsscsi -g -t"], transport=True),
        )
    if lsscsi_devices:
        parsed.linux_scsi_devices = lsscsi_devices
    summaries = {
        match[1]: _storcli_census_blocks(output, match[1])
        for command, output in normalized_outputs.items()
        if (match := re.fullmatch(r"storcli /(c\d+|call) show all J", command))
    }
    for command_key in sorted(normalized_outputs):
        if re.match(r"^storcli /(?:c\d+|call) show all J$", command_key):
            controller_info = parse_storcli_controller_info(normalized_outputs[command_key])
            if controller_info and not parsed.esxi_storcli_controller:
                parsed.esxi_storcli_controller = controller_info
        elif re.match(r"^storcli /(?:c\d+|call)/vall show all J$", command_key):
            controller_match = re.match(r"^storcli /(?P<controller>c\d+)/", command_key)
            parsed.esxi_storcli_virtual_drives.extend(
                parse_storcli_virtual_drives(
                    normalized_outputs[command_key],
                    parsed.warnings,
                    controller_match.group("controller") if controller_match else None,
                )
            )
        elif re.match(r"^storcli /(?:c\d+|call)/eall/sall show all J$", command_key):
            controller_match = re.match(r"^storcli /(?P<controller>c\d+)/", command_key)
            parsed.esxi_storcli_drive_lists[command_key] = storcli_physical_drive_list_complete(
                normalized_outputs[command_key], controller_match["controller"] if controller_match else "call", summaries,
            )
            parsed.esxi_storcli_physical_drives.extend(
                parse_storcli_physical_drives(
                    normalized_outputs[command_key],
                    parsed.warnings,
                    controller_match.group("controller") if controller_match else None,
                )
            )
    for command_key in ("camcontrol devlist", "camcontrol devlist -v"):
        output = normalized_outputs.get(command_key)
        if not output:
            continue
        camcontrol_info = parse_camcontrol_devlist(output)
        parsed.camcontrol_models = camcontrol_info.models
        parsed.camcontrol_controllers = camcontrol_info.controllers
        parsed.camcontrol_peer_devices = camcontrol_info.peer_devices

    ses_map_output = normalized_outputs.get("sesutil map")
    ses_show_output = normalized_outputs.get("sesutil show")
    ses_map_has_enclosures = False
    if ses_map_output:
        ses_map_enclosures = parse_sesutil_map(ses_map_output)
        ses_map_has_enclosures = bool(ses_map_enclosures)
        parsed.ses_enclosures.extend(ses_map_enclosures)

    if ses_show_output:
        parsed.ses_enclosures.extend(parse_sesutil_show_enclosures(ses_show_output))

    sg_start = len(parsed.ses_enclosures)
    for command_key, output in normalized_outputs.items():
        if not command_key.startswith("sg_ses aes /dev/sg"):
            continue
        enclosure = parse_sg_ses_aes(output, command_key)
        if isinstance(enclosure, SESPageRefusal):
            _record_ses_page_refusal(parsed, enclosure)
        elif enclosure:
            parsed.ses_enclosures.append(enclosure)

    for command_key, output in normalized_outputs.items():
        if not command_key.startswith("sg_ses join /dev/sg"):
            continue
        enclosure = parse_sg_ses_join_filter(output, command_key)
        if isinstance(enclosure, SESPageRefusal):
            _record_ses_page_refusal(parsed, enclosure)
        elif enclosure:
            parsed.ses_enclosures.append(enclosure)

    for command_key, output in normalized_outputs.items():
        if not command_key.startswith("sg_ses ec /dev/sg"):
            continue
        enclosure = parse_sg_ses_enclosure_status(output, command_key)
        if isinstance(enclosure, SESPageRefusal):
            _record_ses_page_refusal(parsed, enclosure)
        elif enclosure:
            parsed.ses_enclosures.append(enclosure)

    sg_pages = parsed.ses_enclosures[sg_start:]
    if sg_pages:
        # Resolve identity before merging slot pages. A slot number is local to
        # its enclosure; only the sg device joins an inquiry to its pages.
        kernel_inquiries = {
            d.sg_device: " ".join(filter(None, (d.vendor, d.model, d.revision)))
            for d in lsscsi_devices
            if d.sg_device and d.device_type in {"enclosu", "enclosure"} and d.vendor and d.model
        }
        page_inquiries = {(e.ses_device, e.enclosure_id): e.enclosure_name for e in sg_pages if e.enclosure_name}
        config_models = {}
        for command_key, output in normalized_outputs.items():
            if command_key.startswith("sg_ses cf /dev/sg") and len(output) <= MAX_SES_OUTPUT_CHARS:
                config_models[command_key.rsplit(" ", 1)[1]] = _extract_sg_ses_enclosure_name(output)
        for enclosure in sg_pages:
            device = enclosure.ses_device or ""
            model = (config_models.get(device) or enclosure.enclosure_name
                     or page_inquiries.get((device, enclosure.enclosure_id)) or kernel_inquiries.get(device))
            if model and model != enclosure.enclosure_name:
                enclosure.enclosure_name = model
                _apply_inferred_ses_profile(enclosure)

    if parsed.ses_enclosures:
        parsed.ses_enclosures = _merge_ses_enclosures(parsed.ses_enclosures)
        # Kernel enclosure-driver hints are keyed by device slot number, so
        # they join the merged bays, not the per-page pre-merge records.
        if enclosure_sysfs_slots is None:
            enclosure_sysfs_output = normalized_outputs.get("enclosure sysfs map")
            if enclosure_sysfs_output:
                enclosure_sysfs_slots = parse_enclosure_sysfs_map(enclosure_sysfs_output)
        if enclosure_sysfs_slots:
            _apply_enclosure_sysfs_device_names(parsed.ses_enclosures, enclosure_sysfs_slots)
        for enclosure in parsed.ses_enclosures:
            _flag_degraded_ses_sas_addresses(enclosure)
    if parsed.ses_enclosures or ses_map_output or ses_show_output:
        ses_candidates, ses_meta = build_slot_candidates_from_ses_enclosures(
            parsed.ses_enclosures,
            slot_count,
            enclosure_filter,
            selected_enclosure_id,
            enclosures_are_merged=True,
        )
        parsed.ses_slot_candidates = (
            ses_candidates
            if ses_map_has_enclosures
            else merge_slot_candidate_maps({}, ses_candidates)
        )
        parsed.ses_selected_meta = (
            ses_meta
            if ses_map_output
            else merge_enclosure_meta({}, ses_meta)
        )

    for slot, payload in parsed.ses_slot_candidates.items():
        device_hint = normalize_device_name(payload.get("device_hint"))
        if device_hint:
            parsed.ses_slot_to_device[slot] = device_hint

    return parsed
