"""Choose between a live enclosure list and the offline layout a detail reader can use."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from app.models.domain import InventorySnapshot, utcnow
from app.services.parsers import ParsedSSHData, canonicalize_ssh_command

if TYPE_CHECKING:
    from app.services.inventory_sources import InventorySourceBundle

STALE_WINDOW_MIN_SECONDS = 300
STALE_WINDOW_MAX_SECONDS = 900
STALE_WINDOW_INTERVALS = 3
STALE_CLOCK_SKEW_SECONDS = 120


def refreshing_window_seconds(refresh_interval_seconds: int | float | None) -> int:
    """Same stale-while-revalidate window as Storage Fabric (#1158, #1958)."""
    try:
        interval = float(refresh_interval_seconds) if refresh_interval_seconds is not None else 0.0
    except (TypeError, ValueError):
        interval = 0.0
    scaled = int(interval * STALE_WINDOW_INTERVALS) if interval > 0 else 0
    return min(STALE_WINDOW_MAX_SECONDS, max(STALE_WINDOW_MIN_SECONDS, scaled))


def snapshot_age_seconds(last_updated: datetime | None, *, now: datetime | None = None) -> float | None:
    """Evidence age in seconds, or None when missing or future-skewed beyond tolerance."""
    if last_updated is None:
        return None
    current = now or utcnow()
    read_at = last_updated if last_updated.tzinfo is not None else last_updated.replace(tzinfo=timezone.utc)
    age = (current - read_at).total_seconds()
    if age < -STALE_CLOCK_SKEW_SECONDS:
        return None
    return max(0.0, age)


def format_snapshot_age(age_seconds: float) -> str:
    if age_seconds < 60:
        return "less than a minute ago"
    if age_seconds < 3600:
        return f"{int(age_seconds // 60)} min ago"
    if age_seconds < 86400:
        return f"{int(age_seconds // 3600)} h ago"
    return f"{int(age_seconds // 86400)} d ago"


def stale_snapshot_age_warning(snapshot: InventorySnapshot, *, now: datetime | None = None) -> str | None:
    """Return a staleness warning when a stale-hit snapshot exceeds the Storage Fabric window."""
    age_seconds = snapshot_age_seconds(snapshot.last_updated, now=now)
    window_seconds = refreshing_window_seconds(snapshot.refresh_interval_seconds)
    if age_seconds is not None and age_seconds <= window_seconds:
        return None
    if age_seconds is None:
        return "Showing cached inventory of unknown age; refreshing in the background."
    read_at = snapshot.last_updated
    if read_at.tzinfo is None:
        read_at = read_at.replace(tzinfo=timezone.utc)
    read_at_text = read_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    return (
        f"Showing cached inventory read {format_snapshot_age(age_seconds)} "
        f"({read_at_text}); refreshing in the background."
    )


def ssh_disk_list_read(platform: str, outputs: dict[str, str], parsed: ParsedSSHData) -> bool:
    """Check successful reads, not all command failures or the number of disks returned."""
    if platform == "esxi" and (parsed.esxi_storcli_physical_drives or any(parsed.esxi_storcli_drive_lists.values())):
        return True  # StorCLI can list physical drives independently of esxcli.
    disk_command = "lsblk -OJ" if platform == "linux" else "esxcli storage core device list"
    return any(canonicalize_ssh_command(command) == disk_command for command in outputs)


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
    if status and status.enabled:
        if source == "ssh" and status.disk_list_read is not None:
            if status.disk_list_read:
                return None
            # A successful diagnostic is not a disk list. Don't report its success message as the error.
            if status.ok or status.required_ok:
                return "SSH did not return a disk inventory list."
        if not status.ok:
            return status.message or f"{label} inventory discovery failed."
    return None


class InventoryDiscoveryUnavailable(Exception):
    """No live enclosure list was read. Offline exports can still use the local layout."""

    def __init__(self, snapshot: InventorySnapshot, *, retry_after_seconds: int) -> None:
        self.snapshot = snapshot
        self.retry_after_seconds = retry_after_seconds
        super().__init__(discovery_failure_reason(snapshot) or "Inventory discovery did not provide an enclosure list.")

    def is_other_layout(self, enclosure_id: str | None) -> bool:
        return enclosure_id is not None and self.snapshot.selected_enclosure_id not in (None, enclosure_id)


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
            update={
                "warnings": warnings,
                "sources": {**retained.sources, **attempt.sources},
                "stale_notice": warning,
            }
        )

    def _disclosed_cached_snapshot(
        self,
        cache_key: str,
        snapshot: InventorySnapshot,
        *,
        allow_sibling_failure: bool = False,
    ) -> InventorySnapshot:
        retained = self._retained_inventory_snapshots.get(cache_key)
        if retained is not None:
            return retained
        if (
            allow_sibling_failure
            and self._retained_inventory_snapshots
            and utcnow() >= self._cache_until.get(cache_key, datetime.min.replace(tzinfo=timezone.utc))
        ):
            return next(iter(self._retained_inventory_snapshots.values()))
        return snapshot

    def _retained_inventory_note(self, cache_key: str) -> str | None:
        retained = self._retained_inventory_snapshots.get(cache_key)
        return retained.warnings[0] if retained is not None and retained.warnings else None

    def _stale_snapshot_response(self, snapshot: InventorySnapshot, *, waited: bool = False) -> InventorySnapshot:
        warning = self._refresh_delay_warning(snapshot, waited=waited)
        if warning is None:
            warning = stale_snapshot_age_warning(snapshot)
        if warning is None:
            return snapshot
        return snapshot.model_copy(
            update={"warnings": [warning, *snapshot.warnings], "stale_notice": warning}
        )

    async def get_snapshot(
        self,
        force_refresh: bool = False,
        selected_enclosure_id: str | None = None,
        allow_stale_cache: bool = False,
        *,
        force_source_refresh: bool | None = None,
        require_discovery: bool = False,
    ) -> InventorySnapshot:
        try:
            result = await self._get_snapshot_result(
                force_refresh=force_refresh,
                selected_enclosure_id=selected_enclosure_id,
                allow_stale_cache=allow_stale_cache,
                force_source_refresh=force_source_refresh,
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
