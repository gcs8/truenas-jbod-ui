"""Wait on shared inventory work without cancelling or draining another reader's task."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

RetainedResultT = TypeVar("RetainedResultT")


class SnapshotStateBusyError(Exception):
    """A snapshot request could not be served or published safely right now.

    ``reason`` names the branch that refused, for logs and metrics only; the
    public message stays the same (#1169).
    """

    reason = "busy"

    def __init__(self, reason: str | None = None) -> None:
        super().__init__("The server is busy. Try again in a moment.")
        if reason is not None:
            self.reason = reason


class SnapshotRefreshWaitTimeout(SnapshotStateBusyError):
    """A user request waited its full bound on a background refresh (#1125)."""

    reason = "wait-timeout"

    def __init__(self, *, first_read: bool = False) -> None:
        Exception.__init__(
            self,
            # Before anything has been read, as while startup prewarming runs.
            "No inventory snapshot is available yet: the first inventory read is still running. "
            "Try again in a moment."
            if first_read
            else "The inventory is still refreshing. Try again in a moment.",
        )


class SnapshotRefreshJoinTimeout(SnapshotRefreshWaitTimeout):
    """The selected layout's running worker did not finish before its deadline."""


@dataclass(slots=True)
class _BackgroundRefreshTicket:
    """One background refresh run; set ``abandoned`` once its deadline passed."""

    abandoned: bool = False
    # Loop times when the run started and when it is abandoned (#1139).
    started: float = 0.0
    deadline: float = 0.0


async def _await_retained(future: asyncio.Future[RetainedResultT]) -> RetainedResultT:
    """Cancel this waiter, not its retained work or another waiter's outcome."""
    try:
        if not future.done():
            # Unlike an abandoned shield on Python 3.14, wait removes its
            # callback on cancellation without logging a later worker failure.
            await asyncio.wait({future})
    except asyncio.CancelledError:
        # Observe detached failures without changing what active joiners see.
        future.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        raise
    return future.result()


async def await_background_refresh(
    task: asyncio.Task[RetainedResultT], *, ticket: _BackgroundRefreshTicket | None,
    deadline: float, first_read: Callable[[], bool],
) -> RetainedResultT:
    """A stuck worker keeps its permit and publication fence, not its waiter."""
    timeout = asyncio.timeout_at(min(deadline, ticket.deadline) if ticket else deadline)
    try:
        async with timeout:
            result = await _await_retained(task)
            if ticket is None or not ticket.abandoned:
                return result
    except TimeoutError:
        if not timeout.expired():
            raise
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if not task.cancelled() or (current is not None and current.cancelling()):
            raise
    raise SnapshotRefreshJoinTimeout(first_read=first_read())
