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
    def test_cached_health_carries_the_original_disk_and_deadline_not_the_reply_time(self) -> None:
        service = _service("linux")
        slot = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, present=True,
                        device_name="nvme0n1", serial="SANITIZED-DISK", logical_unit_id="0x" + "a" * 16, state=SlotState.unknown)
        value = json_summary(smart_status={"passed": True})
        self.assertTrue(service._store_smart_summary_cache(slot, value))
        cached = asyncio.run(service._get_slot_smart_summary_for_slot_view(slot))
        self.assertEqual(cached.serial, slot.serial)
        self.assertEqual(cached.logical_unit_id, slot.logical_unit_id)
        self.assertEqual(cached.health_read_at, value.health_read_at)
        self.assertGreater(service._smart_cache_until[service._smart_cache_key(slot)].timestamp() * 1000, cached.health_read_at)
        self.assertFalse(cached.refresh_pending)
        exported = asyncio.run(service.cached_export_smart({0: slot}))["0"]
        self.assertEqual(exported["health_read_at"], value.health_read_at)
        self.assertNotIn("health_age_ms", exported)
        self.assertNotIn("health_age_ms", cached.model_dump(mode="json"))

    def test_pickup_waits_for_the_existing_read_but_never_starts_one(self) -> None:
        from datetime import datetime, timedelta, timezone
        from app.models.domain import InventorySnapshot, SmartBatchResponse

        async def check():
            service = _service("linux")
            slot = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, present=True,
                            enclosure_id="front", device_name="nvme0n1", serial="SANITIZED-A")
            service._cache["front"] = InventorySnapshot(slots=[slot], selected_enclosure_id="front", refresh_interval_seconds=30)
            at = datetime(2026, 1, 1, tzinfo=timezone.utc)
            with patch("app.services.inventory.utcnow", return_value=at):
                service._store_smart_summary_cache(slot, json_summary(smart_status={"passed": True}))
            now = at + timedelta(seconds=330)
            with (patch("app.services.inventory.utcnow", return_value=now), patch("app.models.domain.utcnow", return_value=now),
                  patch.object(service, "_load_uncached_smart_summary") as read):
                async def refresh(*args, **kwargs):
                    answer = json_summary(smart_status={"passed": False})
                    service._store_smart_summary_cache(slot, answer)
                    return answer
                read.side_effect = refresh
                stale = await service._get_slot_smart_summary_for_slot_view(slot, allow_stale_cache=True)
                self.assertTrue(stale.refresh_pending)
                self.assertEqual(stale.live_reply().model_dump(mode="json")["health_age_ms"], 330000)
                results = await service.pick_up_smart([0], "front")
                self.assertEqual(results[0].summary.smart_health_status, "FAILED")
                batch = SmartBatchResponse(summaries=results).model_dump(mode="json")
                self.assertEqual(batch["summaries"][0]["summary"]["health_age_ms"], 0)
                self.assertNotIn("health_age_ms", results[0].model_dump(mode="json")["summary"])
                service._smart_cache.clear()
                self.assertEqual(await service.pick_up_smart([0], "front"), [])
                self.assertEqual(await service.pick_up_smart([0], "other"), [])
                read.assert_awaited_once()

        asyncio.run(check())

    def test_pickup_returns_negative_cache_error_when_background_refresh_fails(self) -> None:
        from datetime import datetime, timedelta, timezone
        from app.models.domain import InventorySnapshot

        async def check():
            service = _service("linux")
            slot = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, present=True,
                            enclosure_id="front", device_name="nvme0n1", serial="SANITIZED-A")
            service._cache["front"] = InventorySnapshot(slots=[slot], selected_enclosure_id="front", refresh_interval_seconds=30)
            at = datetime(2026, 1, 1, tzinfo=timezone.utc)
            with patch("app.services.inventory.utcnow", return_value=at):
                service._store_smart_summary_cache(slot, json_summary(smart_status={"passed": True}))
            now = at + timedelta(seconds=330)
            err = "SMART data collection over SSH failed: connection timed out."
            with (patch("app.services.inventory.utcnow", return_value=now), patch("app.models.domain.utcnow", return_value=now),
                  patch.object(service, "_load_uncached_smart_summary") as read):
                async def fail_refresh(slot_view, *, cache_key, generation_token, **_kwargs):
                    failed = SmartSummaryView(available=False, message=err)
                    service._admit_smart_summary_to_saved_row(
                        slot_view, failed, expected_generation=generation_token, cache_key=cache_key,
                    )
                    return failed
                read.side_effect = fail_refresh
                stale = await service._get_slot_smart_summary_for_slot_view(slot, allow_stale_cache=True)
                self.assertTrue(stale.refresh_pending)
                results = await service.pick_up_smart([0], "front")
                self.assertEqual(len(results), 1)
                self.assertFalse(results[0].summary.available)
                self.assertEqual(results[0].summary.message, err)

        asyncio.run(check())

    def test_background_cleanup_clears_refresh_pending_on_replacement_entry(self) -> None:
        async def check():
            service = _service("linux")
            slot = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, present=True,
                            enclosure_id="front", device_name="nvme0n1", serial="SANITIZED-A")
            key = service._smart_cache_key(slot)
            first = json_summary(smart_status={"passed": True})
            second = json_summary(smart_status={"passed": True})
            service._smart_cache[key] = first
            gate = asyncio.Event()

            async def slow_refresh(*_args, **_kwargs):
                await gate.wait()

            with patch.object(service, "_background_refresh_smart_summary", side_effect=slow_refresh):
                service._schedule_background_smart_refresh(key, slot)
                service._smart_cache[key] = second
                service._schedule_background_smart_refresh(key, slot)
                self.assertTrue(second.refresh_pending)
                gate.set()
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                self.assertFalse(second.refresh_pending)

        asyncio.run(check())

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
            ("StorCLI", esxi_summary("Onln"), None),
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
        (lambda: esxi_summary("Onln"), (None, None)),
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
            drive = {"state": "Onln", "esxi_device_id": "naa.synthetic", "virtual_drive_names": volumes}
            slot = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, present=True,
                            raw_status={"storcli_physical_drive": drive})

            async def answer(commands):
                return [SSHCommandResult(command=command, ok=True, exit_code=0,
                                         stdout="Health Status    FAILED    N/A\nDrive Temperature    34    N/A\n")
                        for command in commands]

            with self.subTest(volumes=volumes), patch.object(service, "_run_ssh_commands", side_effect=answer):
                summary = asyncio.run(service._fetch_esxi_host_smart_summary(slot))
                self.assertEqual((summary.smart_health_status, summary.temperature_c), (status, 34))


class HistoryPassTests(unittest.TestCase):
    """Several passes of History: every failure text counts, and an unclear word ends no failure (#2063)."""

    READ_WITHOUT_RESULT = (
        ("Proxmox", ("FAILED!", PREDICTED), "OK", ("UNKNOWN", "UNKNOWN!", "SMART Disabled", "STANDBY", WARM)),
        ("QuantaStor", ("FAILED", PREDICTED), "OK", ("[N/A]", "STANDBY", COUNTER)),
        ("StorCLI", ("Failed",), "UGood", ("Rbld", "Onln", "JBOD")),
        ("smartctl", ("FAILED", PREDICTED), "OK", ("UNKNOWN!", "STANDBY", "N/A", WARM)),
    )
    READERS = {
        "Proxmox": lambda words: proxmox_inventory.smart_summary(proxmox_slot(words)),
        "QuantaStor": quantastor_summary,
        "StorCLI": esxi_summary,
        "smartctl": lambda words: text_summary(SAS_LINE + words),
    }

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name) / "history.db")

    def test_a_replaced_history_database_has_its_own_cutover(self) -> None:
        store = HistoryStore(self.path)
        store.health_truth_upgrade_cutover("2026-01-01T00:00:00+00:00")
        replacement = Path(self.path).with_name("replacement.db")
        HistoryStore(str(replacement))
        replacement.replace(self.path)
        later = "2026-01-02T00:00:00+00:00"
        self.assertEqual(store.health_truth_upgrade_cutover(later), later)
        self.assertEqual(HistoryStore(self.path).health_truth_upgrade_cutover("2026-01-03T00:00:00+00:00"), later)

    def test_upgrade_settles_a_silent_disk_only_once_even_over_restart(self) -> None:
        from dataclasses import replace
        from history_service.domain import SlotStateRecord

        settings = HistorySettings(sqlite_path=self.path)
        old = SlotStateRecord(
            system_id="linux", system_label="Linux", enclosure_key="enc", enclosure_id="enc",
            enclosure_label="Shelf", slot=0, slot_label="00", present=True, state="healthy",
            identify_active=False, device_name="sda", serial="SANITIZED-A", model="Disk",
            gptid=None, pool_name=None, vdev_name=None, health="ONLINE",
        )
        silent = replace(old, state="unknown", health=None)
        store = HistoryStore(self.path)
        store.upsert_slot_state(old, "2026-01-01T00:00:00+00:00")
        collector = HistoryCollector(settings, store)
        collector._record_slot_changes([silent], "2026-01-01T00:01:00+00:00")
        self.assertEqual(store.list_slot_events("linux", "enc", 0), [])
        collector._record_slot_changes([old], "2026-01-01T00:02:00+00:00")
        reopened = HistoryStore(self.path)
        HistoryCollector(settings, reopened)._record_slot_changes([silent], "2026-01-01T00:03:00+00:00")
        self.assertEqual([e["event_type"] for e in reopened.list_slot_events("linux", "enc", 0)],
                         ["slot_state_changed", "slot_state_changed"])

    def counts(self, source: str, *passes: tuple[tuple[str, str], ...]) -> list[int]:
        """The count after each pass, where a pass is the (serial, words) of each bay."""
        collector = HistoryCollector(HistorySettings(sqlite_path=self.path), HistoryStore(self.path))
        counts: list[int] = []
        for disks in passes:
            scope = ScopeSnapshot("lin", None, "bay", None, {
                "selected_system_id": "lin", "selected_system_platform": "linux", "selected_enclosure_id": "bay",
                "sources": {"ssh": {"enabled": True, "ok": True, "required_ok": True}},
                "slots": [{"slot": slot, "present": True, "serial": serial, "state": "healthy"}
                          for slot, (serial, _words) in enumerate(disks)],
            })
            readings = {slot: self.READERS[source](words).model_dump(mode="json") | {"temperature_c": 30}
                        for slot, (_serial, words) in enumerate(disks)}
            with (patch.object(collector, "_enumerate_scopes", return_value=[scope]),
                  patch.object(collector, "_fetch_smart_summaries", return_value=readings)):
                asyncio.run(collector.run_once(force_fast=True, include_due_intervals=False))
            self.assertEqual(collector.last_smart_failure_unread_disks > 0, collector.degraded_reason() is not None)
            counts.append(collector.last_smart_failure_evidence_disks)
        return counts

    def test_an_unclear_reading_ends_no_failure(self) -> None:
        for source, failures, healthy, unclear_words in self.READ_WITHOUT_RESULT:
            for failed in failures:
                for unclear in unclear_words:
                    with self.subTest(source=source, failed=failed, unclear=unclear):
                        self.assertEqual(self.counts(
                            source, (("A", unclear),), (("A", failed),), (("A", unclear),), (("A", healthy),),
                            (("A", unclear), ("B", failed)), (("A", unclear), ("B", healthy)),
                        ), [0, 1, 1, 0, 1, 0])

    def test_a_failure_ends_when_storcli_calls_the_disk_good(self) -> None:
        for state in ("UGood", "GHS", "DHS"):
            with self.subTest(state):
                self.assertEqual(self.counts("StorCLI", (("A", "Failed"),), (("A", state),), (("A", state),)), [1, 0, 0])

    def test_a_proxmox_disk_shows_its_own_word(self) -> None:
        for word in ("UNKNOWN!", "STANDBY", WARM):
            with self.subTest(word):
                summary = proxmox_inventory.smart_summary(proxmox_slot(word))
                self.assertEqual((summary.available, summary.smart_health_status), (False, word))

    def test_another_disk_in_the_bay_never_takes_over_a_failure(self) -> None:
        # A removed Proxmox disk whose neighbour moves up, and a replaced QuantaStor disk.
        for failed in ("FAILED!", PREDICTED):
            with self.subTest(failed=failed):
                good = ("GOOD", "SMART Disabled")
                self.assertEqual(self.counts("Proxmox", (("BAD", failed), good), (good,), (good,)), [1, 0, 0])
                self.assertEqual(
                    self.counts("QuantaStor", (("BAD", failed),), (("NEW", "[N/A]"),), (("NEW", "[N/A]"),)), [1, 0, 0])


if __name__ == "__main__":
    unittest.main()
