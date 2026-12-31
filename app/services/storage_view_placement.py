"""Put each saved drive in its own slot of a saved view (#1956).

The answer depends only on the saved values and the drives reported now. Never
keep earlier positions here: they showed drives in the wrong slot.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from typing import Any

from app.config import StorageViewBindingConfig
from app.services.parsers import normalize_device_name, normalize_text

Candidate = dict[str, Any]


def saved_values(binding: StorageViewBindingConfig) -> list[tuple[str, str]]:
    """Every saved value in matching order: serials, addresses, device names, then pools."""
    # Serials match in any case, so one saved twice in two cases is one drive.
    serials: dict[str, str] = {}
    for value in filter(None, map(normalize_text, binding.serials)):
        serials.setdefault(value.casefold(), value)
    values: list[tuple[str, str | None]] = [("serial", value) for value in serials.values()]
    values += [("pcie", normalize_text(value)) for value in binding.pcie_addresses]
    values += [("device", normalize_device_name(value) or normalize_text(value)) for value in binding.device_names]
    values += [("pool", normalize_text(value)) for value in binding.pool_names]
    return [(field, value) for field, value in values if value]


def used_values(binding: StorageViewBindingConfig) -> list[tuple[str, str]]:
    """The saved values that the view's mode uses (#2074).

    They alone decide which drives belong to the view, which slot is held and
    which serial is reported missing. The order follows all ``saved_values``.
    """
    values = saved_values(binding)
    if binding.mode == "serial":
        return [item for item in values if item[0] != "pool"]
    if binding.mode == "pool":
        # A view that names no pool can match only by its other values, so use
        # them rather than leave every slot empty.
        return [item for item in values if item[0] == "pool"] or values
    return values


def _slot_values_by_address(ordered: list[Candidate], saved: list[tuple[str, str]]) -> dict[str, str]:
    """The saved serial that belongs to each saved address, or nothing when that is not clear.

    Admin saves both of a drive at once, so the two lists name the same drives
    when they are as long and no drive reported now contradicts them. Lists put
    in different orders by hand go unnoticed once only the drives that agree are
    left. Device names are left out: they can change with a restart.
    """
    serials = [value for field, value in saved if field == "serial"]
    addresses = list(dict.fromkeys(value for field, value in saved if field == "pcie"))
    if len(serials) != len(addresses):
        return {}
    by_address = dict(zip(addresses, serials))
    known = {serial.casefold() for serial in serials}
    for candidate in ordered:
        serial = (normalize_text(candidate.get("serial")) or "").casefold()
        expected = by_address.get(normalize_text(candidate.get("transport_address")) or "")
        if serial in known and expected and expected.casefold() != serial:
            return {}
    return by_address


def place_candidates(
    ordered: list[Candidate], saved: list[tuple[str, str]], slot_count: int, is_reported: Callable[[str, str], bool],
    is_in_a_bay: Callable[[str], bool],
) -> tuple[list[Candidate | str | None], list[str], list[Candidate]]:
    """Slots, the saved serials that are missing, and the drives that did not fit.

    A slot is a drive, the missing serial it is held for, or None when empty.
    ``ordered`` follows every saved value. ``saved`` is ``used_values``: its first
    kind keeps its slots, in saved order. A pool keeps none. A saved serial that a
    bay holds keeps its slot like a missing one, and leaves it empty when no drive
    takes it. With several held slots a new drive takes one only when its address
    names it or every open slot fills anyway. Otherwise it does not fit, and all
    these slots stay held, since it can be in any of them.
    """
    matched: dict[str, list[Candidate]] = defaultdict(list)
    for candidate in ordered:
        matched[candidate["_placement_key"]].append(candidate)
    rows: list[Candidate | str | None] = []
    for field, value in dict.fromkeys(saved):
        if field != saved[0][0] or field == "pool":
            break
        if found := matched.pop(f"{field} match: {value}", None):
            rows.extend(found)
        elif not is_reported(field, value):
            # An address or name without a drive is an empty socket, not a missing drive.
            rows.append(value if field == "serial" else None)
    waiting = [row for row in rows[slot_count:] if isinstance(row, dict)]
    waiting += [candidate for group in matched.values() for candidate in group]
    slots = (rows + [None] * slot_count)[:slot_count]
    open_slots = [index for index, row in enumerate(slots) if not isinstance(row, dict)]
    by_address = _slot_values_by_address(ordered, saved)
    for candidate in list(waiting):
        serial = by_address.get(normalize_text(candidate.get("transport_address")) or "")
        if serial is not None and serial in slots:
            index = slots.index(serial)
            slots[index] = candidate
            open_slots.remove(index)
            waiting.remove(candidate)
    # When every open slot fills anyway, keep slot order: a stale saved serial then moves no drive.
    fills_view = len(waiting) >= len(open_slots)
    several_held = sum(isinstance(row, str) for row in slots) > 1
    unplaced: list[Candidate] = []
    while waiting and open_slots:
        candidate = waiting.pop(0)
        # A drive that matches a saved value takes a held slot first, a pool-only match an empty one.
        pool_only = candidate["_placement_key"].startswith("pool match")
        index = open_slots[0] if fills_view else min(open_slots, key=lambda i: (slots[i] is None) != pool_only)
        if several_held and not fills_view and isinstance(slots[index], str):
            unplaced.append(candidate)
            continue
        open_slots.remove(index)
        slots[index] = candidate
    in_bays = {row for row in rows if isinstance(row, str) and is_in_a_bay(row)}
    missing = [row for row in rows if isinstance(row, str) and row not in in_bays]
    if not unplaced:
        slots = [None if isinstance(row, str) and row in in_bays else row for row in slots]
    return slots, missing, unplaced + waiting


def missing_drive_text(serial: str) -> str:
    """Only what is known: another drive may sit in the slot, or this one may not report its serial."""
    return f"No drive with the saved serial {serial} was found for this view."


def placement_warnings(
    label: str, missing: list[str], unplaced: list[Candidate], *, view_full: bool,
) -> tuple[list[str], list[dict[str, str | None]]]:
    """What the page says about a view, and the unplaced drives as data that an export can mask."""
    warnings = [f"{label}: {missing_drive_text(serial)}" for serial in missing]
    drives = [
        {"serial": item.get("serial"), "device_name": (item.get("device_names") or [item["candidate_id"]])[0]}
        for item in unplaced
    ]
    if drives:
        names = ", ".join(item["serial"] or item["device_name"] for item in drives)
        warnings.append(f"{label}: no free slot for {names}." if view_full else f"{label}: {names} can be in more than one slot.")
    return warnings, drives
