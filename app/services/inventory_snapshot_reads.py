"""Choose between a live enclosure list and the offline layout a detail reader can use."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from app.models.domain import InventorySnapshot, SlotView, SmartSummaryView, SourceStatus, utcnow
from app.services.parsers import ParsedSSHData, canonicalize_ssh_command

if TYPE_CHECKING:
    from app.services.inventory_sources import InventorySourceBundle

SNAPSHOT_NO_ENCLOSURE_KEY = "__service_no_enclosure__"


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


def enclosure_discovery_incomplete_reason(snapshot: InventorySnapshot) -> str | None:
    """Why an unseen enclosure ID cannot yet be ruled nonexistent."""
    if reason := discovery_failure_reason(snapshot):
        return reason
    platform = (snapshot.selected_system_platform or "").lower()
    if platform in {"quantastor", "proxmox"} and snapshot.platform_context.get("topology_complete") is False:
        api = snapshot.sources.get("api")
        return (api.message if api and api.enabled and not api.ok and api.message else None) or "Enclosure discovery is incomplete."
    has_physical = any(option.kind == "physical" for option in snapshot.enclosures)
    for key, label, platforms in (("ssh", "SSH", {"core", "scale", "linux", "esxi"}), ("api", "API", None), ("bmc", "BMC", {"ipmi"})):
        status = snapshot.sources.get(key)
        if not ((platforms is None or platform in platforms) and status and status.enabled and not status.ok):
            continue
        if (key == "ssh" and status.required_ok is True) or (key == "api" and platform in {"core", "scale"} and has_physical):
            continue
        return status.message or f"{label} enclosure discovery did not complete."
    return None


class InventoryDiscoveryUnavailable(Exception):
    """No live enclosure list was read. Offline exports can still use the local layout."""

    def __init__(self, snapshot: InventorySnapshot, *, retry_after_seconds: int, reason: str | None = None) -> None:
        self.snapshot = snapshot
        self.retry_after_seconds = retry_after_seconds
        super().__init__(reason or discovery_failure_reason(snapshot) or "Inventory discovery did not provide an enclosure list.")

    def is_other_layout(self, enclosure_id: str | None) -> bool:
        return enclosure_id is not None and self.snapshot.selected_enclosure_id not in (None, enclosure_id)


@dataclass(frozen=True, slots=True)
class InventoryReadOutcome:
    """Evidence about one host read. Never hold bays or choose a layout here."""

    sequence: int
    attempted_at: datetime
    read_at: datetime
    sources: dict[str, SourceStatus]
    warnings: tuple[str, ...]
    failure: str | None

    def notice(self, snapshot: InventorySnapshot) -> str | None:
        if not self.failure:
            return None
        read_at = snapshot.last_updated
        if read_at.tzinfo is None:
            read_at = read_at.replace(tzinfo=timezone.utc)
        stamp = read_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        return f"{self.failure} This view keeps the inventory read at {stamp}."


def inventory_reply(service: Any, snapshot: InventorySnapshot, note: str | None = None) -> InventorySnapshot:
    """Decorate only at serialization, after the last await, including cache joins."""
    if not isinstance(service, InventorySnapshotReadMixin):
        return snapshot
    return service._inventory_reply(snapshot, note)


def health_snapshot(service: Any) -> InventorySnapshot | None:
    """Use the latest host observation, never an arbitrary sibling's bays or TTL."""
    if not isinstance(service, InventorySnapshotReadMixin) or service._host_read is None:
        return service.peek_cached_snapshot()
    read = service._host_read
    evidence = InventorySnapshot(
        slots=[], selected_system_platform=service.system.truenas.platform,
        refresh_interval_seconds=service.settings.app.refresh_interval_seconds,
        sources=read.sources, warnings=list(read.warnings), last_updated=read.read_at,
    )
    if notice := read.notice(evidence):
        evidence.stale_notice = notice
        evidence.warnings.insert(0, notice)
    return evidence


class InventorySnapshotReadMixin:
    _host_read: InventoryReadOutcome | None = None

    def _record_inventory_read(
        self, snapshot: InventorySnapshot, sequence: int, *, retained: InventorySnapshot | None = None,
        failure: str | None = None,
    ) -> InventoryReadOutcome:
        # Rebuilding another shelf from an older bundle cannot undo a newer
        # source publication. For the same bundle, completion order wins.
        if failure is None and not self._snapshot_has_trusted_topology(snapshot):
            failure = "The latest inventory refresh was incomplete."
        read = InventoryReadOutcome(
            sequence, utcnow(), (retained or snapshot).last_updated,
            {**(retained.sources if retained else {}), **snapshot.sources}, tuple(snapshot.warnings), failure,
        )
        if self._host_read is None or sequence >= self._host_read.sequence:
            self._host_read = read
        return read

    def _record_interrupted_read(self, message: str, cache_key: str | None = None) -> None:
        cached = self.peek_cached_snapshot()
        if cached is None:
            return
        host = self._host_read
        # A source read holds this lock, so only a newer source read clears its
        # failure. A failed build is cleared by a good one from the same read.
        read = InventoryReadOutcome(
            self._source_bundle_published_sequence + int(self._source_bundle_lock.locked()), utcnow(),
            host.read_at if host else cached.last_updated,
            {name: SourceStatus(enabled=True, ok=False, message=message) if status.enabled else status
             for name, status in cached.sources.items()}, (), message,
        )
        if cache_key in self._cache:
            self._retained_reads[cache_key] = read  # Another shelf's good build does not clear this one.
        if host is None or not host.failure or read.sequence >= host.sequence:
            self._host_read = read

    def _read_failure(self, snapshot: InventorySnapshot) -> InventoryReadOutcome | None:
        key = snapshot.selected_enclosure_id or SNAPSHOT_NO_ENCLOSURE_KEY
        local = self._retained_reads.get(key)
        host = self._host_read
        if host and host.failure and (local is None or (host.sequence, host.attempted_at) > (local.sequence, local.attempted_at)):
            return host
        return local

    def _inventory_note(self, snapshot: InventorySnapshot, *, waited: bool = False) -> str | None:
        if not self._snapshot_has_trusted_topology(snapshot):
            return None  # No earlier read to retain; the failed attempt speaks for itself.
        if failure := self._read_failure(snapshot):
            return failure.notice(snapshot)
        until = self._cache_until.get(snapshot.selected_enclosure_id or SNAPSHOT_NO_ENCLOSURE_KEY)
        if waited or (until is not None and utcnow() >= until):
            return self._refresh_delay_warning(snapshot, waited=waited)
        return None

    def _inventory_reply(self, snapshot: InventorySnapshot, note: str | None) -> InventorySnapshot:
        if hasattr(self, "apply_cached_smart_health"):
            snapshot = self.apply_cached_smart_health(snapshot)
        notice = self._inventory_note(snapshot) or note
        if not notice:
            return snapshot
        failure = self._read_failure(snapshot)
        key = snapshot.selected_enclosure_id or SNAPSHOT_NO_ENCLOSURE_KEY
        # A host outage applies across shelves; correlation warnings and
        # successful reads of another shelf do not.
        sources = dict(snapshot.sources)
        extra: tuple[str, ...] = ()
        if failure is not None:
            if failure is self._retained_reads.get(key):
                sources.update(failure.sources)
                extra = failure.warnings
            else:
                sources.update({k: v for k, v in failure.sources.items() if v.enabled and not v.ok})
        return snapshot.model_copy(update={
            "sources": sources,
            # A slow refresh has not failed: it stays a warning (#1125).
            "stale_notice": notice if failure else None,
            "warnings": list(dict.fromkeys([notice, *extra, *snapshot.warnings])),
        })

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
        warning separately, so view assembly can use the original read inputs.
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
        return result.value, self._inventory_note(result.value, waited=result.cache_state == "stale-hit")

    def _remove_smart_cache_keys(self, cache_keys: Iterable[Any]) -> bool:
        removed = False
        for cache_key in cache_keys:
            removed = cache_key in self._smart_cache or cache_key in self._smart_cache_until or removed
            self._smart_cache.pop(cache_key, None)
            self._smart_cache_until.pop(cache_key, None)
        return removed

    def _evict_expired_smart_cache_entries(self) -> None:
        now = utcnow()
        eviction_horizon = now - self._smart_cache_stale_retention()
        smart_until = self._smart_cache_until
        if (smart_until and min(smart_until.values()) <= eviction_horizon) or not (
            self._smart_cache.keys() <= smart_until.keys()
        ):
            expired_keys = {
                cache_key
                for cache_key in set(self._smart_cache) | set(smart_until)
                if smart_until.get(cache_key, datetime.min.replace(tzinfo=timezone.utc))
                <= eviction_horizon
            }
            if self._remove_smart_cache_keys(expired_keys):
                self._observe_inventory_cache_metrics()
        negative = self._smart_negative_cache
        if negative and min(expires_at for _summary, expires_at in negative.values()) <= now:
            for cache_key, (_summary, expires_at) in tuple(negative.items()):
                if expires_at <= now:
                    negative.pop(cache_key, None)

    def _store_smart_summary_cache(
        self,
        slot_view: SlotView,
        summary: SmartSummaryView,
        *,
        expires_at: datetime | None = None,
        expected_generation: Any = None,
        cache_key: Any = None,
    ) -> bool:
        if cache_key is None:
            cache_key = self._smart_cache_key(slot_view)
        if summary.available is False or not self._smart_disk_is_current(cache_key):
            return False
        if (
            expected_generation is not None
            and self._smart_cache_generation_token(cache_key) != expected_generation
        ):
            return False
        self._evict_expired_smart_cache_entries()
        now = utcnow()
        if expires_at is None:
            if summary.read_at is None:
                summary.read_at = now
            if (facts := getattr(self, "_smart_health_facts", None)) is not None:
                facts.record_attempt(slot_view, summary, read_at=summary.read_at)
        self._smart_cache[cache_key] = summary
        self._smart_cache_until[cache_key] = expires_at or (
            now + timedelta(seconds=max(0, int(self.settings.app.smart_cache_ttl_seconds)))
        )
        self._smart_negative_cache.pop(cache_key, None)
        return True

    def apply_cached_smart_health(self, snapshot: InventorySnapshot) -> InventorySnapshot:
        facts = getattr(self, "_smart_health_facts", None)
        return facts.apply_to_snapshot(snapshot, self.system.truenas.platform) if facts else snapshot
