"""Render one cluster member in the existing virtual (non-bay) inventory view."""

from __future__ import annotations

from app.config import Settings, SystemConfig
from app.models.domain import (
    EnclosureOption,
    InventorySnapshot,
    InventorySummary,
    PlatformCapability,
    SlotState,
    SlotView,
    SmartSummaryView,
    SourceStatus,
    StorageViewRuntimePayload,
    SystemOption,
    utcnow,
)
from app.models.smart_health import smart_health_result
from app.services.inventory_accounting import build_disk_retention_accounting
from app.services.parsers import format_bytes
from app.services.proxmox_api import Cluster, Member


NO_BAYS = "Proxmox reports local disks, not enclosure bays. Mapping and drive lights are unavailable."


def member_id(name: str) -> str:
    return f"virtual-system:proxmox:{name}"


def member_view(member: Member) -> EnclosureOption:
    count = len(member.disks)
    return EnclosureOption(
        id=member_id(member.name),
        name=member.name,
        label=f"{member.name} · local disks",
        kind="virtual",
        rows=1 if count else 0,
        columns=count,
        slot_count=count,
        slot_layout=[list(range(count))] if count else [],
    )


def view_runtime(system: SystemConfig, snapshot: InventorySnapshot, include_view_order: bool) -> StorageViewRuntimePayload:
    # Options and the preferred readable member belong to this snapshot, including on cache-only exports.
    order = [f"enclosure:{item.id}" for item in snapshot.enclosures] if include_view_order else []
    default_id = snapshot.platform_context.get("default_enclosure_id")
    default = f"enclosure:{default_id}" if default_id else None
    return StorageViewRuntimePayload(
        system_id=system.id, system_label=system.label or system.id, views=[], view_order=order,
        default_selection=default if default in order else None,
    )


def smart_summary(slot: SlotView) -> SmartSummaryView:
    result = smart_health_result(slot.health)
    # Any other word without a clear result is shown as the disk's health only.
    # Here it means not read, so History doesn't take it for a good disk (#2072).
    known = result is not None or slot.health in ("UNKNOWN", "SMART Disabled")
    return SmartSummaryView(
        available=result is not None,
        smart_health_status=slot.health if known else None,
        message="Proxmox API whole-disk health only; no SMART attributes were read.",
    )


def build_snapshot(
    settings: Settings,
    system: SystemConfig,
    cluster: Cluster | None,
    sources: dict[str, SourceStatus],
    warnings: list[str],
    selection: str | None,
) -> InventorySnapshot:
    members = cluster.members if cluster else []
    options = [member_view(m) for m in members]
    preferred = next((m for m in members if m.disk_census == "observed"), members[0] if members else None)
    member = next((m for m in members if member_id(m.name) == selection), preferred)
    selected = member_view(member) if member else None
    slots = []
    for index, disk in enumerate(member.disks if member else []):
        assert member is not None and selected is not None
        slots.append(
            SlotView(
                slot=index,
                slot_label=disk.device_name,
                row_index=0,
                column_index=index,
                enclosure_id=selected.id,
                enclosure_label=selected.label,
                present=True,
                identity_state="known" if disk.serial or disk.lunid else "unknown",
                physical_location_known=False,
                mapping_supported=False,
                mapping_reason=NO_BAYS,
                mapping_source="proxmox-api",
                led_supported=False,
                led_reason=NO_BAYS,
                serial=disk.serial,
                logical_unit_id=disk.lunid,
                model=disk.model,
                size_bytes=disk.size,
                size_human=format_bytes(disk.size),
                device_name=disk.device_name,
                health=disk.health,
                state=SlotState.healthy
                if smart_health_result(disk.health) == "healthy"
                else SlotState.fault
                if smart_health_result(disk.health) == "failed"
                else SlotState.unknown,
                raw_status={
                    "virtual_enclosure": True,
                    "physical_location_known": False,
                    "smart_state": disk.smart_state,
                    "member": member.name,
                },
                search_text=" ".join(filter(None, [disk.device_name, disk.serial, disk.model, disk.lunid])),
            )
        )
    retention = build_disk_retention_accounting(source_disks=member.disks if member else [], slots=slots)
    disk_census = member.disk_census if member else "not_read"
    if disk_census == "observed":
        inventory_status = "available"
    elif disk_census == "partial":
        inventory_status = "partial"
    else:
        inventory_status = "unavailable"
    if member is not None:
        # History trusts the selected member's census, not optional enrichment or a peer's read.
        sources = {
            **sources,
            "api": SourceStatus(enabled=True, ok=disk_census == "observed", message=f"Member disk census: {disk_census}."),
        }
    context = {
        "default_enclosure_id": member_id(preferred.name) if preferred else None,
        "member": member.name if member else None,
        "members": [
            {
                "name": m.name,
                "cached_status": m.cached_status,
                "uptime": m.uptime,
                "disk_census": m.disk_census,
            }
            for m in members
        ],
        "storage_definitions": cluster.storage if cluster else None,
        "disk_census": disk_census,
        "san": member.san if member else "not_read",
        "topology_complete": disk_census == "observed",
    }
    sections = [
        {
            "id": "members",
            "title": "Visible members",
            "entries": [
                {"label": m.name, "value": f"{m.cached_status} (cached); disk census: {m.disk_census}"}
                for m in members
            ],
        }
    ]
    if cluster and cluster.storage:
        sections.append(
            {
                "id": "storage",
                "title": "Configured storage (not probed)",
                "entries": [{"label": row["storage"], "value": row["type"]} for row in cluster.storage],
            }
        )
    context["details"] = {
        "title": "Proxmox VE cluster",
        "summary": "Inventory visible to the configured token.",
        "sections": sections,
    }
    return InventorySnapshot(
        last_updated=cluster.read_at if cluster is not None else utcnow(),
        slots=slots,
        enclosures=options,
        layout_slot_count=len(slots),
        layout_columns=len(slots),
        layout_rows=(selected.slot_layout or [] if selected else []),
        selected_enclosure_id=selected.id if selected else None,
        selected_enclosure_label=selected.label if selected else None,
        selected_enclosure_name=member.name if member else None,
        selected_system_id=system.id,
        selected_system_label=system.label or system.id,
        selected_system_platform="proxmox",
        systems=[
            SystemOption(id=s.id, label=s.label or s.id, platform=s.truenas.platform)
            for s in settings.systems
        ],
        refresh_interval_seconds=settings.app.refresh_interval_seconds,
        sources=sources,
        platform_context=context,
        warnings=[*warnings, NO_BAYS],
        capabilities={
            "inventory": PlatformCapability(
                label="Local disk inventory",
                status=inventory_status,
                summary="Member disk list and whole-disk health from the Proxmox API.",
                sources=["api"],
            )
        },
        summary=InventorySummary(
            disk_count=len(slots),
            enclosure_source="none",
            source_disk_count=retention.source_disk_count,
            rendered_unique_disk_count=retention.rendered_unique_disk_count,
            duplicate_disk_view_count=retention.duplicate_disk_view_count,
            unplaced_disk_count=retention.unplaced_disk_count,
        ),
    )
