"""The one rule for which live bay a saved view's bay stands for (#1986).

SMART, the export and History all ask here, so they always mean the same node.
"""
from __future__ import annotations

from typing import Any


def storage_view_live_bay(view: Any, slot: Any, selected_enclosure_id: str | None) -> tuple[int, str | None] | None:
    """The live bay and its enclosure, or None when this bay has no live one there.

    A chassis view shows the bays of its own enclosure, whatever node the page
    is on. A bay number only names a disk inside its own enclosure.
    """
    backing = view.backing_enclosure_id
    chassis = getattr(view, "source", None) == "selected_enclosure_snapshot"
    enclosure_id = backing if chassis and backing else selected_enclosure_id or backing
    if slot.snapshot_slot is None or slot.snapshot_enclosure_id not in {None, enclosure_id}:
        return None
    return int(slot.snapshot_slot), enclosure_id


def storage_view_history_bay(view: Any, slot: Any, selected_enclosure_id: str | None) -> tuple[int, str | None]:
    """Where History keeps this bay: under the live bay, or else under the view itself."""
    return storage_view_live_bay(view, slot, selected_enclosure_id) or (int(slot.slot_index), f"storage-view:{view.id}")
