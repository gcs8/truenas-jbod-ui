"""Physical enclosure identity, independent of the controller-local route."""
from __future__ import annotations

import re
from collections import defaultdict

from app.models.domain import InventorySnapshot, SasFabricLink, SasFabricNode, SasFabricTrace


def logical_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip().lower().removeprefix("0x")
    if value == "0" * 16:
        return None
    return value if re.fullmatch(r"[0-9a-f]{16}", value) else None


def project_enclosures(
    nodes: dict[str, SasFabricNode], links: dict[str, SasFabricLink],
    traces: dict[str, SasFabricTrace], snapshot: InventorySnapshot,
) -> None:
    """Join only explicit logical IDs. A label or a bay range is never identity.

    SES device nodes remain observations attached to their physical enclosure.
    They do not become a second enclosure object. Provider handles stay in the
    observation list, not in the enclosure key or its controller_id.
    """
    by_id: dict[str, SasFabricNode] = {}
    replacements: dict[str, str] = {}
    observed_aliases: dict[str, set[str]] = defaultdict(set)
    ses_ids: dict[str, set[str]] = defaultdict(set)

    def board(identity: str) -> SasFabricNode:
        node_id = f"enclosure:{identity}"
        if node_id not in by_id:
            by_id[node_id] = SasFabricNode(
                id=node_id, kind="enclosure", label=identity, raw_id=identity,
                evidence=["SES enclosure logical id"],
                raw={"logical_id": identity, "observations": [], "legacy_alias_ids": []},
            )
        return by_id[node_id]

    for node in list(nodes.values()):
        if node.kind != "mpr-enclosure":
            continue
        identity = logical_id(node.raw.get("logical_id"))
        if identity is None:
            continue
        physical = board(identity)
        replacements[node.id] = physical.id
        physical.raw["observations"].append({"id": node.id, "controller_id": node.controller_id,
                                             "enc_handle": node.raw.get("enc_handle"), "unit": node.raw.get("unit"),
                                             "metrics": dict(node.metrics)})
        physical.raw["legacy_alias_ids"].append(node.id)
        physical.evidence = list(dict.fromkeys([*physical.evidence, *node.evidence]))
        if node.alias:
            observed_aliases[physical.id].add(node.alias)
        node.raw["physical_enclosure_id"] = physical.id
        link_id = f"enclosure-observation:{physical.id}->{node.id}"
        links[link_id] = SasFabricLink(id=link_id, source=physical.id, target=node.id,
                                      kind="enclosure-observation", evidence=["SES enclosure logical id"])

    slots_by_board: dict[str, set[int]] = defaultdict(set)
    for slot in snapshot.slots:
        if not slot.physical_location_known:
            continue
        raw = slot.raw_status or {}
        # A contradictory SES location cannot choose which board owns this bay.
        identities = {identity for value in (slot.enclosure_id, raw.get("enclosure_id"))
                      if (identity := logical_id(value)) is not None}
        if len(identities) != 1:
            continue
        identity = next(iter(identities))
        physical = board(identity)
        slots_by_board[physical.id].add(slot.slot)
        for target in slot.ssh_ses_targets:
            if logical_id(target.get("enclosure_id") or identity) == identity and target.get("ses_device"):
                ses_ids[f"ses:{target['ses_device']}"].add(physical.id)
        if slot.ssh_ses_device:
            ses_ids[f"ses:{slot.ssh_ses_device}"].add(physical.id)
        bay_id = f"bay:{slot.slot}"
        link_id = f"enclosure-bay:{physical.id}->{bay_id}:{slot.slot}"
        links[link_id] = SasFabricLink(
            id=link_id, source=physical.id, target=bay_id, kind="enclosure-bay",
            slot=slot.slot, related_slots=[slot.slot], evidence=["SES enclosure logical id"],
        )
        trace = traces.get(bay_id)
        if trace:
            trace.node_ids = list(dict.fromkeys([*trace.node_ids, physical.id]))
            trace.link_ids.append(link_id)

    for ses_id, owners in ses_ids.items():
        node = nodes.get(ses_id) or nodes.get(ses_id.replace("ses:/dev/", "ses:"))
        if node is None or len(owners) != 1:
            continue
        ses_id = node.id
        owner = next(iter(owners))
        node.raw["physical_enclosure_id"] = owner
        link_id = f"enclosure-ses:{owner}->{ses_id}"
        links[link_id] = SasFabricLink(id=link_id, source=owner, target=ses_id, kind="enclosure-ses",
                                     related_slots=node.related_slots, evidence=["SES enclosure logical id"])

    # Retain only agreement across observations; never sum the same disks
    # once per HBA. Individual route measurements remain in observations.
    for physical in by_id.values():
        physical.related_slots = sorted(slots_by_board[physical.id])
        inherited_aliases = observed_aliases.get(physical.id, set())
        if len(inherited_aliases) == 1:
            inherited = next(iter(inherited_aliases))
            physical.alias = inherited
            physical.display_label = inherited
        observed = physical.raw["observations"]
        unread = {key for row in observed for key in row["metrics"].get("not_read", [])}
        for key in {key for row in observed for key in row["metrics"]} - {"not_read"}:
            values = [row["metrics"].get(key) for row in observed]
            if values and all(value == values[0] for value in values):
                physical.metrics[key] = values[0]
            else:
                # The HBAs disagree: the board's value is not read.
                physical.metrics[key] = None
                unread.add(key)
        if unread:
            physical.metrics["not_read"] = sorted(unread)
        if "device_count" in physical.metrics:
            physical.raw["device_count"] = physical.metrics["device_count"]
    nodes.update(by_id)
    # Controller-local observations and their original links remain intact.
    # A physical board aggregates them, never replaces path-owned evidence.
    for trace in traces.values():
        for row in trace.metrics.get("mpr_devices", []):
            identity = replacements.get(row.get("enclosure_id"))
            if identity:
                row["physical_enclosure_id"] = identity
