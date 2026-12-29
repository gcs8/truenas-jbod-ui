"""The collector's background build of the index that finds a disk's former bays in the events (#2052)."""
from __future__ import annotations

import logging
import time

from history_service.disk_history import EVENT_HOME_INDEX
from history_service.store import HistoryIndexBuildCancelled, is_database_corruption_error

logger = logging.getLogger("history_service.collector")


class EventIndexMixin:
    """Part of ``HistoryCollector``."""

    # (st_dev, st_ino) of the hot database that has the index, and of one that failed with the time of the next try.
    _event_index_identity: tuple[int, int] | None = None
    _event_index_retry: tuple[tuple[int, int] | None, float] = (None, 0.0)

    def _build_event_index(self) -> None:
        """Optional hot-file upgrade. Never gate startup or a collection pass."""
        from history_service.collector import INDEX_BUILD_SLOW_RETRY_SECONDS, HistoryCollectionAlreadyRunning

        identity = self._history_database_identity()
        failed, retry_at = self._event_index_retry
        if not identity or identity == self._event_index_identity or (failed == identity and time.monotonic() < retry_at):
            return
        if self.collection_pause()[0]:
            return  # The pass before this one can have found the damage. Nothing is written to such a file.
        try:
            self._build_index_blocking(EVENT_HOME_INDEX, 1, 1)
        except (HistoryIndexBuildCancelled, HistoryCollectionAlreadyRunning):
            return
        except Exception as exc:  # noqa: BLE001 - same damage policy, otherwise retry after collecting.
            if is_database_corruption_error(exc):
                self._pause_for_damage(exc)
            else:
                self._event_index_retry = identity, time.monotonic() + INDEX_BUILD_SLOW_RETRY_SECONDS
                logger.warning("Optional history event index deferred (%s); will retry.", type(exc).__name__)
        else:
            self._event_index_identity = identity
