"""Choose between a live enclosure list and the offline layout a detail reader can use."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from app.models.domain import InventorySnapshot

if TYPE_CHECKING:
    from app.services.inventory_sources import InventorySourceBundle


@dataclass(frozen=True, slots=True)
class FailedDiscovery:
    """A completed failed attempt, not a source bundle or a publishable snapshot."""

    rejected_source: InventorySourceBundle
    expires_at: datetime
    forced: bool


def discovery_failure_reason(snapshot: InventorySnapshot) -> str | None:
    """A saved bay layout is not a successful read of a host's disks."""
    platform = snapshot.selected_system_platform
    if platform in {"linux", "esxi"}:
        source, label = "ssh", "SSH"
    elif platform == "ipmi":
        source, label = "bmc", "BMC"
    elif snapshot.enclosures:
        # On API-backed systems SSH may still have discovered actual shelves.
        return None
    else:
        source, label = "api", "API"
    status = snapshot.sources.get(source)
    if status and status.enabled and not status.ok and not (source == "ssh" and status.required_ok is True):
        return status.message or f"{label} inventory discovery failed."
    return None


class InventoryDiscoveryUnavailable(Exception):
    """No live enclosure list was read. Offline exports can still use the local layout."""

    def __init__(self, snapshot: InventorySnapshot) -> None:
        self.snapshot = snapshot
        super().__init__(discovery_failure_reason(snapshot) or "Inventory discovery did not provide an enclosure list.")

    def is_other_layout(self, enclosure_id: str | None) -> bool:
        return enclosure_id is not None and self.snapshot.selected_enclosure_id not in (None, enclosure_id)


class InventorySnapshotReadMixin:
    async def get_snapshot(
        self,
        force_refresh: bool = False,
        selected_enclosure_id: str | None = None,
        allow_stale_cache: bool = False,
        *,
        require_discovery: bool = False,
    ) -> InventorySnapshot:
        try:
            result = await self._get_snapshot_result(
                force_refresh=force_refresh,
                selected_enclosure_id=selected_enclosure_id,
                allow_stale_cache=allow_stale_cache,
            )
        except InventoryDiscoveryUnavailable as exc:
            if require_discovery or exc.is_other_layout(selected_enclosure_id):
                raise
            # Detail and export readers can still use local mappings without a live list.
            return exc.snapshot
        return result.value

    async def get_current_or_cached_snapshot(
        self,
        selected_enclosure_id: str | None = None,
    ) -> tuple[InventorySnapshot, str | None]:
        """A current snapshot, or the cached one while a refresh runs (#1144).

        For reads that want current data but must not dead-end on a running
        background refresh, such as the snapshot export and its size estimate.
        The read is the strict one: an expired view is rebuilt as before. Only
        when that read waits its user bound behind a running refresh is the
        cached view served instead, even if it has expired, with a warning
        that says when it was read. With no cached view the retryable busy
        answer stands. Returns the snapshot and, for that fallback, its
        warning (also the first of the snapshot's warnings); otherwise None.
        """
        try:
            result = await self._get_snapshot_result(
                selected_enclosure_id=selected_enclosure_id,
                stale_on_busy=True,
            )
        except InventoryDiscoveryUnavailable as exc:
            if exc.is_other_layout(selected_enclosure_id):
                raise
            # A failed live listing does not erase persisted bay mappings from a download.
            return exc.snapshot, None
        if result.cache_state not in {"stale-hit", "trusted-fallback"}:
            return result.value, None
        # _get_snapshot_result always prepends a note to a waited fallback,
        # and a view kept past an incomplete refresh always carries one (#1208).
        return result.value, result.value.warnings[0]
