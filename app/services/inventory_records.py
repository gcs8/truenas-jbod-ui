"""Inventory correlation records and disk capacity and identity helpers."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from app.config import normalize_value_text
from app.models.domain import EnclosureOption, EnclosureProfileView, ManualMapping, SlotView
from app.services.parsers import normalize_gptid, normalize_hex_identifier, normalize_text, shift_hex_identifier

SERIAL_LUNID_IDENTIFIER_REGEX = re.compile(r"^\{\$?serial_lunid\}\$?(?P<identifier>.+)$", re.IGNORECASE)


def parse_size_to_bytes(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = normalize_value_text(value)
    if not text:
        return None
    match = re.match(r"^(?P<number>\d+(?:\.\d+)?)\s*(?P<unit>[KMGTPE]?)(?P<binary>i)?B?$", text, re.IGNORECASE)
    if not match:
        return None
    number = float(match.group("number"))
    unit = match.group("unit").upper()
    power = {"": 0, "K": 1, "M": 2, "G": 3, "T": 4, "P": 5, "E": 6}[unit]
    # KiB/MiB/GiB are binary units (1024^n); KB/MB/GB stay decimal. ESXi and
    # StorCLI both report binary-suffixed sizes.
    base = 1024 if match.group("binary") else 1000
    return int(number * (base ** power))


def _read_capacity_bytes(value: Any) -> int | None:
    """Accept a capacity reading, never a substring of an SES descriptor."""
    if type(value) is int:
        return value if value > 0 else None
    if not isinstance(value, str) or len(value) > 64:
        return None
    text = value.strip()
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?\s*(?:[KMGTPE](?:iB|B)?|B)?", text, re.IGNORECASE):
        return None
    size_bytes = parse_size_to_bytes(text)
    return size_bytes if size_bytes is not None and size_bytes > 0 else None


def build_lunid_alias_tiers(value: str | None, platform: str) -> tuple[str | None, set[str]]:
    """Split lunid aliases into the exact identity and its shifted neighbors."""
    exact = normalize_hex_identifier(value)
    if exact == "0":
        return None, set()  # All zeros names no disk, and neither do its neighbors.

    # CORE shelves have mostly matched on exact lunid or +1 shifted SAS hints.
    # On the user's SCALE host, the rear SSD enclosure exposes AES SAS addresses
    # that can differ from disk.query lunids by up to two hex counts, so we keep
    # the match window intentionally small but a little wider there.
    deltas = (1,) if platform not in {"scale", "quantastor"} else (-2, -1, 1, 2)
    shifted: set[str] = set()
    for delta in deltas:
        candidate = shift_hex_identifier(value, delta)
        if candidate and candidate != exact:
            shifted.add(candidate)
    return exact, shifted


def build_lunid_aliases(value: str | None, platform: str) -> set[str]:
    exact, shifted = build_lunid_alias_tiers(value, platform)
    aliases = set(shifted)
    if exact:
        aliases.add(exact)
    return aliases


def lunid_alias_tier_sets(value: str | None, platform: str) -> tuple[set[str], set[str]]:
    exact, shifted = build_lunid_alias_tiers(value, platform)
    return ({exact} if exact else set()), shifted


def resolve_persistent_id(*candidates: str | None) -> tuple[str | None, str | None]:
    fallback_value: str | None = None
    fallback_label: str | None = None
    for candidate in candidates:
        value = normalize_text(candidate)
        if not value:
            continue

        lowered = value.lower()
        leaf = value.rsplit("/", 1)[-1]
        leaf_lowered = leaf.lower()

        if "/dev/disk/by-partuuid/" in lowered:
            return leaf, "PARTUUID"
        if "/dev/disk/by-id/" in lowered:
            if leaf_lowered.startswith("wwn-"):
                return leaf, "WWN"
            return leaf, "Disk ID"
        if lowered.startswith("gptid/") or "/gptid/" in lowered:
            return normalize_gptid(value) or value, "GPTID"
        if leaf_lowered.startswith("wwn-"):
            return leaf, "WWN"
        if leaf_lowered.startswith("eui."):
            return leaf, "EUI64"

        if fallback_value is None:
            serial_lunid_match = SERIAL_LUNID_IDENTIFIER_REGEX.match(value)
            if serial_lunid_match:
                fallback_value = re.sub(r"\s+", "", serial_lunid_match.group("identifier").strip())
                fallback_label = "Serial/LUN ID"
            else:
                fallback_value = value
                fallback_label = None

    return fallback_value, fallback_label


@dataclass(slots=True)
class DiskRecord:
    raw: dict[str, Any]
    device_name: str | None
    path_device_name: str | None
    multipath_name: str | None
    multipath_member: str | None
    serial: str | None
    model: str | None
    size_bytes: int | None
    identifier: str | None
    health: str | None
    pool_name: str | None
    lunid: str | None
    bus: str | None
    temperature_c: int | None
    last_smart_test_type: str | None
    last_smart_test_status: str | None
    last_smart_test_lifetime_hours: int | None
    logical_block_size: int | None
    physical_block_size: int | None
    enclosure_id: str | None
    slot: int | None
    smart_devices: list[str]
    lookup_keys: set[str]


@dataclass(slots=True)
class _QuantastorCliDiskHints:
    # Original representatives and sticky payload ambiguity, normalized once.
    # Batch aggregates retain counts and ordinal sums, never ordinal postings.
    groups: list[tuple[dict[str, Any], bool]] = field(default_factory=list)
    identities: list[dict[str, set[str]]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class QuantaStorEnclosureOptionsRead:
    """QuantaStor enclosure choices, with the count left out at the bound."""

    options: list[EnclosureOption]
    read_count: int
    omitted_count: int
    limit: int

    @property
    def incomplete(self) -> bool:
        return self.omitted_count > 0


@dataclass(frozen=True, slots=True)
class DiskResolution:
    disk: DiskRecord | None
    source: str
    stale_manual_mapping: bool = False


_CorrelationResult = tuple[
    list[SlotView],
    list[EnclosureOption],
    dict[str, Any],
    list[list[int | None]],
    int,
    int,
]


@dataclass(slots=True)
class _LayoutFrame:
    available_enclosures: list[EnclosureOption]
    selected_option: EnclosureOption | None
    selected_profile: EnclosureProfileView | None
    selected_meta: dict[str, Any]
    layout_rows: list[list[int | None]]
    layout_slot_count: int
    layout_columns: int
    slot_positions: dict[int, tuple[int, int]]
    allow_legacy_mapping_fallback: bool
    loaded_mappings: Mapping[str, ManualMapping]

    def actual_slot_ids(self) -> list[int]:
        """Return rendered physical slot ids in ascending order."""
        if self.slot_positions:
            return sorted(self.slot_positions)
        return list(range(self.layout_slot_count))

    def exclusive_slot_bound(self) -> int:
        """Return the exclusive upper bound for bounded source candidates."""
        return max(self.actual_slot_ids(), default=-1) + 1

    def result(
        self,
        slot_views: list[SlotView],
        *,
        selected_meta: dict[str, Any] | None = None,
        layout_slot_count: int | None = None,
    ) -> _CorrelationResult:
        return (
            slot_views,
            self.available_enclosures,
            self.selected_meta if selected_meta is None else selected_meta,
            self.layout_rows,
            self.layout_slot_count if layout_slot_count is None else layout_slot_count,
            self.layout_columns,
        )
