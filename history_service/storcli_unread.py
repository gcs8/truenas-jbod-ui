"""What History says about disks it knew on an ESXi host that has no StorCLI any more (#1918)."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
from typing import TYPE_CHECKING

from history_service.domain import SlotStateRecord, history_utc_instant
from history_service.scope_enumeration import ScopeSnapshot

if TYPE_CHECKING:
    from history_service.store import HistoryStore


def storcli_unread_text(
    store: HistoryStore,
    skipped: Iterable[tuple[ScopeSnapshot, str | None]],
    unread: set[str],
    disk_key: Callable[[SlotStateRecord], str],
    now: datetime,
    *,
    named: set[str],
    previous: str | None = None,
) -> str:
    """Which recorded disks can't be read because StorCLI is missing, since when, and what helps (#1918).

    Only hosts with a disk in ``named`` are mentioned. The text continues ``previous`` and gives the advice once.
    """
    # A renamed system or shelf has one row per name.
    seen: dict[tuple[str, str], list[datetime]] = {}
    for row in store.list_scopes(include_activity_counts=False):
        if read := history_utc_instant(row["last_seen_at"]):
            seen.setdefault((row["system_id"], row["enclosure_key"]), []).append(read)
    disks: dict[str, set[str]] = {}
    labels: dict[str, str] = {}
    reads: dict[str, list[datetime]] = {}
    for scope, reason in skipped:
        if reason != "storcli_missing":
            continue
        found = {disk_key(disk) for disk in store.get_slot_states(scope.system_id, scope.enclosure_id).values()} & unread
        if found:
            disks.setdefault(scope.system_id, set()).update(found)
            labels[scope.system_id] = scope.system_label or scope.system_id
            reads.setdefault(scope.system_id, []).extend(seen.get((scope.system_id, scope.enclosure_id or ""), []))
    disks = {system_id: found for system_id, found in disks.items() if found & named}
    before, advice, plural = (previous or "").partition(" Install StorCLI on the host")
    several = len(disks) > 1 or plural == "s." or bool(advice) and any(
        f" on {labels[system_id]} can't be read" not in before for system_id in disks)
    sentences = [
        f"{len(found)} disk{'' if len(found) == 1 else 's'} on {labels[system_id]} can't be read "
        f"because StorCLI is missing there.{_last_read_text(max(reads[system_id], default=None), now)}"
        for system_id, found in disks.items()
    ]
    return " ".join([*filter(None, [before]), *sentences, f"Install StorCLI on the host{'s' if several else ''}."])


def _last_read_text(read: datetime | None, now: datetime) -> str:
    if read is None:
        return ""
    # The server doesn't know the reader's time zone, so the date says which one it uses.
    return f" Last read on {read:%b} {read.day}{'' if read.year == now.year else f', {read.year}'} (UTC)."
