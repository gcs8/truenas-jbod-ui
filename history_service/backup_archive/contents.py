"""Which groups a backup really contains, as retention counts them (#1965).

``None`` means unknown. Unknown is never the same as empty: a backup with
unknown contents cannot replace another one.
"""

from __future__ import annotations

import sqlite3
import tempfile
from collections.abc import Collection, Mapping
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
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
}


def archived_contents(present: Collection[str], history: Path | bytes | None, store: HistoryStore) -> frozenset[str]:
    """The groups in a checked archive. History counts only if it needed no recovery.

    ``history`` is the extracted member, so acknowledging recovery on the live
    database after the copy was taken changes nothing here.
    """
    if history is not None and _history_usable(history, store):
        return frozenset(present)
    return frozenset(present) - {HISTORY_GROUP}


def _history_usable(history: Path | bytes, store: HistoryStore) -> bool:
    with tempfile.TemporaryDirectory() as folder:
        path = history
        if not isinstance(path, Path):
            path = Path(folder) / "history.sqlite3"
            path.write_bytes(history)
        try:
            with closing(sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro&immutable=1", uri=True)) as connection:
                return store.read_quarantine_recovery(archived=connection) is None
        except (OSError, ValueError, sqlite3.Error):
            return False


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
