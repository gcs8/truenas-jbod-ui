"""Offline hardware mirror approved for publication by the project owner.

Chassis geometry, drive models, capacities, vdev layout and known path wiring
mirror a real deployment. Every identifier, name, serial, address and telemetry
value is synthetic. Built-in chassis profiles stand in for unconfirmed faces.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
from typing import Any, Literal

from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from starlette.datastructures import URLPath
from starlette.requests import Request

from app import __version__
from app.config import (
    Settings,
    StorageViewBindingConfig,
    StorageViewConfig,
    StorageViewLayoutOverridesConfig,
    StorageViewRenderConfig,
)
from app.models.domain import (
    EnclosureOption,
    InventorySnapshot,
    InventorySummary,
    MultipathMember,
    MultipathView,
    PlatformCapability,
    SasFabricLink,
    SasFabricNode,
    SasFabricSnapshot,
    SasFabricTrace,
    SlotState,
    SlotView,
    SmartSummaryView,
    SourceStatus,
    StorageViewRuntimePayload,
    StorageViewRuntimeSlot,
    StorageViewRuntimeView,
    SystemOption,
)
from app.script_json import register_script_json_filters
from app.services.profile_registry import ProfileRegistry
from app.services.public_demo_wiring import DemoWiring, build_wiring_snapshot
from app.services.snapshot_export import SnapshotExportService
from app.services.storage_view_templates import get_storage_view_template
from app.services.storage_views import (
    build_storage_view_rows,
    ordered_storage_view_slot_indices,
    storage_view_slot_label,
    storage_view_slot_size,
)


ROOT = Path(__file__).resolve().parents[2]
PUBLIC_DEMO_FIXTURE_PATH = ROOT / "tests" / "fixtures" / "public_demo" / "public_demo.json"
PUBLIC_DEMO_HISTORY_WINDOW_HOURS = 7 * 24
SYNTHETIC_ID_PATTERN = re.compile(r"^(?:demo-[a-z0-9-]+|boot-doms|nvme-carrier-x4)$")
SYNTHETIC_SERIAL_PATTERN = re.compile(r"^DEMO-SN-[A-Z0-9-]+$")
SENSITIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private IPv4 address",
        re.compile(r"(?<![0-9])(?:10|192\.168|172\.(?:1[6-9]|2[0-9]|3[01]))\.(?:[0-9]{1,3}\.)?[0-9]{1,3}(?![0-9])"),
    ),
    ("credential field or value", re.compile(r"(?i)\b(?:password|passwd|api[_-]?key|secret|token|private[_-]?key)\b")),
    ("private key block", re.compile(r"-----BEGIN [A-Z ]+PRIVATE KEY-----")),
    ("WWN or NAA identifier", re.compile(r"(?i)\b(?:wwn|naa)\.[0-9a-f]{16,}\b")),
)


class FixtureModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PublicDemoSystem(FixtureModel):
    id: str = Field(pattern=r"^demo-[a-z0-9-]+$", max_length=64)
    label: str = Field(min_length=1, max_length=64)
    platform: Literal["core", "scale", "quantastor"]


class PublicDemoEnclosure(FixtureModel):
    id: str = Field(pattern=r"^demo-[a-z0-9-]+$", max_length=96)
    label: str = Field(min_length=1, max_length=96)
    name: str = Field(min_length=1, max_length=96)
    profile_id: Literal["supermicro-cse-946-top-60", "supermicro-ssg-6048r-front-24",
                        "supermicro-ssg-6048r-rear-12", "supermicro-ssg-2028r-shared-front-24"]


class PublicDemoEvent(FixtureModel):
    hours_before_capture: int = Field(ge=0, le=168)
    event_type: Literal["health_change", "temperature_notice"]
    previous_value: str = Field(max_length=64)
    current_value: str = Field(max_length=64)
    detail: str = Field(max_length=160)


class PublicDemoSlot(FixtureModel):
    slot: int = Field(ge=0, le=59)
    state: SlotState
    device_name: str | None = Field(default=None, pattern=r"^demo-disk-(?:[a-z]+-[a-z]+-)?[0-9]{2}$", max_length=40)
    serial: str | None = Field(default=None, pattern=r"^DEMO-SN-[A-Z]+(?:-[A-Z]+)?-[0-9]{4}$", max_length=40)
    model: Literal["WDC WUH721818AL5204", "HGST HUH728080AL5200", "SAMSUNG MZILT3T8HALS/007",
                   "ATA MK001920GWHRU", "HGST H7240AS60SUN4.0T", "WUH721414AL4204", "XS800LE70004",
                   "SAMSUNG MZILT3T8HALS0D3", "HI_SAMSU SLM5A-M3R8SS"] | None = None
    media: Literal["ssd", "hdd"] | None = None
    controllers: list[Literal[0, 1]] = Field(default_factory=list, max_length=4)
    size_bytes: int | None = Field(default=None, ge=1)
    size_human: str | None = Field(default=None, max_length=32)
    pool_name: str | None = Field(default=None, pattern=r"^demo-[a-z0-9-]+$", max_length=64)
    vdev_name: str | None = Field(
        default=None,
        pattern=r"^(?:(?:raidz2|mirror|spare)-[0-9]+|spares)$",
        max_length=32,
    )
    vdev_class: Literal["data", "special", "spare"] | None = None
    health: Literal["ONLINE", "AVAILABLE"] | None = None
    temperature_c: int | None = Field(default=None, ge=15, le=60)
    power_on_hours: int | None = Field(default=None, ge=0, le=200_000)
    bytes_read: int | None = Field(default=None, ge=0)
    bytes_written: int | None = Field(default=None, ge=0)
    event: PublicDemoEvent | None = None

    @model_validator(mode="after")
    def validate_presence_shape(self) -> "PublicDemoSlot":
        populated = self.state != SlotState.empty
        values = (self.device_name, self.serial, self.model, self.size_bytes, self.size_human)
        if populated and any(value is None for value in values):
            raise ValueError("populated demo slots require device, serial, model, and size fields")
        if not populated and (self.controllers or any(value is not None for value in values)):
            raise ValueError("empty demo slots cannot carry disk identity fields")
        return self


class PublicDemoStorageSlot(FixtureModel):
    slot_index: int = Field(ge=0, le=15)
    m2_form_factor: Literal["2230", "2242", "2260", "2280", "22110"] | None = None
    occupied: bool
    device_name: str | None = Field(default=None, pattern=r"^demo-(?:boot|nvme)-[0-9]{2}$", max_length=32)
    serial: str | None = Field(default=None, pattern=r"^DEMO-SN-(?:BOOT|NVME)-[0-9]{4}$", max_length=32)
    model: Literal["SuperMicro SSD", "Samsung SSD 970 EVO 2TB", "INTEL SSDPEL1K200GA",
                   "Virtual_disk", "ATA SuperMicro SSD"] | None = None
    vdev_name: Literal["mirror-9", "cache"] | None = None
    vdev_class: Literal["log", "cache"] | None = None
    size_bytes: int | None = Field(default=None, ge=1)
    size_human: str | None = Field(default=None, max_length=32)
    pool_name: str | None = Field(default=None, pattern=r"^demo-[a-z0-9-]+$", max_length=64)
    health: Literal["ONLINE"] | None = None
    temperature_c: int | None = Field(default=None, ge=15, le=70)
    power_on_hours: int | None = Field(default=None, ge=0, le=200_000)
    bytes_read: int | None = Field(default=None, ge=0)
    bytes_written: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_occupied_shape(self) -> "PublicDemoStorageSlot":
        values = (self.device_name, self.serial, self.model, self.size_bytes, self.size_human)
        if self.occupied and any(value is None for value in values):
            raise ValueError("occupied demo storage slots require identity and size fields")
        if not self.occupied and any(value is not None for value in values):
            raise ValueError("empty demo storage slots cannot carry disk identity fields")
        if (self.vdev_class, self.vdev_name) not in {(None, None), ("cache", "cache"), ("log", "mirror-9")}:
            raise ValueError("storage slot role and vdev do not agree")
        if self.vdev_name and (not self.occupied or not self.pool_name):
            raise ValueError("storage slot vdev requires an occupied disk in a pool")
        return self


class PublicDemoStorageView(FixtureModel):
    id: str = Field(pattern=r"^(?:boot-doms|nvme-carrier-x4|demo-[a-z0-9-]+)$", max_length=64)
    label: str = Field(pattern=r"^Demo [A-Za-z0-9 -]+$", max_length=64)
    kind: Literal["boot_devices", "nvme_carrier"]
    template_id: Literal["satadom-pair-2", "nvme-carrier-4", "embedded-boot-media-1"]
    order: int = Field(ge=0, le=100)
    slots: list[PublicDemoStorageSlot] = Field(min_length=1, max_length=16)


class PublicDemoFabricPath(FixtureModel):
    id: str = Field(pattern=r"^demo-[a-z0-9-]+$", max_length=64)
    label: str = Field(min_length=1, max_length=64)
    state: Literal["active", "passive", "degraded", "fail"]
    slot_numbers: list[int] = Field(min_length=1, max_length=60)

    @field_validator("slot_numbers")
    @classmethod
    def validate_slot_numbers(cls, value: list[int]) -> list[int]:
        if value != sorted(set(value)) or min(value) < 0 or max(value) > 59:
            raise ValueError("fabric bay numbers must be unique, ordered and in range")
        return value


class PublicDemoFabricController(FixtureModel):
    id: str = Field(pattern=r"^demo-[a-z0-9-]+$", max_length=64)
    label: str = Field(min_length=1, max_length=64)
    device: str = Field(pattern=r"^demo-[a-z0-9]+$", max_length=32)
    firmware: str = Field(pattern=r"^[0-9]{2}(?:\.[0-9]{2}){3}$")
    temperature_c: int = Field(ge=0, le=120)
    enclosure_label: str = Field(min_length=1, max_length=64)
    paths: list[PublicDemoFabricPath] = Field(min_length=1, max_length=4)

    @property
    def slot_numbers(self) -> list[int]:
        return [slot_number for path in self.paths for slot_number in path.slot_numbers]


class PublicDemoStorageFabric(FixtureModel):
    wiring: DemoWiring | None = None
    controllers: list[PublicDemoFabricController] = Field(min_length=2, max_length=2)

    @model_validator(mode="after")
    def validate_bay_coverage(self) -> "PublicDemoStorageFabric":
        for controller in self.controllers:
            if len(set(controller.slot_numbers)) != len(controller.slot_numbers):
                raise ValueError("fabric path lists overlap on one controller")
        if not any(path.state != "active" for controller in self.controllers for path in controller.paths):
            raise ValueError("storage fabric must declare at least one non-active path")
        return self


class DemoShelf(PublicDemoEnclosure):
    slots: list[PublicDemoSlot] = Field(min_length=1, max_length=60)
    storage_fabric: PublicDemoStorageFabric | None = None
    attached_address: str | None = Field(default=None, pattern=r"^demo-sas-[a-z0-9-]+$", max_length=64)
    shared_with: str | None = Field(default=None, pattern=r"^demo-[a-z0-9-]+$", max_length=96)

    @model_validator(mode="after")
    def validate_geometry(self) -> "DemoShelf":
        expected = int(self.profile_id.rsplit("-", 1)[1])
        if [s.slot for s in self.slots] != list(range(expected)):
            raise ValueError("bay sequence does not match the profile")
        if self.storage_fabric:
            wiring = self.storage_fabric.wiring
            if wiring:
                if {n for group in wiring.enclosure_bays for n in group} != {s.slot for s in self.slots}:
                    raise ValueError("wiring must cover the selected enclosure")
                wired = {d.controller: {n for chip in d.expanders for n, _ in chip.ports} for d in wiring.domains}
                if wired != {c.id: set(c.slot_numbers) for c in self.storage_fabric.controllers}:
                    raise ValueError("wired ports must match controller bay membership")
            for slot in self.slots:
                paths = [i for i, c in enumerate(self.storage_fabric.controllers) if slot.slot in c.slot_numbers]
                if paths != slot.controllers:
                    raise ValueError("controller membership must match bay path count")
        return self


class DemoSystem(PublicDemoSystem):
    pools: list[str] = Field(min_length=1, max_length=8)
    topology_note: Literal["Selected shelf shows pool membership.", "Pool membership and cable routing not included.",
                           "Shared shelf shown from each head; cable routing and pool membership not included."]
    enclosures: list[DemoShelf] = Field(min_length=1, max_length=4)
    storage_views: list[PublicDemoStorageView] = Field(max_length=4)

    @model_validator(mode="after")
    def validate_selections(self) -> "DemoSystem":
        if len(set(self.pools)) != len(self.pools) or any(not re.fullmatch(r"demo-[a-z0-9-]+", p) for p in self.pools):
            raise ValueError("pool names must be unique synthetic IDs")
        if any(s.pool_name and s.pool_name not in self.pools for e in [*self.enclosures, *self.storage_views] for s in e.slots):
            raise ValueError("pool reference is outside the system")
        shelves = {e.id: e for e in self.enclosures}
        for shelf in self.enclosures:
            if shelf.shared_with is None:
                continue
            peer = shelves.get(shelf.shared_with)
            if not peer or peer is shelf or peer.shared_with or peer.profile_id != shelf.profile_id or peer.slots != shelf.slots:
                raise ValueError("shared presentations must refer to the same physical bays and disks")
        options = [x.id for x in [*self.enclosures, *self.storage_views]]
        if len(options) != len(set(options)):
            raise ValueError("duplicate selection within system")
        return self


class PublicDemoFixture(FixtureModel):
    schema_version: Literal[2]
    provenance: Literal["owner-approved-hardware-mirror"] = Field(description=(
        "The project owner approved mirroring a real deployment's chassis geometry, drive models, "
        "capacities, vdev layout and known path wiring. All identifiers, names, serials, addresses "
        "and telemetry values are synthetic."
    ))
    generated_at: datetime
    history_window_hours: Literal[168]
    history_sample_offsets_hours: list[int] = Field(min_length=2, max_length=24)
    default_system_id: str = Field(pattern=r"^demo-[a-z0-9-]+$")
    systems: list[DemoSystem] = Field(min_length=1, max_length=8)

    def scope(self, system_id: str | None = None, shelf_id: str | None = None) -> "DemoScope":
        system = next(s for s in self.systems if s.id == (system_id or self.default_system_id))
        shelf = next(e for e in system.enclosures if e.id == shelf_id) if shelf_id else system.enclosures[0]
        return DemoScope(self, system, shelf)

    @field_validator("generated_at")
    @classmethod
    def require_utc_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() != timedelta(0):
            raise ValueError("generated_at must be timezone-aware UTC")
        return value

    @field_validator("history_sample_offsets_hours")
    @classmethod
    def validate_offsets(cls, value: list[int]) -> list[int]:
        if value != sorted(set(value), reverse=True) or value[-1] != 0:
            raise ValueError("history offsets must be unique, descending, and end at zero")
        if any(offset < 0 or offset > PUBLIC_DEMO_HISTORY_WINDOW_HOURS for offset in value):
            raise ValueError("history offsets must stay inside the fixture window")
        return value

    @model_validator(mode="after")
    def validate_complete_fixture(self) -> "PublicDemoFixture":
        ids = [system.id for system in self.systems]
        if len(ids) != len(set(ids)) or self.default_system_id not in ids:
            raise ValueError("system IDs must be unique and include the default")
        for view in (v for system in self.systems for v in system.storage_views):
            if (view.template_id == "nvme-carrier-4") != (view.kind == "nvme_carrier"):
                raise ValueError("carrier kind and template must agree")
            if view.template_id != "nvme-carrier-4" and any(slot.m2_form_factor is not None for slot in view.slots):
                raise ValueError("only M.2 carrier slots may declare a module form factor")
            slot_indices = {slot.slot_index for slot in view.slots}
            if len(slot_indices) != len(view.slots):
                raise ValueError(f"storage view {view.id} has duplicate slot indices")
            template = get_storage_view_template(view.template_id)
            if template is None:
                raise ValueError(f"storage view {view.id} references an unknown template")
            template_slot_indices = {
                slot_index
                for row in template.slot_layout
                for slot_index in row
                if slot_index is not None
            }
            if slot_indices != template_slot_indices:
                expected = ", ".join(str(slot_index) for slot_index in sorted(template_slot_indices))
                raise ValueError(
                    f"storage view {view.id} must declare exactly template slots {expected}"
                )
        return self


@dataclass(frozen=True)
class DemoScope:
    catalog: PublicDemoFixture
    system: DemoSystem
    enclosure: DemoShelf

    @property
    def slots(self) -> list[PublicDemoSlot]:
        return self.enclosure.slots

    @property
    def storage_views(self) -> list[PublicDemoStorageView]:
        return self.system.storage_views

    @property
    def generated_at(self) -> datetime:
        return self.catalog.generated_at

    @property
    def history_sample_offsets_hours(self) -> list[int]:
        return self.catalog.history_sample_offsets_hours


@dataclass(frozen=True)
class PublicDemoSnapshotBundle:
    primary_snapshot: InventorySnapshot
    live_enclosure_snapshots: dict[str, InventorySnapshot]
    smart_summary_cache: dict[str, dict[str, Any]]
    live_enclosure_smart_summary_cache: dict[str, dict[str, dict[str, Any]]]
    storage_view_runtime: StorageViewRuntimePayload
    storage_view_smart_summary_cache: dict[str, dict[str, dict[str, Any]]]
    sas_fabric: SasFabricSnapshot | None


class PublicDemoHistoryBackend:
    configured = True

    def __init__(self, fixture: DemoScope) -> None:
        self.fixture = fixture

    async def get_status(self) -> dict[str, Any]:
        tracked = sum(len(x.slots) for x in [*self.fixture.system.enclosures, *self.fixture.storage_views])
        samples = tracked * len(self.fixture.history_sample_offsets_hours) * 4
        return {
            "configured": True,
            "available": True,
            "detail": None,
            "counts": {"tracked_slots": tracked, "metric_samples": samples},
            "collector": {"last_completed_at": self.fixture.generated_at.isoformat()},
        }

    async def get_scope_history(
        self,
        *,
        system_id: str | None,
        enclosure_id: str | None,
        slots: list[int],
        window_hours: int | None = None,
        **_: Any,
    ) -> dict[int, dict[str, Any]]:
        source_slots = _history_source_slots(self.fixture, enclosure_id)
        return {
            slot: _history_payload(
                self.fixture,
                source_slots.get(slot),
                slot=slot,
                system_id=system_id,
                enclosure_id=enclosure_id,
            )
            for slot in slots
        }


def load_public_demo_fixture(path: Path = PUBLIC_DEMO_FIXTURE_PATH) -> PublicDemoFixture:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Unable to load deterministic public demo fixture: {path}") from exc
    fixture = PublicDemoFixture.model_validate(payload)
    validate_public_demo_fixture_privacy(fixture)
    return fixture


def validate_public_demo_fixture_privacy(fixture: PublicDemoFixture) -> None:
    fixture_text = fixture.model_dump_json()
    for label, pattern in SENSITIVE_PATTERNS:
        if pattern.search(fixture_text):
            raise ValueError(f"public demo fixture contains forbidden {label}")
    identifiers = [item.id for s in fixture.systems for item in [s, *s.enclosures, *s.storage_views]]
    if any(not SYNTHETIC_ID_PATTERN.fullmatch(value) for value in identifiers):
        raise ValueError("public demo fixture contains a non-synthetic identifier")
    serials = [
        slot.serial
        for system in fixture.systems
        for item in [*system.enclosures, *system.storage_views]
        for slot in item.slots
        if slot.serial
    ]
    if any(not SYNTHETIC_SERIAL_PATTERN.fullmatch(value) for value in serials):
        raise ValueError("public demo fixture contains a non-synthetic serial")


def _demo_fabric_link(source: str, target: str, kind: str, slots: list[int], *,
                      state: str | None = None, slot: int | None = None) -> SasFabricLink:
    suffix = "" if slot is None else f":{slot}"
    return SasFabricLink(id=f"{kind}:{source}->{target}{suffix}", source=source, target=target,
                         kind=kind, status=state, slot=slot, related_slots=slots)


def _demo_member_device(slot: PublicDemoSlot, index: int) -> str:
    disk = (slot.serial or "").removeprefix("DEMO-SN-").lower()
    return f"demo-path-{disk}-{index}"


def build_public_demo_sas_fabric(
    *,
    fixture: DemoScope | None = None,
) -> SasFabricSnapshot | None:
    """
    Build the public demo's offline map of the known path wiring.

    Every value comes from the checked-in fixture seed or is derived from it,
    so the payload is deterministic and carries no real controller, expander,
    enclosure or address identifier. Multiple controllers can reach the same
    bay. No expander or physical cable is inferred from that observation.
    """

    source = fixture or load_public_demo_fixture().scope()
    seed = source.enclosure.storage_fabric
    if seed is None:
        return None
    if seed.wiring is not None:
        return build_wiring_snapshot(source, seed.wiring, member_device=_demo_member_device)
    slots_by_number = {slot.slot: slot for slot in source.slots}

    nodes: list[SasFabricNode] = [
        SasFabricNode(
            id="host",
            kind="host",
            label=source.system.label,
            status="online",
            metrics={"slot_count": len(source.slots), "controller_count": len(seed.controllers)},
            evidence=["Owner-approved hardware mirror"],
        )
    ]
    controllers: list[dict[str, Any]] = []
    enclosures: list[dict[str, Any]] = []
    paths: list[dict[str, Any]] = []
    traces: list[SasFabricTrace] = []
    links: list[SasFabricLink] = []
    # As in the live CORE producer, the selected enclosure owns one bay:<n>
    # trace per inventory slot, including bays without observed paths.
    bays: dict[int, SasFabricTrace] = {}
    for slot in source.slots:
        bay_id = f"bay:{slot.slot}"
        label = f"Bay {slot.slot:02d}"
        nodes.append(SasFabricNode(id=bay_id, kind="bay", label=label, slot=slot.slot,
                                   status=slot.state.value, related_slots=[slot.slot]))
        bays[slot.slot] = SasFabricTrace(
            id=bay_id, label=label, kind="bay", node_ids=["host", bay_id], slots=[slot.slot],
            metrics={"device_name": slot.device_name, "pool_name": slot.pool_name,
                     "vdev_name": slot.vdev_name, "path_states": []},
            evidence=["Owner-approved hardware mirror"],
        )

    for controller in seed.controllers:
        controller_id = f"controller:{controller.id}"
        controller_slots = sorted(controller.slot_numbers)
        path_counts = {
            "active": sum(len(path.slot_numbers) for path in controller.paths if path.state == "active"),
            "passive": sum(len(path.slot_numbers) for path in controller.paths if path.state == "passive"),
            "fail": sum(len(path.slot_numbers) for path in controller.paths if path.state == "fail"),
            "degraded": sum(len(path.slot_numbers) for path in controller.paths if path.state == "degraded"),
            "total": len(controller_slots),
        }
        degraded = path_counts["fail"] > 0 or path_counts["degraded"] > 0
        nodes.append(
            SasFabricNode(
                id=controller_id,
                kind="controller",
                label=controller.id,
                display_label=controller.label,
                raw_id=controller.device,
                status="degraded" if degraded else "online",
                related_slots=controller_slots,
                metrics={
                    "temperature": controller.temperature_c,
                    "firmware": controller.firmware,
                    "path_counts": path_counts,
                },
                evidence=["Owner-approved hardware mirror"],
            )
        )
        controllers.append(
            {
                "id": controller_id,
                "name": controller.id,
                "display_label": controller.label,
                "device": controller.device,
                "firmware": controller.firmware,
                "temperature": controller.temperature_c,
                "related_slots": controller_slots,
                "path_counts": path_counts,
            }
        )
        enclosure_id = f"ses-enclosure:{controller.id}"
        nodes.append(
            SasFabricNode(
                id=enclosure_id,
                kind="ses-enclosure",
                label=controller.enclosure_label,
                display_label=controller.enclosure_label,
                status="degraded" if degraded else "online",
                controller_id=controller_id,
                related_slots=controller_slots,
                metrics={"slot_count": len(controller_slots)},
                evidence=["Owner-approved hardware mirror"],
            )
        )
        enclosures.append(
            {
                "id": enclosure_id,
                "label": controller.enclosure_label,
                "controller_id": controller_id,
                "related_slots": controller_slots,
            }
        )
        host_link = _demo_fabric_link("host", controller_id, "host-controller", controller_slots)
        links.append(host_link)
        for path in controller.paths:
            path_id = f"path:{controller.id}:{path.id}"
            path_slots = path.slot_numbers
            nodes.append(SasFabricNode(id=path_id, kind="path", label=path.label, status=path.state,
                                       controller_id=controller_id, related_slots=path_slots))
            path_link = _demo_fabric_link(controller_id, path_id, "controller-path", path_slots, state=path.state)
            links.append(path_link)
            paths.append(
                {
                    "id": path_id,
                    "controller": controller.id,
                    "display_label": f"{controller.label} / {path.label}",
                    "state": path.state,
                    "count": len(path_slots),
                    "slots": path_slots,
                }
            )
            traces.append(
                SasFabricTrace(
                    id=path_id,
                    label=f"{controller.label} / {path.label}",
                    display_label=f"{controller.label} / {path.label}",
                    kind="path",
                    node_ids=["host", controller_id, path_id, enclosure_id],
                    link_ids=[host_link.id, path_link.id],
                    slots=path_slots,
                    metrics={"state": path.state, "count": len(path_slots)},
                    evidence=["Owner-approved hardware mirror"],
                )
            )
            for slot_number in path_slots:
                slot = slots_by_number[slot_number]
                bay = bays[slot_number]
                bay_link = _demo_fabric_link(path_id, bay.id, "path-bay", [slot_number],
                                            state=path.state, slot=slot_number)
                links.append(bay_link)
                bay.node_ids.extend([controller_id, path_id, enclosure_id])
                bay.link_ids.extend([host_link.id, path_link.id, bay_link.id])
                # The fixture validates slot.controllers in this same controller order.
                members = bay.metrics["path_states"]
                members.append({
                    "controller": controller.id, "state": path.state,
                    "device_name": _demo_member_device(slot, len(members)),
                })
                traces.append(
                    SasFabricTrace(
                        id=f"bay:{controller.id}:{slot_number}",
                        label=f"Bay {slot_number:02d}",
                        kind="bay",
                        node_ids=[controller_id, enclosure_id],
                        slots=[slot_number],
                        metrics={
                            "state": path.state,
                            "occupied": slot.state != SlotState.empty,
                        },
                        evidence=["Owner-approved hardware mirror"],
                    )
                )

    traces.extend(bays.values())
    traces.sort(key=lambda trace: (trace.kind != "path", trace.id))
    return SasFabricSnapshot(
        available=True,
        system_id=source.system.id,
        system_label=source.system.label,
        platform=source.system.platform,
        selected_enclosure_id=source.enclosure.id,
        selected_enclosure_label=source.enclosure.label,
        generated_at=source.generated_at,
        snapshot_cache_state="hit",
        source_cache_state="hit",
        nodes=nodes,
        links=links,
        traces=traces,
        controllers=controllers,
        expanders=[],
        enclosures=enclosures,
        paths=paths,
        warnings=[
            "This offline map mirrors known paths. Controller names, addresses and readings are synthetic.",
        ],
        raw={"fabric_domain": "sas_fabric", "fabric_kind": "core_mpr"},
    )


def build_public_demo_snapshot_bundle(
    *,
    fixture: PublicDemoFixture | None = None,
    system_id: str | None = None,
    settings: Settings | None = None,
) -> PublicDemoSnapshotBundle:
    catalog = fixture or load_public_demo_fixture()
    source = catalog.scope(system_id)
    shelves = [_build_demo_shelf(catalog.scope(source.system.id, shelf.id), settings) for shelf in source.system.enclosures]
    primary = shelves[0]
    snapshots = {shelf.id: b.primary_snapshot for shelf, b in zip(source.system.enclosures, shelves)}
    options = [snapshot.enclosures[0] for snapshot in snapshots.values()]
    for snapshot in snapshots.values():
        snapshot.enclosures = options
        snapshot.summary.enclosure_count = len(options)
    return PublicDemoSnapshotBundle(primary.primary_snapshot, snapshots, primary.smart_summary_cache,
                                    {shelf.id: b.smart_summary_cache for shelf, b in zip(source.system.enclosures, shelves)},
                                    primary.storage_view_runtime, primary.storage_view_smart_summary_cache, primary.sas_fabric)


def _build_demo_shelf(source: DemoScope, settings: Settings | None) -> PublicDemoSnapshotBundle:
    resolved_settings = settings or Settings()
    profile = ProfileRegistry(resolved_settings).get(source.enclosure.profile_id)
    if profile is None:
        raise RuntimeError(f"Built-in public demo profile is missing: {source.enclosure.profile_id}")
    profile = profile.model_copy(
        update={
            "eyebrow": "Demo",
            "summary": f"{source.enclosure.label}. Click a bay to inspect its disk, capacity and sample history.",
            "panel_title": source.enclosure.label,
        }
    )
    systems = [SystemOption(id=s.id, label=s.label, platform=s.platform) for s in source.catalog.systems]
    enclosures = [
        EnclosureOption(
            id=source.enclosure.id,
            label=source.enclosure.label,
            name=source.enclosure.name,
            profile_id=profile.id,
            rows=profile.rows,
            columns=profile.columns,
            slot_count=profile.slot_count,
            slot_layout=profile.slot_layout,
        )
    ]
    slots = [_slot_view(source, fixture_slot, profile.slot_layout) for fixture_slot in source.slots]
    snapshot = InventorySnapshot(
        slots=slots,
        layout_rows=profile.slot_layout,
        layout_slot_count=len(slots),
        layout_columns=profile.columns,
        last_updated=source.generated_at,
        generated_at=source.generated_at,
        refresh_interval_seconds=30,
        selected_system_id=source.system.id,
        selected_system_label=source.system.label,
        selected_system_platform=source.system.platform,
        selected_enclosure_id=source.enclosure.id,
        selected_enclosure_label=source.enclosure.label,
        selected_enclosure_name=source.enclosure.name,
        selected_profile=profile,
        systems=systems,
        enclosures=enclosures,
        platform_context={
            "platform": f"Demo {source.system.platform.upper()}",
            "demo_fixture": True,
            "demo_source": source.catalog.provenance,
            "identifier_policy": "Every identifier, name, serial, address and telemetry value is synthetic.",
        },
        sources={
            "api": SourceStatus(enabled=False, ok=True, message="Offline hardware mirror; no API is configured."),
            "ssh": SourceStatus(enabled=False, ok=True, message="Offline hardware mirror; no SSH is configured."),
        },
        capabilities={
            "physical_slots": PlatformCapability(
                label="Physical Slots",
                status="available",
                summary=f"This fixture includes the {len(source.slots)}-bay layout.",
                sources=["Owner-approved hardware mirror"],
            ),
            "smart_detail": PlatformCapability(
                label="SMART Detail",
                status="available",
                summary="Saved SMART details are included for occupied demo bays.",
                sources=["Synthetic SMART samples"],
            ),
            "identify": PlatformCapability(
                label="Identify LEDs",
                status="unsupported",
                summary="Locate lights are unavailable in an offline copy.",
                sources=["offline snapshot"],
            ),
        },
        summary=InventorySummary(
            disk_count=sum(slot.state != SlotState.empty for slot in slots),
            pool_count=len(source.system.pools),
            enclosure_count=1,
            mapped_slot_count=sum(slot.state != SlotState.empty for slot in slots),
            manual_mapping_count=0,
            ssh_slot_hint_count=0,
        ),
        warnings=[
            source.system.topology_note,
            "No storage system, credentials, history service or LED controls are connected to this page.",
        ],
    )
    smart = {
        str(slot.slot): _smart_summary(slot).model_dump(mode="json", exclude_none=True)
        for slot in source.slots
        if slot.state != SlotState.empty
    }
    runtime = _storage_view_runtime(source)
    storage_smart = {
        view.id: {
            str(slot.slot_index): _smart_summary(slot).model_dump(mode="json", exclude_none=True)
            for slot in view.slots
            if slot.occupied
        }
        for view in source.storage_views
    }
    return PublicDemoSnapshotBundle(
        primary_snapshot=snapshot,
        live_enclosure_snapshots={source.enclosure.id: snapshot},
        smart_summary_cache=smart,
        live_enclosure_smart_summary_cache={source.enclosure.id: smart},
        storage_view_runtime=runtime,
        storage_view_smart_summary_cache=storage_smart,
        sas_fabric=build_public_demo_sas_fabric(fixture=source),
    )


def _offline_system_packet(catalog: PublicDemoFixture, system: DemoSystem, settings: Settings) -> dict[str, Any]:
    scope = catalog.scope(system.id)
    bundle = build_public_demo_snapshot_bundle(fixture=catalog, system_id=system.id, settings=settings)
    histories = {}
    for selection, slots in [*((e.id, e.slots) for e in system.enclosures),
                             *((f"storage-view:{v.id}", v.slots) for v in system.storage_views)]:
        for item in slots:
            index = item.slot if isinstance(item, PublicDemoSlot) else item.slot_index
            histories[f"{system.id}|{selection}|{index}"] = _history_payload(
                scope, item, slot=index, system_id=system.id, enclosure_id=selection)
    tracked = [h for h in histories.values() if h["available"]]
    return {
        "preloadedHistorySummary": {"counts": {"tracked_slots": len(tracked), "metric_sample_count": sum(
            sum(h["sample_counts"].values()) for h in tracked)}, "collector": {"last_completed_at": scope.generated_at.isoformat()}},
        "snapshot": bundle.primary_snapshot.model_dump(mode="json", exclude_none=True),
        "storageViewsRuntime": bundle.storage_view_runtime.model_dump(mode="json", exclude_none=True),
        "preloadedSnapshotsByEnclosure": {k: v.model_dump(mode="json", exclude_none=True)
                                         for k, v in bundle.live_enclosure_snapshots.items()},
        "preloadedSnapshotSmartSummaries": bundle.live_enclosure_smart_summary_cache,
        "preloadedStorageViewSmartSummaries": bundle.storage_view_smart_summary_cache,
        "preloadedHistoryBySlot": histories,
        "preloadedSasFabric": bundle.sas_fabric.model_dump(mode="json") if bundle.sas_fabric else None,
    }


async def build_public_demo_html(
    *,
    fixture_path: Path = PUBLIC_DEMO_FIXTURE_PATH,
    settings: Settings | None = None,
) -> str:
    fixture = load_public_demo_fixture(fixture_path)
    resolved_settings = settings or Settings()
    templates = Jinja2Templates(directory=str(ROOT / "app" / "templates"))
    register_script_json_filters(templates.env)
    bundle = build_public_demo_snapshot_bundle(fixture=fixture, settings=resolved_settings)
    exporter = SnapshotExportService(
        resolved_settings,
        PublicDemoHistoryBackend(fixture.scope()),
        templates,
        embed_all_images=True,
        demo_systems_json=json.dumps({
            system.id: _offline_system_packet(fixture, system, resolved_settings)
            for system in fixture.systems if system.id != fixture.default_system_id
        }, separators=(",", ":")),
    )
    rendered = await exporter.build_enclosure_snapshot_html(
        request=build_static_demo_request(),
        snapshot=bundle.primary_snapshot,
        smart_summary_cache=bundle.smart_summary_cache,
        live_enclosure_snapshots=bundle.live_enclosure_snapshots,
        live_enclosure_smart_summary_cache=bundle.live_enclosure_smart_summary_cache,
        storage_view_runtime=bundle.storage_view_runtime,
        storage_view_smart_summary_cache=bundle.storage_view_smart_summary_cache,
        sas_fabric=bundle.sas_fabric,
        selected_slot=None,
        history_window_hours=fixture.history_window_hours,
        history_panel_open=True,
        io_chart_mode="total",
        generated_at=fixture.generated_at,
        identifier_policy_label="Synthetic IDs",
        identifier_policy_note="Disk models and capacities describe hardware. Identifiers and measurements are synthetic.",
    )
    return _attach_demo_fabric_page(rendered.html, templates=templates, snapshot=bundle.primary_snapshot,
                                    fabric=bundle.sas_fabric)


# Inlined in this order after the enclosure page's own scripts.
DEMO_FABRIC_ASSETS = (
    "sas_fabric_topology.css",
    "public_demo_fabric.js",
    "sas_fabric_transport.js",
    "sas_fabric_topology_layout.js",
    "sas_fabric_topology_ui.js",
    "sas_fabric_topology_evidence.js",
    "sas_fabric_topology.js",
    "sas_fabric_view.js",
)
_DEMO_FABRIC_OPEN_LINK = '<a class="button secondary small hidden" id="demo-open-fabric" href="#demo-storage-fabric">Open full page</a>'


def _demo_replace_once(html: str, needle: str, replacement: str) -> str:
    if html.count(needle) != 1:
        raise RuntimeError(f"public demo page anchor is missing or repeated: {needle[:80]}")
    return html.replace(needle, replacement, 1)


def _attach_demo_fabric_page(
    html: str,
    *,
    templates: Jinja2Templates,
    snapshot: InventorySnapshot,
    fabric: SasFabricSnapshot | None,
) -> str:
    """
    Add the saved full Storage Fabric page to the public demo document only.

    The shared index and Storage Fabric templates stay unchanged. The page body
    is rendered from ``sas_fabric.html`` and its assets are inlined, so the
    offline copy makes no request. ``public_demo_fabric.js`` builds the page
    bootstrap from the enclosure page's saved data at load.
    """
    if fabric is None:
        return html
    request = build_static_demo_request()
    template = templates.env.get_template("sas_fabric.html")
    context = template.new_context({
        "request": request, "snapshot": snapshot, "fabric": fabric, "app_version": __version__,
        "bootstrap_json": "null",
    })
    body = "".join(template.blocks["body"](context))
    stylesheet = f'<link rel="stylesheet" href="{request.url_for("static", path="sas_fabric_topology.css")}?v={__version__}">'
    body = _demo_replace_once(body, stylesheet, "")
    body = _demo_replace_once(body, "<script>\n  window.SAS_FABRIC_BOOTSTRAP = null;\n</script>", "")
    assets = []
    for name in DEMO_FABRIC_ASSETS:
        source = (ROOT / "app" / "static" / name).read_text(encoding="utf-8")
        tag = "style" if name.endswith(".css") else "script"
        assets.append(f'<{tag} data-inline-source="{name}">\n{source}\n</{tag}>')
    refresh = re.search(r'<button [^>]*id="sas-fabric-refresh-button"[^>]*>\s*Refresh connections\s*</button>', html)
    if refresh is None or html.count('id="sas-fabric-refresh-button"') != 1:
        raise RuntimeError("public demo page anchor is missing or repeated: sas-fabric-refresh-button")
    html = html[:refresh.end()] + "\n" + _DEMO_FABRIC_OPEN_LINK + html[refresh.end():]
    page = f'<div id="demo-storage-fabric" hidden>\n{body}\n</div>\n' + "\n".join(assets) + "\n"
    end = html.rfind("</body>")
    if end < 0:
        raise RuntimeError("public demo page anchor is missing: </body>")
    return html[:end] + page + html[end:]


def build_static_demo_request() -> Request:
    request = Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "https",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 1234),
            "server": ("public-demo.invalid", 443),
            "root_path": "",
            "app": None,
        }
    )
    request.scope["app"] = type(
        "StaticDemoApp",
        (),
        {"url_path_for": lambda _, name, **params: URLPath(f"/static/{params['path']}")},
    )()
    return request


def _slot_view(
    fixture: DemoScope,
    source: PublicDemoSlot,
    layout: list[list[int | None]],
) -> SlotView:
    coordinates = {
        int(slot): (row_index, column_index)
        for row_index, row in enumerate(layout)
        for column_index, slot in enumerate(row)
        if slot is not None
    }
    row_index, column_index = coordinates[source.slot]
    occupied = source.state != SlotState.empty
    disk = (source.serial or "").removeprefix("DEMO-SN-").lower()
    fabric = fixture.enclosure.storage_fabric
    member_states = {i: path.state.upper() for i, c in enumerate(fabric.controllers if fabric else [])
                     for path in c.paths if source.slot in path.slot_numbers}
    members = [MultipathMember(device_name=_demo_member_device(source, n), controller_label=f"demo-hba-{controller}",
                               state=member_states.get(controller, "PASSIVE" if n else "ACTIVE"))
               for n, controller in enumerate(source.controllers)]
    return SlotView(
        slot=source.slot,
        slot_label=f"{source.slot:02d}",
        row_index=row_index,
        column_index=column_index,
        enclosure_id=fixture.enclosure.id,
        enclosure_label=fixture.enclosure.label,
        enclosure_name=fixture.enclosure.name,
        present=occupied,
        multipath=(MultipathView(name=f"demo-mpath-{disk}", device_name=source.device_name or "", members=members)
                   if members else None),
        attached_sas_address=fixture.enclosure.attached_address if occupied else None,
        state=source.state,
        identify_active=False,
        device_name=source.device_name,
        smart_device_names=[source.device_name] if source.device_name else [],
        serial=source.serial,
        model=source.model,
        size_bytes=source.size_bytes,
        size_human=source.size_human,
        gptid=f"demo-gptid-{disk}" if occupied else None,
        persistent_id_label="Synthetic persistent ID" if occupied else None,
        pool_name=source.pool_name,
        vdev_name=source.vdev_name,
        vdev_class=source.vdev_class,
        topology_label=(
            f"{source.pool_name} > {source.vdev_name} > {source.vdev_class}"
            if source.pool_name and source.vdev_name and source.vdev_class
            else None
        ),
        health=source.health,
        temperature_c=source.temperature_c,
        logical_unit_id=f"demo-lun-{disk}" if occupied else None,
        sas_address=f"demo-sas-{disk}" if occupied else None,
        enclosure_identifier="demo-enclosure-address-0001" if occupied else None,
        led_supported=False,
        led_reason="LED actions are disabled in the offline public demo.",
        mapping_source="hardware_mirror" if occupied else "empty",
        search_text=f"demo slot {source.slot} {source.model or 'empty'} {source.pool_name or ''}",
        raw_status={"fixture_provenance": fixture.catalog.provenance},
    )


def _storage_view_runtime(fixture: DemoScope) -> StorageViewRuntimePayload:
    views: list[StorageViewRuntimeView] = []
    for source_view in fixture.storage_views:
        config = StorageViewConfig(
            id=source_view.id,
            label=source_view.label,
            kind=source_view.kind,
            template_id=source_view.template_id,
            enabled=True,
            order=source_view.order,
            render=StorageViewRenderConfig(show_in_main_ui=True, show_in_admin_ui=True),
            binding=StorageViewBindingConfig(mode="auto", target_system_id=fixture.system.id),
            layout_overrides=StorageViewLayoutOverridesConfig(slot_sizes={
                slot.slot_index: slot.m2_form_factor
                for slot in source_view.slots if slot.m2_form_factor is not None
            }),
        )
        source_slots = {slot.slot_index: slot for slot in source_view.slots}
        layout = build_storage_view_rows(config)
        template = get_storage_view_template(source_view.template_id)
        runtime_slots = [
            _storage_runtime_slot(
                fixture,
                config,
                source_slots[slot_index],
                assignment_rank=rank,
            )
            for rank, slot_index in enumerate(ordered_storage_view_slot_indices(config), start=1)
        ]
        views.append(
            StorageViewRuntimeView(
                id=source_view.id,
                label=source_view.label,
                kind=source_view.kind,
                template_id=source_view.template_id,
                panel_title=source_view.label,
                edge_label=template.summary if template else None,
                face_style="nvme-carrier" if source_view.kind == "nvme_carrier" else "generic",
                latch_edge="bottom",
                enabled=True,
                render=config.render.model_dump(mode="json"),
                binding=config.binding.model_dump(mode="json"),
                order=source_view.order,
                template_label=template.label if template else source_view.template_id,
                slot_layout=layout,
                source="inventory_binding",
                backing_enclosure_id=fixture.enclosure.id,
                backing_enclosure_label=fixture.enclosure.label,
                notes=["This saved view shows the fixture layout; no live device is connected."],
                matched_count=sum(slot.occupied for slot in runtime_slots),
                slot_count=len(runtime_slots),
                slots=runtime_slots,
            )
        )
    return StorageViewRuntimePayload(
        system_id=fixture.system.id,
        system_label=fixture.system.label,
        views=views,
    )


def _storage_runtime_slot(
    fixture: DemoScope,
    config: StorageViewConfig,
    source: PublicDemoStorageSlot,
    *,
    assignment_rank: int,
) -> StorageViewRuntimeSlot:
    return StorageViewRuntimeSlot(
        slot_index=source.slot_index,
        slot_label=storage_view_slot_label(config, source.slot_index),
        target_system_id=fixture.system.id,
        target_system_label=fixture.system.label,
        occupied=source.occupied,
        state="healthy" if source.occupied else "empty",
        source="inventory_candidate" if source.occupied else "placeholder",
        match_reasons=["Hardware mirror"] if source.occupied else [],
        placement_key=source.device_name or f"layout slot {assignment_rank}",
        assignment_rank=assignment_rank,
        device_name=source.device_name,
        smart_device_names=[source.device_name] if source.device_name else [],
        serial=source.serial,
        pool_name=source.pool_name,
        vdev_name=source.vdev_name,
        vdev_class=source.vdev_class,
        model=source.model,
        size_bytes=source.size_bytes,
        size_human=source.size_human,
        gptid=f"demo-gptid-{config.id}-{source.slot_index:04d}" if source.occupied else None,
        persistent_id_label="Synthetic persistent ID" if source.occupied else None,
        health=source.health,
        temperature_c=source.temperature_c,
        logical_block_size=512 if source.occupied else None,
        physical_block_size=4096 if source.occupied else None,
        logical_unit_id=f"demo-lun-{config.id}-{source.slot_index:04d}" if source.occupied else None,
        transport_address=source.device_name,
        description="Fixed demo storage view slot" if source.occupied else None,
        led_supported=False,
        slot_size=storage_view_slot_size(config, source.slot_index),
    )


def _annualized_bytes(total_bytes: int | None, power_on_hours: int | None) -> int | None:
    if not total_bytes or not power_on_hours or power_on_hours <= 0:
        return None
    return int(total_bytes * 8760 / power_on_hours)


def _smart_summary(source: PublicDemoSlot | PublicDemoStorageSlot) -> SmartSummaryView:
    m2 = source.m2_form_factor if isinstance(source, PublicDemoStorageSlot) else None
    flash = source.media == "ssd" if isinstance(source, PublicDemoSlot) else True
    return SmartSummaryView(
        available=bool(getattr(source, "state", None) != SlotState.empty and getattr(source, "occupied", True)),
        temperature_c=source.temperature_c,
        smart_health_status=source.health,
        power_on_hours=source.power_on_hours,
        power_on_days=int((source.power_on_hours or 0) / 24),
        logical_block_size=512,
        physical_block_size=4096,
        bytes_read=source.bytes_read,
        bytes_written=source.bytes_written,
        annualized_bytes_read=_annualized_bytes(source.bytes_read, source.power_on_hours),
        annualized_bytes_written=_annualized_bytes(source.bytes_written, source.power_on_hours),
        rotation_rate_rpm=0 if flash else 7200,
        form_factor=f"M.2 {m2}" if m2 else ("2.5 inches" if flash else "3.5 inches"),
        firmware_version="DEMO-1.0",
        transport_protocol="Synthetic",
        logical_unit_id=(
            f"demo-lun-{getattr(source, 'slot', getattr(source, 'slot_index', 0)):04d}"
            if source.model
            else None
        ),
        message="Synthetic SMART summary generated from the checked-in public fixture.",
    )


def _history_source_slots(
    fixture: DemoScope,
    enclosure_id: str | None,
) -> dict[int, PublicDemoSlot | PublicDemoStorageSlot]:
    for shelf in fixture.system.enclosures:
        if enclosure_id == shelf.id or (not enclosure_id and shelf == fixture.enclosure):
            return {slot.slot: slot for slot in shelf.slots}
    if enclosure_id and enclosure_id.startswith("storage-view:"):
        view_id = enclosure_id.removeprefix("storage-view:")
        view = next((item for item in fixture.storage_views if item.id == view_id), None)
        if view is not None:
            return {slot.slot_index: slot for slot in view.slots}
    return {}


def _history_payload(
    fixture: DemoScope,
    source: PublicDemoSlot | PublicDemoStorageSlot | None,
    *,
    slot: int,
    system_id: str | None,
    enclosure_id: str | None,
) -> dict[str, Any]:
    available = source is not None and (
        getattr(source, "state", None) != SlotState.empty and getattr(source, "occupied", True)
    )
    metrics: dict[str, list[dict[str, Any]]] = {}
    if available and source is not None:
        offsets = fixture.history_sample_offsets_hours
        bases = {
            "temperature_c": source.temperature_c or 30,
            "power_on_hours": source.power_on_hours or 0,
            "bytes_read": source.bytes_read or 0,
            "bytes_written": source.bytes_written or 0,
            "annualized_bytes_read": _annualized_bytes(source.bytes_read, source.power_on_hours) or 0,
            "annualized_bytes_written": _annualized_bytes(source.bytes_written, source.power_on_hours) or 0,
        }
        for metric_name, base in bases.items():
            samples: list[dict[str, Any]] = []
            for index, offset in enumerate(offsets):
                value = base
                if metric_name == "temperature_c":
                    value = base if offset == 0 else base + (-1, 0, 1, 0)[index % 4]
                elif metric_name == "power_on_hours":
                    value = max(0, base - offset)
                elif metric_name in {"bytes_read", "bytes_written"}:
                    value = max(0, base - (offset * 1_000_000))
                samples.append(
                    {
                        "observed_at": (fixture.generated_at - timedelta(hours=offset)).isoformat(),
                        "value": value,
                    }
                )
            metrics[metric_name] = samples
    events = []
    event = getattr(source, "event", None) if source is not None else None
    if event is not None:
        events.append(
            {
                "observed_at": (fixture.generated_at - timedelta(hours=event.hours_before_capture)).isoformat(),
                "event_type": event.event_type,
                "previous_value": event.previous_value,
                "current_value": event.current_value,
                "details_json": json.dumps({"detail": event.detail}, sort_keys=True, separators=(",", ":")),
            }
        )
    return {
        "configured": True,
        "available": available,
        "detail": None if available else "No synthetic history is assigned to this empty slot.",
        "slot": slot,
        "system_id": system_id,
        "enclosure_id": enclosure_id,
        "metrics": metrics,
        "events": events,
        "sample_counts": {name: len(values) for name, values in metrics.items()},
        "latest_values": {name: values[-1]["value"] for name, values in metrics.items()},
        "disk_history": {},
    }


PUBLIC_DEMO_GENERATED_AT = load_public_demo_fixture().generated_at
PUBLIC_DEMO_SYSTEM_ID = load_public_demo_fixture().scope().system.id
PUBLIC_DEMO_SYSTEM_LABEL = load_public_demo_fixture().scope().system.label
PUBLIC_DEMO_ENCLOSURE_ID = load_public_demo_fixture().scope().enclosure.id
PUBLIC_DEMO_ENCLOSURE_LABEL = load_public_demo_fixture().scope().enclosure.label
