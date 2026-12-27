"""One dated, identity-bound SMART health fact per bay (#1960, #1950)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal

from app.models.domain import (
    InventorySnapshot, SlotSmartHealth, SlotState, SlotView, SmartSummaryView,
    StorageViewRuntimeSlot, StorageViewRuntimeView, slot_occupancy, utcnow,
)
from app.models.smart_health import smart_health_result
from app.services.disk_health import decide_occupied_slot_state, positive_count
from app.services.parsers import normalize_hex_identifier, normalize_text
from app.services.quantastor_smart import canonical_lun, is_placeholder_lun

SMART_HEALTH_CURRENT_WINDOW_SECONDS = 3600
UNSCOPED_BAY = "__default__"
DiskIds = tuple[str | None, ...]


def parse_read_at(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _norm(value: object, mode: str = "id") -> str | None:
    if not isinstance(value, str) or not (text := value.strip()):
        return None
    if is_placeholder_lun(text):
        return None
    if mode == "lun":
        canon = canonical_lun(text)
        return (normalize_hex_identifier(canon) or canon.casefold()) if canon else text.casefold()
    return (normalize_hex_identifier(text) or text.casefold()) if mode == "hex" else text.casefold()


IdMatch = Literal["same", "different", "unknown"]


def compare_disk_ids(left: DiskIds, right: DiskIds) -> IdMatch:
    shared = False
    for a, b in zip(left, right, strict=True):
        if a and b:
            if a != b:
                return "different"
            shared = True
    return "same" if shared else "unknown"


def _merge_ids(left: DiskIds, right: DiskIds) -> DiskIds:
    return tuple(a or b for a, b in zip(left, right, strict=True))


def extract_disk_ids(slot: SlotView | StorageViewRuntimeSlot, summary: SmartSummaryView | None = None) -> DiskIds:
    raw = getattr(slot, "raw_status", None)
    raw_d = raw if isinstance(raw, dict) else {}
    disk_raw = raw_d.get("disk_raw") if raw_d else None
    blk = raw_d.get("linux_blockdevice") if raw_d else None
    mp = getattr(slot, "multipath", None)
    gptid_raw = slot.gptid
    label = slot.persistent_id_label.strip().upper() if gptid_raw and isinstance(slot.persistent_id_label, str) else ""
    lun_src = slot.logical_unit_id or (mp.lunid if mp is not None else None) or (summary.logical_unit_id if summary is not None else None)
    wwn_src = (blk.get("wwn") if isinstance(blk, dict) else None) or (disk_raw.get("wwn") if isinstance(disk_raw, dict) else None) or (gptid_raw if label == "WWN" else None)
    eui_src = (summary.namespace_eui64 if summary is not None else None) or (disk_raw.get("eui64") if isinstance(disk_raw, dict) else None) or (gptid_raw if label == "EUI64" else None)
    nguid_src = (summary.namespace_nguid if summary is not None else None) or (gptid_raw if label == "NGUID" else None)
    return (
        _norm(slot.serial) if slot.serial else None,
        _norm(lun_src, "lun") if lun_src else None,
        _norm(wwn_src, "hex") if wwn_src else None,
        _norm(eui_src, "hex") if eui_src else None,
        _norm(nguid_src, "hex") if nguid_src else None,
        _norm(gptid_raw) if gptid_raw else None,
    )


@dataclass(frozen=True, slots=True)
class SmartHealthFact:
    result: Literal["healthy", "failed"]
    words: str | None
    read_at: datetime
    ids: DiskIds
    current: bool
    view_current: SlotSmartHealth
    view_stale: SlotSmartHealth

    @classmethod
    def make(cls, result: Literal["healthy", "failed"], words: str | None, read_at: datetime, ids: DiskIds, current: bool) -> SmartHealthFact:
        return cls(
            result, words, read_at, ids, current,
            SlotSmartHealth(result=result, words=words, read_at=read_at, current=True),
            SlotSmartHealth(result=result, words=words, read_at=read_at, current=False),
        )


class SmartHealthFactStore:
    """In-memory per-bay SMART health facts; survives config reload, not restart."""

    def __init__(self, initial: Mapping[tuple[str, int], SmartHealthFact] | None = None, observed: Mapping[tuple[str, int], DiskIds] | None = None) -> None:
        self._by_bay: dict[tuple[str, int], SmartHealthFact] = dict(initial or {})
        self._observed_ids: dict[tuple[str, int], DiskIds] = dict(observed or {})

    def __bool__(self) -> bool:
        return bool(self._by_bay)

    def copy(self) -> SmartHealthFactStore:
        return SmartHealthFactStore(self._by_bay, self._observed_ids)

    @staticmethod
    def bay_key(enclosure_id: str | None, slot_number: int) -> tuple[str, int]:
        return (normalize_text(enclosure_id) or UNSCOPED_BAY, int(slot_number))

    def record_attempt(self, slot: SlotView, summary: SmartSummaryView | None, *, read_at: datetime | None = None) -> None:
        if slot_occupancy(slot) != "present" or not any(ids := extract_disk_ids(slot, summary)):
            return
        key = self.bay_key(slot.enclosure_id, slot.slot)
        existing = self._by_bay.get(key)
        if existing is not None:
            match = compare_disk_ids(existing.ids, ids)
            if match == "different" or (match == "unknown" and existing.result != "failed"):
                self._by_bay.pop(key, None)
                existing = None
            elif match == "unknown":
                return
        ts = read_at or (summary.read_at if summary is not None else None) or utcnow()
        if existing is not None and ts < existing.read_at:
            return
        merged = _merge_ids(existing.ids, ids) if existing else ids
        if summary is not None and summary.available and not summary.unavailable_reason and not summary.unavailable_since:
            word_res = smart_health_result(summary.smart_health_status)
            if word_res == "failed" or positive_count(summary.predictive_errors):
                words = (summary.smart_health_words or summary.smart_health_status) if word_res == "failed" else "predicted failure"
                self._by_bay[key] = SmartHealthFact.make("failed", words, ts, merged, True)
                return
            if word_res == "healthy":
                self._by_bay[key] = SmartHealthFact.make("healthy", summary.smart_health_status, ts, merged, True)
                return
        if existing is not None:
            self._by_bay[key] = SmartHealthFact.make(existing.result, existing.words, existing.read_at, merged, existing.result == "failed")

    def observe_slots(self, slots: Iterable[SlotView], *, complete: bool = False) -> set[tuple[str, int]]:
        changed: set[tuple[str, int]] = set()
        seen_by_enc: dict[str, set[int]] = {}
        for slot in slots:
            key = self.bay_key(slot.enclosure_id, slot.slot)
            if complete:
                seen_by_enc.setdefault(key[0], set()).add(key[1])
            occ = slot_occupancy(slot)
            if occ == "empty":
                self._observed_ids.pop(key, None)
                self._by_bay.pop(key, None)
                continue
            if occ != "present" or not any(ids := extract_disk_ids(slot)):
                continue
            if (prev := self._observed_ids.get(key)) is None:
                self._observed_ids[key] = ids
            elif (obs := compare_disk_ids(prev, ids)) == "same":
                self._observed_ids[key] = _merge_ids(prev, ids)
            else:
                changed.add(key)
                if obs == "different":
                    self._observed_ids[key] = ids
            if (fact := self._by_bay.get(key)) is not None:
                match = compare_disk_ids(fact.ids, ids)
                if match == "different" or (match == "unknown" and fact.result != "failed"):
                    self._by_bay.pop(key, None)
                elif match == "same" and (merged := _merge_ids(fact.ids, ids)) != fact.ids:
                    self._by_bay[key] = SmartHealthFact(fact.result, fact.words, fact.read_at, merged, fact.current, fact.view_current, fact.view_stale)
        if complete and seen_by_enc:
            for store in (self._by_bay, self._observed_ids):
                for key in [k for k in store if k[0] in seen_by_enc and k[1] not in seen_by_enc[k[0]]]:
                    store.pop(key, None)
        return changed

    def _view(self, fact: SmartHealthFact, now: datetime) -> SlotSmartHealth:
        current = fact.current if fact.result == "failed" else (fact.current and (now - fact.read_at) <= timedelta(seconds=SMART_HEALTH_CURRENT_WINDOW_SECONDS))
        return fact.view_current if current else fact.view_stale

    def _for_bay(self, slot: SlotView | StorageViewRuntimeSlot, key: tuple[str, int], now: datetime) -> SlotSmartHealth | None:
        if (fact := self._by_bay.get(key)) is None or slot_occupancy(slot) != "present":
            return None
        return self._view(fact, now) if compare_disk_ids(fact.ids, extract_disk_ids(slot)) == "same" else None

    def apply_to_snapshot(self, snapshot: InventorySnapshot, platform: str) -> InventorySnapshot:
        if not self._by_bay or not snapshot.slots:
            return snapshot
        now, updated, changed = utcnow(), [], False
        for slot in snapshot.slots:
            key = self.bay_key(slot.enclosure_id, slot.slot)
            smart = self._for_bay(slot, key, now) if key in self._by_bay else None
            if smart is None:
                updated.append(slot)
                continue
            raw = slot.raw_status if isinstance(slot.raw_status, dict) else {}
            base_fault = (slot.non_identify_state or slot.state) == SlotState.fault and not (slot.smart_health and slot.smart_health.result == "failed")
            base = decide_occupied_slot_state(slot.health, raw, platform=platform, smart_health=smart, extra_values=(normalize_text(raw.get("status")), normalize_text(raw.get("value"))), base_fault=base_fault)
            next_state = SlotState.identify if slot.identify_active else base
            if slot.state == next_state and slot.non_identify_state == base.value and slot.smart_health == smart:
                updated.append(slot)
            else:
                changed = True
                updated.append(slot.model_copy(update={"state": next_state, "non_identify_state": base.value, "smart_health": smart}))
        return snapshot.model_copy(update={"slots": updated}) if changed else snapshot

    def apply_to_runtime_views(self, views: list[StorageViewRuntimeView], platform: str, slot_base: int) -> None:
        if not self._by_bay:
            return
        now = utcnow()
        for view in views:
            for rslot in view.slots:
                if slot_occupancy(rslot) != "present" or rslot.smart_health is not None:
                    continue
                smart = self._for_bay(rslot, self.bay_key(rslot.snapshot_enclosure_id, rslot.snapshot_slot), now) if rslot.snapshot_slot is not None else None
                if smart is None:
                    smart = self._for_bay(rslot, self.bay_key(f"storage-view:{view.id}", slot_base + rslot.slot_index), now)
                if smart is None and any(ids := extract_disk_ids(rslot)):
                    if matches := [f for f in self._by_bay.values() if compare_disk_ids(f.ids, ids) == "same"]:
                        smart = self._view(max(matches, key=lambda item: (item.result == "failed", item.read_at)), now)
                if smart is None:
                    continue
                rslot.smart_health = smart
                if rslot.state == SlotState.identify.value:
                    continue
                if smart.result == "failed":
                    rslot.state = SlotState.fault.value
                elif smart.result == "healthy" and smart.current and rslot.state == SlotState.unknown.value and decide_occupied_slot_state(rslot.health, None, platform=platform, smart_health=smart) == SlotState.healthy:
                    rslot.state = "matched" if rslot.source == "inventory_candidate" else SlotState.healthy.value
