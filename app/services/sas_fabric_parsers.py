from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Mapping
from typing import Any

from app.services.parsers import canonicalize_ssh_command, normalize_text
from app.services.sas_diagnostics import (
    finalize_mpr_event_summary,
    make_decoded_event_record,
    new_mpr_event_summary,
    record_mpr_event_summary,
)
from app.services.sas_diagnostics.decoder import (
    MAX_DIAGNOSTIC_NUMERIC_TOKEN_LENGTH,
    MAX_DIAGNOSTIC_TEXT_LENGTH,
    bound_diagnostic_value,
)


CORE_MPRUTIL_UNIT_SUBCOMMANDS = ("adapter", "devices", "enclosures", "expanders", "iocfacts")


def parse_mpr_adapter_summary(text: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for line in text.splitlines():
        if not line.strip().startswith("/dev/"):
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        # Only the whole field `/dev/mpr<unit>` names an adapter; text before
        # or after the name leaves the row without a unit (#1316).
        device = _MPR_ADAPTER_DEVICE.fullmatch(parts[0])
        rows.append(
            {
                "device": parts[0],
                "unit": device.group("unit") if device else None,
                "chip": parts[1],
                "board": " ".join(parts[2:-1]),
                "firmware": parts[-1],
            }
        )
    return rows


def parse_mpr_adapter_detail(text: str) -> dict[str, Any]:
    detail: dict[str, Any] = {"phy_rows": []}
    malformed_phy_rows = 0
    discovering_phys: list[int] = []
    # mprutil prints PHY i at position i, a discovery line holding its own.
    out_of_order_phy_rows = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped == "Discovery still in progress":
            # mprutil prints this in place of the row of a PHY still being
            # discovered and goes on; it holds that PHY's place, adds no row.
            discovering_phys.append(len(detail["phy_rows"]) + len(discovering_phys))
            continue
        if stripped.endswith("Adapter:"):
            detail["name"] = stripped.removesuffix(" Adapter:")
            continue
        if ":" in stripped and not re.match(r"^\d+\s+", stripped):
            key, value = stripped.split(":", 1)
            detail[re.sub(r"[^a-z0-9]+", "_", key.strip().lower()).strip("_")] = value.strip()
            continue
        if re.match(r"^\d+\s+", stripped):
            parts = stripped.split()
            # The length bound keeps int() off an unbounded digit run.
            if len(parts[0]) > 6 or int(parts[0]) != len(detail["phy_rows"]) + len(discovering_phys):
                out_of_order_phy_rows += 1
            unattached = _MPR_UNATTACHED_ADAPTER_PHY.match(stripped)
            if unattached:
                # mprutil leaves both handles and the speed blank for a PHY
                # with nothing attached; the row is still part of the table.
                detail["phy_rows"].append(
                    {
                        "phy": parts[0],
                        "controller_handle": None,
                        "device_handle": None,
                        "disabled": parts[1],
                        "speed": None,
                        "min": parts[2],
                        "max": parts[3],
                        "device": " ".join(parts[4:]),
                    }
                )
            elif len(parts) >= 8:
                detail["phy_rows"].append(
                    {
                        "phy": parts[0],
                        "controller_handle": parts[1],
                        "device_handle": parts[2],
                        "disabled": parts[3],
                        "speed": parts[4],
                        "min": parts[5],
                        "max": parts[6],
                        "device": " ".join(parts[7:]),
                    }
                )
            else:
                malformed_phy_rows += 1
    rows = detail["phy_rows"]
    # Counts come only from a PHY table that was read whole. No table, a
    # malformed row, or a PHY number that is not its printed position (0 to
    # n-1 in order, as mprutil lists them: a repeat, a gap or a reordering)
    # leaves both counts unknown. A PHY still in discovery fills only its own
    # position; printed rows are counted.
    if (rows or discovering_phys) and not malformed_phy_rows and not out_of_order_phy_rows:
        detail["phy_count"] = len(rows)
        detail["linked_phy_count"] = sum(
            1 for row in rows if row.get("device_handle") and row.get("device") and row.get("device") != "No Device"
        )
        detail["phy_table"] = "read"
    else:
        detail["phy_count"] = None
        detail["linked_phy_count"] = None
        # No table at all is "absent" (as before); rows that were seen but
        # did not form a whole table are "rejected": not read, not zero.
        detail["phy_table"] = "rejected" if rows or malformed_phy_rows else "absent"
    return detail


_MPR_PHY_SPEED = r"(?:[\d.]+|\?\?\?|Unk)"
_MPR_UNATTACHED_ADAPTER_PHY = re.compile(rf"^\d+\s+[YN]\s+{_MPR_PHY_SPEED}\s+{_MPR_PHY_SPEED}\s+\S.*$")


def parse_mpr_devices(text: str) -> list[dict[str, str | None]]:
    return parse_mpr_device_list(text)[0]


# Every device type mprutil's get_device_type() prints, each two words.
MPR_DEVICE_TYPES = frozenset(
    {
        "SEP Target",
        "ATAPI Target",
        "SAS Target",
        "STP Target",
        "SMP Target",
        "SATA Target",
        "SAS Initiator",
        "SATA Initiator",
        "No Device",
        "Unknown Device",
    }
)


# mprutil's `show devices` heading, which names the four columns after the
# device type: `Speed Enc  Slot  Wdt`.
_MPR_DEVICES_HEADING = re.compile(r"^\s*B_*T?\s+SAS Address\s+Handle\s+Parent\s+Device\s+Speed\s+Enc\s+Slot\s+Wdt\s*$")
# A negotiated rate as a number (mprutil prints `1.5`, `3.0`, `6.0`, `12`; any
# digits with an optional fraction are read, as before), and the same or the
# `Unk` or `???` it prints for a rate it has no name for.
_MPR_DEVICE_RATE = re.compile(r"\d+(?:\.\d+)?")
_MPR_DEVICE_SPEED = re.compile(r"\d+(?:\.\d+)?|Unk|\?\?\?")
# Fixed-column prefixes for FreeBSD `usr.sbin/mpsutil/mps_show.c` `show_devices()`:
#   printf("%-10s", bt);  # "       " or "%02d   %02d" (touches SAS Address when len >= 10)
#   printf("%-17s", sas); printf("%-8s", handle); printf("%-10s", parent);
#   printf("%-14s%-6s%-5s%-6s%d\n", type, speed, enchandle, slot, width);
_MPR_FIXED_PREFIX_BLANK = re.compile(r"^\s*([0-9a-fA-F]{16}) ")
_MPR_FIXED_PREFIX_BT = re.compile(r"^\s*(\d+)\s+(\d+)\s+([0-9a-fA-F]{16}) ")
_MPR_FIXED_PREFIX_TOUCHING = re.compile(r"^([0-9]{2,5})   ([0-9]{2,5})([0-9a-fA-F]{16}) ")
_MPR_TOUCHING_SAS_ROW = re.compile(r"^\s*\d+\s+\d+[0-9a-fA-F]{16}(?:\s|$)")
_MPR_HEX4 = re.compile(r"[0-9a-fA-F]{4}")
_MPR_FIXED_SPEED = re.compile(r"(?:[0-9]+(?:\.[0-9]+)?|Unk|\?\?\?) +")
_MPR_FIXED_SLOT = re.compile(r"[0-9]+ +")
_MPR_FIXED_WIDTH = re.compile(r"[0-9]+\s*")


def _parse_mpr_fixed_device_row(line: str) -> dict[str, str | None] | None:
    """Parse one fixed-column `mprutil show devices` row by its printed column offsets.

    Accepts exact `mps_show.c` column positions only: blank Speed (`""`),
    blank Enc+Slot together (`EnclosureHandle == 0`), 14-char Device types
    (`SATA Initiator`, `Unknown Device`) touching Speed, and wide `B____T`
    touching SAS Address. Never shifts a column into its neighbour's place.
    """
    bus: str | None = None
    target: str | None = None
    if match := _MPR_FIXED_PREFIX_BLANK.match(line):
        sas_pos = match.start(1)
    elif match := _MPR_FIXED_PREFIX_BT.match(line):
        bus, target, sas_pos = match.group(1), match.group(2), match.start(3)
    elif match := _MPR_FIXED_PREFIX_TOUCHING.match(line):
        bus, target, sas_pos = match.group(1), match.group(2), match.start(3)
        if len(bus) + 3 + len(target) < 10 or int(bus, 10) > 65534 or int(target, 10) > 65534:
            return None
    else:
        return None
    if len(line) < sas_pos + 67:
        return None
    sas = line[sas_pos : sas_pos + 16]
    handle_field = line[sas_pos + 17 : sas_pos + 25]
    parent_field = line[sas_pos + 25 : sas_pos + 35]
    device_field = line[sas_pos + 35 : sas_pos + 49]
    speed_field = line[sas_pos + 49 : sas_pos + 55]
    enc_field = line[sas_pos + 55 : sas_pos + 60]
    slot_field = line[sas_pos + 60 : sas_pos + 66]
    width_field = line[sas_pos + 66 :]

    handle = handle_field[:4]
    parent = parent_field[:4]
    if (
        handle_field[4:] != "    "
        or parent_field[4:] != "      "
        or not _MPR_HEX4.fullmatch(handle)
        or not _MPR_HEX4.fullmatch(parent)
    ):
        return None
    if device_field.startswith(" "):
        return None
    device = device_field.rstrip(" ")
    if device not in MPR_DEVICE_TYPES:
        return None
    if speed_field == "      ":
        speed: str | None = None
    elif _MPR_FIXED_SPEED.fullmatch(speed_field):
        speed = speed_field.rstrip(" ")
    else:
        return None
    if enc_field == "     " and slot_field == "      ":
        enclosure_handle: str | None = None
        slot: str | None = None
    elif (
        enc_field[4:] == " "
        and _MPR_HEX4.fullmatch(enc_field[:4])
        and _MPR_FIXED_SLOT.fullmatch(slot_field)
    ):
        enclosure_handle = enc_field[:4]
        slot = slot_field.rstrip(" ")
    else:
        return None
    if not _MPR_FIXED_WIDTH.fullmatch(width_field):
        return None
    return {
        "sas_address": sas,
        "handle": handle,
        "parent": parent,
        "device": device,
        "device_type": device,
        "speed": speed,
        "enclosure_handle": enclosure_handle,
        "slot": slot,
        "bus": bus,
        "target": target,
    }


def parse_mpr_device_list(text: str) -> tuple[list[dict[str, str | None]], int]:
    """The device rows of a `show devices` reply and how many rows were not understood.

    A line carrying a SAS address is a device row. One whose device type is
    not one mprutil prints, or whose columns cannot be read, is counted as
    not understood, so the list is not read whole. Other text (a notice, the
    heading) is not a device row.
    """
    rows: list[dict[str, str | None]] = []
    rejected = 0
    printed_heading = any(_MPR_DEVICES_HEADING.match(line) for line in text.splitlines())
    for line in text.splitlines():
        if printed_heading:
            fixed = _parse_mpr_fixed_device_row(line)
            if fixed is not None:
                rows.append(fixed)
                continue
        stripped = line.strip()
        parts = stripped.split()
        sas_index = next((index for index, part in enumerate(parts) if re.fullmatch(r"[0-9a-fA-F]{16}", part)), None)
        if sas_index is None:
            if printed_heading and _MPR_TOUCHING_SAS_ROW.match(line):
                rejected += 1
            continue
        if len(parts) <= sas_index + 6:
            rejected += 1
            continue
        bus = parts[0] if sas_index >= 2 and re.fullmatch(r"\d+", parts[0]) else None
        target = parts[1] if sas_index >= 2 and re.fullmatch(r"\d+", parts[1]) else None
        device_words: list[str] = []
        index = sas_index + 3
        # The speed column ends the device column: a number, or the `Unk` or
        # `???` mprutil prints for a rate it has no name for.
        while index < len(parts) and not re.fullmatch(r"\d+(?:\.\d+)?|\?\?\?|Unk", parts[index]):
            device_words.append(parts[index])
            index += 1
        # The device column starts with its type; a provider may name the disk
        # after it. Under mprutil's heading a row then ends with exactly four
        # columns: speed, enclosure handle, slot and width, so a row missing
        # one is not understood, never shifted (a four-digit slot is not read
        # as the enclosure handle). Bare rows without the heading may omit the
        # width, so their layout cannot show a missing column; their speed
        # must be a printed number, as before, never `Unk` or `???`, and a
        # three-column bare row whose speed is a four-digit whole number reads
        # equally as handle, slot and width with the speed missing, so it is
        # refused rather than guessed.
        trailing = parts[index:]
        if (
            len(trailing) not in ((4,) if printed_heading else (3, 4))
            or (not printed_heading and len(trailing) == 3 and re.fullmatch(r"\d{4}", trailing[0]))
            or " ".join(device_words[:2]) not in MPR_DEVICE_TYPES
            or not (_MPR_DEVICE_SPEED if printed_heading else _MPR_DEVICE_RATE).fullmatch(trailing[0])
            or not re.fullmatch(r"[0-9a-fA-F]{4}", trailing[1])
            or not re.fullmatch(r"\d+", trailing[2])
            or (len(trailing) == 4 and not re.fullmatch(r"\d+", trailing[3]))
        ):
            rejected += 1
            continue
        rows.append(
            {
                "sas_address": parts[sas_index],
                "handle": parts[sas_index + 1],
                "parent": parts[sas_index + 2],
                "device": " ".join(device_words),
                # The first two words are mprutil's closed device-type
                # grammar. Keep them separately without changing the reported
                # device text, including an optional destination name.
                "device_type": " ".join(device_words[:2]),
                "speed": parts[index],
                "enclosure_handle": parts[index + 1],
                "slot": parts[index + 2],
                "bus": bus,
                "target": target,
            }
        )
    return rows, rejected


def parse_mpr_enclosures(text: str) -> list[dict[str, str | None]]:
    rows: list[dict[str, str | None]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not re.match(r"^\d+\s+[0-9a-fA-F]{8,}", stripped):
            continue
        parts = stripped.split()
        # mprutil prints the SEP handle as blanks for an enclosure that is not
        # an SES device; only those printed columns make a one-handle row.
        sep_handle = parts[2] if len(parts) >= 5 and re.fullmatch(r"[0-9a-fA-F]{4}", parts[3]) else None
        handles = 2 if sep_handle else 1
        if not sep_handle and not _MPR_ENCLOSURE_BLANK_SEP.match(line):
            continue
        rows.append(
            {
                "slots": parts[0],
                "logical_id": parts[1],
                "sep_handle": sep_handle,
                "enc_handle": parts[1 + handles],
                "type": " ".join(parts[2 + handles:]),
            }
        )
    return rows


# "  %.2d    %08x%08x    %s       %04x     %s" with a four-blank SEP column.
_MPR_ENCLOSURE_BLANK_SEP = re.compile(r"^\s*\d+ {4}[0-9a-fA-F]{16} {15}[0-9a-fA-F]{4} {5}\S")


def _skip_whitespace(line: str, index: int) -> int:
    while index < len(line) and line[index].isspace():
        index += 1
    return index


def _skip_rate_characters(line: str, index: int) -> int:
    while index < len(line) and (line[index] == "." or line[index].isdecimal()):
        index += 1
    return index


_MPR_PHY_UNKNOWN_RATES = ("???", "Unk")


def _mpr_phy_rate_end(line: str, index: int) -> int | None:
    """End of a `[\\d.]+`, `???`, or `Unk` field at `index` that whitespace follows."""

    end = _skip_rate_characters(line, index)
    if end == index:
        for token in _MPR_PHY_UNKNOWN_RATES:
            if line.startswith(token, index):
                end = index + len(token)
                break
    return end if index < end < len(line) and line[end].isspace() else None


def _mpr_phy_max_and_device(line: str, index: int) -> tuple[str, str] | None:
    """`<max> <device>` from `index`; the device is the rest of the line."""

    max_end = _mpr_phy_rate_end(line, index)
    # At least one separator and one more character, which may be whitespace.
    if max_end is None or len(line) - max_end < 2:
        return None
    return line[index:max_end], line[max_end:].strip()


def _mpr_phy_min_max_and_device(line: str, index: int) -> tuple[str, str, str] | None:
    min_end = _mpr_phy_rate_end(line, index)
    if min_end is None:
        return None
    rest = _mpr_phy_max_and_device(line, _skip_whitespace(line, min_end))
    return None if rest is None else (line[index:min_end], *rest)


def _match_mpr_expander_phy_line(line: str) -> dict[str, str | None] | None:
    """Read one `mprutil show expanders` PHY row with work linear in the line.

    Same result as the pattern
    `^\\s*(\\d+)\\s+(?:(\\d+)\\s+([0-9a-fA-F]{4})\\s+([\\d.]+|\\?\\?\\?|Unk)\\s+)?([\\d.]+|\\?\\?\\?|Unk)\\s+([\\d.]+|\\?\\?\\?|Unk)\\s+(.+?)\\s*$`
    with the device stripped (#1216). That pattern retried overlapping
    whitespace and digit runs from every position. Each field here is scanned
    once: the full row (PHY, remote PHY, handle, speed, min, max, device) is
    tried first, then the short row (PHY, min, max, device).
    """

    phy_start = _skip_whitespace(line, 0)
    phy_end = _skip_rate_characters(line, phy_start)
    if phy_end == phy_start or "." in line[phy_start:phy_end] or phy_end == len(line) or not line[phy_end].isspace():
        return None
    fields_start = _skip_whitespace(line, phy_end)
    row: dict[str, str | None] = {
        "phy": line[phy_start:phy_end],
        "remote_phy": None,
        "dev_handle": None,
        "speed": None,
        "min": None,
        "max": None,
        "device": None,
    }

    remote_end = _skip_rate_characters(line, fields_start)
    handle_start = _skip_whitespace(line, remote_end)
    handle_end = handle_start + 4
    speed_start = _skip_whitespace(line, handle_end)
    speed_end = _mpr_phy_rate_end(line, speed_start)
    if (
        remote_end > fields_start
        and "." not in line[fields_start:remote_end]
        and handle_start > remote_end
        and handle_end < len(line)
        and line[handle_end].isspace()
        and not line[handle_start:handle_end].strip(_HEX_DIGITS)
        and len(line[handle_start:handle_end]) == 4
    ):
        if speed_end is None:
            return None
        full = _mpr_phy_min_max_and_device(line, _skip_whitespace(line, speed_end))
        if full is None:
            return None
        row.update(
            remote_phy=line[fields_start:remote_end],
            dev_handle=line[handle_start:handle_end],
            speed=line[speed_start:speed_end],
        )
        row["min"], row["max"], row["device"] = full
        return row

    short = _mpr_phy_min_max_and_device(line, fields_start)
    if short is None:
        return None
    row["min"], row["max"], row["device"] = short
    return row


def parse_mpr_expanders(text: str) -> list[dict[str, Any]]:
    expanders: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in text.splitlines():
        header = _match_mpr_expander_header(line)
        if header:
            current = {
                "num_phys": header.group(1),
                "sas_address": header.group(2),
                "dev_handle": header.group(3),
                "parent": header.group(4).strip() or None,
                "enc_handle": _mpr_expander_enclosure_handle(header.group(5)),
                "sas_level": header.group(6),
                "phys": [],
            }
            expanders.append(current)
            continue
        if current is None:
            continue
        phy = _match_mpr_expander_phy_line(line)
        if not phy:
            continue
        if str(phy["device"]).lower().startswith("phy "):
            continue
        current["phys"].append(phy)
    candidate_lines = _mpr_expander_phy_candidate_lines(text)
    for expander, candidates in zip(expanders, candidate_lines):
        # Counts come only from a PHY table read whole: one row per reported
        # PHY, each PHY number unique and in range, and no rejected rows.
        # Otherwise the linked count and device tally are unknown, not 0.
        if _mpr_expander_phy_table_complete(expander, candidates):
            counts = Counter(str(row.get("device") or "unknown").strip() for row in expander["phys"])
            expander["device_counts"] = dict(counts)
            expander["linked_phys"] = sum(1 for row in expander["phys"] if row.get("device") != "No Device")
        else:
            expander["device_counts"] = None
            expander["linked_phys"] = None
    return expanders


# The enclosure handle is printed "%04d": a 16-bit handle from 10000 up takes
# five decimal digits (#1416).
_MPR_EXPANDER_HEADER = re.compile(
    r"^\s*(\d+)\s+([0-9a-fA-F]{16})\s+([0-9a-fA-F]{4})\s+([0-9a-fA-F]{4})\s+([0-9]{5}|[0-9a-fA-F]{4})\s+(\d+)\s*$"
)
# mprutil prints a zero parent or enclosure handle as four blanks in its fixed
# columns ("%04x       %s     %s       %d"), so those headers are read by position.
_MPR_EXPANDER_HEADER_BLANK_HANDLES = re.compile(
    r"^\s*(\d+)\s+([0-9a-fA-F]{16})\s+([0-9a-fA-F]{4}) {7}([0-9a-fA-F]{4}| {4}) {5}([0-9]{5}|[0-9a-fA-F]{4}| {4}) {7}(\d+)\s*$"
)
# Any line that starts like an expander header: a PHY count, then a SAS address.
_MPR_EXPANDER_HEADER_SHAPE = re.compile(r"\s*[0-9]+\s+[0-9a-fA-F]{16}(?:\s|$)")


def rejected_mpr_expander_headers(text: str) -> int:
    """Lines shaped like an expander header that neither header form admits.

    Each is an expander whose header was not read, so the list is not whole.
    """
    return sum(
        1
        for line in text.splitlines()
        if _MPR_EXPANDER_HEADER_SHAPE.match(line) and not _match_mpr_expander_header(line)
    )


def _mpr_expander_enclosure_handle(printed: str) -> str | None:
    """The expander header's enclosure handle, written as the other lists write it.

    mprutil prints this one field in decimal ("%04d") while `show devices` and
    `show enclosures` print the same handle in hexadecimal ("%04x"), so 16 is
    "0016" here and "0010" there. The decimal value is returned as "%04x" so
    the three lists compare one number. A field that is not decimal digits
    names no enclosure; it is not guessed to be hexadecimal.
    """
    text = printed.strip()
    if not _MPR_EXPANDER_DECIMAL_HANDLE.fullmatch(text) or int(text, 10) > 0xFFFF:
        # Past 16 bits the field is no handle and names no enclosure.
        return None
    return f"{int(text, 10):04x}"


_MPR_EXPANDER_DECIMAL_HANDLE = re.compile(r"[0-9]{1,5}")


def _match_mpr_expander_header(line: str) -> re.Match[str] | None:
    return _MPR_EXPANDER_HEADER.match(line) or _MPR_EXPANDER_HEADER_BLANK_HANDLES.match(line)


def _mpr_expander_phy_candidate_lines(text: str) -> list[int]:
    """Per expander header, the non-blank lines under it other than the column heading."""
    counts: list[int] = []
    for line in text.splitlines():
        if _match_mpr_expander_header(line):
            counts.append(0)
            continue
        stripped = line.strip()
        if counts and stripped and not stripped.lower().startswith("phy "):
            counts[-1] += 1
    return counts


def _mpr_expander_phy_table_complete(expander: dict[str, Any], candidate_lines: int) -> bool:
    rows = expander.get("phys") or []
    reported = str(expander.get("num_phys") or "")
    # Zero rows are whole only under a header that reports zero PHYs.
    if not reported.isdecimal() or len(rows) != int(reported) or candidate_lines != len(rows):
        return False
    numbers = [str(row.get("phy") or "") for row in rows]
    if not all(number.isdecimal() and int(number) < int(reported) for number in numbers):
        return False
    return len({int(number) for number in numbers}) == len(numbers)


def parse_mpr_iocfacts(text: str) -> dict[str, str]:
    facts: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        normalized_key = re.sub(r"[^a-z0-9]+", "_", key.strip().lower()).strip("_")
        if normalized_key and value.strip():
            facts[normalized_key] = value.strip()
    return facts


# `key=value` attributes. A match can only start where a key run starts: the
# same matches as without the guard, because a run that fails at its start
# fails at every later position too, but a long run without "=" is read once
# instead of once per character (#1216).
_PCICONF_ATTRIBUTE_PATTERN = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z0-9_]+)=([^\s]+)")
_SYSCTL_LOCATION_ATTRIBUTE_PATTERN = re.compile(r"(?<![a-zA-Z_])([a-zA-Z_]+)=([^\s]+)")


def parse_pciconf_sas_controllers(text: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    header_pattern = re.compile(
        r"^(?P<driver>[A-Za-z0-9_.-]+)@pci(?P<domain>\d+):(?P<bus>\d+):(?P<slot>\d+):"
        r"(?P<function>\d+):\s*(?P<attrs>.*)$"
    )
    for line in text.splitlines():
        header = header_pattern.match(line.strip())
        if header:
            driver = header.group("driver")
            if not re.match(r"^(?:mpr|mps)\d+$", driver, flags=re.IGNORECASE):
                current = None
                continue
            current = {
                "controller": driver,
                "unit": _mpr_unit_from_text(driver) or "",
                "pci_location": (
                    f"pci{header.group('domain')}:{header.group('bus')}:"
                    f"{header.group('slot')}:{header.group('function')}"
                ),
                "pci_address": _pciconf_bus_address(
                    header.group("domain"),
                    header.group("bus"),
                    header.group("slot"),
                    header.group("function"),
                ),
            }
            for key, value in _PCICONF_ATTRIBUTE_PATTERN.findall(header.group("attrs")):
                normalized_key = key.lower()
                if normalized_key == "class":
                    current["class_code"] = value
                elif normalized_key == "rev":
                    current["revision"] = value
                elif normalized_key == "vendor":
                    current["vendor_id"] = value
                elif normalized_key == "device":
                    current["device_id"] = value
                elif normalized_key in {"subvendor", "subdevice"}:
                    current[f"{normalized_key}_id"] = value
                else:
                    current[normalized_key] = value
            rows.append(current)
            continue

        if current is None:
            continue
        stripped = line.strip()
        if "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        normalized_key = key.strip().lower().replace(" ", "_")
        cleaned_value = value.strip().strip("'\"")
        if normalized_key == "vendor":
            current["vendor_name"] = cleaned_value
        elif normalized_key == "device":
            current["device_name"] = cleaned_value
        elif normalized_key == "class":
            current["class_name"] = cleaned_value
        elif normalized_key == "subclass":
            current["subclass_name"] = cleaned_value
        else:
            current[normalized_key] = cleaned_value
    return rows


def parse_dmidecode_slots(text: str) -> list[dict[str, Any]]:
    slots: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    collecting_characteristics = False

    def flush_current() -> None:
        nonlocal current
        if current and (current.get("designation") or current.get("bus_address")):
            slots.append(current)
        current = None

    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("Handle "):
            flush_current()
            collecting_characteristics = False
            continue
        if stripped == "System Slot Information":
            current = {}
            collecting_characteristics = False
            continue
        if current is None:
            continue
        if not stripped:
            flush_current()
            collecting_characteristics = False
            continue
        if stripped == "Characteristics:":
            current["characteristics"] = []
            collecting_characteristics = True
            continue
        if collecting_characteristics and ":" not in stripped:
            current.setdefault("characteristics", []).append(stripped)
            continue
        if ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        normalized_key = re.sub(r"[^a-z0-9]+", "_", key.strip().lower()).strip("_")
        cleaned_value = value.strip()
        if not normalized_key or not cleaned_value:
            continue
        if normalized_key == "id":
            normalized_key = "slot_id"
        elif normalized_key == "bus_address":
            cleaned_value = cleaned_value.lower()
        current[normalized_key] = cleaned_value
        collecting_characteristics = False

    flush_current()
    return slots


def parse_mpr_sysctl_locations(text: str) -> dict[str, dict[str, str]]:
    controllers: dict[str, dict[str, str]] = {}
    location_pattern = re.compile(r"^dev\.mpr\.(?P<unit>\d+)\.%location:\s*(?P<value>.+)$")
    parent_pattern = re.compile(r"^dev\.mpr\.(?P<unit>\d+)\.%parent:\s*(?P<value>.+)$")
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        location_match = location_pattern.match(stripped)
        if location_match:
            controller = f"mpr{location_match.group('unit')}"
            row = controllers.setdefault(controller, {"controller": controller, "unit": location_match.group("unit")})
            for key, value in _SYSCTL_LOCATION_ATTRIBUTE_PATTERN.findall(location_match.group("value")):
                normalized_key = key.lower()
                if normalized_key == "dbsf":
                    row["pci_location"] = value
                    row["pci_address"] = _freebsd_pci_location_to_address(value)
                elif normalized_key == "handle":
                    row["acpi_handle"] = value
                else:
                    row[f"pci_{normalized_key}"] = value
            row["raw_location"] = location_match.group("value").strip()
            continue
        parent_match = parent_pattern.match(stripped)
        if parent_match:
            controller = f"mpr{parent_match.group('unit')}"
            row = controllers.setdefault(controller, {"controller": controller, "unit": parent_match.group("unit")})
            row["pci_parent"] = parent_match.group("value").strip()
    return controllers


_HEX_DIGITS = "0123456789abcdefABCDEF"


def parse_mpr_dmesg_events(text: str, disk_names: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Read controller and disk lines. ``disk_names`` gives the disk at ``mpr0:0:11:0``.

    The kernel prints a disk's lines as ``da3``, or as ``pass3`` or ``probe0``
    when a program or the bus scan sent the command. Those two numbers are not
    the disk's, so such a line gets the disk's name from its bus, target and
    LUN. ``by_controller_target`` has the controller's lines about a target at
    ``mpr0:11`` and the lines of one disk there at ``mpr0:11:da3``. A line of no
    known disk is in neither.
    """
    disk_names = disk_names or {}
    known_disks = set(disk_names.values())
    controller_pattern = re.compile(r"^(?P<controller>mpr\d+):\s+(?P<body>.+)$")
    disk_pattern = re.compile(
        r"^\((?P<device>(?:da|pass|probe)\d+):(?P<controller>mpr\d+):(?P<bus>\d+):"
        r"(?P<target>\d+):(?P<lun>\d+)\):\s+(?P<message>.+)$"
    )
    summaries = {
        "by_controller": defaultdict(new_mpr_event_summary),
        "by_device": defaultdict(new_mpr_event_summary),
        "by_controller_target": defaultdict(new_mpr_event_summary),
    }
    recent_events: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        source_timestamp, source_line = _split_mpr_dmesg_timestamp(stripped)
        event: dict[str, Any] | None = None
        disk: str | None = None
        disk_match = disk_pattern.match(source_line)
        if disk_match:
            message = disk_match.group("message").strip()
            target = _bounded_numeric_token(disk_match.group("target"))
            controller, device = disk_match.group("controller", "device")
            disk = disk_names.get(":".join(disk_match.group("controller", "bus", "target", "lun")))
            if not device.startswith("da"):
                device = disk or device
            elif device not in known_disks:
                disk = disk or device
            event = {
                "source": "cam",
                "controller": controller,
                "device": device,
                "bus": disk_match.group("bus"),
                "target": target,
                "lun": disk_match.group("lun"),
                "message": message,
                "event_type": _mpr_dmesg_event_type(message),
                "severity": _mpr_dmesg_severity(message),
                "line": stripped,
            }
            if source_timestamp:
                event["timestamp_raw"] = source_timestamp
            sense = _parse_mpr_sense_message(message)
            if sense:
                event.update(sense)
        else:
            controller_match = controller_pattern.match(source_line)
            if controller_match:
                message, tail_match, rejected_tail = _split_mpr_controller_tail(controller_match.group("body"))
                target = _bounded_numeric_token(tail_match.group("target")) if tail_match else None
                event = {
                    "source": "controller",
                    "controller": controller_match.group("controller"),
                    "target": target,
                    "smid": tail_match.group("smid") if tail_match else None,
                    # An empty loginfo field is present but malformed, not absent.
                    "loginfo": (tail_match.group("loginfo") or "") if tail_match else None,
                    "message": message,
                    "event_type": _mpr_dmesg_event_type(message),
                    "severity": "error" if tail_match or rejected_tail is not None else _mpr_controller_severity(message),
                    "line": stripped,
                }
                if rejected_tail is not None:
                    event["controller_tail_malformed"] = True
                    event["controller_tail_raw"] = rejected_tail
                if source_timestamp:
                    event["timestamp_raw"] = source_timestamp
        if not event:
            continue
        event_id = f"mpr-dmesg-{len(recent_events) + 1:04d}"
        event["event_id"] = event_id
        decoded_record = make_decoded_event_record(event, event_id=event_id, sequence=len(recent_events))
        if disk_match and _is_normal_scan_line(disk_match.group("device"), event["message"]):
            decoded_record["severity"] = "info"
            decoded_record.pop("family", None)  # Nothing to report as a finding.
        event["severity"] = decoded_record["severity"]
        recent_events.append(bound_diagnostic_value(event))
        record_mpr_event_summary(summaries["by_controller"][event["controller"]], event, decoded_record)
        if event.get("device"):
            record_mpr_event_summary(summaries["by_device"][event["device"]], event, decoded_record)
        if event.get("target") and (disk or not disk_match):
            key = f"{event['controller']}:{event['target']}" + (f":{disk}" if disk else "")
            record_mpr_event_summary(summaries["by_controller_target"][key], event, decoded_record)

    return {
        "event_count": len(recent_events),
        "recent_events": recent_events[-40:],
        "by_controller": {
            key: finalize_mpr_event_summary(summary)
            for key, summary in sorted(summaries["by_controller"].items())
        },
        "by_device": {
            key: finalize_mpr_event_summary(summary)
            for key, summary in sorted(summaries["by_device"].items())
        },
        "by_controller_target": {
            key: finalize_mpr_event_summary(summary)
            for key, summary in sorted(summaries["by_controller_target"].items())
        },
    }


_CONTROLLER_TAIL_MARKERS = tuple(re.compile(marker, re.IGNORECASE) for marker in ("tgt", "SMID", "loginfo"))
# The kernel prints "tgt %u SMID %u loginfo %x". The loginfo value is the whole
# rest of the line, whatever it holds: the decoder decides whether it is a number.
_CONTROLLER_TAIL = re.compile(r"tgt\s+(?P<target>[0-9]+)\s+SMID\s+(?P<smid>[0-9]+)\s+loginfo(?:\s+(?P<loginfo>.*))?")


def _split_mpr_controller_tail(body: str) -> tuple[str, re.Match[str] | None, str | None]:
    """Split a controller line into its message and its first tgt/SMID/loginfo tail.

    The tail is found by its three markers, in order and in any case, before
    any field is validated, so a later tail is never read in place of the
    first. Returns the message, the tail match when every field is in the
    kernel's form, and the raw tail text when it is present but rejected.
    """
    start = _CONTROLLER_TAIL_MARKERS[0].search(body)
    if start is None:
        return body.strip(), None, None
    position = start.end()
    for marker in _CONTROLLER_TAIL_MARKERS[1:]:
        found = marker.search(body, position)
        if found is None:
            return body.strip(), None, None
        position = found.end()
    message, tail = body[: start.start()], body[start.start() :]
    tail_match = _CONTROLLER_TAIL.fullmatch(tail) if message.strip() and message[-1].isspace() else None
    if tail_match is None:
        return message.strip() or body.strip(), None, tail
    return message.strip(), tail_match, None


def _bounded_numeric_token(value: str | None) -> str | None:
    if value is None or len(value) <= MAX_DIAGNOSTIC_NUMERIC_TOKEN_LENGTH:
        return value
    return f"{value[: MAX_DIAGNOSTIC_NUMERIC_TOKEN_LENGTH - 3]}..."


def _split_mpr_dmesg_timestamp(line: str) -> tuple[str | None, str]:
    bracketed_match = re.match(r"^\[(?P<timestamp>\s*\d+(?:\.\d+)?)\]\s+(?P<rest>.+)$", line)
    if bracketed_match:
        return f"[{bracketed_match.group('timestamp').strip()}]", bracketed_match.group("rest").strip()

    iso_match = re.match(
        r"^(?P<timestamp>\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\s+(?P<rest>.+)$",
        line,
    )
    if iso_match:
        return iso_match.group("timestamp"), _strip_syslog_kernel_prefix(iso_match.group("rest").strip())

    syslog_match = re.match(
        r"^(?P<timestamp>[A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2})\s+(?P<rest>.+)$",
        line,
    )
    if syslog_match:
        return syslog_match.group("timestamp"), _strip_syslog_kernel_prefix(syslog_match.group("rest").strip())

    return None, line


def _strip_syslog_kernel_prefix(line: str) -> str:
    kernel_match = re.match(r"^(?:\S+\s+)?kernel:\s+(?P<rest>.+)$", line)
    if kernel_match:
        return kernel_match.group("rest").strip()
    host_prefixed_match = re.match(
        r"^\S+\s+(?P<rest>(?:mpr\d+:|\((?:da|pass|probe)\d+:mpr\d+:).+)$",
        line,
    )
    return host_prefixed_match.group("rest").strip() if host_prefixed_match else line


def _mpr_dmesg_event_type(message: str) -> str:
    lowered = message.lower()
    if "controller reported" in lowered or "ioc terminated" in lowered:
        return "ioc_terminated"
    if lowered.startswith("cam status:"):
        return "cam_status"
    if re.match(r"error\s+\d+\s*,", lowered):
        return "cam_error"
    if lowered.startswith("scsi sense:"):
        return "scsi_sense"
    if lowered.startswith("scsi status:"):
        return "scsi_status"
    if lowered.startswith("retrying"):
        return "retry"
    if ". cdb:" in lowered or " cdb:" in lowered:
        return "cdb"
    return "message"


def _mpr_dmesg_severity(message: str) -> str:
    lowered = message.lower()
    if lowered == "cam status: ccb request completed without error":
        return "info"
    if any(token in lowered for token in _DISK_FAULT_WORDS):
        return "error"
    normal = len(message) <= MAX_DIAGNOSTIC_TEXT_LENGTH and _DISK_NORMAL_MESSAGE.fullmatch(message)
    return "info" if normal else "warning"


# Words of a failed command, and what FreeBSD prints when a disk is gone.
_DISK_FAULT_WORDS = (
    "error", "aborted", "nak", "timeout", "connection lost", "terminated", "hardware failure",
    "device not present", "device not there", "nexus lost", "invalidating pack", "periph destroyed",
)
# The disk lines of FreeBSD's cam(4) that report nothing wrong: a command that
# is done, sense data without a sense key, and the values printed beside a
# status or sense line, which is rated itself. "Unconditionally Re-queue Request"
# is not here: the kernel prints it only when it did not requeue the command.
_DISK_NORMAL_MESSAGE = re.compile(
    r"SCSI status: (?:OK|Good|Condition Met|Intermediate(?:-Condition Met)?)"
    r"|SCSI sense: NO SENSE asc:[0-9a-f]{1,2},[0-9a-f]{1,2} \(.*\)"
    r"|[^:]+\. CDB: [0-9a-f]{2}(?: [0-9a-f]{2})*"
    r"|(?:Info|Command Specific Info): (?:0|0x[0-9a-f]+)"
    r"|(?:Field Replaceable Unit|Actual Retry Count): \d+"
    r"|Sense Key Specific: (?:0|0x[0-9a-f]+),(?:0|0x[0-9a-f]+)"
    r"|Descriptor 0x[0-9a-f]+:(?: [0-9a-f]{2})*"
    r"|Block Command Sense Data: ILI",
    re.IGNORECASE,
)
# The bus scan meets the power-on notice of every disk that was just switched
# on, finds disks that still spin up (4,1), and asks for optional commands a healthy disk may refuse (20,0 and 24,0,
# which the kernel ends with error 22). The status and retry lines around them
# name no fault of their own: a real one has its own sense or status line.
_PROBE_NORMAL_MESSAGE = re.compile(
    r"CAM status: SCSI Status Error|SCSI status: Check Condition|Retrying command(?: \(per sense data\)|, \d+ more tries remain)"
    r"|SCSI sense: NOT READY asc:4,1 \(.*\)"
    r"|SCSI sense: UNIT ATTENTION asc:29,[01] \(.*\)|SCSI sense: ILLEGAL REQUEST asc:2[04],0 \(.*\)"
    r"|Error 22, Unretryable error",
    re.IGNORECASE,
)
# What pass(4) prints about the program that called it, not about the disk.
_PASS_CALLER_MESSAGE = re.compile(
    r"(?:passmem\w*|passcopysglist): |Copy (?:of|to) user CCB |Unable to copy |CCB function code "
    r"|can't do nonblocking access"
)


def _is_normal_scan_line(device: str, message: str) -> bool:
    if device.startswith("probe"):
        return bool(_PROBE_NORMAL_MESSAGE.fullmatch(message))
    return device.startswith("pass") and bool(_PASS_CALLER_MESSAGE.match(message))


# What FreeBSD's mpr(4) driver and the bus print when a controller attaches, its
# disks are found, and it shuts down (sys/dev/mpr, releases 11.3 to 14.1). A line
# is normal only when the whole line has this form, link rate included.
_MPR_NORMAL_MESSAGE = re.compile(
    r"<[^<>]*>[ \w:,.-]* at device [0-9a-f.]+(?: numa-domain \d+)? on pci\d+"
    r"|Firmware: [\w.-]+, Driver: [\w.-]+"
    r"|IOCCapabilities: [0-9a-f]+(?:<[\w,]*>)?"
    r"|HBA is in Configurable Secure mode"
    r"|Found (?:PCIe )?device <[\w<>, ]*> <[0-9.]+G(?:bps|T/s)> handle<0x[0-9a-f]+>"
    r" enclosureHandle<0x[0-9a-f]+> slot \d+"
    r"|At enclosure level \d+ and connector name \([^()]*\)"
    r"|(?:SAS Address (?:for|from) (?:SATA|SAS) device|PCIe WWID from PCIe device)(?: page0)? = [0-9a-f]+"
    r"|LUN \d+ for target ID \d+ is formatted for EEDP support\."
    r"|Sending (?:StopUnit|read cap): path \([\w:]+\):? *handle \d+"
    r"|Completing stop unit for \([\w:]+\):?"
    r"|(?:Incrementing|Decrementing) SSU count\.?"
)
# Words of the driver's own fault, error and recovery messages.
_MPR_FAULT_WORDS = (
    "error", "fail", "fault", "timeout", "timed out", "expired", "abort", "terminated", "reset", "reinit", "recovery",
    "cannot", "unable", "invalid", "null", "corrupt", "conflict", "controller reported", "loginfo", "log_info",
    "not supported", "not fully", "does not", "no scsi io", "unknown state", "exceed", "greater than", "unaligned",
    "warning", "celsius", "unhandled", "non secure", "0 slots", "is zero", "wiping", "cm_flags",
    # The driver is taking a disk away.
    "clearing target", "remove_device", "devq for target", "missing from",
)


def _mpr_controller_severity(message: str) -> str:
    """Rate a controller line: normal announcement, fault, or text to check."""
    if len(message) <= MAX_DIAGNOSTIC_TEXT_LENGTH and _MPR_NORMAL_MESSAGE.fullmatch(message):
        return "info"
    lowered = message.lower()
    return "error" if any(word in lowered for word in _MPR_FAULT_WORDS) else "warning"


_SENSE_PREFIX = re.compile(r"SCSI sense:", re.IGNORECASE)
_SENSE_ASC_MARKER = re.compile(r"asc:", re.IGNORECASE)
_SENSE_REASON_OPENER = re.compile(r"\s\(")


def _parse_mpr_sense_message(message: str) -> dict[str, str]:
    """Split a sense line into sense key, ASC/ASCQ field and reason.

    The kernel prints ``SCSI sense: <key> asc:%x,%x (<reason>)``. The first
    ``asc:`` marker (any case) is the only ASC field read. Its complete raw
    value, everything up to the reason, is kept whatever it contains, so the
    strict reader decides whether it is a code. The sense key is the text
    before that marker, so a malformed field is never absorbed into the key,
    and a later ``asc:`` fragment is never read in its place. An empty field
    is kept as ``""`` (present but malformed); no marker means no ASC field.
    """
    prefix = _SENSE_PREFIX.search(message)
    if not prefix:
        return {}
    body = message[prefix.end() :]
    marker = _SENSE_ASC_MARKER.search(body)
    if not marker:
        return {}
    sense = body[: marker.start()].strip()
    rest = body[marker.end() :]
    asc, reason = rest, None
    opener = _SENSE_REASON_OPENER.search(rest)
    close = rest.rfind(")")
    if opener and close > opener.end():
        end = opener.start()
        while end and rest[end - 1].isspace():
            end -= 1
        asc = rest[:end]
        reason = rest[opener.end() : close].strip()
    parsed = {"sense": sense, "sense_key": sense.upper(), "asc": asc.lower()}
    if reason is not None:
        parsed["reason"] = reason
    return parsed


# A failed unit read whose unit was not admitted carries this fixed reason in
# place of a controller name.
MPR_REJECTED_CONTROLLER_REASON = "not_a_unit_number"


def admit_mpr_unit_number(token: str | None) -> int | None:
    """A controller unit number is 1 to 4 ASCII digits; anything else is rejected."""
    return int(token) if token is not None and _MPR_UNIT_NUMBER.fullmatch(token) else None


# A runaway bound on the unique units one adapter summary may plan reads for,
# far above any real host (each unit is one controller). Units past it are
# counted and not read; every unit inside it is still read.
MAX_CORE_MPR_SUMMARY_UNITS = 128


def rejected_mpr_summary_rows(text: str) -> int:
    """Adapter summary rows whose device field is not an mpr device name at all.

    A row naming `/dev/mpr<token>` with a token that is not a unit number is a
    rejected unit instead (see `rejected_mpr_summary_unit_tokens`).
    """
    return sum(1 for row in parse_mpr_adapter_summary(text) if not row["device"].startswith("/dev/mpr"))


def mpr_summary_units_over_limit(text: str) -> int:
    """Admitted unique units of an adapter summary past `MAX_CORE_MPR_SUMMARY_UNITS`."""
    return max(0, len(_admitted_mpr_summary_units(text)) - MAX_CORE_MPR_SUMMARY_UNITS)


def rejected_mpr_summary_unit_tokens(text: str) -> set[str]:
    """Unit tokens of adapter summary rows naming an mpr device whose unit number was not admitted."""
    return {
        row["device"].removeprefix("/dev/mpr")
        for row in parse_mpr_adapter_summary(text)
        if row["device"].startswith("/dev/mpr") and admit_mpr_unit_number(row.get("unit")) is None
    }


def _admitted_mpr_summary_units(text: str) -> list[int]:
    units: set[int] = set()
    for row in parse_mpr_adapter_summary(text):
        unit = admit_mpr_unit_number(row.get("unit"))
        if unit is not None:
            units.add(unit)
    return sorted(units)


def discover_mpr_units_from_adapter_summary(text: str) -> list[int]:
    """The admitted units, lowest first, up to `MAX_CORE_MPR_SUMMARY_UNITS`."""
    return _admitted_mpr_summary_units(text)[:MAX_CORE_MPR_SUMMARY_UNITS]


def build_core_mprutil_unit_commands(adapter_summary_output: str, seen_commands: set[str] | None = None) -> list[str]:
    seen = seen_commands or set()
    commands: list[str] = []
    for unit in discover_mpr_units_from_adapter_summary(adapter_summary_output):
        for subcommand in CORE_MPRUTIL_UNIT_SUBCOMMANDS:
            command = f"sudo -n /usr/sbin/mprutil -u {unit} show {subcommand}"
            if canonicalize_ssh_command(command) in seen:
                continue
            commands.append(command)
    return commands


def _pciconf_bus_address(domain: str, bus: str, slot: str, function: str) -> str:
    try:
        return f"{int(domain, 10):04x}:{int(bus, 10):02x}:{int(slot, 10):02x}.{int(function, 10)}"
    except ValueError:
        return f"{domain}:{bus}:{slot}.{function}".lower()


def _freebsd_pci_location_to_address(location: str) -> str:
    match = re.match(
        r"^pci(?P<domain>\d+):(?P<bus>\d+):(?P<slot>\d+):(?P<function>\d+)$",
        normalize_text(location),
    )
    if not match:
        return normalize_text(location)
    return _pciconf_bus_address(
        match.group("domain"),
        match.group("bus"),
        match.group("slot"),
        match.group("function"),
    )


def _mpr_unit_from_text(value: str | None) -> str | None:
    if not value:
        return None
    match = re.search(r"\bmpr(?P<unit>[0-9]{1,4})\b", value)
    return match.group("unit") if match else None


_MPR_UNIT_NUMBER = re.compile(r"[0-9]{1,4}")
# The adapter summary's device field, matched whole: the unit is the token
# after the name, admitted separately by `admit_mpr_unit_number`.
_MPR_ADAPTER_DEVICE = re.compile(r"/dev/mpr(?P<unit>[0-9]{1,4})")
