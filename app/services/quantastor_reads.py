"""What a QuantaStor read left unanswered, and which nodes may be asked for a disk."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from app.models.domain import SourceStatus
from app.services.parsers import ParsedSSHData, normalize_value_text
from app.services.truenas_ws import TrueNASRawData


def _unanswered(raw_data: TrueNASRawData) -> set[str]:
    """The failed REST requests whose data did not arrive over SSH either."""
    over_ssh = {"hwDiskEnum": raw_data.cli_hw_disks, "hwEnclosureEnum": raw_data.cli_hw_enclosures}
    return {request for request in raw_data.failed_requests if not over_ssh.get(request)}


def _shelves_unread(raw_data: TrueNASRawData) -> bool:
    """Whether the shelf list failed where a node may have several shelves."""
    unanswered = _unanswered(raw_data)
    if "hwEnclosureEnum" not in unanswered:
        return False
    shelves: dict[str | None, set[str]] = {}
    for row in raw_data.cli_hw_disks or raw_data.hw_disks:
        if shelf := normalize_value_text(row.get("enclosureId") or row.get("enclosure_id")):
            shelves.setdefault(normalize_value_text(row.get("storageSystemId")), set()).add(shelf)
    return "hwDiskEnum" in unanswered or any(len(ids) > 1 for ids in shelves.values())


def bays_unread(raw_data: TrueNASRawData) -> bool:
    """Whether a bay without a disk may only look empty, because a request that places disks failed (#1962)."""
    return bool(_unanswered(raw_data) & {"hwDiskEnum", "storagePoolDeviceEnum"}) or _shelves_unread(raw_data)


def unread_context(raw_data: TrueNASRawData) -> dict[str, Any]:
    """Page context that keeps an incomplete bay map out of History. Without the shelf list, the last good page stays."""
    context: dict[str, Any] = {"bays_unread": True} if bays_unread(raw_data) else {}
    if _shelves_unread(raw_data):
        context.update(topology_complete=False, topology_source="incomplete")
    return context


def report_failed_requests(raw_data: TrueNASRawData, sources: dict[str, SourceStatus], warnings: list[str]) -> None:
    """Show the API as partial, and say what that means for the bays."""
    if not raw_data.failed_requests:
        return
    names = ", ".join(raw_data.failed_requests)
    sources["api"] = SourceStatus(
        enabled=True, ok=False, required_ok=True, message=f"QuantaStor API answered, but these requests failed: {names}.",
    )
    if bays_unread(raw_data):
        effect = "Some bays may be shown as unknown, and History waits for a complete read."
    elif _unanswered(raw_data):
        effect = "The bays are complete, but some cluster or enclosure details may be missing."
    else:
        effect = "The same data was read over SSH."
    warnings.append(
        f"QuantaStor did not answer these requests: {names}. {effect} "
        "Refresh to try again. If this stays, check what the API user may read."
    )


def add_node_failures(
    overlay: ParsedSSHData, failures: list[str], best_host: str | None,
    failures_by_host: Mapping[str, list[str]], nodes: Iterable[str],
) -> list[str]:
    """Report every configured node that could not be read, not only the one whose bays are shown (#1985)."""
    configured = set(nodes)
    combined = list(failures)
    for host, host_failures in failures_by_host.items():
        if not host_failures or host not in configured:
            continue
        overlay.ses_unread_nodes.append(host)
        if host != best_host:
            combined.extend(failure for failure in host_failures[:-1] if failure not in combined)
            combined.append(
                f"{host_failures[-1]} Bays are shown from another node. "
                "A light can't be confirmed off until this node answers."
            )
    return combined


def hosts_that_reported(
    hosts: list[str], raw_status: Mapping[str, Any], configured: Mapping[str, str],
) -> list[str]:
    """Leave out each host known to belong to a node that did not report this disk (#1434).

    Nothing is left out where this read does not say who reported it, as in a saved drive view.
    """
    learned = raw_status.get("quantastor_ssh_hosts_by_system_id")
    nodes = {**(learned if isinstance(learned, dict) else {}), **configured}
    allowed = {nodes[node] for node in raw_status.get("quantastor_reported_by_system_ids") or [] if node in nodes}
    return [host for host in hosts if host in allowed or host not in nodes.values()] if allowed else hosts
