"""Keep BMC-only bay numbering stable when disks disappear (#1959)."""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

from app.services.atomic_write import write_atomically
from app.services.json_state_budget import JsonStateFileRefused, read_json_state

logger = logging.getLogger(__name__)

_STORE_FILENAME = "bmc_bay_numbering.json"
DIRECT_FIT_WARNING = "Bays use the BMC's reported bay numbers directly; verify against the chassis."
KEPT_ORDER_WARNING = (
    "BMC bay numbers do not fit this layout; keeping the first observed bay numbering until reset. "
    "Verify against the chassis."
)


class BmcBayNumberingStore:
    """Persist first-observed BMC bay assignments when reported numbers do not fit a layout."""

    def __init__(self, file_path: Path | None) -> None:
        self.file_path = file_path
        self._lock = threading.Lock()
        self._loaded = file_path is None
        self._entries: dict[str, dict[str, Any]] = {}

    @classmethod
    def from_mapping_store(cls, mapping_store: Any) -> "BmcBayNumberingStore":
        raw_path = getattr(mapping_store, "file_path", None)
        if isinstance(raw_path, (str, Path)):
            return cls(Path(raw_path).parent / _STORE_FILENAME)
        return cls(None)

    @staticmethod
    def _key(system_id: str, enclosure_id: str) -> str:
        return f"{system_id}:{enclosure_id}"

    def _ensure_loaded_locked(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if self.file_path is None:
            return
        try:
            with self.file_path.open("rb") as handle:
                payload = json.loads(read_json_state(handle, self.file_path.name).decode("utf-8"))
        except FileNotFoundError:
            return
        except (JsonStateFileRefused, OSError, ValueError) as exc:
            logger.warning("BMC bay numbering store %s could not be loaded: %s", self.file_path, exc)
            return
        raw_entries = payload.get("entries") if isinstance(payload, dict) else None
        if isinstance(raw_entries, dict):
            self._entries = {str(k): v for k, v in raw_entries.items() if isinstance(v, dict)}

    def _persist_locked(self) -> None:
        if self.file_path is None:
            return
        try:
            self.file_path.parent.mkdir(parents=True, exist_ok=True)
            data = json.dumps({"entries": self._entries}, indent=2, sort_keys=True) + "\n"
            write_atomically(self.file_path, lambda handle: handle.write(data))
        except OSError as exc:
            logger.warning("BMC bay numbering store %s could not be saved: %s", self.file_path, exc)

    def get(self, system_id: str, enclosure_id: str, actual_slots: list[int]) -> dict[int, int] | None:
        key = self._key(system_id, enclosure_id)
        with self._lock:
            self._ensure_loaded_locked()
            entry = self._entries.get(key)
            if not isinstance(entry, dict):
                return None
            if entry.get("slots") != actual_slots:
                return None
            raw_map = entry.get("bmc_by_slot")
            if not isinstance(raw_map, dict):
                return None
            parsed: dict[int, int] = {}
            for raw_slot, raw_bmc in raw_map.items():
                try:
                    slot_id = int(raw_slot)
                    bmc_num = int(raw_bmc)
                except (TypeError, ValueError):
                    return None
                if isinstance(raw_bmc, bool):
                    return None
                parsed[slot_id] = bmc_num
            return parsed

    def save(self, system_id: str, enclosure_id: str, actual_slots: list[int], bmc_by_slot: dict[int, int]) -> None:
        key = self._key(system_id, enclosure_id)
        with self._lock:
            self._ensure_loaded_locked()
            self._entries[key] = {
                "slots": list(actual_slots),
                "bmc_by_slot": {str(slot): bmc_num for slot, bmc_num in bmc_by_slot.items()},
            }
            self._persist_locked()

    def reset(self, system_id: str, enclosure_id: str | None = None) -> bool:
        with self._lock:
            self._ensure_loaded_locked()
            if enclosure_id is not None:
                removed = self._entries.pop(self._key(system_id, enclosure_id), None) is not None
            else:
                prefix = f"{system_id}:"
                keys = [key for key in self._entries if key.startswith(prefix)]
                for key in keys:
                    del self._entries[key]
                removed = bool(keys)
            if removed:
                self._persist_locked()
            return removed


def _overflow_warning(overflow: list[int]) -> str:
    joined = ", ".join(str(number) for number in overflow)
    return f"The BMC reported more bay numbers than fit this layout: {joined}."


def resolve_bmc_bay_numbering(
    *,
    system_id: str,
    enclosure_id: str,
    actual_slots: list[int],
    bmc_slot_hints: dict[int, int],
    discovered_slot_numbers: list[int],
    manual_only: bool,
    store: BmcBayNumberingStore,
) -> tuple[dict[int, int], list[str]]:
    """Map layout slot IDs to BMC bay numbers without shifting bays when disks disappear."""
    if bmc_slot_hints:
        return ({slot: bmc_slot_hints[slot] for slot in actual_slots if slot in bmc_slot_hints}, [])
    if manual_only:
        return ({}, [])

    saved = store.get(system_id, enclosure_id, actual_slots)
    if saved is not None:
        used_bmc = set(saved.values())
        free_slots = [slot for slot in actual_slots if slot not in saved]
        overflow: list[int] = []
        updated = False
        for bmc_num in discovered_slot_numbers:
            if bmc_num in used_bmc:
                continue
            if free_slots:
                saved[free_slots.pop(0)] = bmc_num
                used_bmc.add(bmc_num)
                updated = True
            else:
                overflow.append(bmc_num)
        if updated:
            store.save(system_id, enclosure_id, actual_slots, saved)
        warnings = [KEPT_ORDER_WARNING]
        if overflow:
            warnings.append(_overflow_warning(overflow))
        return (saved, warnings)

    if not discovered_slot_numbers:
        return ({}, [])
    if set(discovered_slot_numbers).issubset(set(actual_slots)):
        return ({slot: slot for slot in actual_slots}, [DIRECT_FIT_WARNING])

    initial = {
        actual_slots[index]: discovered_slot_numbers[index]
        for index in range(min(len(actual_slots), len(discovered_slot_numbers)))
    }
    store.save(system_id, enclosure_id, actual_slots, initial)
    warnings = [KEPT_ORDER_WARNING]
    if len(discovered_slot_numbers) > len(actual_slots):
        warnings.append(_overflow_warning(discovered_slot_numbers[len(actual_slots):]))
    return (initial, warnings)
