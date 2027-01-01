"""How each platform's words and flags for a disk are graded (#1994)."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from app.models.domain import SlotState, SlotView
from app.models.smart_health import smart_health_result
from app.services.disk_health import assess_disk, disk_health, health_words
from app.services.inventory import InventoryService


def _grade(health: str | None = None, *, platform: str = "quantastor", state: SlotState = SlotState.healthy, **raw: object) -> str:
    slot = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, present=True, state=state, health=health, raw_status=raw)
    return disk_health(slot, platform)["health_grade"]


class DiskHealthTests(unittest.TestCase):
    def test_only_a_whole_known_good_word_is_good(self) -> None:
        for word in ("ONLINE", "OK", "Normal", "Optimal", "PASSED", "AVAIL", "OK (0x01 0x00 0x00 0x00)", "OK (0x11 0x00 0x00 0x00)"):
            self.assertEqual(_grade(word), "good", word)
        for word in (
            "OK / Noncritical", "OK (non-critical)", "OK (warning)", "OK (rebuilding)", "OK - missing", "OK, 0 faults",
            "0 faults", "no fault", "Noncritical", "unhealthy", "UNKNOWN", "Rebuilding", "OK (0x07 0x00 0x00 0x00)",
        ):
            self.assertEqual(_grade(word), "unknown", word)
        self.assertEqual(_grade(None), "not_read", "the bay's own state is no health reading")

    def test_every_word_the_inventory_calls_a_fault_is_one_here(self) -> None:
        failed = ("1 fault", "10 faults", "FAILED!", "UNAVAIL", "OFFLINE", "REMOVED", "Critical", "Offln", "UBad", "UBUnsp", "Msng", "Unrecoverable", "0 faults, 1 failure")
        for word in failed:
            self.assertEqual((_grade(word), InventoryService._health_is_bad(word)), ("critical", True), word)
        for word in ("DEGRADED", "Dgrd"):
            self.assertEqual((_grade(word), InventoryService._health_is_bad(word)), ("warning", True), word)
        for word in ("ONLINE", "0 faults", "no fault", "Noncritical", "non-critical", None):
            self.assertFalse(InventoryService._health_is_bad(word), word)

    def test_fault_words_and_latched_flags_do_not_hide_other_evidence(self) -> None:
        self.assertEqual(assess_disk("default", {"value": "default"})[0], SlotState.unknown)
        self.assertEqual(assess_disk("Noncritical", {"status": "  ", "ses_fault_sensed": True})[0], SlotState.unknown)
        self.assertEqual(assess_disk("Rbld", {"status": "Noncritical", "ses_fault_sensed": True}),
                         (SlotState.unknown, "unknown", "rbld"))

    def test_enclosure_flags_and_status_bytes_outrank_a_good_word(self) -> None:
        self.assertEqual(_grade("OK (0x51 0x00 0x00 0x40)"), "critical")
        self.assertEqual(_grade("OK (0x41 0x00 0x00 0x00)"), "warning")
        self.assertEqual(_grade("ONLINE", ses_fault_sensed=True), "critical")
        self.assertEqual(_grade("ONLINE", ses_predicted_failure=True), "warning")
        self.assertEqual(_grade("Normal", status="Critical"), "critical")
        self.assertEqual(_grade("Normal", status="Noncritical", ses_fault_sensed=False), "good")
        # The bay is marked Fault for its pool: never a pass, and not the disk's own fault.
        self.assertEqual(_grade("Normal", state=SlotState.fault), "warning")
        self.assertEqual(_grade("ONLINE", status="Noncritical", ses_fault_sensed=True), "good")
        self.assertEqual(_grade("ONLINE", bmc_match_source="serial", bmc_health="Critical"), "critical")
        self.assertEqual(_grade("ONLINE", bmc_health="Critical"), "good")
        for key in ("predictiveErrors", "errCountPredictive"):
            self.assertEqual(_grade("Normal", disk_raw={key: "2", "smartHealthTest": "PASSED"}), "warning")
        self.assertEqual(_grade("Normal", disk_raw={"smartHealthTest": "FAILED"}), "critical")

    def test_a_health_the_inventory_fills_in_is_not_a_reading(self) -> None:
        self.assertEqual(_grade("ONLINE", platform="linux"), "good")
        self.assertEqual(_grade("good", platform="linux"), "good")
        for state, grade in (("Onln", "good"), ("DHS", "good"), ("Dgrd", "warning"), ("UBad", "critical"), ("Rbld", "unknown"), ("", "not_read")):
            drive = {"slot_key": "8:0", "state": state}
            self.assertEqual(_grade("ONLINE", platform="esxi", storcli_physical_drive=drive), grade, state)
        for alert in ({"smart_alert": "Yes"}, {"predictive_errors": 2}):
            self.assertEqual(_grade("ONLINE", platform="esxi", storcli_physical_drive={"state": "Onln", **alert}), "warning")


    def test_smart_health_failures_and_scsi_test_sense_agree_everywhere(self) -> None:
        for word in (
            "BAD",
            "bad",
            "SPARE AREA EXHAUSTION PREDICTION THRESHOLD EXCEEDED",
            "THRESHOLD EXCEEDED [ASC=5d, ASCQ=10]",
            "Media impending failure endurance limit met",
            "Hardware impending failure general hard drive failure",
        ):
            self.assertEqual(smart_health_result(word), "failed", word)
            self.assertEqual((_grade(word), InventoryService._health_is_bad(word)), ("critical", True), word)
        for test_sense in (
            "FAILURE PREDICTION THRESHOLD EXCEEDED [ASC=5d, ASCQ=ff]",
            "Failure prediction threshold exceeded (false) [asc=5d, ascq=ff]",
        ):
            self.assertIsNone(smart_health_result(test_sense), test_sense)
            self.assertEqual((_grade(test_sense), InventoryService._health_is_bad(test_sense)), ("unknown", False), test_sense)

    def test_unknown_unmatched_bay_is_not_read_unless_enclosure_reports_a_fault(self) -> None:
        unknown_ok = SlotView(
            slot=0, slot_label="00", row_index=0, column_index=0, present=True,
            state=SlotState.unknown, non_identify_state="unknown", health="OK", raw_status={"status": "OK"},
        )
        self.assertEqual(disk_health(unknown_ok, "quantastor"), {"health_grade": "not_read", "health_text": ""})
        lit_unknown = unknown_ok.model_copy(update={"state": SlotState.identify})
        self.assertEqual(disk_health(lit_unknown, "quantastor"), {"health_grade": "not_read", "health_text": ""})
        self.assertEqual(_grade("Critical", state=SlotState.unknown), "critical")
        self.assertEqual(_grade("OK", state=SlotState.unknown, ses_fault_sensed=True), "critical")
        self.assertEqual(_grade("OK (0x51 0x00 0x00 0x40)", state=SlotState.unknown), "critical")
        self.assertEqual(_grade("OK", state=SlotState.unknown, ses_predicted_failure=True), "warning")

    def test_unknown_ses_status_code_keeps_its_code_instead_of_reading_ok(self) -> None:
        self.assertEqual(assess_disk("OK (0x01 0x00 0x00 0x00)", {}), (SlotState.healthy, "good", "ok"))
        self.assertEqual(assess_disk("OK (0x07 0x00 0x00 0x00)", {}), (SlotState.unknown, "unknown", "ok (0x07 0x00 0x00 0x00)"))
        self.assertEqual(assess_disk("Normal (0x07 0x00 0x00 0x00)", {}), (SlotState.unknown, "unknown", "normal (0x07 0x00 0x00 0x00)"))
        self.assertEqual(assess_disk("(0x07 0x00 0x00 0x00)", {}), (SlotState.unknown, "unknown", "(0x07 0x00 0x00 0x00)"))
        self.assertEqual(assess_disk("Noncritical (0x03 0x00 0x00 0x40)", {}), (SlotState.unknown, "not_read", ""))
        slot = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, present=True, state=SlotState.healthy, health="OK (0x07 0x00 0x00 0x00)", raw_status={})
        self.assertEqual(disk_health(slot, "quantastor"), {"health_grade": "unknown", "health_text": "ok (0x07 0x00 0x00 0x00)"})

    def test_the_words_of_the_page_test_are_these_words(self) -> None:
        # tests/js/status_colour_meaning.test.js judges health text with this file.
        fixture = Path(__file__).parent / "fixtures" / "health_words.json"
        self.assertEqual(json.loads(fixture.read_text(encoding="utf-8")), health_words())


if __name__ == "__main__":
    unittest.main()
