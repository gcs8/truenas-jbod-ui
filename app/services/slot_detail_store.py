from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, PrivateAttr, ValidationError, field_validator

from app.models.domain import SmartSummaryView, utcnow
from app.services.atomic_write import write_atomically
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


class SlotDetailStore:
    """Persist stable slot and SMART detail fields in a small local JSON file."""

    def __init__(self, file_path: str) -> None:
        self.file_path = Path(file_path)
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _slot_key(self, system_id: str | None, enclosure_id: str | None, slot: int) -> str:
        return f"{system_id or 'default_system'}:{enclosure_id or 'default'}:{slot}"

    def load_all(self) -> dict[str, SlotDetailCacheEntry]:
        if not self.file_path.exists():
            return {}

        try:
            # Binary, so the budget counts encoded bytes; decoded as UTF-8.
            with self.file_path.open("rb") as handle:
                payload = json.load(BudgetedJsonSource(handle, self.file_path.name))
        except JsonStateFileRefused as exc:
            # Read like an unreadable file, but say so: the cache is not served.
            logger.warning("Slot detail cache %s not loaded: %s", self.file_path, exc)
            return {}
        except (OSError, UnicodeError, json.JSONDecodeError):
            return {}

        if not isinstance(payload, dict):
            return {}
        raw_entries = payload.get("slot_details", {})
        if not isinstance(raw_entries, dict):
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
    ) -> None:
        if not entries:
            return
        if commit_guard is not None:
            with commit_guard() as valid:
                if not valid:
                    return

        with self._lock:
            current = self.load_all()
            legacy_fields = self._holds_mapping_owned_fields(current)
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
                    expected_json = None if expected is None else self._content_json(expected)
                    actual_json = None if actual is None else self._content_json(actual)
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
                    or self._content_json(entry) == self._content_json(current[key])
                )
                for key, entry in merged.items()
            ):
                return
            if commit_guard is None:
                self._write(merged)
            else:
                self._write(merged, commit_guard=commit_guard)

    @staticmethod
    def _content_json(entry: SlotDetailCacheEntry) -> str:
        payload = entry.model_dump(mode="json")
        payload.pop("updated_at", None)
        return json.dumps(payload, sort_keys=True)

    def prune_unknown_systems(self, valid_system_ids: set[str]) -> int:
        """Drop rows of unknown systems; also scrub mapping-owned fields (#909).

        The registry calls this at startup, so a pre-#909 cache loses its
        stored notes even for bays whose entries are never rebuilt.
        """
        with self._lock:
            try:
                current = self.load_all()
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
                self._write(retained)
            return removed

    def _write(
        self, entries: dict[str, SlotDetailCacheEntry], *,
        commit_guard: Callable[[], AbstractContextManager[bool]] | None = None,
    ) -> None:
        payload = {
            "version": 1,
            "updated_at": utcnow().isoformat(),
            "slot_details": {key: value.model_dump(mode="json") for key, value in entries.items()},
        }
        # The store lock still owns the reload/merge/write. A caller's generation
        # guard serializes just publication with invalidation, not JSON I/O.
        # Separate store instances share no lock, so each write stages into its
        # own temporary file rather than one fixed ``.tmp`` sibling (#1063).
        write_atomically(
            self.file_path,
            lambda handle: json.dump(payload, handle, indent=2, sort_keys=True),
            commit_guard=commit_guard,
        )
