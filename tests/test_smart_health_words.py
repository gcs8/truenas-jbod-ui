"""The health words of every SMART source: failed, healthy or no clear result (#2072).

Each case goes through the real parser, model and merge, and ends at the check
History uses to count a failed disk. All data is made up. The sentences are the
ones smartctl prints (ataprint.cpp, nvmeprint.cpp, scsicmds.cpp).
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.models.domain import SlotState, SlotView, SmartSummaryView
from app.models.smart_health import FAILED_WORDS, HEALTHY_WORDS, smart_health_result
from app.services import proxmox_api as pve, proxmox_inventory
from app.services.inventory import STABLE_SMART_DETAIL_FIELDS, InventoryService
from app.services.parsers import parse_esxcli_smart_get
from app.services.parsers_smart import parse_smartctl_summary, parse_smartctl_text_enrichment
from app.services.ssh_probe import SSHCommandResult
from history_service.collector import HistoryCollector, ScopeSnapshot
from history_service.config import HistorySettings
from history_service.store import HistoryStore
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

    def test_not_applicable_stays_visible_as_an_unclear_word(self) -> None:
        esxi = SmartSummaryView.model_validate(parse_esxcli_smart_get("Health Status    N/A    N/A    N/A\n"))
        for summary in (quantastor_summary("[N/A]"), quantastor_summary("n/a"), esxi):
            self.assertEqual(summary.smart_health_status, "N/A")
            self.assertIsNone(smart_health_result(summary.smart_health_status))

    def test_lower_case_reads_the_same_and_long_words_are_cut(self) -> None:
        for words, expected in (("failed", ("FAILED", None)), ("failed!", ("FAILED", "FAILED!"))):
            summary = quantastor_summary(words)
            self.assertEqual((summary.smart_health_status, summary.smart_health_words), expected)
        unclear = text_summary(SAS_LINE + "x" * 50_000).smart_health_status
        self.assertEqual((len(unclear), unclear[-2:]), (256, "x\u2026"))
        reason = json_summary(smart_status={"passed": False, "scsi": {"ie_string": "y" * 50_000}}).smart_health_words
        self.assertEqual((len(reason), reason[-2:]), (256, "y\u2026"))
        # The result comes from the whole text, not from the part that is shown.
        cut = text_summary(f"{SAS_LINE}{'z' * 300} [asc=5d, ascq=0]")
        self.assertEqual((cut.smart_health_status, len(cut.smart_health_words)), ("FAILED", 256))

    def test_proxmox_shows_words_it_does_not_know_without_a_verdict(self) -> None:
        for words, state in ((PREDICTED, SlotState.fault), ("OK", SlotState.healthy),
                             (WARM, SlotState.unknown), ("UNKNOWN!", SlotState.unknown)):
            with self.subTest(words=words):
                slot = proxmox_slot(words)
                self.assertEqual((slot.health, slot.state), (words, state))
        self.assertEqual(proxmox_slot(" OK ").health, "OK")
        for words in (None, "", "   ", 7):
            with self.subTest(words=words):
                self.assertEqual((proxmox_slot(words).health, proxmox_slot(words).state), (None, SlotState.unknown))


COUNTER = "Uncorrected read errors detected."
WARM_REASON = "Warning - specified temperature exceeded"


class SecondSourceTests(unittest.TestCase):
    """The same disk read twice, for example by QuantaStor and then by smartctl over SSH."""

    # Each source's possible answers with the (status, words) they give alone.
    QUANTASTOR = (
        (lambda: quantastor_summary("OK"), ("OK", None)),
        (lambda: quantastor_summary("STANDBY"), ("STANDBY", None)),
        (lambda: quantastor_summary(COUNTER), (COUNTER, None)),
        (lambda: quantastor_summary("[N/A]"), ("N/A", None)),
        (lambda: quantastor_summary(None), (None, None)),
        (lambda: quantastor_summary("FAILED"), ("FAILED", None)),
        (lambda: quantastor_summary(PREDICTED), ("FAILED", PREDICTED)),
    )
    JSON = (
        (lambda: json_summary(smart_status={"passed": True}), ("PASSED", None)),
        (lambda: json_summary(), (None, None)),
        (lambda: json_summary(smart_status={"passed": False}), ("FAILED", None)),
        (lambda: json_summary(smart_status={"passed": False, "scsi": {"ie_string": WARM_REASON}}),
         ("FAILED", WARM_REASON)),
    )
    TEXT = (
        (lambda: text_summary(SAS_LINE + "OK"), ("OK", None)),
        (lambda: text_summary(ATA_LINE + "UNKNOWN!"), ("UNKNOWN!", None)),
        (lambda: text_summary(ATA_LINE + "FAILED!"), ("FAILED", "FAILED!")),
        (lambda: text_summary(SAS_LINE + PREDICTED), ("FAILED", PREDICTED)),
    )
    STORCLI = (
        (lambda: esxi_summary("Onln"), ("PASSED", None)),
        (lambda: esxi_summary("GHS"), ("GHS", None)),
        (lambda: esxi_summary("Onln", alert="Yes"), ("FAILED", None)),
    )
    ESXCLI = tuple(
        (lambda word=word: SmartSummaryView.model_validate(parse_esxcli_smart_get(f"Health Status    {word}    0\n")),
         (word, None))
        for word in ("OK", "N/A", "FAILED")
    )

    def merged(self, first: SmartSummaryView, second: SmartSummaryView) -> tuple[str | None, str | None]:
        summary = InventoryService._merge_missing_smart_fields(first, second)
        self.assertEqual(counted(summary), summary.smart_health_status == "FAILED")
        return summary.smart_health_status, summary.smart_health_words

    def test_every_pair_of_sources_in_both_orders(self) -> None:
        def expected(first, second):
            failed = [answer for answer in (first, second) if answer[0] == "FAILED"]
            if failed:  # A failure wins, with the first text that gives a reason.
                reasons = [words for _status, words in failed if words not in (None, "FAILED!")]
                return "FAILED", next(iter(reasons or [words for _status, words in failed if words]), None)
            return second if first[0] in (None, "N/A") and second[0] is not None else first

        pairs = ((self.QUANTASTOR, self.JSON), (self.QUANTASTOR, self.TEXT), (self.JSON, self.TEXT),
                 (self.STORCLI, self.ESXCLI))
        for one, other in (*pairs, *((other, one) for one, other in pairs)):
            for first, first_alone in one:
                for second, second_alone in other:
                    with self.subTest(first=first_alone, second=second_alone):
                        self.assertEqual(self.merged(first(), second()), expected(first_alone, second_alone))

    def test_the_cases_from_the_review(self) -> None:
        failed, passed = {"smart_status": {"passed": False}}, {"smart_status": {"passed": True}}
        self.assertEqual(self.merged(quantastor_summary("OK"), json_summary(**failed)), ("FAILED", None))
        self.assertEqual(self.merged(json_summary(**passed), text_summary(ATA_LINE + "FAILED!")), ("FAILED", "FAILED!"))
        self.assertEqual(self.merged(quantastor_summary("STANDBY"), json_summary(**failed)), ("FAILED", None))
        self.assertEqual(self.merged(quantastor_summary(COUNTER), json_summary(**passed)), (COUNTER, None))
        self.assertEqual(self.merged(json_summary(**failed), text_summary(SAS_LINE + PREDICTED)), ("FAILED", PREDICTED))

    def test_saved_readings_hold_no_health_that_could_beat_a_new_one(self) -> None:
        self.assertFalse({"smart_health_status", "smart_health_words"} & set(STABLE_SMART_DETAIL_FIELDS))

    def test_the_health_of_a_raid_volume_is_not_given_to_its_disks(self) -> None:
        service = _service("esxi")
        service.system.ssh.enabled = True
        for volumes, status in (([], "FAILED"), (["VD0"], None)):
            drive = {"state": "Onln", "esxi_device_id": "naa.5000c500a1b2c3d4", "virtual_drive_names": volumes}
            slot = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, present=True,
                            raw_status={"storcli_physical_drive": drive})

            async def answer(commands):
                return [SSHCommandResult(command=command, ok=True, exit_code=0,
                                         stdout="Health Status    FAILED    N/A\nDrive Temperature    34    N/A\n")
                        for command in commands]

            with self.subTest(volumes=volumes), patch.object(service, "_run_ssh_commands", side_effect=answer):
                summary = asyncio.run(service._fetch_esxi_host_smart_summary(slot))
                self.assertEqual((summary.smart_health_status, summary.temperature_c), (status, 34))


def reading(words: str | None, **values: object) -> dict:
    return SmartSummaryView(available=True, smart_health_status=words, temperature_c=30, **values).model_dump(mode="json")


class HistoryPassTests(unittest.TestCase):
    """Several passes of History over the same bays: an unclear word ends no failure it counts."""

    UNCLEAR = ("UNKNOWN!", "UNKNOWN", "STANDBY", "SMART Disabled", "N/A", WARM, COUNTER)

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name) / "history.db")
        self.restart()

    def restart(self) -> None:
        self.collector = HistoryCollector(HistorySettings(sqlite_path=self.path), HistoryStore(self.path))

    def count(self, *readings: dict, complete: bool = True) -> int:
        scope = ScopeSnapshot("lin", None, "bay", None, {
            "selected_system_id": "lin", "selected_system_platform": "linux", "selected_enclosure_id": "bay",
            "sources": {"ssh": {"enabled": True, "ok": True, "required_ok": True}},
            "slots": [{"slot": slot, "present": True, "serial": f"SYNTHETIC-{slot}", "state": "healthy"}
                      for slot in range(len(readings))],
        })
        before = self.collector.last_smart_failure_evidence_at
        with (patch.object(self.collector, "_enumerate_scopes", return_value=[scope]),
              patch.object(self.collector, "_fetch_smart_summaries", return_value=dict(enumerate(readings)))):
            asyncio.run(self.collector.run_once(force_fast=True, include_due_intervals=False))
        self.assertIsNone(self.collector.degraded_reason())
        if complete:
            self.assertIsNotNone(self.collector.last_smart_failure_evidence_at)
        else:
            self.assertEqual(self.collector.last_smart_failure_evidence_at, before)
        return self.collector.last_smart_failure_evidence_disks

    def test_an_unclear_word_keeps_a_failure_until_a_healthy_reading(self) -> None:
        for words in self.UNCLEAR:
            for values in ({}, {"predictive_errors": 0}):
                with self.subTest(words=words, values=values):
                    self.restart()
                    unclear, healthy = reading(words, **values), reading("OK")
                    self.assertEqual(self.count(reading(PREDICTED, **values), healthy), 1)
                    failed_at = self.collector.last_smart_failure_evidence_at
                    self.assertEqual([self.count(unclear, healthy) for _ in range(3)], [1, 1, 1])
                    # Its age stays visible: the time is that of the failed reading.
                    self.assertEqual(self.collector.last_smart_failure_evidence_at, failed_at)
                    self.assertEqual([self.count(healthy, healthy), self.count(unclear, healthy)], [0, 0])

    def test_a_disk_that_never_gives_a_clear_word_changes_nothing(self) -> None:
        for words in (*self.UNCLEAR, "GHS", "DHS", "UGOOD"):
            with self.subTest(words=words):
                self.restart()
                unclear = reading(words)
                self.assertEqual([self.count(unclear), self.count(unclear)], [0, 0])
                self.assertEqual([self.count(unclear, reading("OK")), self.count(unclear, reading("FAILED")),
                                  self.count(unclear, reading("OK"))], [0, 1, 0])
                self.restart()
                self.assertEqual(self.count(unclear), 0)

    def test_a_disk_the_controller_calls_good_again_is_no_longer_failed(self) -> None:
        for words in ("UGOOD", "GHS", "DHS"):
            with self.subTest(words=words):
                self.assertEqual([self.count(reading("FAULT")), self.count(reading(words))], [1, 0])

    def test_a_healthy_reading_in_an_incomplete_pass_is_not_forgotten(self) -> None:
        unread = {"available": True, "temperature_c": 30}
        self.assertEqual(self.count(reading("FAILED"), reading("OK")), 1)
        self.assertEqual(self.count(reading("OK"), unread, complete=False), 1)
        self.assertEqual(self.count(reading("STANDBY"), reading("OK")), 0)

    def test_a_proxmox_disk_keeps_its_failure_through_unclear_words(self) -> None:
        def answer(words):
            return proxmox_inventory.smart_summary(proxmox_slot(words)).model_dump(mode="json") | {"temperature_c": 30}

        self.assertEqual(self.count(answer(PREDICTED)), 1)
        self.assertEqual([self.count(answer(words)) for words in ("UNKNOWN!", "STANDBY", WARM)], [1, 1, 1])
        self.assertEqual(self.count(answer("OK")), 0)


if __name__ == "__main__":
    unittest.main()
