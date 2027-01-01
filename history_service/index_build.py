"""The collector's builds of the chronological indexes a large upgraded database deferred (#910)."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import AbstractContextManager, nullcontext

from history_service.domain import isoformat_utc
from history_service.store import HistoryIndexBuildCancelled, HistoryIndexBuildSpaceError, is_database_corruption_error

logger = logging.getLogger("history_service.collector")


class IndexBuildMixin:
    """Part of ``HistoryCollector``."""

    def _history_database_identity(self) -> tuple[int, int] | None:
        file_path = getattr(self.store, "file_path", None)
        if not isinstance(file_path, (str, os.PathLike)):
            return None
        try:
            metadata = os.stat(file_path)
        except OSError:
            return None
        return int(metadata.st_dev), int(metadata.st_ino)

    async def _build_pending_indexes(self) -> bool:
        """Build the chronological indexes a large upgraded database deferred (#910).

        Returns whether the hot database has all of them. Holds the collection
        lock so no pass writes while SQLite's write lock is taken; reads and
        /healthz keep answering. A failure is logged, reported as degraded, and
        retried; reads use the older path until the build succeeds.
        """
        from history_service.collector import INDEX_BUILD_SPACE_RETRY_SECONDS, HistoryCollectionAlreadyRunning

        identity = self._history_database_identity()
        if identity is not None and identity == self._chronological_indexes_identity:
            return True
        reader = getattr(self.store, "pending_chronological_indexes", None)
        try:
            pending = await asyncio.to_thread(reader) if callable(reader) else ()
        except Exception as exc:  # noqa: BLE001 - retried like a failed build.
            self._index_build_failures += 1
            self._index_build_waiting_for_space = False
            logger.warning(
                "Could not list the history indexes still to build (%s, attempt %d); it will be retried.",
                type(exc).__name__,
                self._index_build_failures,
            )
            if is_database_corruption_error(exc):
                self._pause_for_damage(exc)
            return False
        if not isinstance(pending, tuple) or not pending:
            self._chronological_indexes_identity = identity
            self._index_build_failures = 0
            self._index_build_waiting_for_space = False
            return True
        if self.collection_pause()[0]:
            return False
        # Exact-count overview scans stay deferred for the whole run, not just
        # while each index builds, so none starts in the gap between two (#1092).
        maintenance = getattr(self.store, "index_maintenance", None)
        maintenance_context = maintenance() if callable(maintenance) else None
        if not isinstance(maintenance_context, AbstractContextManager):
            maintenance_context = nullcontext()
        with maintenance_context:
            for position, name in enumerate(pending, start=1):
                if self._stopping.is_set():
                    return False
                try:
                    await asyncio.to_thread(self._build_index_blocking, name, position, len(pending))
                except HistoryCollectionAlreadyRunning:
                    return False
                except HistoryIndexBuildCancelled:
                    # An intentional stop is neither damage nor a retry failure.
                    return False
                except HistoryIndexBuildSpaceError:
                    # Not damage: keep collecting and retry later (#1093).
                    # The store logged how much space the build needs.
                    self._index_build_failures += 1
                    self._index_build_waiting_for_space = True
                    self._index_build_space_retry_at = time.monotonic() + INDEX_BUILD_SPACE_RETRY_SECONDS
                    logger.warning(
                        "History index %s is waiting for free disk space (attempt %d); collection "
                        "continues and the build is retried in %.0f seconds.",
                        name,
                        self._index_build_failures,
                        INDEX_BUILD_SPACE_RETRY_SECONDS,
                    )
                    return False
                except Exception as exc:  # noqa: BLE001 - retried; see INDEX_BUILD_QUICK_RETRIES.
                    self._index_build_failures += 1
                    self._index_build_waiting_for_space = False
                    logger.warning(
                        "Could not build history index %s (%s, attempt %d); it will be retried.",
                        name,
                        type(exc).__name__,
                        self._index_build_failures,
                    )
                    if is_database_corruption_error(exc):
                        self._pause_for_damage(exc)
                    return False
        if self._stopping.is_set():
            return False
        self._chronological_indexes_identity = identity
        self._index_build_failures = 0
        self._index_build_waiting_for_space = False
        return True

    def _index_build_due(self) -> bool:
        """False only while a space-refused build waits for its next retry (#1093)."""

        return not self._index_build_waiting_for_space or time.monotonic() >= self._index_build_space_retry_at

    def _build_index_blocking(self, name: str, position: int, total: int) -> None:
        from history_service.collector import HistoryCollectionAlreadyRunning

        if not self._run_lock.acquire(blocking=False):
            raise HistoryCollectionAlreadyRunning("History collection already running.")
        self.current_collection_started_at = isoformat_utc()
        self.current_collection_kind = "maintenance"
        self.current_collection_activity = f"building history index {position} of {total}"
        try:
            self.store.build_chronological_index(
                name, should_continue=lambda: not self._index_build_stopping.is_set()
            )
        finally:
            self.current_collection_started_at = None
            self.current_collection_kind = None
            self.current_collection_activity = None
            self._run_lock.release()
