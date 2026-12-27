from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from enum import Enum
import re
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, FailFast, Field, field_validator, model_validator
from starlette.exceptions import HTTPException

from app.models.smart_health import gives_reason, shorten_words, smart_health_result
from app.slot_layout import normalize_slot_layout, validate_slot_layout


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


SlotOccupancy = Literal["present", "empty", "unknown"]


def slot_occupancy(slot: Any) -> SlotOccupancy:
    """The one reader of a bay's occupancy (#1218): present, empty or unknown.

    Slot views and history rows say ``present``, storage-view runtime slots say
    ``occupied``, and ``presence_known`` says whether occupancy was read at all.
    The legacy boolean alone cannot tell an empty bay from an unread one, so
    every place that states emptiness, counts a disk or words a message about
    the current occupant asks this function. ``slotOccupancy`` in
    ``app/static/app.js`` is the page's twin. A slot with no boolean occupancy
    is unknown.
    """

    if slot is None:
        return "unknown"
    if isinstance(slot, Mapping):
        known = slot.get("presence_known")
        flag = slot.get("present") if "present" in slot else slot.get("occupied")
    else:
        known = getattr(slot, "presence_known", True)
        flag = getattr(slot, "present", None)
        if flag is None:
            flag = getattr(slot, "occupied", None)
    if known is False or not isinstance(flag, bool):
        return "unknown"
    return "present" if flag else "empty"


def trim_optional_text(value: str | None, *, max_length: int) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned[:max_length] if cleaned else None


def comparable_host(value: str | None) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    host = re.sub(r"^[a-z][a-z0-9+.-]*://", "", raw, flags=re.IGNORECASE)
    host = re.split(r"[/?#]", host, maxsplit=1)[0]
    if host.startswith("[") and "]" in host:
        host = host[1 : host.index("]")]
    elif host.count(":") == 1:
        host = host.split(":", 1)[0]
    return host.rstrip(".").lower()


def same_host(left: str | None, right: str | None) -> bool:
    normalized_left = comparable_host(left)
    return bool(normalized_left and normalized_left == comparable_host(right))


def preserve_optional_secret(value: str | None, *, max_length: int) -> str | None:
    if value is None:
        return None
    return str(value)[:max_length]


POSIX_SERVICE_USER_PATTERN = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
SERVICE_USER_INVALID_DETAIL = (
    "Service account username must match POSIX syntax: 1 to 32 lowercase ASCII letters, "
    "digits, underscores, or hyphens, starting with a lowercase letter or underscore."
)
ESXI_PACKAGE_TOKEN_PATTERN = re.compile(r"[0-9a-f]{32}")
ESXI_UPLOAD_TOKEN_INVALID_DETAIL = (
    "ESXi staged package token must be a 32-character lowercase hexadecimal identifier."
)


def validate_posix_service_user(value: str) -> str:
    if not isinstance(value, str) or POSIX_SERVICE_USER_PATTERN.fullmatch(value) is None:
        raise ValueError(SERVICE_USER_INVALID_DETAIL)
    return value


def validate_esxi_package_token(value: str) -> str:
    if not isinstance(value, str) or ESXI_PACKAGE_TOKEN_PATTERN.fullmatch(value) is None:
        raise ValueError(ESXI_UPLOAD_TOKEN_INVALID_DETAIL)
    return value


CacheState = Literal[
    "hit",
    "stale-hit",
    "hit-after-wait",
    "miss",
    "forced-refresh",
    "trusted-fallback",
]


class SlotState(str, Enum):
    healthy = "healthy"
    empty = "empty"
    identify = "identify"
    fault = "fault"
    unknown = "unknown"
    unmapped = "unmapped"


class LedAction(str, Enum):
    identify = "IDENTIFY"
    fault = "FAULT"
    clear = "CLEAR"
    issue = "ISSUE"


class ManualMapping(BaseModel):
    system_id: str | None = None
    slot: int
    enclosure_id: str | None = None
    serial: str | None = None
    device_name: str | None = None
    gptid: str | None = None
    notes: str | None = None
    updated_at: datetime = Field(default_factory=utcnow)
    source: str = "manual"

    @field_validator("serial", "device_name", "gptid", "notes")
    @classmethod
    def trim_strings(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned[:256] if cleaned else None


class SasFabricAlias(BaseModel):
    system_id: str | None = None
    enclosure_id: str | None = None
    object_id: str
    object_kind: str | None = None
    label: str
    updated_at: datetime = Field(default_factory=utcnow)
    source: str = "operator"

    @field_validator("system_id", "enclosure_id", "object_id", "object_kind", "label", "source")
    @classmethod
    def trim_strings(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned[:256] if cleaned else None

    @model_validator(mode="after")
    def validate_alias(self) -> "SasFabricAlias":
        if not self.object_id:
            raise ValueError("A SAS Fabric alias object id is required.")
        if not self.label:
            raise ValueError("A SAS Fabric alias label is required.")
        return self


class SasFabricAliasRequest(BaseModel):
    object_id: str
    object_kind: str | None = None
    label: str | None = None
    scope: Literal["auto", "system", "enclosure"] = "auto"

    @field_validator("object_id", "object_kind", "label")
    @classmethod
    def trim_strings(cls, value: str | None) -> str | None:
        return trim_optional_text(value, max_length=256)

    @model_validator(mode="after")
    def validate_alias_request(self) -> "SasFabricAliasRequest":
        if not self.object_id:
            raise ValueError("A SAS Fabric alias object id is required.")
        return self


class MultipathMember(BaseModel):
    device_name: str
    state: str | None = None
    mode: str | None = None
    controller_label: str | None = None


class ObservedBayPaths(BaseModel):
    """Direct paths to this occupant, not a provider or a census of all paths.

    SES supplies bay membership, CAM supplies controller labels when read,
    and active/standby describe observed pool usage, not GEOM failover health.
    """

    source: str = "core_ses"
    members: list[MultipathMember]
    limited: bool = False


class MultipathView(BaseModel):
    name: str
    device_name: str
    uuid: str | None = None
    mode: str | None = None
    state: str | None = None
    provider_state: str | None = None
    path_device_name: str | None = None
    alternate_path_device: str | None = None
    lunid: str | None = None
    bus: str | None = None
    members: list[MultipathMember] = Field(default_factory=list)


class SasPortView(BaseModel):
    """One reported disk PHY from smartctl's SAS port log, not an expander log."""

    port: int = Field(ge=0, le=65535, strict=True)
    phy: int = Field(ge=0, le=255, strict=True)
    attached_type: str | None = None
    attached_reason: str | None = None
    sas_address: str | None = None
    attached_sas_address: str | None = None
    negotiated_link_rate: str | None = None
    invalid_dword_count: int | None = Field(default=None, ge=0, le=0xFFFFFFFF, strict=True)
    running_disparity_error_count: int | None = Field(default=None, ge=0, le=0xFFFFFFFF, strict=True)
    loss_of_dword_synchronization_count: int | None = Field(default=None, ge=0, le=0xFFFFFFFF, strict=True)
    phy_reset_problem_count: int | None = Field(default=None, ge=0, le=0xFFFFFFFF, strict=True)


class SataPhyEventView(BaseModel):
    """Disk-side SATA GP log 0x11 event, not a SAS/expander PHY counter."""

    id: int = Field(ge=1, le=0x8FFF, strict=True)
    size: Literal[2, 4, 6, 8]
    name: str | None = None
    # Decimal wire strings preserve 64-bit totals through browser JSON parsing.
    value: str | None = Field(default=None, strict=True, pattern=r"^(0|[1-9][0-9]{0,19})$")

    @model_validator(mode="after")
    def validate_counter_bounds(self) -> SataPhyEventView:
        if self.id & ~0x8FFF:
            raise ValueError("Unsupported SATA PHY event identifier")
        if self.value is not None and int(self.value) >= 1 << (8 * self.size):
            raise ValueError("SATA PHY event value exceeds its reported size")
        return self


class SmartSummaryView(BaseModel):
    available: bool = False
    # Bound to the admitted read, not the later HTTP reply. Times are Unix milliseconds.
    health_read_at: int | None = Field(default=None, exclude_if=lambda value: value is None)
    # Same display metadata as mergeSmartReading. Not a fresh observation for History.
    retainedHealth: Literal["passed", "failed"] | None = Field(default=None, exclude_if=lambda value: value is None)
    refresh_pending: bool = Field(default=False, exclude_if=lambda value: not value)
    health_age_ms: int | None = Field(default=None, exclude_if=lambda value: value is None)
    serial: str | None = Field(default=None, exclude_if=lambda value: value is None)
    gptid: str | None = Field(default=None, exclude_if=lambda value: value is None)
    layout_bounds: Literal["verified", "unavailable"] | None = None
    unavailable_since: str | None = Field(default=None, exclude_if=lambda value: value is None)
    unavailable_reason: Literal["absent", "refused", "unavailable"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    temperature_c: int | None = None
    warning_temperature_c: int | None = None
    critical_temperature_c: int | None = None
    # FAILED for every source's failure words; any other word stays as it came
    # and is healthy only if ``smart_health_result`` says so (#2072).
    smart_health_status: str | None = None
    # The words of the source whose failure is shown, when they say more than FAILED.
    smart_health_words: str | None = Field(default=None, exclude_if=lambda value: value is None)
    last_test_type: str | None = None
    last_test_status: str | None = None
    last_test_lifetime_hours: int | None = None
    last_test_age_hours: int | None = None
    power_on_hours: int | None = None
    power_on_days: int | None = None
    power_cycle_count: int | None = None
    power_on_resets: int | None = None
    logical_block_size: int | None = None
    physical_block_size: int | None = None
    available_spare_percent: int | None = None
    available_spare_threshold_percent: int | None = None
    endurance_used_percent: int | None = None
    endurance_remaining_percent: int | None = None
    bytes_read: int | None = None
    bytes_written: int | None = None
    annualized_bytes_read: int | None = None
    annualized_bytes_written: int | None = None
    estimated_lifetime_bytes_written: int | None = None
    estimated_remaining_bytes_written: int | None = None
    read_commands: int | None = None
    write_commands: int | None = None
    read_error_count: int | None = None
    write_error_count: int | None = None
    media_errors: int | None = None
    predictive_errors: int | None = None
    non_medium_errors: int | None = None
    uncorrected_read_errors: int | None = None
    uncorrected_write_errors: int | None = None
    unsafe_shutdowns: int | None = None
    hardware_resets: int | None = None
    interface_crc_errors: int | None = None
    rotation_rate_rpm: int | None = None
    form_factor: str | None = None
    firmware_version: str | None = None
    protocol_version: str | None = None
    namespace_eui64: str | None = None
    namespace_nguid: str | None = None
    read_cache_enabled: bool | None = None
    writeback_cache_enabled: bool | None = None
    trim_supported: bool | None = None
    transport_protocol: str | None = None
    logical_unit_id: str | None = None
    sas_address: str | None = None
    attached_sas_address: str | None = None
    negotiated_link_rate: str | None = None
    # None means no supported port log was reported, not an empty measurement.
    sas_ports: list[SasPortView] | None = None
    sata_phy_events: list[SataPhyEventView] | None = None
    # smartctl's exit status bit mask and the names of its set bits, when the
    # summary came from smartctl over SSH. Bits 3-7 are drive health (failing
    # status, attributes at threshold, error/self-test log entries); bit 2 is a
    # SMART command or checksum problem with output still read (#1171).
    smartctl_exit_status: int | None = None
    smartctl_status_flags: list[str] | None = None
    # Names of fields above that the source reported in a shape that could not
    # be read. Such a field is "not read": its value is None, but unlike an
    # absent field the source did report it, and it is never a zero.
    unread_fields: list[str] = Field(default_factory=list)
    message: str | None = None

    def health_verdict(self) -> Literal["passed", "failed"] | None:
        if self.retainedHealth:
            return self.retainedHealth
        if not self.available or self.unavailable_reason or self.layout_bounds == "unavailable":
            return None
        status = self.smartctl_exit_status or 0
        verdict = smart_health_result(self.smart_health_status)
        if status & 24 or verdict == "failed":
            return "failed"
        if not status & 3 and "smart_health_status" not in self.unread_fields and verdict == "healthy":
            return "passed"
        return None

    def keep_health(self, previous: SmartSummaryView | None, slot: SlotView) -> None:
        """Carry just a verdict and its original date, never a stale measurement."""
        if (not previous or not previous.health_read_at or self.health_verdict() or slot_occupancy(slot) != "present"
                or slot.identity_state == "unknown" or not (old := previous.health_verdict())):
            return
        # The caller already matched the cache key and generation. A second ID
        # can contradict that key even when the preferred one hasn't changed.
        for name in ("serial", "gptid", "logical_unit_id"):
            before, now = getattr(previous, name), getattr(slot, name) or getattr(self, name)
            if before and now and before.strip().lower() != now.strip().lower():
                return
        unread = (self.smartctl_exit_status or 0) & 3 or "smart_health_status" in self.unread_fields
        reason = self.message or ("Health not read" if unread else self.smart_health_status or "Health not reported")
        self.message = f"Latest SMART read: {reason}"
        self.retainedHealth = old
        self.smart_health_status = previous.smart_health_status
        self.smart_health_words = previous.smart_health_words
        self.health_read_at = previous.health_read_at
        self.serial, self.gptid, self.logical_unit_id = previous.serial, previous.gptid, previous.logical_unit_id
        self.unread_fields = [name for name in self.unread_fields if name != "smart_health_status"]
        if not self.available:
            self.unavailable_reason = self.unavailable_reason or "unavailable"
            self.available = True

    def live_reply(self) -> SmartSummaryView:
        """Age is response metadata. Never add it to cached or exported readings."""
        if self.health_read_at is None:
            return self
        age = max(0, int(utcnow().timestamp() * 1000) - self.health_read_at)
        return self.model_copy(update={"health_age_ms": age})

    @model_validator(mode="after")
    def read_smart_health_words(self) -> SmartSummaryView:
        words = (self.smart_health_status or "").strip()
        if words.startswith("[") and words.endswith("]"):
            words = words[1:-1].strip() or words  # QuantaStor's CLI writes [PASSED].
        if words.upper() in ("N/A", "FAILED", "FAILED!"):
            words = words.upper()
        self.smart_health_status = shorten_words(words) or None
        if words != "FAILED" and smart_health_result(words) == "failed":
            self.smart_health_status = "FAILED"
            self.smart_health_words = self.smart_health_words or words
        if self.smart_health_words:
            self.smart_health_words = shorten_words(self.smart_health_words)
        return self

    def add_smart_health(self, other: SmartSummaryView) -> None:
        """Add what a second source says about the same disk (#2072).

        A failure from either source wins. Otherwise the first one that says
        anything stays; N/A, which QuantaStor shows for most good SATA disks,
        says nothing.
        """
        failed, other_failed = self.smart_health_status == "FAILED", other.smart_health_status == "FAILED"
        silent = self.smart_health_status in (None, "N/A") and other.smart_health_status is not None
        if silent or (other_failed and not failed):
            self.smart_health_status, self.smart_health_words = other.smart_health_status, other.smart_health_words
        elif failed and other_failed and not gives_reason(self.smart_health_words):
            self.smart_health_words = other.smart_health_words or self.smart_health_words


# Match the largest enclosure profile accepted by configuration while keeping
# layout-unavailable requests bounded before route execution.
SMART_BATCH_MAX_SLOTS = 4096


class SmartBatchRequest(BaseModel):
    slots: list[int] = Field(default_factory=list, max_length=SMART_BATCH_MAX_SLOTS)
    max_concurrency: int | None = None

    @field_validator("slots")
    @classmethod
    def validate_slots(cls, value: list[int]) -> list[int]:
        return [int(slot) for slot in value]

    @field_validator("max_concurrency")
    @classmethod
    def validate_max_concurrency(cls, value: int | None) -> int | None:
        if value is None:
            return None
        return max(1, min(int(value), 128))


class SmartBatchItem(BaseModel):
    slot: int
    summary: SmartSummaryView


class SmartBatchResponse(BaseModel):
    summaries: list[SmartBatchItem] = Field(default_factory=list)
    layout_bounds: Literal["verified", "unavailable"] | None = None

    def model_post_init(self, __context: Any) -> None:
        self.summaries = [item.model_copy(update={"summary": item.summary.live_reply()}) for item in self.summaries]


class SlotView(BaseModel):
    slot: int
    slot_label: str
    row_index: int
    column_index: int
    enclosure_id: str | None = None
    enclosure_label: str | None = None
    enclosure_name: str | None = None
    present: bool = False
    # False when no evidence decided this bay's occupancy (#1218). `present`
    # is then False too, but means "not known to hold a disk", not "empty":
    # consumers must not draw, count, store or alert on the bay as either.
    # Known is the default, so it is serialized only when False and saved
    # snapshots without it read as before.
    presence_known: bool = Field(default=True, exclude_if=lambda value: value is True)
    state: SlotState = SlotState.unknown
    # Live producers record the same state predicate before the locate mask.
    # Older saved snapshots omit it; never treat identify itself as a base state.
    non_identify_state: Literal["healthy", "fault", "empty", "unknown", "unmapped"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    # "unknown" marks an occupied bay whose live observation carries none of the
    # strong disk identifiers (serial, logical_unit_id, gptid). The bay-scoped
    # sas_address and the reusable device alias cannot tell one occupant from
    # the next, so nothing about the previous disk may be shown as current.
    identity_state: Literal["known", "unknown"] = "known"
    identify_active: bool = False
    device_name: str | None = None
    smart_device_names: list[str] = Field(default_factory=list)
    smart_device_type: str | None = None
    serial: str | None = None
    model: str | None = None
    size_bytes: int | None = None
    size_human: str | None = None
    gptid: str | None = None
    persistent_id_label: str | None = None
    pool_name: str | None = None
    vdev_name: str | None = None
    vdev_class: str | None = None
    topology_label: str | None = None
    health: str | None = None
    multipath: MultipathView | None = None
    observed_paths: ObservedBayPaths | None = Field(default=None, exclude_if=lambda value: value is None)
    temperature_c: int | None = None
    last_smart_test_type: str | None = None
    last_smart_test_status: str | None = None
    last_smart_test_lifetime_hours: int | None = None
    logical_block_size: int | None = None
    physical_block_size: int | None = None
    logical_unit_id: str | None = None
    sas_address: str | None = None
    attached_sas_address: str | None = None
    transport_protocol: str | None = None
    sg_device: str | None = None
    scsi_hctl: str | None = None
    phy_identifier: str | None = None
    target_port_protocol: str | None = None
    enclosure_identifier: str | None = None
    physical_location_known: bool = True
    led_supported: bool = False
    led_backend: str | None = None
    led_reason: str | None = None
    # What to tell the person who turns this light on, by the reading behind the
    # light. It names serial numbers, so it never leaves in a snapshot.
    led_notices: dict[str, str] = Field(default_factory=dict, exclude=True, repr=False)
    ssh_ses_device: str | None = None
    ssh_ses_element_id: int | None = None
    ssh_ses_targets: list[dict[str, Any]] = Field(default_factory=list)
    mapping_source: str = "unknown"
    mapping_supported: bool = True
    mapping_reason: str | None = None
    mapping_revision: str | None = None
    mapping_clear_revision: str | None = None
    notes: str | None = None
    search_text: str = ""
    operator_context: dict[str, Any] = Field(default_factory=dict)
    raw_status: dict[str, Any] = Field(default_factory=dict)


class SourceStatus(BaseModel):
    enabled: bool
    ok: bool
    message: str | None = None
    # True when only optional reads failed, so the source is partial, not down.
    # Over SSH that also means the bay map is complete (#927). For the QuantaStor
    # API, `platform_context.bays_unread` says when it isn't (#1962). None, and
    # left out of the JSON, where nothing assessed it.
    required_ok: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    # A missing tool still leaves the bay map untrusted, even when it is not a service failure.
    unavailable_reason: Literal["storcli_missing"] | None = Field(default=None, exclude_if=lambda value: value is None)
    # Internal discovery evidence. A disk list can answer even when the bay map is incomplete.
    disk_list_read: bool | None = Field(default=None, exclude=True)


class SystemOption(BaseModel):
    id: str
    label: str
    platform: str | None = None


class EnclosureOption(BaseModel):
    id: str
    label: str
    kind: Literal["physical", "virtual"] = "physical"
    raw_label: str | None = None
    alias: str | None = None
    name: str | None = None
    profile_id: str | None = None
    rows: int | None = None
    columns: int | None = None
    slot_count: int | None = None
    slot_layout: list[list[int | None]] | None = None


class EnclosureProfileView(BaseModel):
    id: str
    label: str
    eyebrow: str | None = None
    summary: str | None = None
    panel_title: str | None = None
    edge_label: str | None = None
    face_style: str = "generic"
    latch_edge: str = "bottom"
    bay_size: str | None = None
    rows: int
    columns: int
    slot_count: int = 0
    slot_layout: list[list[int | None]] = Field(default_factory=list)
    row_groups: list[int] = Field(default_factory=list)
    slot_hints: dict[int, list[str]] = Field(default_factory=dict)
    slot_number_base: int | None = None
    face_variant: str | None = None
    manual_mapping_only: bool = False


class InventorySummary(BaseModel):
    disk_count: int = 0
    pool_count: int = 0
    enclosure_count: int = 0
    mapped_slot_count: int = 0
    manual_mapping_count: int = 0
    ssh_slot_hint_count: int = 0
    # Aggregate disk-retention totals. They carry no identifiers, so a release
    # acceptance check can prove that every source disk became exactly one
    # logical rendered disk across a physical-to-virtual inventory change.
    source_disk_count: int = 0
    rendered_unique_disk_count: int = 0
    duplicate_disk_view_count: int = 0
    unplaced_disk_count: int = 0
    # Where the enclosures counted above came from: "truenas", "ssh",
    # "truenas_and_ssh", "quantastor", or "layout" (a host drawn from its
    # enclosure layout). A plain string, so an older saved copy still loads.
    enclosure_source: str = "truenas"


class PlatformCapability(BaseModel):
    label: str
    status: Literal["available", "partial", "unavailable", "unsupported"] = "unavailable"
    summary: str
    sources: list[str] = Field(default_factory=list)
    requirements: list[str] = Field(default_factory=list)


class InventorySnapshot(BaseModel):
    slots: list[SlotView]
    layout_rows: list[list[int | None]] = Field(default_factory=list)
    layout_slot_count: int = 0
    layout_columns: int = 0
    last_updated: datetime = Field(default_factory=utcnow)
    generated_at: datetime = Field(default_factory=utcnow)
    refresh_interval_seconds: int
    selected_system_id: str | None = None
    selected_system_label: str | None = None
    selected_system_platform: str | None = None
    # CORE only: a successful gmultipath listing, even when it returned no providers.
    geom_provider_read: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    selected_enclosure_id: str | None = None
    selected_enclosure_label: str | None = None
    selected_enclosure_name: str | None = None
    selected_profile: EnclosureProfileView | None = None
    systems: list[SystemOption] = Field(default_factory=list)
    enclosures: list[EnclosureOption] = Field(default_factory=list)
    platform_context: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    stale_notice: str | None = Field(default=None, exclude_if=lambda value: value is None)
    sources: dict[str, SourceStatus] = Field(default_factory=dict)
    capabilities: dict[str, PlatformCapability] = Field(default_factory=dict)
    summary: InventorySummary = Field(default_factory=InventorySummary)


class InventoryWritePolicy(BaseModel):
    enabled: bool
    mode: str
    reason: str = ""
    public_origin: str | None = None


class InventoryReadResponse(InventorySnapshot):
    """`GET /api/inventory` payload: the snapshot plus live per-request fields.

    `write_policy` and `app_version` are computed per request so the browser
    can re-sync write controls and notice a container upgrade. Saved copies
    embed a plain `InventorySnapshot`, so both stay optional here.
    """

    write_policy: InventoryWritePolicy | None = None
    app_version: str | None = None

class SasFabricNode(BaseModel):
    id: str
    kind: str
    label: str
    display_label: str | None = None
    alias: str | None = None
    raw_id: str | None = None
    status: str | None = None
    slot: int | None = None
    controller_id: str | None = None
    related_slots: list[int] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    evidence: list[str] = Field(default_factory=list)
    raw: dict[str, Any] = Field(default_factory=dict)


class SasFabricReportedLane(BaseModel):
    """One PHY pair that both link endpoints report toward each other."""

    source_phy: int
    target_phy: int
    # Set only when both endpoints report the same negotiated rate.
    negotiated_rate_gbps: float | None = None


class SasFabricReportedLanes(BaseModel):
    """Reported lane evidence with its endpoint provenance in ``basis``.

    CORE reconciles reciprocal PHY pairs row for row. Linux sysfs reports
    parent-port membership and nested child identity, so only ``source_phys``
    and its count/rate are read. ``target_phys`` and ``lanes`` stay empty,
    meaning not read, rather than invented remote PHY IDs or pairings.
    These are not cable count, physical cable width, active-lane health or
    topology completeness. Missing or contradictory membership leaves it null.
    """

    basis: str
    lane_count: int
    source_phys: list[int] = Field(default_factory=list)
    target_phys: list[int] = Field(default_factory=list)
    # Far-end provenance is independent of the parent-side membership basis.
    target_basis: Literal["reported", "inferred", "not_read"] | None = None
    lanes: list[SasFabricReportedLane] = Field(default_factory=list)
    # Set only when every lane at the stated basis reports the same rate.
    negotiated_rate_gbps: float | None = None
    source_sas_address: str | None = None
    attached_sas_address: str | None = None
    evidence: list[str] = Field(default_factory=list)


class SasFabricLink(BaseModel):
    id: str
    source: str
    target: str
    kind: str
    status: str | None = None
    slot: int | None = None
    related_slots: list[int] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    reported_lanes: SasFabricReportedLanes | None = None


class SasFabricTrace(BaseModel):
    id: str
    label: str
    display_label: str | None = None
    alias: str | None = None
    kind: str
    node_ids: list[str] = Field(default_factory=list)
    link_ids: list[str] = Field(default_factory=list)
    slots: list[int] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    evidence: list[str] = Field(default_factory=list)


class SasFabricSnapshot(BaseModel):
    available: bool = False
    system_id: str | None = None
    system_label: str | None = None
    platform: str | None = None
    selected_enclosure_id: str | None = None
    selected_enclosure_label: str | None = None
    generated_at: datetime = Field(default_factory=utcnow)
    snapshot_cache_state: CacheState = "miss"
    source_cache_state: CacheState = "miss"
    nodes: list[SasFabricNode] = Field(default_factory=list)
    links: list[SasFabricLink] = Field(default_factory=list)
    traces: list[SasFabricTrace] = Field(default_factory=list)
    controllers: list[dict[str, Any]] = Field(default_factory=list)
    expanders: list[dict[str, Any]] = Field(default_factory=list)
    enclosures: list[dict[str, Any]] = Field(default_factory=list)
    paths: list[dict[str, Any]] = Field(default_factory=list)
    aliases: list[SasFabricAlias] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    sources: dict[str, SourceStatus] = Field(default_factory=dict)
    raw: dict[str, Any] = Field(default_factory=dict)


class LedRequest(BaseModel):
    action: LedAction
    lease_generation: UUID | None = None
    lease_boot_epoch: UUID | None = None


class DiskInventorySyncMode(str, Enum):
    multipath = "multipath"
    full = "full"


class DiskInventorySyncRequest(BaseModel):
    mode: DiskInventorySyncMode
    confirm: bool = Field(default=False, strict=True)


class DiskInventorySyncResult(BaseModel):
    mode: DiskInventorySyncMode
    state: str
    job_id: int | None = None
    elapsed_seconds: float = 0.0
    timed_out: bool = False
    error: str | None = None
    message: str


class SystemLocatorRequest(BaseModel):
    active: bool


class SystemLocatorStatusView(BaseModel):
    supported: bool = False
    active: bool = False
    backend: str | None = None
    reason: str | None = None


class MappingRequest(BaseModel):
    expected_revision: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    serial: str | None = None
    device_name: str | None = None
    gptid: str | None = None
    notes: str | None = None
    clear_identify_after_save: bool = True

    @field_validator("serial", "device_name", "gptid", "notes")
    @classmethod
    def sanitize_strings(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned[:256] if cleaned else None


class MappingBundle(BaseModel):
    schema_version: int = 1
    app_version: str | None = None
    exported_at: datetime = Field(default_factory=utcnow)
    system_id: str | None = None
    enclosure_id: str | None = None
    revision: str | None = Field(default=None, min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    mappings: Annotated[list[ManualMapping], FailFast()] = Field(default_factory=list)


def _limit_import(bundle: Any) -> Any:
    """Count before any row is read. An HTTP error doesn't repeat the whole import in its answer."""
    rows = bundle.get("mappings") if isinstance(bundle, dict) else None
    if isinstance(rows, list) and len(rows) > 65_536:  # Sixteen fully assigned shelves of 4,096 bays.
        raise HTTPException(413, "Import at most 65536 bay assignments at a time.")
    return bundle


ImportedMappingBundle = Annotated[MappingBundle, BeforeValidator(_limit_import)]


class MappingImportConfirmation(BaseModel):
    bundle: ImportedMappingBundle
    expected_revision: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    import_digest: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    confirmed: Literal[True]


class SnapshotExportRequest(BaseModel):
    selected_slot: int | None = Field(default=None, ge=0, le=65535)
    selected_storage_view_id: str | None = Field(default=None, max_length=256)
    history_window_hours: int = Field(default=24, ge=1, le=24 * 365)
    history_panel_open: bool = False
    io_chart_mode: Literal["total", "average"] = "total"
    redact_sensitive: bool = False
    packaging: Literal["auto", "html", "zip"] = "auto"
    allow_oversize: bool = False
    include_live_enclosures: bool = False
    enclosure_ids: list[str] = Field(default_factory=list, max_length=128)
    include_storage_views: bool = False
    storage_view_ids: list[str] = Field(default_factory=list, max_length=128)

    @field_validator("history_window_hours", mode="before")
    @classmethod
    def bound_all_history_window(cls, value: Any) -> Any:
        return 24 * 365 if value is None else value

    @field_validator("selected_storage_view_id")
    @classmethod
    def sanitize_selected_storage_view_id(cls, value: str | None) -> str | None:
        return trim_optional_text(value, max_length=256)

    @field_validator("enclosure_ids", "storage_view_ids")
    @classmethod
    def sanitize_scope_ids(cls, value: list[str]) -> list[str]:
        cleaned_items: list[str] = []
        seen: set[str] = set()
        for item in value:
            cleaned = trim_optional_text(str(item), max_length=256)
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                cleaned_items.append(cleaned)
        return cleaned_items


class SystemBackupExportRequest(BaseModel):
    encrypt: bool = False
    passphrase: str | None = None
    packaging: Literal["tar.zst", "zip", "tar.gz", "7z"] = "tar.zst"
    included_paths: list[str] = Field(default_factory=list)

    @field_validator("passphrase")
    @classmethod
    def sanitize_passphrase(cls, value: str | None) -> str | None:
        return preserve_optional_secret(value, max_length=512)

    @field_validator("included_paths")
    @classmethod
    def sanitize_included_paths(cls, value: list[str]) -> list[str]:
        cleaned_items: list[str] = []
        seen: set[str] = set()
        for item in value:
            cleaned = trim_optional_text(item, max_length=128)
            if not cleaned or cleaned in seen:
                continue
            seen.add(cleaned)
            cleaned_items.append(cleaned)
        return cleaned_items

    @model_validator(mode="after")
    def validate_encryption_requirements(self) -> "SystemBackupExportRequest":
        if self.encrypt and not self.passphrase:
            raise ValueError("A passphrase is required when encryption is enabled.")
        return self


class DebugBundleExportRequest(BaseModel):
    encrypt: bool = False
    passphrase: str | None = None
    packaging: Literal["tar.zst", "zip", "tar.gz", "7z"] = "tar.zst"
    included_paths: list[str] = Field(default_factory=list)
    scrub_secrets: bool = True
    scrub_disk_identifiers: bool = True
    scrub_sensitive: bool | None = None

    @field_validator("passphrase")
    @classmethod
    def sanitize_passphrase(cls, value: str | None) -> str | None:
        return preserve_optional_secret(value, max_length=512)

    @field_validator("included_paths")
    @classmethod
    def sanitize_included_paths(cls, value: list[str]) -> list[str]:
        cleaned_items: list[str] = []
        seen: set[str] = set()
        for item in value:
            cleaned = trim_optional_text(item, max_length=128)
            if not cleaned or cleaned in seen:
                continue
            seen.add(cleaned)
            cleaned_items.append(cleaned)
        return cleaned_items

    @model_validator(mode="after")
    def validate_encryption_requirements(self) -> "DebugBundleExportRequest":
        if self.scrub_sensitive is not None:
            if "scrub_secrets" not in self.model_fields_set:
                self.scrub_secrets = self.scrub_sensitive
            if "scrub_disk_identifiers" not in self.model_fields_set:
                self.scrub_disk_identifiers = self.scrub_sensitive
        if self.encrypt and not self.passphrase:
            raise ValueError("A passphrase is required when encryption is enabled.")
        return self


class DemoSystemRequest(BaseModel):
    system_id: str | None = None
    label: str = "Demo Builder Lab"
    make_default: bool = False
    replace_existing: bool = False

    @field_validator("system_id", "label")
    @classmethod
    def sanitize_text_fields(cls, value: str | None) -> str | None:
        return trim_optional_text(value, max_length=256)


class HistoryAdoptRequest(BaseModel):
    source_system_id: str
    target_system_id: str


class EnclosureProfileRequest(BaseModel):
    source_profile_id: str | None = None
    id: str | None = None
    label: str
    eyebrow: str | None = None
    summary: str | None = None
    panel_title: str | None = None
    edge_label: str | None = None
    face_style: str = "front-drive"
    latch_edge: Literal["top", "bottom", "left", "right"] = "bottom"
    bay_size: Literal["3.5", "2.5"] | None = None
    rows: int = Field(default=1, ge=1, le=256)
    columns: int = Field(default=1, ge=1, le=256)
    slot_count: int | None = Field(default=None, ge=1, le=4096)
    row_groups: list[int] = Field(default_factory=list)
    slot_layout: list[list[int | None]] | None = None
    slot_hints: dict[int, list[str]] = Field(default_factory=dict)
    # Match EnclosureProfileConfig: omission preserves the existing/source base;
    # explicit null clears the override and restores the layout fallback.
    slot_number_base: int | None = None

    @field_validator(
        "source_profile_id",
        "id",
        "label",
        "eyebrow",
        "summary",
        "panel_title",
        "edge_label",
        "face_style",
    )
    @classmethod
    def sanitize_text_fields(cls, value: str | None) -> str | None:
        return trim_optional_text(value, max_length=256)

    @field_validator("rows", "columns")
    @classmethod
    def sanitize_dimensions(cls, value: int) -> int:
        return max(1, min(int(value), 256))

    @field_validator("slot_count")
    @classmethod
    def sanitize_slot_count(cls, value: int | None) -> int | None:
        if value is None:
            return None
        return max(1, min(int(value), 4096))

    @field_validator("row_groups")
    @classmethod
    def sanitize_row_groups(cls, value: list[int]) -> list[int]:
        return [int(group) for group in value if int(group) > 0]

    @field_validator("slot_layout", mode="before")
    @classmethod
    def sanitize_slot_layout(cls, value: Any) -> list[list[int | None]] | None:
        return normalize_slot_layout(value)

    @field_validator("slot_hints", mode="before")
    @classmethod
    def sanitize_slot_hints(cls, value: Any) -> dict[int, list[str]]:
        if value is None or value == "":
            return {}
        if not isinstance(value, dict):
            raise ValueError("slot_hints must be a mapping of slot numbers to hint lists.")
        cleaned: dict[int, list[str]] = {}
        for raw_key, raw_values in value.items():
            slot_number = int(raw_key)
            if slot_number < 0:
                continue
            if not isinstance(raw_values, list):
                raise ValueError("slot_hints values must be lists.")
            hints: list[str] = []
            seen: set[str] = set()
            for raw_hint in raw_values:
                normalized = trim_optional_text(str(raw_hint) if raw_hint is not None else None, max_length=256)
                if normalized and normalized not in seen:
                    seen.add(normalized)
                    hints.append(normalized)
            if hints:
                cleaned[slot_number] = hints
        return cleaned

    @model_validator(mode="after")
    def validate_profile_builder_request(self) -> "EnclosureProfileRequest":
        if not self.label:
            raise ValueError("A profile label is required.")
        slot_count_was_set = "slot_count" in self.model_fields_set
        self.slot_count = validate_slot_layout(
            self.slot_layout,
            rows=self.rows,
            columns=self.columns,
            slot_count=self.slot_count,
        )
        if not slot_count_was_set:
            self.model_fields_set.discard("slot_count")
        if self.slot_count is not None and self.slot_layout is None and self.slot_count > (self.rows * self.columns):
            raise ValueError("slot_count cannot exceed rows x columns for the rectangular builder.")
        if self.row_groups and sum(self.row_groups) != self.columns:
            raise ValueError("row_groups must add up to the column count.")
        return self


StorageViewKind = Literal["ses_enclosure", "nvme_carrier", "boot_devices", "manual"]
StorageViewBindingMode = Literal["auto", "pool", "serial", "hybrid"]


class StorageViewRenderRequest(BaseModel):
    show_in_main_ui: bool = True
    show_in_admin_ui: bool = True
    default_collapsed: bool = False


class StorageViewBindingRequest(BaseModel):
    mode: StorageViewBindingMode = "auto"
    target_system_id: str | None = None
    enclosure_ids: list[str] = Field(default_factory=list)
    pool_names: list[str] = Field(default_factory=list)
    serials: list[str] = Field(default_factory=list)
    pcie_addresses: list[str] = Field(default_factory=list)
    device_names: list[str] = Field(default_factory=list)

    @field_validator("target_system_id")
    @classmethod
    def sanitize_target_system_id(cls, value: str | None) -> str | None:
        return trim_optional_text(value, max_length=256)

    @field_validator("enclosure_ids", "pool_names", "serials", "pcie_addresses", "device_names")
    @classmethod
    def sanitize_lists(cls, value: list[str]) -> list[str]:
        cleaned_items: list[str] = []
        seen: set[str] = set()
        for item in value:
            cleaned = trim_optional_text(str(item), max_length=256)
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                cleaned_items.append(cleaned)
        return cleaned_items


class StorageViewLayoutOverridesRequest(BaseModel):
    slot_labels: dict[int, str] = Field(default_factory=dict)
    slot_sizes: dict[int, str] = Field(default_factory=dict)

    @field_validator("slot_labels", mode="before")
    @classmethod
    def sanitize_slot_labels(cls, value: Any) -> dict[int, str]:
        if value is None or value == "":
            return {}
        if not isinstance(value, dict):
            raise ValueError("slot_labels must be a mapping.")
        cleaned: dict[int, str] = {}
        for raw_key, raw_label in value.items():
            try:
                slot_number = int(raw_key)
            except (TypeError, ValueError) as exc:
                raise ValueError("slot label keys must be integers.") from exc
            if slot_number < 0:
                continue
            label = trim_optional_text(str(raw_label) if raw_label is not None else None, max_length=128)
            if label:
                cleaned[slot_number] = label
        return cleaned

    @field_validator("slot_sizes", mode="before")
    @classmethod
    def sanitize_slot_sizes(cls, value: Any) -> dict[int, str]:
        if value is None or value == "":
            return {}
        if not isinstance(value, dict):
            raise ValueError("slot_sizes must be a mapping.")
        allowed_sizes = {"2230", "2242", "2260", "2280", "22110"}
        cleaned: dict[int, str] = {}
        for raw_key, raw_size in value.items():
            try:
                slot_number = int(raw_key)
            except (TypeError, ValueError) as exc:
                raise ValueError("slot size keys must be integers.") from exc
            if slot_number < 0:
                continue
            size_label = trim_optional_text(str(raw_size) if raw_size is not None else None, max_length=16)
            if size_label in allowed_sizes:
                cleaned[slot_number] = size_label
        return cleaned


class StorageViewRequest(BaseModel):
    id: str | None = None
    label: str
    kind: StorageViewKind
    template_id: str
    profile_id: str | None = None
    enabled: bool = True
    order: int = 10
    render: StorageViewRenderRequest = Field(default_factory=StorageViewRenderRequest)
    binding: StorageViewBindingRequest = Field(default_factory=StorageViewBindingRequest)
    layout_overrides: StorageViewLayoutOverridesRequest | None = None

    @field_validator("id", "template_id", "profile_id")
    @classmethod
    def sanitize_text_fields(cls, value: str | None) -> str | None:
        return trim_optional_text(value, max_length=256)

    @field_validator("label")
    @classmethod
    def sanitize_label(cls, value: str | None) -> str:
        return trim_optional_text(value, max_length=256) or ""

    @field_validator("order")
    @classmethod
    def sanitize_order(cls, value: int) -> int:
        return max(0, min(int(value), 100000))

    @model_validator(mode="after")
    def validate_storage_view(self) -> "StorageViewRequest":
        if not self.template_id:
            raise ValueError("A storage view template is required.")
        return self


class StorageViewRuntimeSlot(BaseModel):
    slot_index: int
    slot_label: str
    candidate_id: str | None = None
    target_system_id: str | None = None
    target_system_label: str | None = None
    occupied: bool = False
    # False when the backing enclosure bay's occupancy was not read (#1218):
    # `occupied` is then False without meaning empty. Serialized only when
    # False, like SlotView.presence_known.
    presence_known: bool = Field(default=True, exclude_if=lambda value: value is True)
    state: str = "empty"
    non_identify_state: SlotState | None = Field(default=None, exclude_if=lambda value: value is None)
    source: Literal["snapshot_slot", "inventory_candidate", "manual_mapping", "placeholder"] = "placeholder"
    # The view draws a layout whose bay order is unvalidated (#1068): this bay
    # names a disk only from a saved manual mapping and is never linked to the
    # live enclosure bay at the same index (no snapshot_slot, no light).
    manual_mapping_only: bool = False
    match_reasons: list[str] = Field(default_factory=list)
    placement_key: str | None = None
    assignment_rank: int | None = None
    snapshot_slot: int | None = None
    snapshot_enclosure_id: str | None = None
    device_name: str | None = None
    smart_device_names: list[str] = Field(default_factory=list)
    smart_device_type: str | None = None
    serial: str | None = None
    pool_name: str | None = None
    vdev_name: str | None = None
    vdev_class: str | None = Field(default=None, exclude_if=lambda value: value is None)
    model: str | None = None
    size_bytes: int | None = None
    bus: str | None = None
    size_human: str | None = None
    gptid: str | None = None
    persistent_id_label: str | None = None
    health: str | None = None
    temperature_c: int | None = None
    last_smart_test_type: str | None = None
    last_smart_test_status: str | None = None
    last_smart_test_lifetime_hours: int | None = None
    logical_block_size: int | None = None
    physical_block_size: int | None = None
    logical_unit_id: str | None = None
    sas_address: str | None = None
    attached_sas_address: str | None = None
    transport_address: str | None = None
    description: str | None = None
    led_supported: bool = False
    slot_size: str | None = None

    @property
    def held_for_missing_drive(self) -> bool:
        """A saved view keeps this slot for a drive that was not found (#1956): display only."""
        return self.source == "placeholder" and slot_occupancy(self) == "unknown" and not self.manual_mapping_only


class StorageViewRuntimeView(BaseModel):
    id: str
    label: str
    kind: StorageViewKind
    template_id: str
    profile_id: str | None = None
    profile_label: str | None = None
    eyebrow: str | None = None
    summary: str | None = None
    panel_title: str | None = None
    edge_label: str | None = None
    face_style: str = "generic"
    face_variant: str | None = None
    latch_edge: str = "bottom"
    bay_size: str | None = None
    row_groups: list[int] = Field(default_factory=list)
    enabled: bool = True
    render: StorageViewRenderRequest = Field(default_factory=StorageViewRenderRequest)
    binding: StorageViewBindingRequest = Field(default_factory=StorageViewBindingRequest)
    order: int = 10
    template_label: str | None = None
    slot_layout: list[list[int | None]] = Field(default_factory=list)
    source: Literal["selected_enclosure_snapshot", "inventory_binding"] = "inventory_binding"
    # A chassis view with its own saved layout. False means it follows the
    # system's layout (the generated Primary Chassis, for example) (#953).
    profile_pinned: bool = False
    backing_enclosure_id: str | None = None
    backing_enclosure_label: str | None = None
    notes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)
    # Structured, so that a redacted export can mask the serials named in a warning.
    unplaced_drives: list[dict[str, str | None]] = Field(default_factory=list, exclude_if=lambda value: not value)
    matched_count: int = 0
    slot_count: int = 0
    slots: list[StorageViewRuntimeSlot] = Field(default_factory=list)


class StorageViewRuntimePayload(BaseModel):
    system_id: str | None = None
    system_label: str | None = None
    views: list[StorageViewRuntimeView] = Field(default_factory=list)
    view_order: list[str] = Field(default_factory=list)
    default_selection: str | None = None


class HANodeRequest(BaseModel):
    system_id: str | None = None
    label: str | None = None
    host: str | None = None

    @field_validator("system_id", "label", "host")
    @classmethod
    def sanitize_text_fields(cls, value: str | None) -> str | None:
        return trim_optional_text(value, max_length=256)


class SystemSetupRequest(BaseModel):
    system_id: str | None = None
    label: str
    platform: Literal["core", "scale", "linux", "quantastor", "esxi", "ipmi", "proxmox"] = "core"
    token_id: str | None = None
    token_secret_file: str | None = None
    tls_leaf_sha256: str | None = None
    truenas_host: str
    api_key: str | None = None
    api_user: str | None = None
    api_password: str | None = None
    verify_ssl: bool = False
    tls_ca_bundle_path: str | None = None
    tls_pin_leaf: bool = False
    tls_server_name: str | None = None
    enclosure_filter: str | None = None
    timeout_seconds: int = 15
    ssh_enabled: bool = False
    ssh_host: str | None = None
    ssh_extra_hosts: list[str] = Field(default_factory=list)
    ha_enabled: bool = False
    ha_nodes: list[HANodeRequest] = Field(default_factory=list)
    ssh_port: int = 22
    ssh_user: str | None = None
    ssh_key_path: str | None = None
    ssh_password: str | None = None
    ssh_sudo_password: str | None = None
    ssh_strict_host_key_checking: bool = True
    ssh_timeout_seconds: int = 15
    ssh_commands: list[str] = Field(default_factory=list)
    ssh_commands_action: Literal["default", "preserve", "replace"] = "default"
    ssh_commands_source_system_id: str | None = None
    # The saved system this payload was cloned FROM, sent whenever a loaded
    # system is saved under a new id. It is deliberately separate from
    # `ssh_commands_source_system_id`, which only exists while a redacted
    # command list is being preserved: replacing or defaulting the commands
    # must not erase the clone's source identity.
    clone_source_system_id: str | None = None
    bmc_enabled: bool = False
    bmc_host: str | None = None
    bmc_username: str | None = None
    bmc_password: str | None = None
    bmc_verify_ssl: bool = False
    bmc_timeout_seconds: int = 15
    default_profile_id: str | None = None
    storage_views: list[StorageViewRequest] | None = None
    # None keeps the saved value; False stops generated storage views (#953).
    auto_storage_views: bool | None = None
    view_order: list[str] | None = None
    replace_existing: bool = False
    make_default: bool = False

    @field_validator(
        "system_id",
        "label",
        "truenas_host",
        "api_key",
        "api_user",
        "enclosure_filter",
        "ssh_host",
        "ssh_user",
        "ssh_key_path",
        "ssh_commands_source_system_id",
        "clone_source_system_id",
        "bmc_host",
        "bmc_username",
        "default_profile_id",
    )
    @classmethod
    def sanitize_text_fields(cls, value: str | None) -> str | None:
        return trim_optional_text(value, max_length=1024)

    @field_validator("tls_ca_bundle_path", "tls_server_name")
    @classmethod
    def sanitize_tls_fields(cls, value: str | None) -> str | None:
        # None keeps the saved value; an empty string clears it (#2077).
        return None if value is None else trim_optional_text(value, max_length=1024) or ""

    @field_validator("api_password", "ssh_password", "ssh_sudo_password", "bmc_password")
    @classmethod
    def sanitize_secret_fields(cls, value: str | None) -> str | None:
        return preserve_optional_secret(value, max_length=1024)

    @field_validator("ssh_extra_hosts", "ssh_commands")
    @classmethod
    def sanitize_string_lists(cls, value: list[str]) -> list[str]:
        cleaned_items: list[str] = []
        for item in value:
            cleaned = str(item).strip()
            if cleaned:
                cleaned_items.append(cleaned[:1024])
        return cleaned_items

    @field_validator("view_order", mode="before")
    @classmethod
    def sanitize_view_order(cls, value: Any) -> list[str] | None:
        if value is None:
            return None
        if not isinstance(value, (list, tuple)):
            return []
        cleaned: list[str] = []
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
            cleaned.append(entry)
            if len(cleaned) >= 128:
                break
        return cleaned

    @field_validator("ha_nodes", mode="after")
    @classmethod
    def sanitize_ha_nodes(cls, value: list[HANodeRequest]) -> list[HANodeRequest]:
        cleaned: list[HANodeRequest] = []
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
            cleaned.append(node)
        return cleaned

    @field_validator("timeout_seconds", "ssh_timeout_seconds", "bmc_timeout_seconds")
    @classmethod
    def clamp_timeout(cls, value: int) -> int:
        return max(1, min(int(value), 300))

    @field_validator("ssh_port")
    @classmethod
    def clamp_ssh_port(cls, value: int) -> int:
        return max(1, min(int(value), 65535))

    @model_validator(mode="after")
    def validate_required_fields(self) -> "SystemSetupRequest":
        ssh_only_host_platform = self.platform in {"linux", "esxi"}
        bmc_only_host_platform = self.platform == "ipmi"
        primary_host = (
            self.truenas_host
            or (self.ssh_host if ssh_only_host_platform else None)
            or (self.bmc_host if bmc_only_host_platform else None)
        )
        if not self.label:
            raise ValueError("A system label is required.")
        if not primary_host:
            raise ValueError("A host is required.")
        if bmc_only_host_platform and not self.bmc_enabled:
            raise ValueError("Enable BMC access for IPMI / BMC Only systems.")
        if ssh_only_host_platform and not self.truenas_host:
            self.truenas_host = primary_host
        if bmc_only_host_platform and not self.truenas_host:
            self.truenas_host = primary_host
        has_ha_ssh_hosts = self.platform == "quantastor" and any(node.host for node in self.ha_nodes)
        if self.ssh_enabled and not self.ssh_host and not has_ha_ssh_hosts:
            if bmc_only_host_platform or same_host(primary_host, self.bmc_host):
                raise ValueError("Enter an SSH host.")
            self.ssh_host = primary_host
        if self.ssh_enabled and not self.ssh_user:
            raise ValueError("An SSH user is required when SSH enrichment is enabled.")
        if self.bmc_enabled and not self.bmc_host:
            raise ValueError("A BMC host is required when BMC access is enabled.")
        if self.bmc_enabled and not self.bmc_username:
            raise ValueError("A BMC username is required when BMC access is enabled.")
        if self.bmc_enabled and not self.bmc_password:
            raise ValueError("A BMC password is required when BMC access is enabled.")
        return self


class TLSCertificateInspectRequest(BaseModel):
    host: str
    timeout_seconds: int = 10
    tls_server_name: str | None = None

    @field_validator("host", "tls_server_name")
    @classmethod
    def sanitize_host(cls, value: str | None) -> str:
        return trim_optional_text(value, max_length=1024) or ""

    @field_validator("timeout_seconds")
    @classmethod
    def clamp_timeout(cls, value: int) -> int:
        return max(1, min(int(value), 300))

    @model_validator(mode="after")
    def validate_host(self) -> "TLSCertificateInspectRequest":
        if not self.host:
            raise ValueError("A TLS host is required.")
        return self


class TLSCertificateImportRequest(BaseModel):
    pem_text: str
    bundle_name: str | None = None
    system_id: str | None = None
    host: str | None = None
    tls_server_name: str | None = None

    @field_validator("bundle_name", "system_id", "host", "tls_server_name")
    @classmethod
    def sanitize_optional_text(cls, value: str | None) -> str | None:
        return trim_optional_text(value, max_length=1024)

    @field_validator("pem_text")
    @classmethod
    def sanitize_pem_text(cls, value: str) -> str:
        return str(value or "")[:262144]

    @model_validator(mode="after")
    def validate_payload(self) -> "TLSCertificateImportRequest":
        if not self.pem_text.strip():
            raise ValueError("PEM certificate text is required.")
        return self


class TLSRemoteCertificateTrustRequest(BaseModel):
    host: str
    expected_fingerprint: str | None = Field(default=None, max_length=95)
    timeout_seconds: int = 10
    bundle_name: str | None = None
    system_id: str | None = None
    tls_server_name: str | None = None
    mode: Literal["replace", "add"] = "replace"
    existing_bundle_path: str | None = Field(default=None, max_length=512)

    @field_validator("host", "bundle_name", "system_id", "tls_server_name")
    @classmethod
    def sanitize_text_fields(cls, value: str | None) -> str | None:
        return trim_optional_text(value, max_length=1024)

    @field_validator("timeout_seconds")
    @classmethod
    def clamp_timeout(cls, value: int) -> int:
        return max(1, min(int(value), 300))

    @model_validator(mode="after")
    def validate_host(self) -> "TLSRemoteCertificateTrustRequest":
        if not self.host:
            raise ValueError("A TLS host is required.")
        return self


class _SetupStepRequest(BaseModel):
    """A setup step that also runs before the system is saved."""

    system_id: str | None = None
    # True for a system that isn't saved yet. It wins over a typed ID that is
    # already in use: no trust file, saved secret or pin of that system applies.
    new_system: bool = False

    @model_validator(mode="after")
    def drop_system_id_of_new_system(self) -> "_SetupStepRequest":
        if self.new_system:
            self.system_id = None
        return self


class QuantastorNodeDiscoveryRequest(_SetupStepRequest):
    truenas_host: str
    api_user: str
    api_password: str
    verify_ssl: bool = False
    tls_ca_bundle_path: str | None = None
    tls_pin_leaf: bool = False
    tls_server_name: str | None = None
    timeout_seconds: int = 15
    ssh_enabled: bool = False
    ssh_host: str | None = None
    ssh_port: int = 22
    ssh_user: str | None = None
    ssh_key_path: str | None = None
    ssh_password: str | None = None
    ssh_strict_host_key_checking: bool = True
    ssh_timeout_seconds: int = 15
    ha_nodes: list[HANodeRequest] = Field(default_factory=list)

    @field_validator(
        "system_id",
        "truenas_host",
        "api_user",
        "tls_ca_bundle_path",
        "tls_server_name",
        "ssh_host",
        "ssh_user",
        "ssh_key_path",
    )
    @classmethod
    def sanitize_text_fields(cls, value: str | None) -> str | None:
        return trim_optional_text(value, max_length=1024)

    @field_validator("api_password", "ssh_password")
    @classmethod
    def sanitize_secret_fields(cls, value: str | None) -> str | None:
        return preserve_optional_secret(value, max_length=1024)

    @field_validator("timeout_seconds", "ssh_timeout_seconds")
    @classmethod
    def clamp_timeout(cls, value: int) -> int:
        return max(1, min(int(value), 300))

    @field_validator("ssh_port")
    @classmethod
    def clamp_ssh_port(cls, value: int) -> int:
        return max(1, min(int(value), 65535))

    @model_validator(mode="after")
    def validate_required_fields(self) -> "QuantastorNodeDiscoveryRequest":
        if not self.truenas_host:
            raise ValueError("A host is required.")
        if not self.api_user:
            raise ValueError("An API user is required.")
        if not self.api_password:
            raise ValueError("An API password is required.")
        return self


class SSHHostKeyTrustRequest(_SetupStepRequest, extra="forbid"):
    target_host: str = Field(alias="host", min_length=1, max_length=255)
    port: int = Field(strict=True, ge=1, le=65535)
    system_id: str | None = Field(default=None, max_length=128)
    action: Literal["trust", "replace"]
    fingerprint: str = Field(pattern=r"^SHA256:[a-zA-Z0-9+/]{43}$")
    previous_fingerprint: str | None = Field(default=None, pattern=r"^SHA256:[a-zA-Z0-9+/]{43}$")

    @model_validator(mode="after")
    def confirm_previous(self) -> "SSHHostKeyTrustRequest":
        if (self.action == "replace") != bool(self.previous_fingerprint):
            raise ValueError("Only a replacement requires the previous fingerprint.")
        return self


class SSHKeyGenerateRequest(BaseModel):
    name: str

    @field_validator("name")
    @classmethod
    def sanitize_name(cls, value: str) -> str:
        cleaned = value.strip()
        return cleaned[:128] if cleaned else ""

    @model_validator(mode="after")
    def validate_name(self) -> "SSHKeyGenerateRequest":
        if not self.name:
            raise ValueError("A key name is required.")
        return self


class SystemSetupBootstrapRequest(_SetupStepRequest):
    # Trust follows the saved system, not the optional source of sudo commands.
    system_id: str | None = Field(default=None, max_length=128)
    platform: Literal["core", "scale", "linux", "quantastor", "esxi", "ipmi"] = "core"
    host: str
    port: int = 22
    bootstrap_user: str
    bootstrap_password: str | None = None
    bootstrap_sudo_password: str | None = None
    bootstrap_key_path: str | None = None
    bootstrap_strict_host_key_checking: bool = True
    timeout_seconds: int = 15
    service_user: str = "jbodmap"
    service_shell: str = "/bin/sh"
    service_key_source: Literal["external", "managed"] | None = None
    service_key_name: str | None = None
    service_key_path: str | None = None
    service_public_key: str | None = None
    # TrueNAS CORE only: home for a service account bootstrap has to create.
    # The bootstrap service validates it before connecting (#947).
    service_home: str | None = None
    remove_other_sudo_grants: bool = Field(default=False, strict=True)
    install_sudo_rules: bool = True
    # Off by default: identify LEDs and disk inventory actuation are separate
    # from the read commands installed by the normal bootstrap.
    allow_write_commands: bool = False
    sudo_commands: list[str] = Field(default_factory=list)
    # Saved-system handle used when the editor still shows redacted command placeholders;
    # the server resolves the saved `sudo ...` lines instead of the platform defaults.
    ssh_commands_source_system_id: str | None = None

    @field_validator(
        "host",
        "bootstrap_user",
        "bootstrap_key_path",
        "service_shell",
        "service_key_name",
        "service_key_path",
        "service_public_key",
        "service_home",
        "ssh_commands_source_system_id",
    )
    @classmethod
    def sanitize_bootstrap_text_fields(cls, value: str | None) -> str | None:
        return trim_optional_text(value, max_length=4096)

    @field_validator("service_user")
    @classmethod
    def validate_service_user(cls, value: str) -> str:
        if not value:
            raise ValueError("A target service-account user is required.")
        return validate_posix_service_user(value)

    @field_validator("bootstrap_password", "bootstrap_sudo_password")
    @classmethod
    def sanitize_bootstrap_secret_fields(cls, value: str | None) -> str | None:
        return preserve_optional_secret(value, max_length=4096)

    @field_validator("sudo_commands")
    @classmethod
    def sanitize_bootstrap_command_list(cls, value: list[str]) -> list[str]:
        cleaned_items: list[str] = []
        for item in value:
            cleaned = str(item).strip()
            if cleaned:
                cleaned_items.append(cleaned[:1024])
        return cleaned_items

    @field_validator("port")
    @classmethod
    def clamp_port(cls, value: int) -> int:
        return max(1, min(int(value), 65535))

    @field_validator("timeout_seconds")
    @classmethod
    def clamp_timeout(cls, value: int) -> int:
        return max(1, min(int(value), 300))

    @model_validator(mode="after")
    def validate_bootstrap_requirements(self) -> "SystemSetupBootstrapRequest":
        if not self.host:
            raise ValueError("A bootstrap host is required.")
        if not self.bootstrap_user:
            raise ValueError("A one-time bootstrap username is required.")
        if not self.bootstrap_password and not self.bootstrap_key_path:
            raise ValueError("Provide either a bootstrap password or a bootstrap key path.")
        if not self.service_user:
            raise ValueError("A target service-account user is required.")
        if not self.service_key_name and not self.service_key_path and not self.service_public_key:
            raise ValueError("Select or provide the SSH key that should be installed for the service account.")
        return self


class ESXiHostPrepInstallRequest(_SetupStepRequest):
    host: str
    port: int = 22
    user: str
    key_path: str | None = None
    password: str | None = None
    strict_host_key_checking: bool = True
    timeout_seconds: int = 15
    upload_token: str

    @field_validator("system_id", "host", "user", "key_path")
    @classmethod
    def sanitize_text_fields(cls, value: str | None) -> str | None:
        return trim_optional_text(value, max_length=4096)

    @field_validator("upload_token")
    @classmethod
    def validate_upload_token(cls, value: str) -> str:
        if not value:
            raise ValueError("Choose a staged ESXi package before installing it.")
        return validate_esxi_package_token(value)

    @field_validator("password")
    @classmethod
    def sanitize_secret_field(cls, value: str | None) -> str | None:
        return preserve_optional_secret(value, max_length=4096)

    @field_validator("port")
    @classmethod
    def clamp_port(cls, value: int) -> int:
        return max(1, min(int(value), 65535))

    @field_validator("timeout_seconds")
    @classmethod
    def clamp_timeout(cls, value: int) -> int:
        return max(1, min(int(value), 300))

    @model_validator(mode="after")
    def validate_requirements(self) -> "ESXiHostPrepInstallRequest":
        if not self.host:
            raise ValueError("An ESXi SSH host is required.")
        if not self.user:
            raise ValueError("An ESXi SSH user is required.")
        if not self.password and not self.key_path:
            raise ValueError("Provide either an ESXi SSH password or key path.")
        if not self.upload_token:
            raise ValueError("Choose a staged ESXi package before installing it.")
        return self


class SystemSetupSudoPreviewRequest(BaseModel):
    platform: Literal["core", "scale", "linux", "quantastor", "esxi", "ipmi"] = "core"
    service_user: str = "jbodmap"
    install_sudo_rules: bool = True
    allow_write_commands: bool = False
    sudo_commands: list[str] = Field(default_factory=list)
    ssh_commands_source_system_id: str | None = None

    @field_validator("service_user")
    @classmethod
    def sanitize_service_user(cls, value: str | None) -> str:
        if value is None or value == "":
            return "jbodmap"
        return validate_posix_service_user(value)

    @field_validator("ssh_commands_source_system_id")
    @classmethod
    def sanitize_source_system_id(cls, value: str | None) -> str | None:
        return trim_optional_text(value, max_length=1024)

    @field_validator("sudo_commands")
    @classmethod
    def sanitize_preview_command_list(cls, value: list[str]) -> list[str]:
        cleaned_items: list[str] = []
        for item in value:
            cleaned = str(item).strip()
            if cleaned:
                cleaned_items.append(cleaned[:1024])
        return cleaned_items
