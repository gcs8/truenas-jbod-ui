"""Which groups a backup really contains, as retention counts them (#1965).

``None`` means unknown. Unknown is never the same as empty: a backup with
unknown contents cannot replace another one.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Iterator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from history_service import lost_history
from history_service.work_folders import CHECK_PREFIX, work_folder

if TYPE_CHECKING:
    from datetime import datetime

    from history_service.store import HistoryStore

    from .catalog import ArtifactRecord

CONFIG_GROUP = "config_file"
HISTORY_GROUP = "history_db"
GROUP_LABELS = {
    CONFIG_GROUP: "Config",
    HISTORY_GROUP: "History",
    "mapping_file": "Mappings",
    "profile_file": "Profiles",
    "runtime_overrides_file": "Runtime overrides",
    "slot_detail_file": "Slot details",
    "sas_fabric_alias_file": "SAS aliases",
    "ssh_keys": "SSH keys",
    "tls_trust": "Certificates",
    "known_hosts": "Known hosts",
}


def archived_contents(
    present: Collection[str], history: Path | bytes | None, store: HistoryStore, archived_at: datetime | None = None,
    *, segmented: bool = False,
) -> dict[str, Any]:
    """The groups in a checked archive, and when the History in it began if nobody has decided about it.

    History counts only if it needed no recovery and holds something, or someone
    chose to start over with it. ``history`` is the extracted member, so a decision
    about the live database after the copy was taken changes nothing here.
    ``archived_at`` says that the archive is an older one. An error then says nothing
    about it, so it is raised instead of being taken for a copy without usable History.
    """
    usable, started_at = False, None
    if history is not None:
        try:
            with _open_history(history) as connection:
                usable = store.read_quarantine_recovery(archived=connection, archived_at=archived_at) is None and (
                    # Only used History is ever segmented.
                    segmented or lost_history.decided(connection) or not lost_history.never_used(connection)
                )
                started_at = lost_history.undecided_start(connection)
        except (OSError, ValueError, sqlite3.Error):
            if archived_at is not None:
                raise
            usable = False
    contents = frozenset(present) - (frozenset() if usable else {HISTORY_GROUP})
    return {"contents": sorted(contents), "history_started_at": started_at if usable else None}


@contextmanager
def _open_history(history: Path | bytes) -> Iterator[sqlite3.Connection]:
    with work_folder(CHECK_PREFIX) as folder:
        path = history
        if not isinstance(path, Path):
            path = folder / "history.sqlite3"
            path.write_bytes(history)
        with closing(sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro&immutable=1", uri=True)) as connection:
            yield connection


def known_contents(record: ArtifactRecord, meta: Mapping[str, Any]) -> frozenset[str] | None:
    """The contents the catalogue recorded, or what the details of an older copy prove.

    Older details list the groups that were selected, not the ones that were
    there. Only Config and, through ``history_replacement``, History can be
    told from them. Without either the contents are unknown.
    """
    if record.contents is not None:
        return record.contents
    groups = meta.get("groups")
    if not isinstance(groups, list) or (HISTORY_GROUP in groups and "history_replacement" not in meta):
        return None
    proven = {CONFIG_GROUP} & set(groups)
    if meta.get("history_replacement") is True:
        proven.add(HISTORY_GROUP)
    return frozenset(proven) or None


def possible_contents(record: ArtifactRecord, meta: Mapping[str, Any]) -> frozenset[str]:
    """Everything the copy may hold: an older one lists what was selected, whether it was there or not."""
    if record.contents is not None:
        return record.contents
    groups = meta.get("groups")
    listed = frozenset(groups if isinstance(groups, list) else ())
    return listed - {HISTORY_GROUP} if meta.get("history_replacement") is False else listed
