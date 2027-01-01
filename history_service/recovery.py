"""Operator recovery for the history database (#417).

In the History container, run ``python -m history_service.recovery status``
or ``python -m history_service.recovery acknowledge``. With Compose:

    docker compose exec enclosure-history python -m history_service.recovery status
    docker compose exec enclosure-history python -m history_service.recovery acknowledge

``status`` only reads. ``acknowledge`` first runs ``PRAGMA quick_check`` on the
live database, read-only, and refuses while it fails. It then clears the
collection pause marker and acknowledges a pending quarantine. It never
touches quarantined ``*.broken-*`` files and never deletes or rewrites history
rows. This adds no network endpoint.

A FULL restore in Admin does this by itself (``end_pause_after_restore``). The
command is for a database that was replaced by hand with a known-good copy.
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing
from datetime import datetime
from typing import Any

from history_service import lost_history
from history_service.config import get_history_settings
from history_service.startup import HistoryStartupError
from history_service.store import SCHEMA, HistoryStore

EXIT_OK = 0
EXIT_REFUSED = 2

_ACKNOWLEDGE = "run python -m history_service.recovery acknowledge in the History container"

_NOTICE_TABLE = next(sql for sql in SCHEMA.split(";") if "EXISTS history_maintenance_state" in sql)

logger = logging.getLogger(__name__)


def _open_store() -> HistoryStore:
    # initialize=False: never run schema setup or quarantine logic from here.
    settings = get_history_settings()
    return HistoryStore(
        settings.sqlite_path,
        segment_catalog_path=settings.segment_catalog_path,
        shared_dir_mode=settings.shared_dir_mode,
        shared_file_mode=settings.shared_file_mode,
        initialize=False,
    )


def _status(store: HistoryStore) -> dict[str, object]:
    paused, paused_at = store.read_collection_pause()
    check = store.quick_check()
    try:
        store._require_no_pending_quarantine_intent()
        # mode=ro: inspection must not switch the journal mode or write (#604).
        recovery = store.quarantine_recovery_status(readonly=True)
    except Exception:  # noqa: BLE001 - a damaged database still gets a status line.
        recovery = {"history_recovery_required": True, "history_quarantined_at": None}
    return {
        "database_check": check,
        "collection_paused": paused,
        "collection_paused_at": paused_at.isoformat() if paused_at else None,
        "recovery_required": bool(recovery.get("history_recovery_required")),
        "quarantined_at": recovery.get("history_quarantined_at"),
    }


def _acknowledge_all(store: HistoryStore, *, migration_lock_held: bool = False) -> bool:
    """Acknowledge every pending quarantine: the store settles one kept file at a time."""
    acknowledged = False
    while store.acknowledge_quarantine_recovery(migration_lock_held=migration_lock_held):
        acknowledged = True
    return acknowledged


def end_pause_after_restore(store: HistoryStore, result: dict[str, Any]) -> dict[str, Any]:
    """The last step of a restore: do what ``acknowledge`` does for a database replaced by hand (#2096).

    The restore is final by now, so nothing here fails it. What is left to do is
    added as ``history_follow_up`` for Admin to show.
    """
    if not result.get("restored_history_database"):
        return result
    paused = store.read_collection_pause()[0]
    follow_up = ""
    try:
        # Without either there is nothing to end, and no notice of the restored History is touched.
        if paused or store._quarantine_evidence_timestamps():
            follow_up = " ".join(_settle(store, result.get("exported_at"), paused))
    except Exception as exc:  # noqa: BLE001 - a finished restore stays finished.
        logger.exception("The pause or damage notice of the replaced History could not be ended.")
        follow_up = _not_checked(paused, getattr(exc, "strerror", None) or str(exc))
    else:
        try:
            lost_history.note_restored(store)
        except Exception:  # noqa: BLE001 - at most a notice about an earlier History appears, and nothing is deleted.
            logger.warning("Could not note that History was restored from a backup.", exc_info=True)
    return {**result, "history_follow_up": follow_up} if follow_up else result


def _not_checked(paused: bool, reason: str) -> str:
    left = "History stays paused" if paused else "the notice about an earlier damaged database stays"
    return f"The restored History could not be checked ({reason}), so {left}. Restore the backup again, or {_ACKNOWLEDGE}."


def _made_at(exported_at: Any) -> datetime | None:
    """When the backup was made, or None if it doesn't say so in a usable way."""
    try:
        made_at = datetime.fromisoformat(exported_at)
    except (TypeError, ValueError):
        return None
    return made_at if made_at.tzinfo is not None else None


def _settle(store: HistoryStore, exported_at: Any, paused: bool) -> list[str]:
    """End what belongs to the replaced database; return what is left to do.

    Nothing is written to the database before it has passed the check, and then
    only to acknowledge a notice.
    """
    # Imported here so that the command still loads where fcntl does not exist.
    from history_service.migration_lock import history_snapshot_lock

    left: list[str] = []
    made_at = _made_at(exported_at)
    with history_snapshot_lock(store.file_path):
        store._require_no_pending_quarantine_intent()
        store._require_no_pending_lifecycle_markers()
        if (check := store.quick_check()) != "ok":
            raise sqlite3.DatabaseError(check)
        with store._readonly_connection() as restored, closing(sqlite3.connect(":memory:")) as no_notice:
            no_notice.execute(_NOTICE_TABLE)
            has_table = restored.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'history_maintenance_state'"
            ).fetchone()
            # A backup from before v0.22.2 has no place for a notice. Only kept files can speak then.
            source = restored if has_table else no_notice
            notice = store.read_quarantine_recovery(archived=source)
            # A notice that was there when the backup was made is about the restored
            # readings and stays. A later one is about the database that was replaced.
            # If the backup doesn't say when it was made, any notice stays.
            stays = notice and store.read_quarantine_recovery(archived=source, archived_at=made_at)
        if stays:
            why = "The restored History has a notice of its own" if made_at else (
                "The backup does not say when it was made, so a notice stays"
            )
            left.append(
                f"{why}: on {stays:%Y-%m-%d %H:%M} UTC an earlier database was damaged and set aside, or lost, so older "
                f"readings can be missing. Restore a backup made before that, or {_ACKNOWLEDGE}."
            )
        elif notice:
            try:
                if not has_table:
                    with closing(store._connect(migration_lock_held=True)) as connection, connection:
                        connection.execute(_NOTICE_TABLE)
                _acknowledge_all(store, migration_lock_held=True)
            except (sqlite3.Error, OSError) as exc:
                logger.exception("The notice about the replaced History could not be ended.")
                left.append(f"The notice about the replaced database stays ({exc}). To end it, {_ACKNOWLEDGE}.")
        if paused:
            try:
                store.clear_collection_pause()
            except OSError as exc:
                logger.exception("The History pause marker could not be removed for good.")
                if store.read_collection_pause()[0]:
                    left.append(
                        f"History stays paused, because Admin could not delete {store.collection_pause_marker_path} "
                        f"({exc.strerror or exc}). Delete it, and History records again without a restart."
                    )
    return left


def main(argv: Sequence[str] | None = None, *, store: HistoryStore | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m history_service.recovery",
        description=(
            "Show or acknowledge history database recovery. Acknowledge only after "
            "restoring a good database; it refuses while the integrity check fails."
        ),
    )
    parser.add_argument("action", choices=("status", "acknowledge"))
    args = parser.parse_args(argv)
    store = store or _open_store()
    before = _status(store)
    if args.action == "status":
        print(json.dumps(before, indent=2, sort_keys=True))
        return EXIT_OK

    if before["database_check"] != "ok":
        print(
            "Refusing to acknowledge: the history database fails its integrity check "
            f"({before['database_check']}). Restore a full backup first, then run this again.",
            file=sys.stderr,
        )
        return EXIT_REFUSED
    try:
        store._require_no_pending_quarantine_intent()
    except HistoryStartupError as error:
        print(f"Refusing to acknowledge: {error}", file=sys.stderr)
        return EXIT_REFUSED
    refusal = lost_history.segments_missing(store)
    if refusal is not None and lost_history.live_history(store).kind == "lost":
        print(f"Refusing to acknowledge: {refusal}", file=sys.stderr)
        return EXIT_REFUSED
    cleared_pause = store.clear_collection_pause()
    acknowledged_quarantine = lost_history.settle(store)
    after = _status(store)
    print(
        json.dumps(
            {
                **after,
                "cleared_collection_pause": cleared_pause,
                "acknowledged_quarantine": acknowledged_quarantine,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
