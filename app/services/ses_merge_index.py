"""Find the earliest cross-host shelf with a matching bay identity."""
from collections import deque
from collections.abc import Collection, Iterable
from heapq import heappop, heappush


BayAnchor = tuple[int, str, str]
Host = str | None


class _HostHeads:
    """Only the earliest live shelf per host competes for this anchor."""

    def __init__(self):
        self.queues: dict[Host, deque[int]] = {}
        self.heads: list[tuple[int, Host]] = []

    def add(self, host: Host, position: int) -> None:
        queue = self.queues.setdefault(host, deque())
        if not queue:
            heappush(self.heads, (position, host))
        queue.append(position)

    def first_other(self, host: Host, excluded: Collection[int]) -> int | None:
        held = None
        while self.heads:
            position, owner = self.heads[0]
            if owner == host:
                held = heappop(self.heads)
            elif position in excluded:
                # An initially ID-less shelf acquired an explicit ID. Retire
                # its position from this anchor once, on its next lookup.
                heappop(self.heads)
                queue = self.queues[owner]
                queue.popleft()
                if queue:
                    heappush(self.heads, (queue[0], owner))
            else:
                break
        first = self.heads[0][0] if self.heads else None
        if held is not None:
            heappush(self.heads, held)
        return first


class ShelfIdentityIndex:
    def __init__(self):
        self.keys: list[str] = []
        self.all: dict[BayAnchor, _HostHeads] = {}
        self.unkeyed: dict[BayAnchor, _HostHeads] = {}
        self.identified: set[int] = set()

    def add(self, key: str, host: Host, enclosure_id: str | None, anchors: Iterable[BayAnchor]) -> int:
        position = len(self.keys)
        self.keys.append(key)
        tables = (self.all,) if enclosure_id else (self.all, self.unkeyed)
        for anchor in anchors:
            for table in tables:
                if anchor not in table:
                    table[anchor] = _HostHeads()
                table[anchor].add(host, position)
        return position

    def earliest(self, host: Host, enclosure_id: str | None, anchors: Iterable[BayAnchor]) -> str | None:
        # An equal explicit ID was already matched directly; two different
        # explicit IDs cannot join even when their disk evidence overlaps.
        table, excluded = (self.unkeyed, self.identified) if enclosure_id else (self.all, ())
        first = min((position for anchor in anchors if anchor in table
                     if (position := table[anchor].first_other(host, excluded)) is not None), default=None)
        return self.keys[first] if first is not None else None
