"""Wait on shared inventory work without cancelling or draining another reader's task."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto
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


class SnapshotRefreshOutcome(Enum):
    COMPLETED = auto()
    FAILED = auto()


class SnapshotRefreshResultUnavailable(SnapshotStateBusyError):
    """The joined worker finished, but this request has no usable snapshot."""

    def __init__(self, outcome: SnapshotRefreshOutcome) -> None:
        failed = outcome is SnapshotRefreshOutcome.FAILED
        self.reason = "refresh-failed" if failed else "no-snapshot"
        action = "failed" if failed else "produced no snapshot for this enclosure"
        self.summary = f"The inventory refresh {action}."
        Exception.__init__(self, f"{self.summary} Try again in a moment.")


@dataclass(slots=True)
class _SnapshotWaitBudget:
    """Seconds one user request has spent queued behind background work."""

    waited: float = 0.0
    # A user Refresh joins a running refresh instead of answering busy at
    # SNAPSHOT_REFRESH_WAIT_SECONDS (#1139); set at its first such wait.
    join_until: float | None = None
    # Set by shared_wait_budget(): every snapshot read in the block draws on
    # this one budget instead of starting its own (#1144).
    shared: bool = False

    def join_deadline(self, now: float, ceiling_seconds: float) -> float:
        if self.join_until is None:
            self.join_until = now + ceiling_seconds
        return self.join_until


def bounded_refresh_deadline(worker_deadline: float, *, ceiling: float, floor: float | None = None) -> float:
    return min(ceiling, worker_deadline if floor is None else max(worker_deadline, floor))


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
    deadline: float, first_read: Callable[[], bool], floor: float | None = None,
) -> RetainedResultT:
    """A stuck worker keeps its permit and publication fence, not its waiter."""
    if ticket is not None:
        deadline = bounded_refresh_deadline(ticket.deadline, ceiling=deadline, floor=floor)
    timeout = asyncio.timeout_at(deadline)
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
