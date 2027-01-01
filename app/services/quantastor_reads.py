"""What a QuantaStor read left unanswered, and which nodes may be asked for a disk."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from app.models.domain import SlotView, SourceStatus, slot_occupancy
from app.services.parsers import ParsedSSHData, normalize_value_text
from app.services.truenas_ws import TrueNASRawData

if TYPE_CHECKING:
    from app.services.inventory import DiskRecord


def _unanswered(raw_data: TrueNASRawData) -> set[str]:
    """The failed REST requests whose data did not arrive over SSH either."""
    over_ssh = {"hwDiskEnum": raw_data.cli_hw_disks, "hwEnclosureEnum": raw_data.cli_hw_enclosures}
    return {request for request in raw_data.failed_requests if not over_ssh.get(request)}


def _shelves_merged(raw_data: TrueNASRawData) -> bool:
    """Whether a node's disks name several shelves while the shelf list failed, so one page holds them all."""
    if "hwEnclosureEnum" not in _unanswered(raw_data):
        return False
    shelves: dict[str | None, set[str]] = {}
    for row in raw_data.cli_hw_disks or raw_data.hw_disks or raw_data.disks:
        if shelf := normalize_value_text(row.get("enclosureId") or row.get("enclosure_id")):
            shelves.setdefault(normalize_value_text(row.get("storageSystemId")), set()).add(shelf)
    return any(len(ids) > 1 for ids in shelves.values())


def bays_may_look_empty(raw_data: TrueNASRawData, disks: Sequence[DiskRecord], shelf_id: str | None) -> bool:
    """Whether a bay without a disk may hold one, because a request that places disks failed (#1962).

    A disk without a bay may be in any of them. When every disk has its bay, the others are empty.
    ``shelf_id`` is the shelf this page shows, or None for a page that shows a whole node.
    """
    if _shelves_merged(raw_data):
        return True
    if not _unanswered(raw_data) & {"hwDiskEnum", "storagePoolDeviceEnum"}:
        return False
    homeless = [disk.slot is None or (shelf_id is not None and disk.enclosure_id != shelf_id) for disk in disks]
    placed = {disk.serial for disk, lost in zip(disks, homeless) if not lost and disk.serial}
    return any(lost and disk.serial not in placed for disk, lost in zip(disks, homeless))


def _bay_unread(slot: SlotView) -> bool:
    occupancy = slot_occupancy(slot)
    if occupancy != "present":
        return occupancy == "unknown"
    return not (slot.raw_status.get("disk_raw") or slot.serial or slot.logical_unit_id or slot.gptid)


def _page_incomplete(
    raw_data: TrueNASRawData, slots: Sequence[SlotView], disks: Sequence[DiskRecord], shelf_ids: set[str], node_id: Any,
) -> bool:
    if _shelves_merged(raw_data):
        # Only the enclosure itself can say which shelf's bay this is.
        return any(_bay_unread(slot) or (slot_occupancy(slot) == "present" and not slot.ssh_ses_targets) for slot in slots)
    shown = {disk.get("id") for slot in slots if isinstance(disk := slot.raw_status.get("disk_raw"), dict)}
    serials = {slot.serial for slot in slots if slot.serial}
    missing = [disk for disk in disks if disk.raw.get("id") not in shown and disk.serial not in serials]
    if missing and any(_bay_unread(slot) for slot in slots):
        return True
    # A disk without a shelf carries its node's ID. Where the page lists shelves, it may be in another one.
    return any(
        disk.slot is not None and (disk.enclosure_id == node_id) == (disk.enclosure_id in shelf_ids) for disk in missing
    )


def note_unread_bays(
    raw_data: TrueNASRawData, slots: Sequence[SlotView], disks: Sequence[DiskRecord], shelf_ids: set[str],
    context: dict[str, Any], warnings: list[str],
) -> None:
    """Keep this page out of History if a failed request left something on it unknown.

    That is a disk that is not on the page while a bay is unknown or holds a disk
    nobody named, or a disk whose bay is on no page. A page that is complete
    without the failed request goes to History, also when it fails for good.
    """
    unanswered = _unanswered(raw_data) & {"hwDiskEnum", "storagePoolDeviceEnum", "hwEnclosureEnum"}
    if not unanswered:
        return
    if _page_incomplete(raw_data, slots, disks, shelf_ids, context.get("selected_view_id")):
        context["bays_unread"] = True
        if "hwEnclosureEnum" in unanswered:
            # Its shelves may be missing from the page, so the last good page stays.
            context.update(topology_complete=False, topology_source="incomplete")
    if context.get("bays_unread") or "storagePoolDeviceEnum" in unanswered:
        warnings.append("Some bay or pool details are missing, so History waits for a complete read.")


def report_failed_requests(raw_data: TrueNASRawData, sources: dict[str, SourceStatus], warnings: list[str]) -> None:
    """Show the API as partial, and say what that means for the bays."""
    if not raw_data.failed_requests:
        return
    names = ", ".join(raw_data.failed_requests)
    sources["api"] = SourceStatus(
        enabled=True, ok=False, required_ok=True, message=f"QuantaStor API answered, but these requests failed: {names}.",
    )
    warnings.append(
        f"QuantaStor did not answer these requests: {names}. "
        "Refresh to try again. If this stays, check what the API user may read."
    )


class NodeNames:
    """Every name and address each node is known by, so that one node is never taken for two."""

    def __init__(
        self, normalize: Callable[[str], str | None], *sources: Mapping[str, Iterable[Any]], floating: set[str | None],
    ) -> None:
        self._normalize = normalize
        self._floating = floating
        self.nodes: set[str] = set()
        self._nodes: dict[str, set[str]] = {}
        self._by_label: dict[str, set[str]] = {}
        for source in sources:
            for node, names in source.items():
                self.nodes.add(node)
                for name in names:
                    if isinstance(name, str) and (identity := normalize(name)):
                        self._nodes.setdefault(identity, set()).add(node)
                        self._by_label.setdefault(self.label(identity), set()).add(node)

    @staticmethod
    def label(identity: str) -> str:
        """The short form of a host name. An IP address has none."""
        return "" if ":" in identity or identity.rpartition(".")[2].isdigit() else identity.partition(".")[0]

    def of(self, host: str) -> set[str]:
        """The nodes this host may be. More than one if it floats, or if a short name fits several."""
        identity = self._normalize(host) or ""
        if identity in self._floating:
            return self.nodes
        label = self.label(identity)
        if identity in self._nodes or not label:
            return self._nodes.get(identity, set())
        # Two different full names are never the same host; one of the two has to be short.
        return self._by_label.get(label, set()) if label in {identity, *self._nodes} else set()


def add_node_failures(
    overlay: ParsedSSHData, failures: list[str], best_host: str | None,
    failures_by_host: Mapping[str, list[str]], configured: set[str], names: NodeNames,
) -> list[str]:
    """Report every configured node that could not be read, not only the one whose bays are shown (#1985)."""
    # A floating address belongs to both nodes, so its answer does not say which one was read.
    owners = [names.of(host) for host, host_failures in failures_by_host.items() if not host_failures]
    read = {node for nodes in owners if len(nodes) == 1 for node in nodes}
    combined = list(failures)
    for host, host_failures in failures_by_host.items():
        if not host_failures or host not in configured:
            continue
        if host != best_host and (nodes := names.of(host)) and nodes <= read:
            overlay.ses_notes.extend(host_failures)  # The node answered under another address.
            continue
        overlay.ses_unread_nodes.append(host)
        if host != best_host:
            combined.extend(failure for failure in host_failures[:-1] if failure not in combined)
            combined.append(
                f"{host_failures[-1]} Bays are shown from another node. "
                "A light can't be confirmed off until this node answers."
            )
    return combined


def hosts_that_reported(hosts: list[str], raw_status: Mapping[str, Any], names: NodeNames) -> list[str] | None:
    """The hosts to ask for this disk, without those of nodes that did not report it (#1434).

    Hosts of the node that the device path comes from are first. Any other address
    follows, and its reply has to name the disk; see `hosts_to_prove`. None means
    that no host is left to ask. Nothing changes where this read does not say who
    reported the disk, as in a saved drive view.
    """
    reported = set(raw_status.get("quantastor_reported_by_system_ids") or [])
    if not reported or not hosts:
        return hosts
    to_prove = hosts_to_prove(hosts, raw_status, names)
    asked = [host for host in hosts if not (nodes := names.of(host)) or nodes & reported]
    return sorted(asked, key=lambda host: host in to_prove) or None


def hosts_to_prove(hosts: Iterable[str | None], raw_status: Mapping[str, Any], names: NodeNames) -> set[str | None]:
    """The hosts where this device path may be another disk, so their reply has to name the disk."""
    reported = set(raw_status.get("quantastor_reported_by_system_ids") or [])
    if not reported or len(names.nodes | reported) == 1:  # A single node: every address is its own.
        return set()
    path_node = raw_status.get("quantastor_presented_by_system_id")
    own = {path_node} if path_node else reported
    return {host for host in hosts if not (nodes := names.of(host or "")) or not nodes <= own}
