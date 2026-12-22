from __future__ import annotations

import json
import logging
import os
import stat
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, PrivateAttr, ValidationError, field_validator

from app.models.domain import SmartSummaryView, utcnow
from app.services.atomic_write import write_atomically
from app.services.file_lock import shared_path_lock, writer_lock
from app.services.json_state_budget import BudgetedJsonSource, JsonStateFileRefused

logger = logging.getLogger(__name__)

# Mapping-owned state that caches written before #909 stored beside the disk's
# hardware facts. It belongs to the mapping store and the live inventory, so a
# cache entry never carries it: loading drops it, and a file that still holds
# it is rewritten on the next save or registry start.
MAPPING_OWNED_SLOT_FIELDS = frozenset({"notes", "mapping_source", "operator_context"})


class SlotDetailCacheEntry(BaseModel):
    system_id: str | None = None
    enclosure_id: str | None = None
    slot: int
    identifiers: list[str] = Field(default_factory=list)
    slot_fields: dict[str, Any] = Field(default_factory=dict)
    smart_fields: dict[str, Any] = Field(default_factory=dict)
    # When the SMART half was last read successfully, and whether it has been
    # carried forward since. ``updated_at`` is only the time this row was last
    # written (a rebuild that changes nothing else is not written, #448), so it
    # cannot date the SMART fields; without a separate stamp a carried-forward
    # value is indistinguishable from one read this second (#521). Both default
    # to the pre-#521 shape so an existing file loads unchanged.
    smart_updated_at: str | None = None
    smart_stale: bool = False
    unavailable_since: str | None = Field(default=None, exclude_if=lambda v: v is None)
    unavailable_reason: Literal["absent", "refused", "unavailable"] | None = Field(default=None, exclude_if=lambda v: v is None)
    # Whether the most recently published view of this bay carried no strong
    # identifier (#525). The entry itself is kept as historical evidence, but a
    # reader that has no slot view to gate on must not serve it while this is
    # set: the process that observed the window may since have restarted, so an
    # in-memory marker alone outlives nothing. Defaults to the pre-#525 shape so
    # an existing file loads unchanged.
    identity_unknown: bool = False
    # Which collection wrote this row: a digest of the system's platform and
    # appliance endpoints, SSH port included (#1207). A reload can keep a system ID while pointing
    # it at another appliance, and this store is reused across reloads, so
    # readers serve only rows written under their own binding. A row without
    # one (written before #1207) cannot say which appliance it describes and
    # is not served; the next successful refresh writes a bound row.
    collection_binding: str | None = None
    updated_at: str = Field(default_factory=lambda: utcnow().isoformat())
    # Set by SlotDetailStore.load_all when the file row still held
    # mapping-owned fields, so the store knows the file needs a rewrite.
    _dropped_mapping_fields: bool = PrivateAttr(default=False)

    @field_validator("slot_fields", mode="before")
    @classmethod
    def drop_mapping_owned_fields(cls, value: Any) -> Any:
        if isinstance(value, Mapping):
            return {key: item for key, item in value.items() if key not in MAPPING_OWNED_SLOT_FIELDS}
        return value


    def record_unavailable(self, summary: SmartSummaryView, previous: SlotDetailCacheEntry | None,
                           stable_fields: tuple[str, ...]) -> None:
        """Keep the measurement dictionary and its date separate from the outage."""
        fields = dict(previous.smart_fields) if previous else {}
        self.unavailable_since = (previous.unavailable_since if previous else None) or utcnow().isoformat()
        self.unavailable_reason = summary.unavailable_reason or "unavailable"
        summary.unavailable_reason, summary.unavailable_since = self.unavailable_reason, self.unavailable_since
        refused = sorted(set(summary.unread_fields).intersection(stable_fields))
        for name in refused:
            fields.pop(name, None)
        if refused:
            fields["unread_fields"] = refused
        else:
            fields.pop("unread_fields", None)
        self.smart_stale = any(fields.get(name) is not None for name in stable_fields)
        self.smart_fields = {**fields, "available": self.smart_stale}
        if self.smart_stale and previous:
            self.smart_updated_at = previous.smart_updated_at or previous.updated_at

    def saved_smart_fields(self) -> dict[str, Any]:
        if not self.unavailable_since:
            return self.smart_fields
        reason = {"absent": "The device did not report SMART counters.", "refused": "The SMART read was refused."}
        note = f"{reason.get(self.unavailable_reason, 'SMART could not be read.')} Unavailable since {self.unavailable_since}."
        if self.smart_stale and self.smart_updated_at:
            note += f" Showing last known readings from {self.smart_updated_at}."
        return {**self.smart_fields, "unavailable_since": self.unavailable_since,
                "unavailable_reason": self.unavailable_reason, "message": note}


_StatKey = tuple[int, int, int, int, int]
_FileIdentityKey = tuple[int, int, int, int]


class SlotDetailStore:
    """Persist stable slot and SMART detail fields in a small local JSON file."""

    writer_lock_timeout_seconds = 2.0
    _WRITER_LOCK_POLL_SECONDS = 0.02

    def __init__(self, file_path: str) -> None:
        self.file_path = Path(file_path)
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = shared_path_lock(self.file_path)
        self._cache_lock = threading.Lock()
        self._cached_stat: _StatKey | None = None
        self._cached_entries: dict[str, SlotDetailCacheEntry] = {}
        self._cached_dumped: dict[str, dict[str, Any]] = {}
        self._cached_content_json: dict[str, str] = {}
        self._internal_read_thread: int | None = None
        self._write_context: tuple[dict[int, dict[str, Any]], dict[int, str]] | None = None

    @property
    def writer_lock_path(self) -> Path:
        return self.file_path.with_name(self.file_path.name + ".lock")

    @contextmanager
    def _writer_transaction(self) -> Iterator[bool]:
        with writer_lock(
            self.writer_lock_path,
            self._lock,
            timeout=self.writer_lock_timeout_seconds,
            poll_seconds=self._WRITER_LOCK_POLL_SECONDS,
            bound_thread_lock=False,
            allow_unlocked=True,
            skip_busy=True,
        ) as acquired:
            yield acquired

    @staticmethod
    def _stat_key_from_result(stat_result: os.stat_result) -> _StatKey | None:
        if not stat.S_ISREG(stat_result.st_mode):
            return None
        return (
            stat_result.st_dev,
            stat_result.st_ino,
            stat_result.st_size,
            stat_result.st_mtime_ns,
            stat_result.st_ctime_ns,
        )

    @staticmethod
    def _clone_entry(entry: SlotDetailCacheEntry) -> SlotDetailCacheEntry:
        return entry.model_copy(deep=True)

    @classmethod
    def _clone_entries(cls, entries: Mapping[str, SlotDetailCacheEntry]) -> dict[str, SlotDetailCacheEntry]:
        return {key: cls._clone_entry(entry) for key, entry in entries.items()}

    def _load_all_internal(self) -> dict[str, SlotDetailCacheEntry]:
        previous = self._internal_read_thread
        self._internal_read_thread = threading.get_ident()
        try:
            return self.load_all()
        finally:
            self._internal_read_thread = previous

    def _current_stat_key(self) -> tuple[bool, _StatKey | None]:
        try:
            stat_result = os.stat(self.file_path)
        except FileNotFoundError:
            return False, None
        except OSError:
            return True, None
        return True, self._stat_key_from_result(stat_result)

    def _invalidate_cache(self) -> None:
        with self._cache_lock:
            self._cached_stat = None
            self._cached_entries = {}
            self._cached_dumped = {}
            self._cached_content_json = {}

    def _slot_key(self, system_id: str | None, enclosure_id: str | None, slot: int) -> str:
        return f"{system_id or 'default_system'}:{enclosure_id or 'default'}:{slot}"

    def load_all(self) -> dict[str, SlotDetailCacheEntry]:
        internal_read = self._internal_read_thread == threading.get_ident()
        exists, pre_stat = self._current_stat_key()
        if not exists:
            self._invalidate_cache()
            return {}
        if pre_stat is not None:
            with self._cache_lock:
                cached = self._cached_entries if self._cached_stat == pre_stat else None
            if cached is not None:
                return dict(cached) if internal_read else self._clone_entries(cached)

        try:
            # Binary, so the budget counts encoded bytes; decoded as UTF-8.
            with self.file_path.open("rb") as handle:
                payload = json.load(BudgetedJsonSource(handle, self.file_path.name))
        except JsonStateFileRefused as exc:
            # Read like an unreadable file, but say so: the cache is not served.
            logger.warning("Slot detail cache %s not loaded: %s", self.file_path, exc)
            self._invalidate_cache()
            return {}
        except (OSError, UnicodeError, json.JSONDecodeError):
            self._invalidate_cache()
            return {}

        if not isinstance(payload, dict):
            self._invalidate_cache()
            return {}
        raw_entries = payload.get("slot_details", {})
        if not isinstance(raw_entries, dict):
            self._invalidate_cache()
            return {}

        loaded: dict[str, SlotDetailCacheEntry] = {}
        for key, value in raw_entries.items():
            try:
                entry = SlotDetailCacheEntry.model_validate(value)
            except (TypeError, ValidationError):
                continue
            raw_slot_fields = value.get("slot_fields") if isinstance(value, dict) else None
            if isinstance(raw_slot_fields, dict) and MAPPING_OWNED_SLOT_FIELDS & raw_slot_fields.keys():
                entry._dropped_mapping_fields = True
            loaded[key] = entry

        if pre_stat is not None:
            _post_exists, post_stat = self._current_stat_key()
            if post_stat == pre_stat:
                with self._cache_lock:
                    self._cached_stat = pre_stat
                    self._cached_entries = loaded
                    self._cached_dumped = {}
                    self._cached_content_json = {}
                return dict(loaded) if internal_read else self._clone_entries(loaded)
        return loaded

    @staticmethod
    def _holds_mapping_owned_fields(entries: Mapping[str, SlotDetailCacheEntry]) -> bool:
        return any(entry._dropped_mapping_fields for entry in entries.values())

    def get_entry(
        self,
        system_id: str | None,
        enclosure_id: str | None,
        slot: int,
        *,
        loaded_entries: Mapping[str, SlotDetailCacheEntry] | None = None,
    ) -> SlotDetailCacheEntry | None:
        current = self.load_all() if loaded_entries is None else loaded_entries
        return current.get(self._slot_key(system_id, enclosure_id, slot))

    def save_entries(
        self, entries: list[SlotDetailCacheEntry], *,
        expected_entries: Mapping[str, SlotDetailCacheEntry] | None = None,
        commit_guard: Callable[[], AbstractContextManager[bool]] | None = None,
    ) -> bool:
        if not entries:
            return True
        if commit_guard is not None:
            with commit_guard() as valid:
                if not valid:
                    return False

        with self._writer_transaction() as acquired:
            if not acquired:
                return False
            current = self._load_all_internal()
            with self._cache_lock:
                cached_entries = self._cached_entries if self._cached_stat is not None else {}
                cached_dumped = self._cached_dumped if self._cached_stat is not None else {}
                cached_content_json = self._cached_content_json if self._cached_stat is not None else {}
            legacy_fields = self._holds_mapping_owned_fields(current)

            local_dumped: dict[int, dict[str, Any]] = {}
            local_content_json: dict[int, str] = {}

            def entry_dumped(key: str, entry: SlotDetailCacheEntry) -> dict[str, Any]:
                if entry is cached_entries.get(key):
                    dumped = cached_dumped.get(key)
                    if dumped is None:
                        dumped = self._dump_entry(entry)
                        with self._cache_lock:
                            if self._cached_entries.get(key) is entry:
                                self._cached_dumped[key] = dumped
                    return dumped
                entry_id = id(entry)
                dumped = local_dumped.get(entry_id)
                if dumped is None:
                    dumped = self._dump_entry(entry)
                    local_dumped[entry_id] = dumped
                return dumped

            def entry_content_json(key: str, entry: SlotDetailCacheEntry) -> str:
                if entry is cached_entries.get(key):
                    content = cached_content_json.get(key)
                    if content is None:
                        content = self._content_json_from_dumped(entry_dumped(key, entry))
                        with self._cache_lock:
                            if self._cached_entries.get(key) is entry:
                                self._cached_content_json[key] = content
                    return content
                entry_id = id(entry)
                content = local_content_json.get(entry_id)
                if content is None:
                    content = self._content_json_from_dumped(entry_dumped(key, entry))
                    local_content_json[entry_id] = content
                return content

            merged = current.copy()
            for entry in entries:
                key = self._slot_key(entry.system_id, entry.enclosure_id, entry.slot)
                if expected_entries is not None:
                    expected = expected_entries.get(key)
                    actual = current.get(key)
                    # A batch may span remote awaits. Do not replace a slot that
                    # another writer changed or removed since that batch read it.
                    # A new row stamp alone is not a change here either: a
                    # snapshot that writes because some other slot changed
                    # restamps every row, and must not fence this one (#448).
                    if expected is not actual:
                        expected_json = None if expected is None else entry_content_json(key, expected)
                        actual_json = None if actual is None else entry_content_json(key, actual)
                        if expected_json != actual_json:
                            continue
                merged[key] = entry
            # Compare final full JSON payloads, including identity, but not the
            # entry's own ``updated_at``. Every snapshot build stamps a new one,
            # so comparing it rewrote the whole file each refresh with nothing
            # else changed (#448). Nothing reads that stamp as a freshness
            # signal: the SMART half carries its own ``smart_updated_at`` and
            # ``smart_stale`` (#521), and those still count as changes. When a
            # real change forces a write anyway, every entry in the batch is
            # written with its new stamp. Model equality alone conflates JSON
            # booleans, integers and floats, hence the JSON comparison.
            if not legacy_fields and all(
                key in current and (
                    entry is current[key]
                    or entry_content_json(key, entry) == entry_content_json(key, current[key])
                )
                for key, entry in merged.items()
            ):
                return True
            self._write_context = (local_dumped, local_content_json)
            try:
                if commit_guard is None:
                    written = self._write(merged)
                else:
                    written = self._write(merged, commit_guard=commit_guard)
                return True if written is None else written
            finally:
                self._write_context = None

    @staticmethod
    def _dump_entry(entry: SlotDetailCacheEntry) -> dict[str, Any]:
        return entry.model_dump(mode="json")

    @staticmethod
    def _content_json_from_dumped(dumped: Mapping[str, Any]) -> str:
        if "updated_at" in dumped:
            payload: Mapping[str, Any] = {key: value for key, value in dumped.items() if key != "updated_at"}
        else:
            payload = dumped
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _content_json(entry: SlotDetailCacheEntry) -> str:
        return SlotDetailStore._content_json_from_dumped(SlotDetailStore._dump_entry(entry))

    def prune_unknown_systems(self, valid_system_ids: set[str]) -> int:
        """Drop rows of unknown systems; also scrub mapping-owned fields (#909).

        The registry calls this at startup, so a pre-#909 cache loses its
        stored notes even for bays whose entries are never rebuilt.
        """
        try:
            initial = self._load_all_internal()
        except (AttributeError, TypeError, ValidationError):
            return 0
        if (
            not any(entry.system_id not in valid_system_ids for entry in initial.values())
            and not self._holds_mapping_owned_fields(initial)
        ):
            return 0
        with self._writer_transaction() as acquired:
            if not acquired:
                return 0
            try:
                current = self._load_all_internal()
            except (AttributeError, TypeError, ValidationError):
                return 0
            legacy_fields = self._holds_mapping_owned_fields(current)
            retained = {
                key: entry
                for key, entry in current.items()
                if entry.system_id in valid_system_ids
            }
            removed = len(current) - len(retained)
            if removed or legacy_fields:
                if not self._write(retained):
                    return 0
            return removed

    def _write(
        self, entries: dict[str, SlotDetailCacheEntry], *,
        commit_guard: Callable[[], AbstractContextManager[bool]] | None = None,
    ) -> bool:
        local_dumped, local_content_json = self._write_context or ({}, {})
        with self._cache_lock:
            cached_entries = self._cached_entries if self._cached_stat is not None else {}
            cached_dumped = self._cached_dumped if self._cached_stat is not None else {}
            cached_content_json = self._cached_content_json if self._cached_stat is not None else {}

        next_dumped: dict[str, dict[str, Any]] = {}
        next_content_json: dict[str, str] = {}
        for key, value in entries.items():
            if value is cached_entries.get(key):
                dumped = cached_dumped.get(key)
                if dumped is None:
                    dumped = self._dump_entry(value)
                content = cached_content_json.get(key)
            else:
                entry_id = id(value)
                dumped = local_dumped.get(entry_id)
                if dumped is None:
                    dumped = self._dump_entry(value)
                content = local_content_json.get(entry_id)
            next_dumped[key] = dumped
            if content is not None:
                next_content_json[key] = content

        payload = {
            "version": 1,
            "updated_at": utcnow().isoformat(),
            "slot_details": next_dumped,
        }
        written_identity: list[_FileIdentityKey | None] = [None]

        def write_payload(handle: Any) -> None:
            json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
            handle.flush()
            stat_key = self._stat_key_from_result(os.fstat(handle.fileno()))
            written_identity[0] = None if stat_key is None else stat_key[:4]

        # The store lock still owns the reload/merge/write. A caller's generation
        # guard serializes just publication with invalidation, not JSON I/O.
        # Separate store instances share no lock, so each write stages into its
        # own temporary file rather than one fixed ``.tmp`` sibling (#1063).
        committed = write_atomically(
            self.file_path,
            write_payload,
            commit_guard=commit_guard,
        )
        if not committed:
            return False

        _exists, post_stat = self._current_stat_key()
        # rename(2) advances st_ctime_ns on POSIX, so match the published inode
        # identity (dev, ino, size, mtime_ns) and cache the full post-rename stat.
        if (
            written_identity[0] is not None
            and post_stat is not None
            and post_stat[:4] == written_identity[0]
        ):
            clean_entries: dict[str, SlotDetailCacheEntry] = {}
            for key, value in entries.items():
                if value is cached_entries.get(key) and not value._dropped_mapping_fields:
                    clean_entries[key] = value
                else:
                    clean = self._clone_entry(value)
                    clean._dropped_mapping_fields = False
                    clean_entries[key] = clean
            with self._cache_lock:
                self._cached_stat = post_stat
                self._cached_entries = clean_entries
                self._cached_dumped = next_dumped
                self._cached_content_json = next_content_json
        else:
            self._invalidate_cache()
        return True
