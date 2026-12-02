"""Choose between a live enclosure list and the offline layout a detail reader can use."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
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


class InventoryDiscoveryUnavailable(Exception):
    """No live enclosure list was read. Offline exports can still use the local layout."""

    def __init__(self, snapshot: InventorySnapshot, *, retry_after_seconds: int) -> None:
        self.snapshot = snapshot
        self.retry_after_seconds = retry_after_seconds
        api = snapshot.sources.get("api")
        reason = api.message if api and api.enabled and not api.ok else None
        super().__init__(reason or "Inventory discovery did not provide an enclosure list.")


class InventorySnapshotReadMixin:
    @staticmethod
    def _retained_snapshot_response(retained: InventorySnapshot, attempt: InventorySnapshot) -> InventorySnapshot:
        """A response copy of ``retained`` that discloses the incomplete ``attempt`` (#1208).

        The slots and their read time stay those of the trusted snapshot. The
        attempt's source status replaces the old one, and its warnings follow
        a first warning that says the view is retained and when it was read.
        ``retained`` itself is not changed.
        """
        read_at = retained.last_updated
        if read_at.tzinfo is None:
            read_at = read_at.replace(tzinfo=timezone.utc)
        read_at_text = read_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        warning = (
            "The latest inventory refresh was incomplete, so this view keeps the inventory "
            f"read at {read_at_text}. Source status is from the latest refresh."
        )
        warnings = [warning]
        for item in (*attempt.warnings, *retained.warnings):
            if item not in warnings:
                warnings.append(item)
        return retained.model_copy(
            update={"warnings": warnings, "sources": {**retained.sources, **attempt.sources}}
        )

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
            if require_discovery:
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
            # A failed live listing does not erase persisted bay mappings from a download.
            return exc.snapshot, None
        if result.cache_state not in {"stale-hit", "trusted-fallback"}:
            return result.value, None
        # _get_snapshot_result always prepends a note to a waited fallback,
        # and a view kept past an incomplete refresh always carries one (#1208).
        return result.value, result.value.warnings[0]
