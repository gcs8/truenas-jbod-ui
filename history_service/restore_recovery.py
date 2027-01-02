"""Finish or undo an interrupted segmented restore from Admin, in plain words (#2106).

The work is done by ``recover_pending_rotation``, as for the recovery command.
"""

from __future__ import annotations

import errno
import logging
from pathlib import Path
from typing import Any, Literal

from history_service import restore_marker
from history_service.recovery import end_pause_after_restore
from history_service.segment_rotation import recover_pending_rotation
from history_service.store import HistoryStore, history_write_lock

logger = logging.getLogger(__name__)

_FINISH = {"choice": "finish", "label": "Finish the restore",
           "effect": "Keeps the restored files and deletes the earlier ones. The earlier History stays under another name."}
_UNDO = {"choice": "undo", "label": "Undo the restore",
         "effect": "Puts the earlier files back and removes the restored ones. The backup itself is not touched."}


def _folders(store: HistoryStore) -> dict[str, Path]:
    if restore_marker.journal_operation(store.file_path) in (None, "rotate"):
        raise ValueError("No interrupted restore is waiting to be finished or undone. Refresh the page.")
    if store.segment_catalog_path is None:
        raise ValueError("HISTORY_SEGMENT_CATALOG_PATH is not set, so Admin can't find the History segments. "
                         "Set it as it was during the restore, then try again.")
    return {"source": store.file_path, "segments_directory": store.segment_catalog_path.parent}


def examine(store: HistoryStore) -> dict[str, Any]:
    """Say what state the files are in, and what can be chosen. Changes nothing."""
    folders = _folders(store)
    try:
        receipt = recover_pending_rotation(**folders)
    except (ValueError, OSError) as error:
        logger.warning("An interrupted restore can be neither finished nor undone: %s", error)
        receipt = {"message": str(error)}
    state = receipt.get("recovery_state")
    if state == "candidate-ready-to-finalize":
        if receipt["undo_possible"]:
            return {"message": "All files of the backup are in place, and the earlier files are still there too.",
                    "choices": [_FINISH, _UNDO]}
        return {"message": "All files of the backup are in place. The restore can't be undone: "
                           "there is no complete earlier History that can be read.", "choices": [_FINISH]}
    if state == "prior-generation-ready-to-restore":
        return {"message": "The restore stopped before it was complete, so it can only be undone. "
                           "If you want the backup, undo this first, then restore the same backup again.",
                "choices": [_UNDO]}
    return {"message": "Admin can neither finish nor undo this restore: the files are not as the restore left them. "
                       f"Nothing was changed. Keep all files. Details: {receipt.get('message')}", "choices": []}


def require_waiting(store: HistoryStore) -> None:
    """Refuse a stale click or a busy History before anything is paused for it."""
    _folders(store)
    with history_write_lock(store.file_path, blocking=False):
        pass


def settle(store: HistoryStore, choice: Literal["finish", "undo"]) -> dict[str, Any]:
    """Do it. Stopped at any point, it can be repeated the same way."""
    folders = _folders(store)
    try:
        receipt = recover_pending_rotation(**folders, apply=True, choice=choice)
    except (ValueError, OSError) as error:
        if getattr(error, "errno", None) in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise  # Admin names the folder it can't write to, as for a restore.
        raise ValueError(f"The restore could not be {choice}{'ed' if choice == 'finish' else 'ne'}: {error}") from error
    finished = receipt["recovery_state"] == "candidate-finalized"
    if not finished and receipt["recovery_state"] != "prior-generation-restored":
        raise ValueError(f"Nothing was changed. {receipt['message']}")
    detail = "The restore is finished." if finished else "The restore is undone. The earlier files are back."
    kept = [*receipt.get("retired_remainders", []), *receipt.get("mismatched_copies", [])]
    if kept:
        detail += f" These leftovers were kept: {', '.join(kept)}. Delete them when everything is right."
    if history := receipt.get("kept_history"):
        detail += (f" The earlier History is kept: {', '.join(history)}. It takes as much space as before. "
                   "Delete it when the restored History is right.")
    restore_again = restore_marker.notice("admin", restore_marker.config_folder(), store.file_path.parent) is not None
    if restore_again:
        detail += " Now restore the same backup again: History or settings are still incomplete."
    if finished:
        detail += " " + end_pause_after_restore(store, {"restored_history_database": True}).get("history_follow_up", "")
    return {"ok": True, "detail": detail.strip(), "restore_again": restore_again}
