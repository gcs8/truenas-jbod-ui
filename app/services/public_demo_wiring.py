"""Bounded, identifier-free input for the public demo's CORE wiring diagram."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.domain import SasFabricLink, SasFabricNode, SasFabricSnapshot, SasFabricTrace


Index = Annotated[int, Field(strict=True, ge=0, le=127)]
Bay = Annotated[int, Field(strict=True, ge=0, le=59)]


class WiringModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DemoChip(WiringModel):
    enclosure: Index
    # The parent is a preceding chip on the same HBA, or the HBA itself.
    parent: Index | None
    phy_count: Annotated[int, Field(strict=True, ge=1, le=128)]
    lanes: list[tuple[Index, Index]] = Field(min_length=1, max_length=16)
    # Each row names a disk bay and its PHY on this chip.
    ports: list[tuple[Bay, Index]] = Field(max_length=60)


class DemoDomain(WiringModel):
    controller: str = Field(pattern=r"^demo-hba-[0-9]+$", max_length=32)
    board: str = Field(pattern=r"^[A-Z0-9][A-Za-z0-9 -]{0,39}$")
    chip: str = Field(pattern=r"^SAS[0-9]{4}$")
    expanders: list[DemoChip] = Field(min_length=1, max_length=8)


class DemoWiring(WiringModel):
    enclosure_bays: list[Annotated[list[Bay], Field(min_length=1, max_length=60)]] = Field(min_length=1, max_length=8)
    domains: list[DemoDomain] = Field(min_length=1, max_length=4)

    @model_validator(mode="after")
    def validate_connections(self) -> DemoWiring:
        slots = [n for group in self.enclosure_bays for n in group]
        if len(slots) != len(set(slots)) or len({d.controller for d in self.domains}) != len(self.domains):
            raise ValueError("duplicate enclosure bay or controller")
        for domain in self.domains:
            claimed: set[tuple[int | None, int]] = set()
            member_bays: set[int] = set()
            for i, chip in enumerate(domain.expanders):
                if chip.parent is not None and chip.parent >= i:
                    raise ValueError("expander parent must precede child on the same controller")
                if chip.enclosure >= len(self.enclosure_bays):
                    raise ValueError("unknown enclosure")
                endpoints: list[tuple[int | None, int]] = [(i, phy) for _, phy in chip.ports]
                for a, b in chip.lanes:
                    endpoints.extend(((chip.parent, a), (i, b)))
                for owner, phy in endpoints:
                    if (owner, phy) in claimed or (owner is not None and phy >= domain.expanders[owner].phy_count):
                        raise ValueError("duplicate or out-of-range PHY on the same endpoint")
                    claimed.add((owner, phy))
                for bay, _ in chip.ports:
                    if bay in member_bays or bay not in self.enclosure_bays[chip.enclosure]:
                        raise ValueError("ambiguous or foreign disk bay")
                    member_bays.add(bay)
        return self


def build_wiring_snapshot(source, wiring: DemoWiring, *, member_device: Callable[[Any, int], str]) -> SasFabricSnapshot:
    """Project only the fixture's connections. No live counters or health are implied.

    Path states come from the saved bay members, so a standby member stays
    passive and no failure is invented. ``member_device`` names each bay member
    exactly as the bay detail does.
    """
    nodes: dict[str, SasFabricNode] = {}
    links: list[SasFabricLink] = []
    traces: list[SasFabricTrace] = []
    ports: dict[int, list[dict]] = defaultdict(list)
    controllers, expanders, enclosures, paths = [], [], [], []
    bay_nodes: dict[int, list[str]] = defaultdict(list)
    bay_links: dict[int, list[str]] = defaultdict(list)

    def node(key, kind, label, **fields):
        nodes[key] = SasFabricNode(id=key, kind=kind, label=label, display_label=label, **fields)
        return key

    def edge(a, b, kind, **fields):
        key = f"{kind}:{a}:{b}"
        links.append(SasFabricLink(id=key, source=a, target=b, kind=kind, **fields))
        return key

    def address(group, ordinal):
        # Only fixture ordinals feed this namespace, never appliance identifiers.
        return f"deadbeef{group:02x}{ordinal:06x}"

    node("host", "host", source.system.label)
    for i, bays in enumerate(wiring.enclosure_bays):
        logical = address(1, i)
        key = node(f"enclosure:{logical}", "enclosure", f"Demo enclosure {i + 1}",
                   related_slots=bays, raw={"logical_id": logical})
        enclosures.append({"id": key, "logical_id": logical, "related_slots": bays})
        for n in bays:
            bay = node(f"bay:{n}", "bay", f"Bay {n:02d}", slot=n, related_slots=[n],
                       metrics={"device_name": source.slots[n].device_name, "present": source.slots[n].device_name is not None})
            bay_nodes[n].extend([key, bay])
            bay_links[n].append(edge(key, bay, "enclosure-bay", slot=n))

    for unit, domain in enumerate(wiring.domains):
        name = domain.controller
        cid = f"controller:{name}"
        member_slots = sorted(n for chip in domain.expanders for n, _ in chip.ports)
        seed = next(c for c in source.enclosure.storage_fabric.controllers if c.id == name)
        controller: dict[str, Any] = {"id": cid, "name": name, "display_label": seed.label, "board": domain.board, "chip": domain.chip,
                                     "device": seed.device, "firmware": seed.firmware, "temperature": seed.temperature_c,
                                     "sas_address": address(2, unit), "phy_rows": [], "related_slots": member_slots}
        controllers.append(controller)
        node(cid, "controller", name, raw=controller, related_slots=member_slots)
        controller["path_counts"] = {state: sum(len(g.slot_numbers) for g in seed.paths if g.state == state)
                                     for state in ("active", "passive", "fail", "degraded")} | {"total": len(member_slots)}
        nodes[cid].display_label = seed.label
        nodes[cid].metrics = {key: controller[key] for key in ("path_counts", "firmware", "temperature")}
        # A passive standby member is healthy; only a failed or degraded path degrades the controller.
        nodes[cid].status = "degraded" if any(g.state in {"fail", "degraded"} for g in seed.paths) else "online"
        host_link = edge("host", cid, "host-controller")
        member_path = {}
        path_traces = {}
        for group in seed.paths:
            path = node(f"path:{name}:{group.id}", "path", group.label, controller_id=cid,
                        related_slots=group.slot_numbers, status=group.state)
            title = f"{seed.label} / {group.label}"
            record = {"id": path, "controller": name, "display_label": title, "state": group.state,
                      "count": len(group.slot_numbers), "slots": group.slot_numbers}
            paths.append(record)
            path_link = edge(cid, path, "controller-path", related_slots=group.slot_numbers, status=group.state)
            path_traces[path] = SasFabricTrace(id=path, label=title, display_label=title, kind="path", slots=group.slot_numbers,
                                               node_ids=["host", cid, path], link_ids=[host_link, path_link], metrics=record)
            for n in group.slot_numbers:
                member_path[n] = (path, path_link, group.state)
        chips = []
        ancestors = []
        for i, chip in enumerate(domain.expanders):
            tag = f"demo-expander-{unit}-{i}"
            xid = f"expander:{tag}"
            raw: dict[str, Any] = {"id": xid, "controller_id": cid, "sas_address": address(3, unit * 8 + i),
                                   "dev_handle": f"{i + 1:04x}", "num_phys": chip.phy_count, "phys": [],
                                   "related_slots": [n for n, _ in chip.ports]}
            node(xid, "expander", tag, controller_id=cid, related_slots=raw["related_slots"], raw_id=raw["sas_address"], raw=raw)
            parent = controller if chip.parent is None else chips[chip.parent]
            raw["sas_level"] = 1 + parent.get("sas_level", 0)
            nodes[xid].raw["sas_level"] = raw["sas_level"]
            parent_phys = parent["phy_rows" if chip.parent is None else "phys"]
            parent_handle = "0080" if chip.parent is None else parent["dev_handle"]
            raw["parent"] = parent_handle
            for a, b in chip.lanes:
                row = {"phy": a, "remote_phy": b, "device": "SMP Target"}
                if chip.parent is None:
                    row.update(controller_handle=parent_handle, device_handle=raw["dev_handle"])
                else:
                    row["dev_handle"] = raw["dev_handle"]
                parent_phys.append(row)
                raw["phys"].append({"phy": b, "remote_phy": a, "dev_handle": parent_handle,
                                    "device": "SAS Initiator" if chip.parent is None else "SMP Target"})
            cable = edge(parent["id"], xid, "controller-expander" if chip.parent is None else "expander-expander",
                         reported_lanes={"basis": "reciprocal_reported_phy_rows", "lane_count": len(chip.lanes),
                                         "source_sas_address": parent["sas_address"], "attached_sas_address": raw["sas_address"],
                                         "source_phys": [a for a, _ in chip.lanes], "target_phys": [b for _, b in chip.lanes],
                                         "lanes": [{"source_phy": a, "target_phy": b} for a, b in chip.lanes]})
            chain_nodes, chain_links = ancestors[chip.parent] if chip.parent is not None else ([], [])
            ancestors.append(([*chain_nodes, xid], [*chain_links, cable]))
            enclosure = enclosures[chip.enclosure]["id"]
            logical = enclosures[chip.enclosure]["logical_id"]
            observation = node(f"mpr-enclosure:{name}:{chip.enclosure}", "mpr-enclosure",
                               f"Demo backplane {chip.enclosure + 1}", controller_id=cid,
                               related_slots=raw["related_slots"], raw={"logical_id": logical})
            edge(enclosure, observation, "enclosure-observation")
            attached = edge(xid, observation, "expander-enclosure")
            for path in {member_path[n][0] for n, _ in chip.ports}:
                path_traces[path].node_ids.extend([xid, observation, enclosure])
                path_traces[path].link_ids.extend([cable, attached])
            for n, phy in chip.ports:
                path, path_link, role = member_path[n]
                handle = f"{256 + n:04x}"
                raw["phys"].append({"phy": phy, "dev_handle": handle, "device": "SAS Target"})
                ports[n].append({"controller": name, "member_device_name": member_device(source.slots[n], len(ports[n])),
                                 "handle": handle, "parent": raw["dev_handle"], "sas_address": address(4 + unit, n),
                                 "expander_ids": [xid], "enclosure_id": observation, "physical_enclosure_id": enclosure, "state": role})
                bay_nodes[n].extend([cid, path, *chain_nodes, xid, observation])
                bay_links[n].extend([host_link, path_link, *chain_links, cable, attached, edge(path, f"bay:{n}", "path-bay", slot=n, status=role)])
            chips.append(raw)
            expanders.append(raw)
        traces.extend(path_traces.values())
    for slot in source.slots:
        n = slot.slot
        states = [{"controller": m["controller"], "state": m["state"], "device_name": m["member_device_name"]} for m in ports[n]]
        traces.append(SasFabricTrace(id=f"bay:{n}", label=f"Bay {n:02d}", kind="bay", slots=[n],
                                     node_ids=list(dict.fromkeys(["host", *bay_nodes[n]])), link_ids=list(dict.fromkeys(bay_links[n])),
                                     metrics={"device_name": slot.device_name, "pool_name": slot.pool_name, "vdev_name": slot.vdev_name,
                                              "path_states": states, "mpr_devices": ports[n]}))
    return SasFabricSnapshot(available=True, system_id=source.system.id, system_label=source.system.label, platform="core",
                             selected_enclosure_id=source.enclosure.id, selected_enclosure_label=source.enclosure.label,
                             generated_at=source.generated_at, snapshot_cache_state="hit", source_cache_state="hit",
                             nodes=list(nodes.values()), links=links, traces=traces, controllers=controllers,
                             expanders=expanders, enclosures=enclosures, paths=paths,
                             raw={"fabric_domain": "sas_fabric", "fabric_kind": "core_mpr", "controller_read": {
                                 "counts": dict.fromkeys(("controllers", "paths", "expanders", "enclosures"), "complete")}},
                             warnings=["Path states follow the saved bay members. The expander chain, cables, PHYs and addresses are an "
                                       "invented example; live rates and counters are not included."])
