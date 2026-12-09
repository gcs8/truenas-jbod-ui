"""Bounded typed decoding of the Linux SAS transport class survey."""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from app.services.core_expander_counters import SYSFS_COUNTER_ATTRIBUTES

MAX_TRANSPORT_BYTES = 2 * 1024 * 1024
MAX_TRANSPORT_ROWS = 4096
KINDS = frozenset({"sas_host", "scsi_host", "sas_expander", "sas_port", "sas_phy", "sas_device", "sas_end_device"})
NAME_PATTERNS = {
    "sas_host": r"host[0-9]+",
    "scsi_host": r"host[0-9]+",
    "sas_expander": r"expander-[0-9]+:[0-9]+",
    "sas_port": r"port-[0-9]+(?::[0-9]+){1,2}",
    "sas_phy": r"phy-[0-9]+(?::[0-9]+){1,2}",
    "sas_device": r"(?:expander|end_device)-[0-9]+(?::[0-9]+){1,2}",
    "sas_end_device": r"end_device-[0-9]+(?::[0-9]+){1,2}",
}
_COMPILED_NAME_PATTERNS = {kind: re.compile(pattern) for kind, pattern in NAME_PATTERNS.items()}
_ADDRESS_RE = re.compile(r"(?:0x)?[0-9a-fA-F]{16}")
_RATE_RE = re.compile(r"[0-9]{1,2}(?:\.[0-9]{1,3})? Gbit")
_PATH_RE = re.compile(r"/[A-Za-z0-9_./:+-]+")
_ATTR_KEY_RE = re.compile(r"[a-z_]{1,64}")
_LINK_KEY_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}")
_ROW_KEYS = frozenset({"kind", "name", "path", "attrs", "links"})
_BAD_UNICODE_CATEGORIES = frozenset({"Cc", "Cf", "Cs"})
_UNREAD_ATTR_VALUES = frozenset({"unknown", "invalid argument"})


@dataclass(frozen=True)
class SasTransportRow:
    kind: str
    name: str
    path: str
    attrs: dict[str, str | None]
    links: dict[str, str]
    sas_address: str | None = None
    enclosure_identifier: str | None = None
    bay_identifier: int | None = None
    phy: int | None = None
    num_phys: int | None = None
    negotiated_rate_gbps: float | None = None
    maximum_rate_gbps: float | None = None
    counters: dict[str, int | None] = field(default_factory=dict)
    not_read: tuple[str, ...] = ()
    minimum_rate_gbps: float | None = None
    owner_path: str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "owner_path", self.path.rsplit("/", 1)[0])


@dataclass(frozen=True)
class SasTransportData:
    rows: tuple[SasTransportRow, ...] = ()
    complete: bool = False
    reason: str | None = "not_read"

    def of_kind(self, kind: str) -> list[SasTransportRow]:
        return [row for row in self.rows if row.kind == kind]


def transport_matches_selected_blocks(data: SasTransportData, blocks: list[str]) -> bool:
    """Admit a no-SES view only when all its disk routes can be retained.

    A host-wide HBA census is not evidence for the selected view. Require
    unique primary block bindings and an explicit nested port chain to a host;
    mixed or unjoined views keep their existing platform-storage routes.
    """
    if not data.complete or not blocks or any(not block for block in blocks) or len(set(blocks)) != len(blocks):
        return False
    admitted = {row.path for row in data.of_kind("sas_host")}
    ports = {row.path: row for row in data.of_kind("sas_port")}

    def attached(row: SasTransportRow) -> bool:
        port = ports.get(row.owner_path)
        return port is not None and port.owner_path in admitted and port.links.get(row.name) == row.path

    # Parents precede nested children. Only controllers and expanders can own
    # downstream ports, matching the projection's ancestry admission.
    for row in sorted(data.of_kind("sas_expander"), key=lambda row: len(row.path)):
        if attached(row):
            admitted.add(row.path)
    ends = data.of_kind("sas_end_device")
    claims = Counter(block for row in ends for block in row.links)
    matched = {block for row in ends if attached(row) for block in row.links}
    return all(claims[block] == 1 and block in matched for block in blocks)


def _integer(value: str | None, maximum: int) -> int | None:
    if value is None or not value or len(value) > 10 or not (value.isascii() and value.isdigit()):
        return None
    number = int(value)
    return number if number <= maximum else None


def _address(value: str | None) -> str | None:
    if value is None or _ADDRESS_RE.fullmatch(value) is None:
        return None
    value = value.lower().removeprefix("0x")
    return value if int(value, 16) else None


def _rate(value: str | None) -> float | None:
    if value is None or _RATE_RE.fullmatch(value) is None:
        return None
    result = float(value[:-5])
    return result if 0 < result <= 100 else None


def _path(value: Any) -> bool:
    return (
        type(value) is str
        and len(value) <= 4096
        and value.startswith("/sys/devices/")
        and _PATH_RE.fullmatch(value) is not None
        and "//" not in value
        and "/./" not in value
        and "/../" not in value
        and not value.endswith(("/", "/.", "/.."))
    )


def _has_control_or_format_char(item: str) -> bool:
    if item.isascii():
        return not item.isprintable()
    return any(unicodedata.category(c) in _BAD_UNICODE_CATEGORIES for c in item)


def _row(value: Any) -> SasTransportRow:
    if type(value) is not dict or len(value) != 5 or value.keys() != _ROW_KEYS:
        raise ValueError("row_shape")
    kind = value["kind"]
    name = value["name"]
    path = value["path"]
    if type(kind) is not str or kind not in KINDS:
        raise ValueError("row_kind")
    if type(name) is not str or len(name) > 128 or _COMPILED_NAME_PATTERNS[kind].fullmatch(name) is None:
        raise ValueError("row_name")
    if not _path(path) or path.rsplit("/", 1)[-1] != name:
        raise ValueError("row_path")
    attrs, links = value["attrs"], value["links"]
    if type(attrs) is not dict or len(attrs) > 32 or type(links) is not dict or len(links) > 2048:
        raise ValueError("row_fields")
    # A bad firmware string is one unread field, not a failed topology census.
    # Preserve structural/type refusal above and do not mutate the source row.
    cleaned_attrs: dict[str, str | None] = {}
    for key, item in attrs.items():
        if type(key) is not str or _ATTR_KEY_RE.fullmatch(key) is None:
            raise ValueError("row_attributes")
        if item is not None:
            if type(item) is not str or len(item) > 512:
                raise ValueError("row_attributes")
            cleaned_attrs[key] = None if _has_control_or_format_char(item) else item
        else:
            cleaned_attrs[key] = None
    attrs = cleaned_attrs
    for key, item in links.items():
        if type(key) is not str or _LINK_KEY_RE.fullmatch(key) is None or not _path(item):
            raise ValueError("row_links")
    phy_id = _integer(attrs.get("phy_identifier"), 255)
    bay_id = _integer(attrs.get("bay_identifier"), 65535)
    num_phys = _integer(attrs.get("num_phys"), 256)
    counters = (
        {target: _integer(attrs.get(source), 0xFFFFFFFF) for source, target in SYSFS_COUNTER_ATTRIBUTES.items()}
        if kind == "sas_phy"
        else {}
    )
    rate = _rate(attrs.get("negotiated_linkrate"))
    maximum = _rate(attrs.get("maximum_linkrate"))
    not_read = [key for key, item in attrs.items() if item is None or item.lower() in _UNREAD_ATTR_VALUES]
    if phy_id is None and "phy_identifier" in attrs:
        not_read.append("phy_identifier")
    if bay_id is None and "bay_identifier" in attrs:
        not_read.append("bay_identifier")
    if num_phys is None and "num_phys" in attrs:
        not_read.append("num_phys")
    if counters:
        not_read.extend(key for key, item in counters.items() if item is None)
    if kind == "sas_phy":
        if rate is None:
            not_read.append("negotiated_linkrate")
        if maximum is None:
            not_read.append("maximum_linkrate")
    return SasTransportRow(
        kind,
        name,
        path,
        attrs,
        links,
        _address(attrs.get("sas_address") or attrs.get("host_sas_address")),
        _address(attrs.get("enclosure_identifier")),
        bay_id,
        phy_id,
        num_phys,
        rate,
        maximum,
        counters,
        tuple(sorted(set(not_read))) if not_read else (),
        _rate(attrs.get("minimum_linkrate")),
    )


def parse_sas_transport(output: str) -> SasTransportData:
    """Reject incomplete/malformed censuses as a whole; field reads stay nullable."""
    if not output:
        return SasTransportData()
    if len(output) > MAX_TRANSPORT_BYTES or len(output.encode("utf-8")) > MAX_TRANSPORT_BYTES:
        return SasTransportData(reason="byte_budget")
    try:
        payload = json.loads(output)
        if not isinstance(payload, dict) or type(payload.get("version")) is not int or payload["version"] != 1:
            raise ValueError("version")
        if payload.get("complete") is not True:
            return SasTransportData(reason="incomplete_survey")
        rows = payload.get("rows")
        if not isinstance(rows, list) or len(rows) > MAX_TRANSPORT_ROWS:
            raise ValueError("row_budget")
        decoded = tuple(_row(row) for row in rows)
        identities = [(row.kind, row.name) for row in decoded]
        if len(set(identities)) != len(identities):
            raise ValueError("duplicate_identity")
        return SasTransportData(decoded, True, None)
    except (ValueError, TypeError, RecursionError):
        return SasTransportData(reason="invalid_survey")
