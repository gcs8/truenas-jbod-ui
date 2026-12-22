"""The health words of every SMART source: failed, healthy or no clear result (#2072).

Each case goes through the real parser, model and merge, and ends at the check
History uses to count a failed disk. All data is made up. The sentences are the
ones smartctl prints (ataprint.cpp, nvmeprint.cpp, scsicmds.cpp).
"""

from __future__ import annotations

import json
import unittest

from app.models.domain import SlotState, SlotView, SmartSummaryView
from app.models.smart_health import FAILED_WORDS, HEALTHY_WORDS, smart_health_result
from app.services import proxmox_api as pve, proxmox_inventory
from app.services.inventory import InventoryService
from app.services.parsers import parse_esxcli_smart_get
from app.services.parsers_smart import parse_smartctl_summary, parse_smartctl_text_enrichment
from history_service.collector import HistoryCollector
from tests.test_quantastor_smart_admission import _service

ATA_LINE = "SMART overall-health self-assessment test result: "
SAS_LINE = "SMART Health Status: "
PREDICTED = "FAILURE PREDICTION THRESHOLD EXCEEDED [asc=5d, ascq=0]"
WARM = "Warning - specified temperature exceeded [asc=b, ascq=1]"
IMPENDING_REASONS = (
    "general hard drive failure", "drive error rate too high", "data error rate too high",
    "seek error rate too high", "too many block reassigns", "access times too high",
    "start unit times too high", "channel parametrics", "controller detected", "throughput performance",
    "seek time performance", "spin-up retry count", "drive calibration retry count",
)
FAILURE_SENTENCES = (
    "Failure prediction threshold exceeded", "Media failure prediction threshold exceeded",
    "Logical unit failure prediction threshold exceeded",
    "spare area exhaustion failure prediction threshold exceeded",
    "SPARE AREA EXHAUSTION PREDICTION THRESHOLD EXCEEDED",
    "Media impending failure endurance limit met",
    "Hardware impending failure power loss protection circuit area exhaustion failure",
    *(f"{part} impending failure {reason}" for part in
      ("Hardware", "Controller", "Data channel", "Servo", "Spindle", "Firmware") for reason in IMPENDING_REASONS),
)
NOT_CLEAR = (
    "UNKNOWN", "UNKNOWN!", "STANDBY", "SMART Disabled", "GHS", "WARNING",
    # What a good disk may report too.
    WARM, "Warning - enclosure degraded [asc=b, ascq=2]", "Warning - background self-test failed [asc=b, ascq=3]",
    "WARNING: ENCLOSURE DEGRADED", "Failure prediction threshold exceeded (false) [asc=5d, ascq=ff]",
    "Failure prediction threshold exceeded (false)",
    # Sentences nobody knows, with a word that sounds bad or good.
    "Not failed", "No impending failure", "Hardware impending failure not detected", "0 failed tests",
    "Failure prediction threshold exceeded: no", "OK, but not tested", "Not healthy",
    "Uncorrected read errors detected.",
)


def text_summary(line: str) -> SmartSummaryView:
    return SmartSummaryView.model_validate(parse_smartctl_text_enrichment(f"=== START ===\n{line}\n"))


def json_summary(**payload) -> SmartSummaryView:
    return SmartSummaryView.model_validate(parse_smartctl_summary(json.dumps(payload)))


def quantastor_summary(words: str | None) -> SmartSummaryView:
    slot = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, present=True,
                    raw_status={"disk_raw": {"smartHealthTest": words, "transportType": "SAS"}})
    return _service()._build_quantastor_smart_summary(slot)


def esxi_summary(state: str, alert: str = "No") -> SmartSummaryView:
    slot = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, present=True,
                    raw_status={"storcli_physical_drive": {"state": state, "smart_alert": alert}})
    return _service("esxi")._build_esxi_smart_summary(slot)


def proxmox_slot(words: object) -> SlotView:
    member = pve.Member("node-a", "online")
    routes = {
        "/n/disks/list?skipsmart=1": [{"devpath": "/dev/sda", "transport": "sas", "serial": "SYNTHETIC"}],
        "/n/disks/smart?disk=%2Fdev%2Fsda&healthonly=1": {"health": words},
    }
    pve.ProxmoxClient._read_disks(routes.__getitem__, "/n", member, [])
    service = _service()
    snapshot = proxmox_inventory.build_snapshot(
        service.settings, service.system, pve.Cluster(members=[member]), {}, [], None)
    return snapshot.slots[0]


def counted(summary: SmartSummaryView) -> bool:
    return HistoryCollector._smart_summary_indicates_failure(summary.model_dump(mode="json"))


class SmartHealthWordsTests(unittest.TestCase):
    def test_every_failure_sentence_of_smartctl_is_failed_with_and_without_its_code(self) -> None:
        for sentence in FAILURE_SENTENCES:
            for words in (sentence, sentence.upper(), f"{sentence} [asc=5d, ascq=10]"):
                with self.subTest(words=words):
                    self.assertEqual(smart_health_result(words), "failed")

    def test_words_nobody_knows_and_warnings_are_neither_failed_nor_healthy(self) -> None:
        for words in (*NOT_CLEAR, "", None):
            with self.subTest(words=words):
                self.assertIsNone(smart_health_result(words))
        for words in NOT_CLEAR:
            with self.subTest(words=words):
                summary = text_summary(SAS_LINE + words)
                self.assertEqual((summary.smart_health_status, counted(summary)), (words, False))
                self.assertNotIn(summary.smart_health_status.upper(), HEALTHY_WORDS)

    def test_history_counts_every_failure_word_and_no_healthy_one(self) -> None:
        for word in FAILED_WORDS | HEALTHY_WORDS:
            with self.subTest(word=word):
                raw = {"smart_health_status": word}
                self.assertEqual(HistoryCollector._smart_summary_indicates_failure(raw), word in FAILED_WORDS)
                self.assertEqual(counted(SmartSummaryView(**raw)), word in FAILED_WORDS)

    def test_each_source_delivers_failed_and_keeps_its_words(self) -> None:
        for source, summary, words in (
            ("SATA text", text_summary(ATA_LINE + "FAILED!"), "FAILED!"),
            ("SAS text", text_summary(SAS_LINE + PREDICTED), PREDICTED),
            ("QuantaStor SAS", quantastor_summary(PREDICTED), PREDICTED),
            ("QuantaStor CLI", quantastor_summary("[FAILED!]"), "FAILED!"),
            ("StorCLI", esxi_summary("UBad"), "FAULT"),
            ("Proxmox SATA", proxmox_inventory.smart_summary(proxmox_slot("FAILED!")), None),
            ("Proxmox SAS", proxmox_inventory.smart_summary(proxmox_slot(PREDICTED)), PREDICTED),
        ):
            with self.subTest(source=source):
                self.assertEqual((summary.smart_health_status, summary.smart_health_words), ("FAILED", words))
                self.assertTrue(counted(summary))

    def test_a_healthy_disk_is_delivered_as_before(self) -> None:
        for source, summary, status in (
            ("SATA text", text_summary(ATA_LINE + "PASSED"), "PASSED"),
            ("SAS text", text_summary(SAS_LINE + "OK"), "OK"),
            ("JSON", json_summary(smart_status={"passed": True}), "PASSED"),
            ("QuantaStor", quantastor_summary("OK"), "OK"),
            ("QuantaStor CLI", quantastor_summary("[PASSED]"), "PASSED"),
            ("StorCLI", esxi_summary("Onln"), "PASSED"),
            ("Proxmox", proxmox_inventory.smart_summary(proxmox_slot("OK")), "OK"),
        ):
            with self.subTest(source=source):
                payload = summary.model_dump(mode="json")
                self.assertEqual(payload["smart_health_status"], status)
                self.assertNotIn("smart_health_words", payload)
                self.assertFalse(counted(summary))

    def test_json_says_why_a_sas_disk_failed(self) -> None:
        reason = "Hardware impending failure drive error rate too high"
        summary = json_summary(smart_status={"passed": False, "scsi": {"asc": 93, "ascq": 17, "ie_string": reason}})
        self.assertEqual((summary.smart_health_status, summary.smart_health_words), ("FAILED", reason))
        for scsi in (None, ["ie_string"], {}, {"ie_string": 7}):
            with self.subTest(scsi=scsi):
                summary = json_summary(smart_status={"passed": False, "scsi": scsi})
                self.assertEqual((summary.smart_health_status, summary.smart_health_words), ("FAILED", None))

    def test_not_applicable_is_no_result(self) -> None:
        esxi = SmartSummaryView.model_validate(parse_esxcli_smart_get("Health Status    N/A    N/A    N/A\n"))
        for summary in (quantastor_summary("[N/A]"), quantastor_summary("N/A"), quantastor_summary("[]"), esxi):
            self.assertIsNone(summary.smart_health_status)

    def test_proxmox_shows_words_it_does_not_know_without_a_verdict(self) -> None:
        for words, state in ((PREDICTED, SlotState.fault), ("OK", SlotState.healthy),
                             (WARM, SlotState.unknown), ("UNKNOWN!", SlotState.unknown)):
            with self.subTest(words=words):
                slot = proxmox_slot(words)
                self.assertEqual((slot.health, slot.state), (words, state))
        for words in (None, "", 7):
            with self.subTest(words=words):
                self.assertEqual((proxmox_slot(words).health, proxmox_slot(words).state), (None, SlotState.unknown))


class SecondSourceTests(unittest.TestCase):
    """The same disk read twice, for example by QuantaStor and then by smartctl over SSH."""

    def merged(self, first: SmartSummaryView, second: SmartSummaryView) -> tuple[str | None, str | None]:
        summary = InventoryService._merge_missing_smart_fields(first, second)
        return summary.smart_health_status, summary.smart_health_words

    def test_a_clear_result_replaces_an_unclear_one_and_keeps_its_words(self) -> None:
        failed = json_summary(smart_status={"passed": False})
        passed = json_summary(smart_status={"passed": True})
        counter = "Uncorrected read errors detected."
        self.assertEqual(self.merged(quantastor_summary("[N/A]"), failed), ("FAILED", None))
        self.assertEqual(self.merged(quantastor_summary("[N/A]"), passed), ("PASSED", None))
        self.assertEqual(self.merged(quantastor_summary(counter), failed), ("FAILED", counter))
        self.assertEqual(self.merged(quantastor_summary(counter), passed), ("PASSED", counter))
        self.assertEqual(self.merged(quantastor_summary(counter), text_summary(SAS_LINE + PREDICTED)),
                         ("FAILED", f"{counter}; {PREDICTED}"))

    def test_the_first_clear_result_stays_and_never_gets_the_other_ones_words(self) -> None:
        self.assertEqual(self.merged(quantastor_summary("OK"), text_summary(SAS_LINE + PREDICTED)), ("OK", None))
        self.assertEqual(self.merged(json_summary(smart_status={"passed": False}), text_summary(SAS_LINE + "OK")),
                         ("FAILED", None))
        self.assertEqual(self.merged(quantastor_summary("STANDBY"), text_summary(ATA_LINE + "UNKNOWN!")),
                         ("STANDBY", None))
        self.assertEqual(self.merged(json_summary(), text_summary(ATA_LINE + "FAILED!")), ("FAILED", "FAILED!"))


if __name__ == "__main__":
    unittest.main()
