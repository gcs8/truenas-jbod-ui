"""Let refreshes that arrive during a running appliance read share it (#1987)."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import wraps
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar

from app.services.inventory_sources import SourcePublication

if TYPE_CHECKING:
    from app.services.inventory_sources import InventorySourceBundle

P = ParamSpec("P")
ResultT = TypeVar("ResultT")

# What a bay view cannot do without; the API on every platform not listed.
REQUIRED_SOURCES = {"core": ("api", "ssh"), "linux": ("ssh",), "esxi": ("ssh",), "ipmi": ("bmc",)}


def appliance_command(command: Callable[P, Awaitable[ResultT]]) -> Callable[P, Awaitable[ResultT]]:
    """Mark a method that changes the appliance.

    A refresh asked for after the command never shares a read that began before
    it ended, even when the command failed and its result is unknown.
    """

    @wraps(command)
    async def run(*args: P.args, **kwargs: P.kwargs) -> ResultT:
        service: Any = args[0]
        service._appliance_command_marks += 1
        try:
            return await command(*args, **kwargs)
        finally:
            service._appliance_command_marks += 1

    return run


class SharedRefreshMixin:
    _appliance_command_marks = 0
    # The changes known when the running forced source read began; None while
    # no forced read is running.
    _forced_read_began_after: tuple[int, int, int] | None = None

    def _changes_so_far(self) -> tuple[int, int, int]:
        return self._snapshot_topology_generation, self._source_bundle_generation, self._appliance_command_marks

    def _refresh_source_requirement(self) -> SourcePublication:
        """The oldest source read that answers a forced refresh asked for now.

        That is the forced read already running, unless something was changed
        since it began. Otherwise it is one that has yet to clear the SG device
        cache, so a read already running without doing so does not count.
        """
        if self.system.truenas.platform == "proxmox":
            return SourcePublication(sequence=self._source_bundle_published_sequence + 1)
        shares_running_read = self._forced_read_began_after == self._changes_so_far()
        return SourcePublication(
            sequence=self._source_bundle_published_sequence + 1,
            sg_cache_generation=self._sg_ses_device_cache_generation + (0 if shares_running_read else 1),
        )

    def _source_read_since(self, sequence: int, required: SourcePublication | None) -> InventorySourceBundle | None:
        """The sources published after ``sequence``, if they meet ``required``.

        A failed read is published too, with its errors, so the refreshes that
        waited for it report the same failure instead of repeating the read.
        """
        bundle = self._source_bundle
        if bundle is None or bundle.publication.sequence <= sequence:
            return None
        return bundle if self._source_publication_meets(bundle.publication, required) else None

    def track_running_source_refresh(self) -> Callable[[], bool]:
        """Check later whether the refresh already in flight started recently and read what the platform needs."""
        task = self._source_bundle_refresh_task
        sequence = self._source_bundle_published_sequence
        ticket = self._background_refresh_workers.get(task) if task is not None else None

        def published_since_request() -> bool:
            if (task is None or ticket is None or ticket.abandoned or not task.done()
                    or task.cancelled() or task.exception() is not None
                    or self._source_bundle_published_sequence <= sequence):
                return False
            bundle = self._source_bundle
            if bundle is None or task.result() is not bundle:
                return False
            ttl = max(0, int(self.settings.app.source_bundle_cache_ttl_seconds))
            if asyncio.get_running_loop().time() - ticket.started >= ttl:
                return False
            # A failed optional read, such as the BMC of a NAS, would only fail again.
            required = REQUIRED_SOURCES.get(self.system.truenas.platform, ("api",))
            return all(status.ok or status.required_ok or not status.enabled
                       for name, status in bundle.sources.items() if name in required)

        return published_since_request

    @staticmethod
    def _source_publication_meets(
        publication: SourcePublication,
        minimum: SourcePublication | None,
    ) -> bool:
        return minimum is None or (
            publication.sequence >= minimum.sequence
            and publication.sg_cache_generation >= minimum.sg_cache_generation
        )

    def _snapshot_meets_source_requirement(
        self,
        cache_key: str,
        minimum: SourcePublication | None,
    ) -> bool:
        return self._source_publication_meets(
            self._snapshot_source_publications.get(cache_key, SourcePublication()),
            minimum,
        )
