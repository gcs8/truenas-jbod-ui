"""Duplicate BMC bay numbers must not choose a bay's disk or identify-light target.

Two RAID controllers, or two shelves behind one controller, can each report a
drive at the same bay number. A profile's bare ``bmc-slot:N`` hint cannot tell
those drives apart. The bay must then stay unknown, the ambiguity must be
reported, and no BMC controller or drive coordinates may be published for it,
whatever order the BMC listed the drives in. Synthetic records only.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from app.config import EnclosureProfileConfig, Settings, SystemConfig, TrueNASConfig
from app.models.domain import ManualMapping, SlotState
from app.services.inventory import InventoryService
from app.services.mapping_store import MappingStore
from app.services.parsers import ParsedSSHData
from app.services.profile_registry import ProfileRegistry
from app.services.slot_detail_store import SlotDetailStore
from app.services.supermicro_bmc import BMCDriveRecord, BMCInventory

PROFILE_ID = "synthetic-two-bay"
SHELF_A_DRIVE = BMCDriveRecord(controller_id=0, physical_index=0, slot_number=0, enclosure_id="shelf-a",
                               serial="SYNTHETIC-A", health="ONLINE")
SHELF_B_DRIVE = BMCDriveRecord(controller_id=1, physical_index=0, slot_number=0, enclosure_id="shelf-b",
                               serial="SYNTHETIC-B", health="ONLINE")
SECOND_BAY_DRIVE = BMCDriveRecord(controller_id=1, physical_index=1, slot_number=1, enclosure_id="shelf-b",
                                  serial="SYNTHETIC-C", health="ONLINE")
BMC_COORDINATE_KEYS = ("bmc_controller_id", "bmc_physical_index", "bmc_slot_number", "bmc_enclosure_id")


class DuplicateBmcBayTests(unittest.TestCase):
    def correlate(self, platform, drives, *, hints=None, mapped_serial=None):
        profile = EnclosureProfileConfig(id=PROFILE_ID, label="Synthetic two bays", rows=1, columns=2,
                                         slot_layout=[[0, 1]], slot_hints=hints or {})
        system = SystemConfig(id="synthetic-system", truenas=TrueNASConfig(platform=platform),
                              default_profile_id=PROFILE_ID)
        settings = Settings(systems=[system], profiles=[profile])
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MappingStore(str(Path(temp_dir) / "slot_mappings.json"))
            if mapped_serial is not None:
                store.save_mapping(ManualMapping(system_id=system.id, enclosure_id=PROFILE_ID, slot=0,
                                                 serial=mapped_serial))
            service = InventoryService(settings, system, MagicMock(), MagicMock(), MagicMock(), store,
                                       ProfileRegistry(settings),
                                       SlotDetailStore(str(Path(temp_dir) / "slot_detail_cache.json")))
            warnings: list[str] = []
            slots, *_ = service._correlate(raw_data=None, ssh_data=ParsedSSHData(), warnings=warnings,
                                           bmc_inventory=BMCInventory(drives=list(drives)))
        return {slot.slot: slot for slot in slots}, warnings

    def assert_ambiguous_bay(self, bay, warnings, *, bmc_slot=0):
        self.assertIsNone(bay.serial)
        self.assertEqual(bay.state, SlotState.unknown)
        self.assertFalse(bay.led_supported)
        self.assertIsNone(bay.led_backend)
        for key in BMC_COORDINATE_KEYS:
            self.assertIsNone(bay.raw_status.get(key), key)
        observations = bay.raw_status.get("bmc_observations")
        self.assertEqual(sorted(item["serial"] for item in observations), ["SYNTHETIC-A", "SYNTHETIC-B"])
        self.assertEqual({item["admission"] for item in observations}, {"ambiguous-bay"})
        self.assertEqual(sorted(item["controller_id"] for item in observations), [0, 1])
        self.assertTrue(any(f"2 drives at bay number {bmc_slot}" in warning and "ambiguous" in warning
                            for warning in warnings), warnings)

    def test_bmc_slot_hint_with_duplicate_bay_number_stays_unknown_in_both_orders(self):
        for order in ((SHELF_A_DRIVE, SHELF_B_DRIVE), (SHELF_B_DRIVE, SHELF_A_DRIVE)):
            with self.subTest(first=order[0].serial):
                bays, warnings = self.correlate("ipmi", order, hints={0: ["bmc-slot:0"]})
                self.assert_ambiguous_bay(bays[0], warnings)

    def test_unique_bmc_bay_is_still_admitted_with_its_identify_target(self):
        bays, warnings = self.correlate("ipmi", (SHELF_A_DRIVE, SECOND_BAY_DRIVE),
                                        hints={0: ["bmc-slot:0"], 1: ["bmc-slot:1"]})
        self.assertEqual(bays[0].serial, "SYNTHETIC-A")
        self.assertEqual(bays[0].mapping_source, "bmc-slot")
        self.assertTrue(bays[0].led_supported)
        self.assertEqual(bays[0].led_backend, "supermicro_bmc")
        self.assertEqual(bays[0].raw_status.get("bmc_controller_id"), 0)
        self.assertEqual(bays[1].serial, "SYNTHETIC-C")
        self.assertEqual(bays[1].raw_status.get("bmc_controller_id"), 1)
        self.assertFalse(any("bay number" in warning for warning in warnings), warnings)

    def test_reported_order_numbering_does_not_choose_between_duplicate_bay_numbers(self):
        for order in ((SHELF_A_DRIVE, SHELF_B_DRIVE, SECOND_BAY_DRIVE),
                      (SECOND_BAY_DRIVE, SHELF_B_DRIVE, SHELF_A_DRIVE)):
            with self.subTest(first=order[0].serial):
                bays, warnings = self.correlate("ipmi", order)
                self.assert_ambiguous_bay(bays[0], warnings)
                self.assertEqual(bays[1].serial, "SYNTHETIC-C")
                self.assertTrue(bays[1].led_supported)
                self.assertEqual(bays[1].raw_status.get("bmc_physical_index"), 1)

    @unittest.skipUnless(os.name == "posix", "persisting a mapping requires POSIX descriptor modes")
    def test_unmatched_saved_mapping_does_not_fall_back_to_the_shared_bay_hint(self):
        for order in ((SHELF_A_DRIVE, SHELF_B_DRIVE), (SHELF_B_DRIVE, SHELF_A_DRIVE)):
            with self.subTest(first=order[0].serial):
                bays, warnings = self.correlate("ipmi", order, hints={0: ["bmc-slot:0"]},
                                                mapped_serial="SYNTHETIC-MISSING")
                self.assertNotIn(bays[0].serial, {"SYNTHETIC-A", "SYNTHETIC-B"})
                self.assertFalse(bays[0].led_supported)
                for key in BMC_COORDINATE_KEYS:
                    self.assertIsNone(bays[0].raw_status.get(key), key)

    @unittest.skipUnless(os.name == "posix", "persisting a mapping requires POSIX descriptor modes")
    def test_saved_mapping_names_one_of_the_duplicates_regardless_of_order(self):
        for order in ((SHELF_A_DRIVE, SHELF_B_DRIVE), (SHELF_B_DRIVE, SHELF_A_DRIVE)):
            with self.subTest(first=order[0].serial):
                bays, _ = self.correlate("ipmi", order, hints={0: ["bmc-slot:0"]}, mapped_serial="SYNTHETIC-A")
                self.assertEqual(bays[0].serial, "SYNTHETIC-A")
                self.assertEqual(bays[0].mapping_source, "manual")
                self.assertFalse(bays[0].led_supported)
                self.assertIsNone(bays[0].raw_status.get("bmc_controller_id"))

    def test_esxi_reports_the_same_ambiguity_as_unknown_not_empty(self):
        for order in ((SHELF_A_DRIVE, SHELF_B_DRIVE), (SHELF_B_DRIVE, SHELF_A_DRIVE)):
            with self.subTest(first=order[0].serial):
                bays, warnings = self.correlate("esxi", order, hints={0: ["bmc-slot:0"]})
                self.assert_ambiguous_bay(bays[0], warnings)


class StableBmcBayNumberingTests(unittest.TestCase):
    """BMC-only hosts keep bay positions stable when disks disappear (#1959)."""

    @staticmethod
    def _make_service(temp_dir: str, profile: EnclosureProfileConfig) -> InventoryService:
        system = SystemConfig(id="bmc-stable", truenas=TrueNASConfig(platform="ipmi"), default_profile_id=profile.id)
        settings = Settings(systems=[system], profiles=[profile])
        store = MappingStore(str(Path(temp_dir) / "slot_mappings.json"))
        return InventoryService(
            settings, system, MagicMock(), MagicMock(), MagicMock(), store,
            ProfileRegistry(settings), SlotDetailStore(str(Path(temp_dir) / "slot_detail_cache.json")),
        )

    @staticmethod
    def _drives(numbers: list[int]) -> BMCInventory:
        return BMCInventory(drives=[
            BMCDriveRecord(controller_id=0, physical_index=n, slot_number=n, enclosure_id="252",
                           serial=f"SER-{n}", health="ONLINE")
            for n in numbers
        ])

    def test_direct_fit_bmc_numbers_never_shift_when_one_or_two_disks_disappear(self):
        profile = EnclosureProfileConfig(id="bmc-12", label="Generic 12", rows=3, columns=4,
                                         slot_layout=[list(range(0, 4)), list(range(4, 8)), list(range(8, 12))])
        with tempfile.TemporaryDirectory() as temp_dir:
            service = self._make_service(temp_dir, profile)
            w_before, w_one, w_two = [], [], []
            before = {s.slot: s for s in service._correlate_bmc_host(w_before, None, self._drives([0, 1, 2, 3]))[0]}
            one = {s.slot: s for s in service._correlate_bmc_host(w_one, None, self._drives([0, 2, 3]))[0]}
            two = {s.slot: s for s in service._correlate_bmc_host(w_two, None, self._drives([0, 3]))[0]}
            self.assertEqual([before[i].serial for i in range(4)], ["SER-0", "SER-1", "SER-2", "SER-3"])
            self.assertEqual([one[i].serial for i in range(4)], ["SER-0", None, "SER-2", "SER-3"])
            self.assertEqual(one[1].state, SlotState.empty)
            self.assertEqual([two[i].serial for i in range(4)], ["SER-0", None, None, "SER-3"])
            self.assertTrue(any("directly" in w for w in w_one))

    def test_non_fitting_bmc_numbers_keep_first_order_across_restarts_until_reset(self):
        profile = EnclosureProfileConfig(id="bmc-4", label="Generic 4", rows=1, columns=4, slot_layout=[[0, 1, 2, 3]])
        with tempfile.TemporaryDirectory() as temp_dir:
            first = self._make_service(temp_dir, profile)
            w1: list[str] = []
            # 1-based [1,2,3,4] does not fit [0,1,2,3]; removing 4 leaves [1,2,3] which would fit!
            before = {s.slot: s for s in first._correlate_bmc_host(w1, None, self._drives([1, 2, 3, 4]))[0]}
            self.assertEqual([before[i].serial for i in range(4)], ["SER-1", "SER-2", "SER-3", "SER-4"])
            self.assertTrue(any("do not fit this layout" in w for w in w1))

            # New service instance reads the persisted numbering and does not re-shift [1,2,3] to bays 1..3.
            restarted = self._make_service(temp_dir, profile)
            w2: list[str] = []
            after = {s.slot: s for s in restarted._correlate_bmc_host(w2, None, self._drives([1, 2, 3]))[0]}
            self.assertEqual([after[i].serial for i in range(4)], ["SER-1", "SER-2", "SER-3", None])
            self.assertTrue(any("do not fit this layout" in w for w in w2))

            # Reset clears the saved order so a fresh direct-fit subset uses BMC numbers directly.
            self.assertTrue(restarted.reset_bmc_bay_numbering())
            w3: list[str] = []
            reset_slots = {s.slot: s for s in restarted._correlate_bmc_host(w3, None, self._drives([1, 2, 3]))[0]}
            self.assertEqual([reset_slots[i].serial for i in range(4)], [None, "SER-1", "SER-2", "SER-3"])
            self.assertTrue(any("directly" in w for w in w3))

    def test_history_records_removal_only_on_pulled_bmc_bay(self):
        import asyncio
        from datetime import datetime, timezone
        from unittest.mock import AsyncMock, patch
        from history_service.collector import HistoryCollector, ScopeSnapshot
        from history_service.config import HistorySettings
        from history_service.store import HistoryStore

        profile = EnclosureProfileConfig(id="bmc-4h", label="Generic 4", rows=1, columns=4, slot_layout=[[0, 1, 2, 3]])
        with tempfile.TemporaryDirectory() as temp_dir:
            service = self._make_service(temp_dir, profile)
            before = service._correlate_bmc_host([], None, self._drives([0, 1, 2, 3]))[0]
            after = service._correlate_bmc_host([], None, self._drives([0, 2, 3]))[0]
            store = HistoryStore(str(Path(temp_dir) / "history.db"))
            store.create_backup = MagicMock(return_value=None)  # type: ignore[method-assign]
            collector = HistoryCollector(
                HistorySettings(
                    sqlite_path=str(Path(temp_dir) / "history.db"),
                    backup_dir=str(Path(temp_dir) / "backups"),
                    poll_interval_seconds=300,
                    failure_backoff_max_seconds=900,
                    startup_grace_seconds=0,
                ),
                store,
            )
            for minute, slots in ((0, before), (5, after)):
                scope = ScopeSnapshot(
                    system_id="bmc-stable", system_label="BMC", enclosure_id=profile.id, enclosure_label=profile.label,
                    snapshot={
                        "selected_system_id": "bmc-stable", "selected_system_platform": "ipmi",
                        "selected_enclosure_id": profile.id, "selected_enclosure_label": profile.label,
                        "sources": {"bmc": {"enabled": True, "ok": True}},
                        "slots": [s.model_dump(mode="json") for s in slots],
                    },
                )
                collector._enumerate_scopes = AsyncMock(return_value=[scope])  # type: ignore[method-assign]
                collector._fetch_smart_summaries = AsyncMock(return_value={})  # type: ignore[method-assign]
                with patch("history_service.collector.utcnow", return_value=datetime(2026, 12, 21, 12, minute, tzinfo=timezone.utc)):
                    asyncio.run(collector.run_once(force_fast=True, force_slow=True, include_due_intervals=False))
            for slot_index in (0, 2, 3):
                self.assertEqual(store.list_slot_events("bmc-stable", profile.id, slot_index), [])
            self.assertTrue(store.list_slot_events("bmc-stable", profile.id, 1))


if __name__ == "__main__":
    unittest.main()
