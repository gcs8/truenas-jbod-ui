"""Indexes of disk observations admitted to physical placement."""
from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from app.services.placement_index import AliasClaims

if TYPE_CHECKING:
    from app.services.inventory import DiskRecord


def index_disks_by_sas(entries: Iterable[tuple[DiskRecord, set[str], set[str]]]) -> dict[str, DiskRecord]:
    """Prefer an exact identity; withhold a tie even if a weaker alias exists."""
    claims: AliasClaims[DiskRecord] = AliasClaims()
    for disk, exact, shifted in entries:
        for rank, aliases in enumerate((shifted, exact)):
            for alias in aliases:
                claims.add(alias, id(disk), disk, rank)
    return claims.unique()
