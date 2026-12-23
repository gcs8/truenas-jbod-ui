from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from history_service.domain import SlotStateRecord, normalize_text

if TYPE_CHECKING:
    from history_service.store import HistoryStore

STORAGE_VIEW_SCOPE_PREFIX = "storage-view:"

# Why a scan read a scope's inventory but did not record it (#927). The codes
# and sentences are the only skip text /healthz and the dashboard publish.
SCOPE_SKIP_REASONS: dict[str, str] = {
    "api_untrusted": "The platform API was unreachable or returned degraded data.",
    "ssh_required_failed": "SSH commands needed for the bay map failed.",
    "storcli_missing": ("Bay map unavailable: StorCLI is not installed on ESXi. Install the Broadcom StorCLI VIB; "
                        "on ESXi 8, reboot the host after installation."),
    "bmc_untrusted": "The BMC could not be read.",
    "topology_incomplete": "The storage topology was incomplete.",
    "inventory_unavailable": "The inventory could not be read.",
    "storage_views_unavailable": "The storage views could not be read.",
    "untrusted": "The inventory was degraded or untrusted.",
}


@dataclass(frozen=True, slots=True)
class ScopeSnapshot:
    system_id: str
    system_label: str | None
    enclosure_id: str | None
    enclosure_label: str | None
    snapshot: dict[str, Any]


@dataclass(frozen=True, slots=True)
class EnumerationRead:
    payload: dict[str, Any]
    forced_succeeded: bool


@dataclass(slots=True)
class SystemEnumerationResult:
    system_id: str
    scopes: list[ScopeSnapshot] = field(default_factory=list)
    unreadable_scopes: list[dict[str, Any]] = field(default_factory=list)
    stage_timings: list[tuple[str, float, dict[str, Any]]] = field(default_factory=list)
    complete: bool = True
    clear_system_topology: bool = False
    clear_enclosure_topologies: list[str] = field(default_factory=list)
    clear_storage_view_topology: bool = False


def can_reuse_root_snapshot(
    root_snapshot: dict[str, Any] | None,
    system_id: str,
    *,
    force_inventory: bool = False,
    root_forced_succeeded: bool = True,
) -> bool:
    if not isinstance(root_snapshot, dict):
        return False
    if force_inventory and not root_forced_succeeded:
        return False
    if normalize_text(root_snapshot.get("selected_system_id")) != system_id:
        return False
    return "enclosures" in root_snapshot or "slots" in root_snapshot


def fresh_read_key(path: str, params: dict[str, Any]) -> tuple[Any, ...]:
    scope = tuple(
        sorted(
            (str(key), str(value))
            for key, value in params.items()
            if key not in {"fresh", "force", "reuse_sources"} and value not in {None, ""}
        )
    )
    return (path, scope)


def scope_skip_reason(snapshot: dict[str, Any]) -> str | None:
    """The SCOPE_SKIP_REASONS code that keeps this snapshot out of history, or None to record it."""
    sources = snapshot.get("sources")
    if not isinstance(sources, dict):
        sources = {}
    api_source = sources.get("api")
    if isinstance(api_source, dict) and api_source.get("enabled") and not api_source.get("ok"):
        return "api_untrusted"
    platform = normalize_text(snapshot.get("selected_system_platform"))
    bmc_source = sources.get("bmc")
    bmc_failed = isinstance(bmc_source, dict) and bmc_source.get("enabled") and not bmc_source.get("ok")
    if platform in {"linux", "esxi"}:
        # These host inventories come from SSH, not the disabled API.
        # SSH remains optional enrichment on API-backed platforms. The
        # explicit required_ok permits optional-command recovery (#927);
        # the durable identity comparison in HistoryCollector also checks the map (#989).
        ssh_source = sources.get("ssh")
        if (
            isinstance(ssh_source, dict)
            and ssh_source.get("enabled")
            and not ssh_source.get("ok")
            and ssh_source.get("required_ok") is not True
        ):
            if (platform == "esxi" and ssh_source.get("required_ok") is False
                    and ssh_source.get("unavailable_reason") == "storcli_missing"):
                return "bmc_untrusted" if bmc_failed else "storcli_missing"
            return "ssh_required_failed"
    if platform == "ipmi" and bmc_failed:
        return "bmc_untrusted"
    if platform == "quantastor":
        platform_context = snapshot.get("platform_context")
        if isinstance(platform_context, dict) and platform_context.get("topology_complete") is False:
            return "topology_incomplete"
    return None


def scope_activity_label(scope: ScopeSnapshot) -> str:
    system_label = scope.system_label or scope.system_id or "unknown system"
    enclosure_label = scope.enclosure_label or scope.enclosure_id or "default view"
    return f"{system_label} / {enclosure_label}"


def storcli_unread_text(
    store: HistoryStore,
    skipped: Iterable[tuple[ScopeSnapshot, str | None]],
    unread: set[str],
    disk_key: Callable[[SlotStateRecord], str],
    now: datetime,
) -> str:
    """Which recorded disks can't be read because StorCLI is missing, since when, and what helps (#1918)."""
    seen = {
        (row["system_id"], row["enclosure_key"]): str(row["last_seen_at"])
        for row in store.list_scopes(include_activity_counts=False)
    }
    disks: dict[str, set[str]] = {}
    last_read: dict[str, str] = {}
    for scope, reason in skipped:
        if reason != "storcli_missing":
            continue
        found = {disk_key(disk) for disk in store.get_slot_states(scope.system_id, scope.enclosure_id).values()} & unread
        if found:
            label = scope.system_label or scope.system_id
            disks.setdefault(label, set()).update(found)
            last_read[label] = max(last_read.get(label, ""), seen.get((scope.system_id, scope.enclosure_id or ""), ""))
    sentences = []
    for label, found in disks.items():
        one = len(found) == 1
        sentences.append(
            f"{len(found)} disk{'' if one else 's'} on {label} can't be read because StorCLI is missing there."
            f"{_last_read_text(last_read[label], now)}"
        )
    return " ".join([*sentences, f"Install StorCLI on the host{'s' if len(disks) > 1 else ''}."])


def _last_read_text(value: str, now: datetime) -> str:
    try:
        read = datetime.fromisoformat(value)
    except ValueError:
        return ""
    return f" Last read on {read:%b} {read.day}{'' if read.year == now.year else f', {read.year}'}."


def skipped_scope_entry(scope: ScopeSnapshot, reason: str) -> dict[str, Any]:
    return skip_entry(
        reason,
        system_id=scope.system_id,
        system_label=scope.system_label,
        enclosure_id=scope.enclosure_id,
        enclosure_label=scope.enclosure_label,
    )


def skip_entry(
    reason: str,
    *,
    system_id: str,
    system_label: str | None = None,
    enclosure_id: str | None = None,
    enclosure_label: str | None = None,
) -> dict[str, Any]:
    # The fixed sentence, never the exception text: that can name hosts.
    return {
        "system_id": system_id,
        "system_label": system_label,
        "enclosure_id": enclosure_id,
        "enclosure_label": enclosure_label,
        "reason": reason,
        "detail": SCOPE_SKIP_REASONS[reason],
    }


def build_storage_view_scopes(
    system_id: str,
    system_snapshot: dict[str, Any],
    payload: dict[str, Any],
    *,
    slot_occupancy_fn: Callable[[Any], str],
) -> list[ScopeSnapshot]:
    system_label = (
        normalize_text(payload.get("system_label"))
        or normalize_text(system_snapshot.get("selected_system_label"))
    )
    platform = normalize_text(system_snapshot.get("selected_system_platform"))
    sources = system_snapshot.get("sources") if isinstance(system_snapshot.get("sources"), dict) else {}
    scopes: list[ScopeSnapshot] = []
    for view_payload in payload.get("views") or []:
        if not isinstance(view_payload, dict):
            continue
        if normalize_text(view_payload.get("source")) != "inventory_binding":
            continue
        view_id = normalize_text(view_payload.get("id"))
        view_label = normalize_text(view_payload.get("label"))
        if not view_id or not view_label:
            continue
        slot_payloads = []
        for slot_payload in view_payload.get("slots") or []:
            if not isinstance(slot_payload, dict):
                continue
            try:
                slot_index = int(slot_payload.get("slot_index"))
            except (TypeError, ValueError):
                continue
            occupancy = slot_occupancy_fn(slot_payload)
            occupied = occupancy == "present"
            slot_payloads.append(
                {
                    "slot": slot_index,
                    "slot_label": normalize_text(slot_payload.get("slot_label")) or f"{slot_index:02d}",
                    "enclosure_id": f"{STORAGE_VIEW_SCOPE_PREFIX}{view_id}",
                    "enclosure_label": view_label,
                    "present": occupied,
                    **({"presence_known": False} if occupancy == "unknown" else {}),
                    "state": normalize_text(slot_payload.get("state")) or ("matched" if occupied else "empty"),
                    "identify_active": False,
                    "device_name": normalize_text(slot_payload.get("device_name")),
                    "serial": normalize_text(slot_payload.get("serial")),
                    "model": normalize_text(slot_payload.get("model")),
                    "gptid": normalize_text(slot_payload.get("gptid")),
                    "persistent_id_label": normalize_text(slot_payload.get("persistent_id_label")),
                    "logical_unit_id": normalize_text(slot_payload.get("logical_unit_id")),
                    "sas_address": normalize_text(slot_payload.get("sas_address")),
                    "pool_name": normalize_text(slot_payload.get("pool_name")),
                    "vdev_name": None,
                    "health": normalize_text(slot_payload.get("health")),
                    "topology_label": normalize_text(slot_payload.get("description"))
                    or normalize_text(slot_payload.get("placement_key")),
                }
            )
        if not slot_payloads:
            continue
        scopes.append(
            ScopeSnapshot(
                system_id=system_id,
                system_label=system_label,
                enclosure_id=f"{STORAGE_VIEW_SCOPE_PREFIX}{view_id}",
                enclosure_label=view_label,
                snapshot={
                    "selected_system_id": system_id,
                    "selected_system_label": system_label,
                    "selected_system_platform": platform,
                    "selected_enclosure_id": f"{STORAGE_VIEW_SCOPE_PREFIX}{view_id}",
                    "selected_enclosure_label": view_label,
                    "storage_view_id": view_id,
                    "storage_view_backing_enclosure_id": normalize_text(view_payload.get("backing_enclosure_id")),
                    "sources": sources,
                    "platform_context": system_snapshot.get("platform_context"),
                    "slots": slot_payloads,
                },
            )
        )
    return scopes
