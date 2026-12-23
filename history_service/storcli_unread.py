"""What History says about disks it knew on an ESXi host that has no StorCLI any more (#1918)."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
from typing import TYPE_CHECKING

from history_service.domain import SlotStateRecord
from history_service.scope_enumeration import ScopeSnapshot

if TYPE_CHECKING:
    from history_service.store import HistoryStore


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
