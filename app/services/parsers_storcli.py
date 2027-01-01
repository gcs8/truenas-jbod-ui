"""StorCLI JSON readers: controller info, physical drives, the drive census check and virtual drives.

Moved out of ``app.services.parsers``, which re-exports every name defined here.
This module must not import ``app.services.parsers``.
"""

from __future__ import annotations

import json
import re
from typing import Any

from app.config import normalize_text, normalize_value_text


def _coerce_int_like(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    match = re.search(r"-?\d+", text.replace(",", ""))
    if not match:
        return None
    try:
        return int(match.group(0))
    except ValueError:
        return None


def _storcli_controller_id(
    controller: dict[str, Any],
    response_data: dict[str, Any],
    controller_index: int,
    default_controller_id: str | None = None,
) -> str:
    command_status = controller.get("Command Status")
    if isinstance(command_status, dict):
        for key in ("Controller", "Controller Number", "Ctl"):
            value = normalize_text(
                str(command_status.get(key)) if command_status.get(key) is not None else None
            )
            if value:
                return value.lower() if value.lower().startswith("c") else f"c{value}"
    for key in response_data:
        if not isinstance(key, str):
            continue
        match = re.search(r"/c(?P<controller>\d+)(?:/|\b)", key, re.IGNORECASE)
        if match:
            return f"c{match.group('controller')}"
    return normalize_text(default_controller_id) or f"c{controller_index}"


def _parse_storcli_controllers(
    output: str,
    warnings: list[str] | None = None,
    default_controller_id: str | None = None,
) -> list[dict[str, Any]]:
    try:
        payload = json.loads(output)
    except json.JSONDecodeError:
        return []
    if not isinstance(payload, dict):
        return []
    controllers = payload.get("Controllers")
    if not isinstance(controllers, list) or not controllers:
        return []
    parsed: list[dict[str, Any]] = []
    for controller_index, controller in enumerate(controllers):
        if not isinstance(controller, dict):
            if warnings is not None:
                warnings.append(
                    f"StorCLI controller block {controller_index} was invalid and was not used: "
                    "controller entry was not an object."
                )
            continue
        raw_command_status = controller.get("Command Status")
        command_status: dict[str, Any] = (
            raw_command_status if isinstance(raw_command_status, dict) else {}
        )
        response_data = controller.get("Response Data")
        if not isinstance(response_data, dict):
            if warnings is not None:
                detail = normalize_text(
                    str(command_status.get("Description") or command_status.get("Status") or "")
                ) or "Response Data was not an object"
                warnings.append(
                    f"StorCLI controller block {controller_index} was invalid and was not used: "
                    f"{detail.rstrip('.')}."
                )
            continue
        parsed.append(
            {
                "controller_id": _storcli_controller_id(
                    controller,
                    response_data,
                    controller_index,
                    default_controller_id if len(controllers) == 1 else None,
                ),
                "controller_index": controller_index,
                "command_status": command_status,
                "response_data": response_data,
            }
        )
    return parsed


def _parse_storcli_json(output: str) -> dict[str, Any]:
    controllers = _parse_storcli_controllers(output)
    return controllers[0] if controllers else {}


def parse_storcli_controller_info(output: str) -> dict[str, Any]:
    parsed = _parse_storcli_json(output)
    response_data = parsed.get("response_data")
    return response_data if isinstance(response_data, dict) else {}


def _storcli_slot_key(enclosure_id: Any, slot: Any) -> str | None:
    enclosure_text = normalize_value_text(enclosure_id)
    slot_text = normalize_value_text(slot)
    if not enclosure_text or not slot_text:
        return None
    return f"{enclosure_text}:{slot_text}"


def _parse_storcli_eid_slot(value: Any) -> tuple[str | None, int | None, str | None]:
    text = normalize_value_text(value)
    if not text or ":" not in text:
        return None, None, None
    enclosure_text, slot_text = text.split(":", 1)
    enclosure_id = normalize_text(enclosure_text)
    slot = _coerce_int_like(slot_text)
    if slot is None:
        return enclosure_id, None, None
    return enclosure_id, slot, _storcli_slot_key(enclosure_id, slot)


def _extract_storcli_drive_path(value: str) -> tuple[str | None, str | None, int | None, str | None]:
    match = re.search(r"/(?P<controller>c\d+)/e(?P<enclosure>\d+)/s(?P<slot>\d+)", value, re.IGNORECASE)
    if not match:
        return None, None, None, None
    enclosure_id = match.group("enclosure")
    slot = int(match.group("slot"))
    return match.group("controller").lower(), enclosure_id, slot, f"{enclosure_id}:{slot}"


def _flatten_storcli_detail(value: Any) -> dict[str, Any]:
    flattened: dict[str, Any] = {}

    def visit(node: Any) -> None:
        if isinstance(node, dict):
            for key, child in node.items():
                if isinstance(child, (dict, list)):
                    visit(child)
                else:
                    flattened[str(key)] = child
        elif isinstance(node, list):
            for child in node:
                visit(child)

    visit(value)
    return flattened


def _first_detail_value(payload: dict[str, Any], *keys: str) -> Any:
    lowered = {key.lower(): value for key, value in payload.items()}
    for key in keys:
        if key in payload:
            return payload[key]
        lowered_value = lowered.get(key.lower())
        if lowered_value is not None:
            return lowered_value
    return None


def _collect_storcli_drive_details(response_data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    details: dict[str, dict[str, Any]] = {}
    for key, value in response_data.items():
        if not isinstance(key, str) or not key.lower().startswith("drive /c"):
            continue
        controller_id, enclosure_id, slot, slot_key = _extract_storcli_drive_path(key)
        if not slot_key:
            continue
        row_entry = re.match(r"^Drive\s+/c\d+/e\d+/s\d+$", key, re.IGNORECASE) is not None
        members = None
        if row_entry and isinstance(value, list):
            members = value
        elif row_entry and isinstance(value, dict) and ("EID:Slt" in value or "EID:Slt " in value):
            members = [value]
        if members is None:
            # A detail object: its nested sections are read as before.
            flattened = _flatten_storcli_detail(value)
        else:
            # Drive rows (#1306): only a member that is this entry's own drive
            # row supplies facts, and only its own top-level fields. The entry
            # still names its slot for the census check.
            flattened = {}
            for member in members:
                if not isinstance(member, dict):
                    continue
                if _parse_storcli_eid_slot(member.get("EID:Slt") or member.get("EID:Slt "))[2] != slot_key:
                    continue
                flattened.update((str(k), v) for k, v in member.items() if not isinstance(v, dict | list))
        if controller_id:
            flattened["controller_id"] = controller_id
        if enclosure_id:
            flattened["enclosure_id"] = enclosure_id
        if slot is not None:
            flattened["slot"] = slot
        if controller_id:
            details.setdefault(f"{controller_id}:{slot_key}", {}).update(flattened)
        details.setdefault(slot_key, {}).update(flattened)
    return details


def _collect_storcli_physical_drive_rows(response_data: dict[str, Any], *, with_entries: bool = False) -> list[Any]:
    # Every entry, objects or not: the parser skips the others, and the census
    # check refuses a reply that has any (#1218).
    rows = response_data.get("Drive Information") or response_data.get("PD LIST") or []
    table = list(rows) if isinstance(rows, list) and rows else []
    if table and not with_entries:
        return table

    fallback_rows: list[Any] = []
    for key, value in response_data.items():
        if not isinstance(key, str) or not re.match(r"^Drive\s+/c\d+/e\d+/s\d+$", key, re.IGNORECASE):
            continue
        if isinstance(value, list):
            fallback_rows.extend(value)
        elif isinstance(value, dict):
            fallback_rows.append(value)
    if not table:
        return fallback_rows
    # With a table, the drive parser also reads a drive that only a
    # `Drive /cN/eM/sK` entry reports (#1305); the table row wins for a drive
    # both name. Disagreement between the two lists rules out a complete census.
    table_rows = [row for row in table if isinstance(row, dict)]
    listed = {_parse_storcli_eid_slot(row.get("EID:Slt") or row.get("EID:Slt "))[2] for row in table_rows}
    entry_rows: list[Any] = []
    for row in fallback_rows:
        if not isinstance(row, dict):
            continue
        slot_key = _parse_storcli_eid_slot(row.get("EID:Slt") or row.get("EID:Slt "))[2]
        if slot_key is not None and slot_key not in listed:
            entry_rows.append(row)
    return table + entry_rows


def _parse_storcli_physical_drive_response(
    response_data: dict[str, Any],
    *,
    controller_id: str,
    controller_index: int,
) -> list[dict[str, Any]]:
    rows = _collect_storcli_physical_drive_rows(response_data, with_entries=True)
    details_by_slot = _collect_storcli_drive_details(response_data)
    drives: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        enclosure_id, slot, slot_key = _parse_storcli_eid_slot(row.get("EID:Slt") or row.get("EID:Slt "))
        if slot_key is None:
            continue
        # Some rows name controller c1 as plain 1.
        controller = str(row.get("Ctl") or row.get("Controller") or controller_id).strip()
        row_controller_id = normalize_text(f"c{controller}" if controller.isdecimal() else controller)
        detail = (
            details_by_slot.get(f"{row_controller_id.lower()}:{slot_key}", {})
            if row_controller_id
            else {}
        ) or details_by_slot.get(slot_key, {})
        serial = normalize_text(
            str(
                _first_detail_value(detail, "SN", "Serial Number", "Inquiry Data")
                or row.get("SN")
                or ""
            )
        )
        connector_name = normalize_text(
            str(_first_detail_value(detail, "Connector Name", "Connector") or row.get("Cntrl") or "")
        )
        connected_port = normalize_text(
            str(_first_detail_value(detail, "Connected Port Number(path)", "Connected Port Number", "Port") or "")
        )
        media_error_count = _coerce_int_like(
            _first_detail_value(detail, "Media Error Count", "Media Errors", "Media_Error_Count")
        )
        other_error_count = _coerce_int_like(
            _first_detail_value(detail, "Other Error Count", "Other Errors", "Other_Error_Count")
        )
        predictive_failure_count = _coerce_int_like(
            _first_detail_value(detail, "Predictive Failure Count", "Predictive Failure", "Predictive_Failure_Count")
        )
        smart_alert = normalize_text(
            str(
                _first_detail_value(
                    detail,
                    "S.M.A.R.T alert flagged by drive",
                    "SMART alert flagged by drive",
                    "SMART Alert",
                )
                or ""
            )
        )
        firmware = normalize_text(
            str(_first_detail_value(detail, "Firmware Revision", "Firmware", "F/W") or row.get("F/W") or "")
        )
        link_speed = normalize_text(
            str(_first_detail_value(detail, "Link Speed", "Negotiated Link Speed", "Drive Speed") or row.get("Sp") or "")
        )
        drives.append(
            {
                "slot_key": slot_key,
                "enclosure_id": enclosure_id,
                "slot": slot,
                "controller_id": normalize_text(
                    str(detail.get("controller_id") or row_controller_id or controller_id)
                ),
                "controller_index": controller_index,
                "device_id": normalize_text(str(row.get("DID") if row.get("DID") is not None else "")),
                "state": normalize_text(str(row.get("State") or "")),
                "drive_group": normalize_text(str(row.get("DG") if row.get("DG") is not None else "")),
                "size": normalize_text(str(row.get("Size") or "")),
                "interface": normalize_text(str(row.get("Intf") or "")),
                "media": normalize_text(str(row.get("Med") or "")),
                "sector_size": normalize_text(str(row.get("SeSz") or row.get("SeSz ") or "")),
                "model": normalize_text(str(row.get("Model") or _first_detail_value(detail, "Model Number") or "")),
                "serial": serial,
                "firmware": firmware,
                "temperature_c": _coerce_int_like(
                    _first_detail_value(detail, "Drive Temperature", "Temperature", "Drive Temperature(C)")
                ),
                "media_errors": media_error_count,
                "other_errors": other_error_count,
                "predictive_errors": predictive_failure_count,
                "smart_alert": smart_alert,
                "connector_name": connector_name,
                "connected_port": connected_port,
                "link_speed": link_speed,
                "raw_size": normalize_text(str(_first_detail_value(detail, "Raw Size") or "")),
                "unmap_capable": normalize_text(str(_first_detail_value(detail, "Unmap Capable") or "")),
                "raw": row,
                "detail": detail,
            }
        )
    return drives


def parse_storcli_physical_drives(
    output: str,
    warnings: list[str] | None = None,
    default_controller_id: str | None = None,
) -> list[dict[str, Any]]:
    drives: list[dict[str, Any]] = []
    for controller in _parse_storcli_controllers(
        output,
        warnings,
        default_controller_id,
    ):
        drives.extend(
            _parse_storcli_physical_drive_response(
                controller["response_data"],
                controller_id=controller["controller_id"],
                controller_index=controller["controller_index"],
            )
        )
    return drives


def _storcli_census_blocks(output: str, scope: str) -> dict[str, dict[str, Any]] | None:
    """Keep successful blocks by controller, never joining replies by array index."""
    try:
        payload = json.loads(output)
    except json.JSONDecodeError:
        return None
    controllers = payload.get("Controllers") if isinstance(payload, dict) else None
    if not isinstance(controllers, list) or not controllers:
        return None
    blocks = {}
    for controller in controllers:
        status = controller.get("Command Status") if isinstance(controller, dict) else None
        response = controller.get("Response Data") if isinstance(controller, dict) else None
        if not isinstance(status, dict) or str(status.get("Status")).strip().casefold() != "success":
            return None
        if not isinstance(response, dict):
            return None
        ident = _storcli_controller_id(controller, response, 0, scope)
        if ident in blocks or (scope != "call" and ident != scope):
            return None
        blocks[ident] = response
    return blocks


def _storcli_census_slots(rows: Any, controller: str) -> set[str] | None:
    slots: set[str] = set()
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, dict):
            return None
        owner = row.get("Ctl", row.get("Controller"))
        if owner is not None and controller != "call" and str(owner).lower().removeprefix("c") != controller[1:]:
            return None
        eid_slot = row.get("EID:Slt") or row.get("EID:Slt ")
        if not isinstance(eid_slot, str) or not re.fullmatch(r"[0-9]+:[0-9]+", eid_slot.strip()):
            return None
        coordinate = _parse_storcli_eid_slot(eid_slot)[2]
        if coordinate is None or coordinate in slots:
            return None
        slots.add(coordinate)
    return slots


def _storcli_coverage_agrees(response: dict[str, Any], controller: str, slots: set[str]) -> bool:
    for table in ("Drive Information", "PD LIST"):
        if table in response and _storcli_census_slots(response[table], controller) != slots:
            return False
    if "Physical Drives" in response and str(response["Physical Drives"]) != str(len(slots)):
        return False
    if "Enclosure LIST" not in response and "Enclosures" not in response:
        return True
    counts: dict[str, int] = {}
    for coordinate in slots:
        eid = coordinate.split(":", 1)[0]
        counts[eid] = counts.get(eid, 0) + 1
    enclosures = response.get("Enclosure LIST", [])
    if enclosures == [] and str(response.get("Enclosures")) == "0":
        return True  # Direct-attached drives need not belong to an enclosure.
    if not isinstance(enclosures, list):
        return False
    seen = set()
    for enclosure in enclosures:
        if not isinstance(enclosure, dict):
            return False
        eid = str(enclosure.get("EID"))
        if not eid.isascii() or not eid.isdecimal() or eid in seen:
            return False
        if str(enclosure.get("PD")) != str(counts.pop(eid, 0)):
            return False
        seen.add(eid)
    return not counts and ("Enclosures" not in response or str(response["Enclosures"]) == str(len(seen)))


def storcli_physical_drive_list_complete(
    output: str, scope: str = "call", summaries: dict[str, dict[str, dict[str, Any]] | None] | None = None,
) -> bool:
    """An omitted bay proves absence only if all available census evidence agrees."""
    blocks = _storcli_census_blocks(output, scope)
    if not blocks:
        return False
    evidence = {controller: [response] for controller, response in blocks.items()}
    for owner, summary in (summaries or {}).items():
        if scope != "call" and owner not in (scope, "call"):
            continue
        # An unidentified block can stand alone, but cannot join two reads.
        if not summary or "call" in summary or "call" in blocks:
            return False
        if scope == "call" and not summary.keys() <= blocks.keys():
            return False
        if owner == "call" and not blocks.keys() <= summary.keys():
            return False
        for controller in blocks.keys() & summary.keys():
            evidence[controller].append(summary[controller])
    for controller, response in blocks.items():
        named: set[str] = set()
        entries: set[str] = set()
        for key, value in response.items():
            row_entry = re.fullmatch(r"Drive\s+/c\d+/e\d+/s\d+", key, re.IGNORECASE)
            if not row_entry and not key.lower().startswith("drive /c"):
                continue
            owner, _, _, slot = _extract_storcli_drive_path(key)
            if slot is None or owner != controller:
                return False
            named.add(slot)
            # Detail sections name a slot but need not contain a drive row.
            if not row_entry:
                continue
            if isinstance(value, dict) and not ("EID:Slt" in value or "EID:Slt " in value):
                continue
            rows = value if isinstance(value, list) else [value]
            if slot in entries or _storcli_census_slots(rows, controller) != {slot}:
                return False
            entries.add(slot)
        slots = _storcli_census_slots(_collect_storcli_physical_drive_rows(response), controller)
        if not slots or (named and named != slots) or (entries and entries != slots):
            return False
        for source in evidence[controller]:
            if not _storcli_coverage_agrees(source, controller, slots):
                return False
    return True


def _collect_storcli_virtual_drive_details(response_data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    details: dict[str, dict[str, Any]] = {}
    for key, value in response_data.items():
        if not isinstance(key, str):
            continue
        match = re.search(r"/c\d+/v(?P<vd>\d+)", key, re.IGNORECASE)
        if not match:
            match = re.search(r"^VD(?P<vd>\d+)\s+Properties$", key, re.IGNORECASE)
        if not match:
            continue
        flattened = _flatten_storcli_detail(value)
        details.setdefault(match.group("vd"), {}).update(flattened)
    return details


def _collect_storcli_virtual_drive_rows(response_data: dict[str, Any]) -> list[dict[str, Any]]:
    rows = response_data.get("VD LIST") or response_data.get("Virtual Drives") or []
    if isinstance(rows, list) and rows:
        return [row for row in rows if isinstance(row, dict)]

    fallback_rows: list[dict[str, Any]] = []
    for key, value in response_data.items():
        if not isinstance(key, str) or not re.match(r"^/c\d+/v\d+$", key, re.IGNORECASE):
            continue
        if isinstance(value, list):
            fallback_rows.extend(item for item in value if isinstance(item, dict))
        elif isinstance(value, dict):
            fallback_rows.append(value)
    return fallback_rows


_STORCLI_PD_SECTION_HEADING_PATTERN = re.compile(r"\bPDs\s+for\s+VD\s+", re.IGNORECASE)
_STORCLI_PD_SECTION_VD_PATTERN = re.compile(r"\w*")


def _collect_storcli_pd_sections(response_data: dict[str, Any]) -> dict[str, list[list[Any]]]:
    """Each "PDs for VD <n>" section value, indexed once by its VD number.

    The VD loop used to search every response key again for each VD (#1216).
    A decimal VD number names a section exactly when the word that follows the
    heading is that number, so one pass over the keys answers every VD, in
    key order, with the same sections as the per-VD search.
    """

    sections: dict[str, list[list[Any]]] = {}
    for key, value in response_data.items():
        if not isinstance(key, str):
            continue
        named: set[str] = set()
        for heading in _STORCLI_PD_SECTION_HEADING_PATTERN.finditer(key):
            vd_id = _STORCLI_PD_SECTION_VD_PATTERN.match(key, heading.end()).group(0)
            if vd_id in named or not (vd_id.isascii() and vd_id.isdigit()):
                continue
            named.add(vd_id)
            if isinstance(value, list):
                sections.setdefault(vd_id, []).append(value)
    return sections


def _parse_storcli_virtual_drive_response(
    response_data: dict[str, Any],
    *,
    controller_id: str,
    controller_index: int,
) -> list[dict[str, Any]]:
    rows = _collect_storcli_virtual_drive_rows(response_data)
    details_by_vd = _collect_storcli_virtual_drive_details(response_data)
    pd_sections_by_vd = _collect_storcli_pd_sections(response_data)
    virtual_drives: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_dg_vd = normalize_text(str(row.get("DG/VD") or row.get("DG VD") or ""))
        vd_id = None
        if raw_dg_vd and "/" in raw_dg_vd:
            vd_id = raw_dg_vd.split("/", 1)[1]
        if vd_id is None:
            vd_id = normalize_text(str(row.get("VD") if row.get("VD") is not None else ""))
        detail = details_by_vd.get(vd_id or "", {})
        # Only a decimal VD number names its sections. A row without one is
        # given no section rather than every section in the response.
        pd_rows = [
            item for section in pd_sections_by_vd.get(vd_id or "", ()) for item in section if isinstance(item, dict)
        ]
        physical_drives = []
        for pd_row in pd_rows:
            enclosure_id, slot, slot_key = _parse_storcli_eid_slot(pd_row.get("EID:Slt") or pd_row.get("EID:Slt "))
            if slot_key:
                physical_drives.append(
                    {
                        "controller_id": controller_id,
                        "slot_key": slot_key,
                        "enclosure_id": enclosure_id,
                        "slot": slot,
                        "raw": pd_row,
                    }
                )
        virtual_drives.append(
            {
                "controller_id": controller_id,
                "controller_index": controller_index,
                "vd_id": vd_id,
                "name": normalize_text(str(row.get("Name") or _first_detail_value(detail, "Name") or "")),
                "raid": normalize_text(str(row.get("TYPE") or row.get("Type") or "")),
                "state": normalize_text(str(row.get("State") or "")),
                "size": normalize_text(str(row.get("Size") or "")),
                "scsi_naa": normalize_text(str(_first_detail_value(detail, "SCSI NAA Id", "SCSI NAA ID") or "")),
                "physical_drives": physical_drives,
                "raw": row,
                "detail": detail,
            }
        )
    return virtual_drives


def parse_storcli_virtual_drives(
    output: str,
    warnings: list[str] | None = None,
    default_controller_id: str | None = None,
) -> list[dict[str, Any]]:
    virtual_drives: list[dict[str, Any]] = []
    for controller in _parse_storcli_controllers(
        output,
        warnings,
        default_controller_id,
    ):
        virtual_drives.extend(
            _parse_storcli_virtual_drive_response(
                controller["response_data"],
                controller_id=controller["controller_id"],
                controller_index=controller["controller_index"],
            )
        )
    return virtual_drives
