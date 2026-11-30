"""Short-lived, request-scoped outcomes from the export inventory reader."""
from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.models.domain import InventorySnapshot

if TYPE_CHECKING:
    from app.services.inventory import InventoryService


ExportInventory = tuple[InventorySnapshot, str | None]


class ExportInventoryUnavailable(Exception):
    """An inventory refresh finished without the inputs this estimate needs."""


@dataclass(frozen=True, slots=True)
class _Outcome:
    expires_at: float
    options_sequence: int
    inventory: ExportInventory | None


class ExportInventoryRecoveries:
    def __init__(self, *, max_entries: int, ttl: float = 30) -> None:
        self.max_entries = max_entries
        self.ttl = ttl
        self._entries: OrderedDict[str | None, _Outcome] = OrderedDict()
        self._expiry: asyncio.TimerHandle | None = None

    def schedule(self, service: InventoryService, enclosure_id: str | None, key: str, *, view_inputs: bool) -> None:
        if self.get(enclosure_id, service._canonical_options_request_sequence) is not None:
            raise ExportInventoryUnavailable()
        generation = service._snapshot_topology_generation
        options_sequence = service._canonical_options_request_sequence
        inventory: ExportInventory | None = None

        async def resolve_layout() -> None:
            nonlocal inventory
            # Ask the download's inventory reader, not the SMART or render path. A
            # degraded layout can be returned to its caller without ever being cached.
            inventory = await service.get_current_or_cached_snapshot(selected_enclosure_id=enclosure_id)

        def finished() -> None:
            if (generation != service._snapshot_topology_generation
                    or options_sequence != service._canonical_options_request_sequence):
                return
            cached = service._peek_export_inventory(enclosure_id)
            if cached is not None and (not view_inputs or service._opening_order_inputs_for(cached[0]) is not None):
                return
            self.remember(enclosure_id, inventory, resolved_key=key, options_sequence=options_sequence)

        # Admit new keys before registering work, as foreground inventory does.
        service._admit_snapshot_key(key)
        service._schedule_background_snapshot_refresh(
            key, default_selection=enclosure_id is None, on_finished=finished,
            read_layout=None if view_inputs else resolve_layout,
        )

    def clear(self) -> None:
        self._entries.clear()
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None

    def remember(self, selection: str | None, inventory: ExportInventory | None, *,
                 resolved_key: str, options_sequence: int) -> None:
        # A scoped read may return an unidentified layout, never another shelf's.
        if inventory is not None and inventory[0].selected_enclosure_id not in (None, resolved_key):
            inventory = None
        self._entries[selection] = _Outcome(time.monotonic() + self.ttl, options_sequence, inventory)
        self._entries.move_to_end(selection)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)
        if inventory is not None and self._expiry is None:
            self._expire()

    def get(self, selection: str | None, options_sequence: int) -> _Outcome | None:
        entry = self._entries.get(selection)
        if entry is not None and (entry.expires_at <= time.monotonic() or entry.options_sequence != options_sequence):
            del self._entries[selection]
            return None
        return entry

    def _expire(self) -> None:
        # A layout holds source inputs. Release it even if nobody polls again,
        # with one timer per service rather than one per request.
        self._expiry = None
        while self._entries:
            remaining = next(iter(self._entries.values())).expires_at - time.monotonic()
            if remaining > 0:
                self._expiry = asyncio.get_running_loop().call_later(remaining, self._expire)
                break
            self._entries.popitem(last=False)
