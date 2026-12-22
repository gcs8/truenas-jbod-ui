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
    present: Collection[str], history: Path | bytes | None, store: HistoryStore, archived_at: datetime | None = None
) -> frozenset[str]:
    """The groups in a checked archive. History counts only if it needed no recovery.

    ``history`` is the extracted member, so acknowledging recovery on the live
    database after the copy was taken changes nothing here. ``archived_at`` says
    that the archive is an older one. An error then says nothing about it, so it
    is raised instead of being taken for a copy without usable History.
    """
    if history is None:
        return frozenset(present) - {HISTORY_GROUP}
    try:
        with _open_history(history) as connection:
            usable = store.read_quarantine_recovery(archived=connection, archived_at=archived_at) is None
    except (OSError, ValueError, sqlite3.Error):
        if archived_at is not None:
            raise
        usable = False
    return frozenset(present) - (frozenset() if usable else {HISTORY_GROUP})


def history_is_empty(history: Path | bytes) -> bool:
    """True for a database without a single reading or event, as a new installation has."""
    try:
        with _open_history(history) as connection:
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite!_%' ESCAPE '!' "
                "AND name NOT IN ('history_maintenance_state', 'history_table_counts')"
            ).fetchall()
            quoted = [name.replace('"', '""') for (name,) in tables]
            return not any(connection.execute(f'SELECT 1 FROM "{name}" LIMIT 1').fetchone() for name in quoted)
    except (OSError, sqlite3.Error):
        return False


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
