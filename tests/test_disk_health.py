"""How each platform's words and flags for a disk are graded (#1994)."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.config import BMCConfig, SSHConfig, Settings, SystemConfig, TrueNASConfig
from app.models.domain import ManualMapping, SlotState, SlotView
from app.models.smart_health import smart_health_result
from app.services.disk_health import disk_health
from app.services.inventory import (
    ESXI_AOC_SLG4_2H8M2_PROFILE_ID,
    SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID,
    UNIFI_UNVR_FRONT_4_PROFILE_ID,
    InventoryService,
    TrueNASRawData,
)
from app.services.parsers import ParsedSSHData, SESMapEnclosure, SESMapSlot
from app.services.ssh_probe import SSHCommandResult
from app.services.supermicro_bmc import BMCDriveRecord, BMCInventory
from tests.inventory_fixtures import build_inventory_service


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
        failed = (
            "1 fault", "10 faults", "FAILED!", "UNAVAIL", "OFFLINE", "REMOVED", "Critical",
            "Unrecoverable", "Unrecoverable (0x03 0x00 0x00 0x00)", "Offln", "UBad", "UBUnsp", "Msng", "0 faults, 1 failure",
        )
        for word in failed:
            self.assertEqual((_grade(word), InventoryService._health_is_bad(word)), ("critical", True), word)
        for word in ("DEGRADED", "Dgrd"):
            self.assertEqual((_grade(word), InventoryService._health_is_bad(word)), ("warning", True), word)
        for word in ("ONLINE", "0 faults", "no fault", "Noncritical", "non-critical", None):
            self.assertFalse(InventoryService._health_is_bad(word), word)

    def test_enclosure_flags_and_status_bytes_outrank_a_good_word(self) -> None:
        self.assertEqual(_grade("OK (0x51 0x00 0x00 0x40)"), "critical")
        self.assertEqual(_grade("OK (0x41 0x00 0x00 0x00)"), "warning")
        self.assertEqual(_grade("ONLINE", ses_fault_sensed=True), "critical")
        self.assertEqual(_grade("ONLINE", ses_predicted_failure=True), "warning")
        self.assertEqual(_grade("Normal", status="Critical"), "critical")
        self.assertEqual(_grade("Normal", status="Noncritical", ses_fault_sensed=False), "good")
        # The bay is marked Fault for its pool: never a pass, and not the disk's own fault.
        self.assertEqual(_grade("Normal", state=SlotState.fault), "warning")

    def test_a_health_the_inventory_fills_in_is_not_a_reading(self) -> None:
        self.assertEqual(_grade("ONLINE", platform="linux"), "not_read")
        self.assertEqual(_grade("good", platform="linux"), "good")
        for state, grade in (("Onln", "good"), ("DHS", "good"), ("Dgrd", "warning"), ("UBad", "critical"), ("Rbld", "unknown"), ("", "not_read")):
            drive = {"slot_key": "8:0", "state": state}
            self.assertEqual(_grade("ONLINE", platform="esxi", storcli_physical_drive=drive), grade, state)
        for alert in ({"smart_alert": "Yes"}, {"smart_alert": "true"}, {"smart_alert": "1"}, {"predictive_errors": 2}):
            self.assertEqual(_grade("ONLINE", platform="esxi", storcli_physical_drive={"state": "Onln", **alert}), "warning")
        # Real inventory nests the raw StorCLI drive inside disk.raw.
        nested = {"platform": "esxi", "storcli_state": "Onln", "storcli_physical_drive": {"state": "Onln"}}
        self.assertEqual(_grade("ONLINE", platform="esxi", storcli_physical_drive=nested), "good")
        nested_msng = {"platform": "esxi", "storcli_state": "Msng", "storcli_physical_drive": {"state": "Msng"}}
        self.assertEqual(_grade("MSNG", platform="esxi", storcli_physical_drive=nested_msng), "critical")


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


class HealthTruthInventoryTests(unittest.TestCase):
    """End-to-end health truth across platforms (#1960)."""

    def _service(self, platform: str, *, profile: str | None = None, bmc: bool = False) -> InventoryService:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        system = SystemConfig(
            id=f"synth-{platform}",
            default_profile_id=profile,
            truenas=TrueNASConfig(platform=platform),
            ssh=SSHConfig(enabled=True, host="192.0.2.10", user="tester"),
            bmc=BMCConfig(enabled=bmc, host="192.0.2.20", username="admin", password="pw"),
        )
        return build_inventory_service(
            Settings(systems=[system]), system, AsyncMock(), AsyncMock(), temp_dir.name,
            bmc_service=MagicMock() if bmc else None,
        )

    def test_linux_does_not_invent_online_while_unvr_good_stays_healthy(self) -> None:
        linux = self._service("linux", profile="generic-2u-12")
        enc_id = linux._build_linux_enclosure_options()[0].id
        linux.mapping_store.save_mapping(ManualMapping(system_id=linux.system.id, enclosure_id=enc_id, slot=0, serial="S-SATA"))
        linux.mapping_store.save_mapping(ManualMapping(system_id=linux.system.id, enclosure_id=enc_id, slot=1, serial="S-NVME"))
        ssh = ParsedSSHData(linux_blockdevices=[
            {"name": "sda", "type": "disk", "serial": "S-SATA", "size": 4_000_000_000_000, "tran": "sata"},
            {"name": "nvme0n1", "type": "disk", "serial": "S-NVME", "size": 1_000_000_000_000, "tran": "nvme"},
        ])
        slots = linux._correlate_linux_host(ssh, [], None)[0]
        self.assertEqual([(slots[0].state, slots[0].health), (slots[1].state, slots[1].health)],
                         [(SlotState.unknown, None), (SlotState.unknown, None)])

        unvr = self._service("linux", profile=UNIFI_UNVR_FRONT_4_PROFILE_ID)
        unvr_ssh = ParsedSSHData(
            linux_blockdevices=[
                {"name": "sda", "type": "disk", "serial": "U-1", "size": 4_000_000_000_000},
                {"name": "sdb", "type": "disk", "serial": "U-2", "size": 4_000_000_000_000},
                {"name": "sdc", "type": "disk", "serial": "U-3", "size": 4_000_000_000_000},
            ],
            ubntstorage_disks=[
                {"node": "sda", "slot": 1, "healthy": "good", "state": "normal", "serial": "U-1"},
                {"node": "sdb", "slot": 2, "state": "normal", "serial": "U-2"},
                {"node": "sdc", "slot": 3, "serial": "U-3"},
            ],
        )
        unvr_slots = unvr._correlate_linux_host(unvr_ssh, [], None)[0]
        self.assertEqual((unvr_slots[0].state, unvr_slots[0].health), (SlotState.healthy, "good"))
        self.assertEqual((unvr_slots[1].state, unvr_slots[1].health), (SlotState.healthy, "normal"))
        self.assertEqual((unvr_slots[2].state, unvr_slots[2].health), (SlotState.unknown, None))

    def test_ses_unrecoverable_and_predicted_failure_are_faults_while_pool_online_stays_healthy(self) -> None:
        core = self._service("core")
        raw = TrueNASRawData(
            enclosures=[],
            disks=[
                {"name": "da0", "serial": "S0"},
                {"name": "da1", "serial": "S1"},
                {"name": "da2", "serial": "S2"},
            ],
            pools=[{
                "name": "tank", "status": "ONLINE",
                "topology": {"data": [{"type": "MIRROR", "name": "mirror-0", "status": "ONLINE",
                                       "children": [
                                           {"type": "DISK", "disk": "da0", "status": "ONLINE"},
                                           {"type": "DISK", "disk": "da1", "status": "ONLINE"},
                                       ]}]},
            }],
            disk_temperatures={}, smart_test_results=[],
        )
        ssh = ParsedSSHData(ses_enclosures=[SESMapEnclosure(
            enclosure_id="enc-1", ses_device="/dev/ses0",
            slots={
                0: SESMapSlot(slot_number=0, status="Noncritical", present=True, device_names=["da0"]),
                1: SESMapSlot(slot_number=1, status="Unrecoverable", present=True, device_names=["da1"]),
                2: SESMapSlot(slot_number=2, status="OK", present=True, device_names=["da2"], predicted_failure=True),
            },
        )])
        slots = core._correlate(raw, ssh, [], None)[0]
        self.assertEqual([slots[0].state, slots[1].state, slots[2].state],
                         [SlotState.healthy, SlotState.fault, SlotState.fault])

    def test_esxi_msng_alert_silent_and_esxcli_failed_over_storcli(self) -> None:
        esxi = self._service("esxi", profile=ESXI_AOC_SLG4_2H8M2_PROFILE_ID)
        for state_word, extra, expected_state, expected_health, expected_smart in (
            ("Msng", {}, SlotState.fault, "MSNG", "MSNG"),
            ("Onln", {"smart_alert": "Yes"}, SlotState.fault, "ONLINE", "FAILED"),
            ("Onln", {"predictive_errors": 1}, SlotState.fault, "ONLINE", "PASSED"),
            ("", {}, SlotState.unknown, None, None),
        ):
            with self.subTest(state_word=state_word, extra=extra):
                ssh = ParsedSSHData(
                    esxi_storcli_physical_drives=[{"slot": 0, "slot_key": "8:0", "enclosure_id": "8",
                                                   "controller_id": "c0", "state": state_word, "serial": "E1", **extra}],
                    esxi_storcli_drive_lists={"storcli /call/eall/sall show all J": True},
                )
                slot = esxi._correlate_esxi_host(ssh, [], None, None)[0][0]
                summary = esxi._build_esxi_smart_summary(slot)
                self.assertEqual((slot.state, slot.health, summary.smart_health_status),
                                 (expected_state, expected_health, expected_smart))

        for card_state in ("JBOD", "Onln"):
            with self.subTest(card_state=card_state):
                ssh = ParsedSSHData(
                    esxi_storcli_physical_drives=[{
                        "slot": 0, "slot_key": "8:0", "enclosure_id": "8", "controller_id": "c0",
                        "device_id": "5", "state": card_state, "serial": "E2",
                    }],
                    esxi_storcli_drive_lists={"storcli /call/eall/sall show all J": True},
                    esxi_storage_devices=[{"id": "naa.synth02", "is_local": "true", "drive_type": "physical", "raid_level": "NA"}],
                    esxi_storage_paths=[{"device": "naa.synth02", "runtime_name": "vmhba0:C0:T5:L0", "target": "5", "state": "active"}],
                )
                slot = esxi._correlate_esxi_host(ssh, [], None, None)[0][0]

                async def fail_esxcli(commands):
                    return [SSHCommandResult(command=c, ok=True, exit_code=0,
                                             stdout="Health Status    FAILED    N/A\nDrive Temperature    33    N/A\n")
                            for c in commands]

                with patch.object(esxi, "_run_ssh_commands", side_effect=fail_esxcli):
                    summary = asyncio.run(esxi._build_esxi_slot_smart_summary(slot))
                self.assertEqual(summary.smart_health_status, "FAILED")
                self.assertNotIn("with drive health from the RAID controller", summary.message or "")

        bmc_esxi = self._service("esxi", profile=SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID, bmc=True)
        bmc_inv = BMCInventory(system_model="SuperServer", drives=[
            BMCDriveRecord(controller_id=0, physical_index=0, slot_number=0, serial="B0", health="OK"),
            BMCDriveRecord(controller_id=0, physical_index=1, slot_number=1, serial="B1", health=None),
        ])
        bmc_slots = bmc_esxi._correlate_esxi_host(ParsedSSHData(), [], None, bmc_inv)[0]
        self.assertEqual((bmc_slots[0].state, bmc_slots[1].state), (SlotState.healthy, SlotState.unknown))

    def test_cached_smart_passed_and_failed_drive_silent_bays_without_overriding_warnings(self) -> None:
        from app.models.domain import InventorySnapshot, SmartSummaryView, utcnow
        from app.services.inventory_snapshot_reads import inventory_reply

        linux = self._service("linux")
        ssh = ParsedSSHData(linux_blockdevices=[
            {"name": "nvme0n1", "type": "disk", "tran": "nvme", "serial": "LNX-NVME-1", "size": 1000204886016},
            {"name": "nvme1n1", "type": "disk", "tran": "nvme", "serial": "LNX-NVME-2", "size": 1000204886016},
        ])
        slots = linux._correlate_linux_host(ssh, [], None)[0]
        linux._mark_slot_identity_states(slots)
        linux._observe_smart_disk_identities(slots)
        snap = InventorySnapshot(slots=slots, refresh_interval_seconds=30, selected_system_platform="linux")
        self.assertEqual([(s.state, s.health) for s in inventory_reply(linux, snap).slots],
                         [(SlotState.unknown, None), (SlotState.unknown, None)])

        linux._store_smart_summary_cache(slots[0], SmartSummaryView(available=True, smart_health_status="PASSED"))
        linux._store_smart_summary_cache(slots[1], SmartSummaryView(available=True, smart_health_status="OK"))
        promoted = inventory_reply(linux, snap)
        self.assertEqual([(s.state, s.health, s.smart_health.result, s.smart_health.current) for s in promoted.slots],
                         [(SlotState.healthy, None, "healthy", True), (SlotState.healthy, None, "healthy", True)])
        self.assertEqual(disk_health(promoted.slots[0], "linux"),
                         {"health_grade": "good", "health_text": "smart passed"})

        # Unavailable refresh marks HEALTHY non-current (blue); persisted-only or unclear words stay blue; FAILED stays red across STANDBY and reload.
        key0 = linux._smart_cache_key(slots[0])
        linux._admit_smart_summary_to_saved_row(
            slots[0], SmartSummaryView(available=False, unavailable_reason="unavailable"),
            expected_generation=linux._smart_cache_generation_token(key0), cache_key=key0,
        )
        self.assertEqual(inventory_reply(linux, snap).slots[0].state, SlotState.unknown)
        linux._store_smart_summary_cache(slots[0], SmartSummaryView(available=True, smart_health_status="PASSED"), expires_at=utcnow())
        self.assertEqual(inventory_reply(linux, snap).slots[0].state, SlotState.unknown)
        linux._store_smart_summary_cache(slots[0], SmartSummaryView(available=True, smart_health_status="STANDBY"))
        self.assertEqual(inventory_reply(linux, snap).slots[0].state, SlotState.unknown)
        linux._store_smart_summary_cache(slots[0], SmartSummaryView(available=True, smart_health_status="FAILED"))
        failed_slot = inventory_reply(linux, snap).slots[0]
        self.assertEqual((failed_slot.state, failed_slot.health, failed_slot.smart_health.result), (SlotState.fault, None, "failed"))
        linux._store_smart_summary_cache(slots[0], SmartSummaryView(available=True, smart_health_status="STANDBY"))
        self.assertEqual(inventory_reply(linux, snap).slots[0].state, SlotState.fault)

        # A warning from another source is never turned green by SMART PASSED.
        warn_snap = InventorySnapshot(slots=[slots[1].model_copy(update={"health": "Warning"})], refresh_interval_seconds=30, selected_system_platform="linux")
        self.assertEqual(inventory_reply(linux, warn_snap).slots[0].state, SlotState.unknown)

    def test_history_upgrade_from_invented_online_emits_no_spurious_state_event(self) -> None:
        from dataclasses import replace
        from history_service.domain import SlotStateRecord, build_slot_events

        cutover = "2026-12-26T00:00:00+00:00"

        def rec(state: str, health: str | None, last_seen_at: str | None = "2026-12-25T23:00:00+00:00") -> SlotStateRecord:
            return SlotStateRecord(
                system_id="linux-a", system_label="Linux A", enclosure_key="enc", enclosure_id="enc",
                enclosure_label="Enc", slot=0, slot_label="00", present=True, presence_known=True,
                state=state, identify_active=False, device_name="nvme0n1", serial="SYN-1",
                model="NVMe", gptid=None, pool_name=None, vdev_name=None, health=health, last_seen_at=last_seen_at,
            )

        for prev, curr in (
            (rec("healthy", "ONLINE"), rec("unknown", None)),
            (rec("healthy", None), rec("unknown", None)),
            (rec("healthy", "ONLINE"), rec("healthy", None)),
        ):
            self.assertEqual(build_slot_events(prev, curr, cutover, upgrade_cutover=cutover), [])
        # Post-cutover rows and SMART-passed rows are never suppressed.
        self.assertEqual([e.event_type for e in build_slot_events(rec("healthy", "ONLINE", cutover), rec("unknown", None), "2026-12-26T00:05:00+00:00", upgrade_cutover=cutover)], ["slot_state_changed"])
        self.assertEqual([e.event_type for e in build_slot_events(rec("healthy", "SMART passed"), rec("unknown", None), cutover, upgrade_cutover=cutover)], ["slot_state_changed"])
        fault_events = build_slot_events(rec("healthy", None), rec("fault", None), cutover, upgrade_cutover=cutover)
        self.assertEqual([e.event_type for e in fault_events], ["slot_state_changed"])
        remove_events = build_slot_events(rec("unknown", None), replace(rec("empty", None), present=False), cutover, upgrade_cutover=cutover)
        self.assertEqual([e.event_type for e in remove_events], ["slot_state_changed"])

    def test_failed_smart_fact_survives_unread_and_unidentified_and_prunes_missing_bays(self) -> None:
        from app.models.domain import (
            InventorySnapshot, SlotState, SlotView, SmartSummaryView,
            StorageViewRuntimeSlot, StorageViewRuntimeView,
        )
        from app.services.smart_health_facts import SmartHealthFactStore, compare_disk_ids, extract_disk_ids

        def bay(slot_num: int = 0, enclosure: str = "shelf-one", **kw) -> SlotView:
            defaults = dict(
                slot=slot_num, slot_label=f"{slot_num:02d}", row_index=0, column_index=slot_num,
                enclosure_id=enclosure, present=True, presence_known=True,
                state=SlotState.unknown, non_identify_state=None, health=None,
                device_name=f"da{slot_num}", serial="SYNSER0001", logical_unit_id="SYNTH-LUN-0001",
            )
            defaults.update(kw)
            return SlotView(**defaults)

        def snap(slots: list[SlotView]) -> InventorySnapshot:
            return InventorySnapshot(slots=slots, refresh_interval_seconds=30, selected_system_platform="linux")

        # Explicit three-valued identity comparison.
        id_a = extract_disk_ids(bay())
        self.assertEqual(compare_disk_ids(id_a, extract_disk_ids(bay(logical_unit_id=None))), "same")
        self.assertEqual(compare_disk_ids(id_a, extract_disk_ids(bay(logical_unit_id="SYNTH-LUN-0002"))), "different")
        self.assertEqual(compare_disk_ids(extract_disk_ids(bay(logical_unit_id=None)), extract_disk_ids(bay(serial=None))), "unknown")
        self.assertEqual(compare_disk_ids(id_a, extract_disk_ids(bay(serial=None, logical_unit_id=None))), "unknown")

        # Four probe cases: same, no identity this time, bay unread, other disk.
        for name, middle, expected_kept in (
            ("same", bay(), True),
            ("no_identity", bay(serial=None, logical_unit_id=None, gptid=None), True),
            ("bay_unread", bay(serial=None, logical_unit_id=None, gptid=None, present=False, presence_known=False), True),
            ("other_disk", bay(serial="SYNSER0002", logical_unit_id="SYNTH-LUN-0002"), False),
        ):
            with self.subTest(probe=name):
                store = SmartHealthFactStore()
                store.record_attempt(bay(), SmartSummaryView(available=True, smart_health_status="FAILED"))
                store.observe_slots([bay()])
                store.observe_slots([middle])
                mid_applied = store.apply_to_snapshot(snap([middle]), "linux").slots[0]
                if name in ("no_identity", "bay_unread"):
                    self.assertIsNone(mid_applied.smart_health)
                    self.assertEqual(mid_applied.state, SlotState.unknown)
                    self.assertTrue(bool(store))
                store.observe_slots([bay()])
                self.assertEqual(bool(store), expected_kept)
                final_slot = store.apply_to_snapshot(snap([bay()]), "linux").slots[0]
                self.assertEqual(final_slot.state, SlotState.fault if expected_kept else SlotState.unknown)

        # Failed refresh of the whole shelf (all bays unread, and empty list), then same disk returns.
        store = SmartHealthFactStore()
        store.record_attempt(bay(0), SmartSummaryView(available=True, smart_health_status="FAILED"))
        store.observe_slots([], complete=True)
        store.observe_slots([bay(0, serial=None, logical_unit_id=None, present=False, presence_known=False)], complete=True)
        self.assertTrue(bool(store))
        store.observe_slots([bay(0)], complete=True)
        self.assertEqual(store.apply_to_snapshot(snap([bay(0)]), "linux").slots[0].state, SlotState.fault)

        # Unread, then another disk -> kept during unread, dropped once another disk arrives.
        store = SmartHealthFactStore()
        store.record_attempt(bay(), SmartSummaryView(available=True, smart_health_status="FAILED"))
        store.observe_slots([bay(serial=None, logical_unit_id=None, present=False, presence_known=False)])
        self.assertTrue(bool(store))
        store.observe_slots([bay(serial="SYNSER0002", logical_unit_id="SYNTH-LUN-0002")])
        self.assertFalse(bool(store))

        # Unread, then empty -> kept during unread, dropped once bay is read as empty.
        store = SmartHealthFactStore()
        store.record_attempt(bay(), SmartSummaryView(available=True, smart_health_status="FAILED"))
        store.observe_slots([bay(serial=None, logical_unit_id=None, present=False, presence_known=False)])
        self.assertTrue(bool(store))
        store.observe_slots([bay(serial=None, logical_unit_id=None, present=False, presence_known=True, state=SlotState.empty)])
        self.assertFalse(bool(store))

        # ID appears later: serial only -> serial + LUN (merges LUN, no gen bump) -> LUN only (keeps FAILED) -> contradicting LUN (drops FAILED, gen bump).
        svc = self._service("linux")
        b_ser = bay(logical_unit_id=None)
        b_both = bay()
        b_lun = bay(serial=None)
        b_other_lun = bay(logical_unit_id="SYNTH-LUN-0002")
        svc._observe_smart_disk_identities([b_ser])
        svc._smart_health_facts.record_attempt(b_ser, SmartSummaryView(available=True, smart_health_status="FAILED"))
        gen_before = svc._smart_disk_identities[svc._smart_cache_key(b_ser)[:4]][1]
        # Disjoint ID in record_attempt (LUN only while stored fact has serial only) must NOT replace FAILED.
        svc._smart_health_facts.record_attempt(b_lun, SmartSummaryView(available=True, smart_health_status="PASSED"))
        self.assertEqual(svc._smart_health_facts.apply_to_snapshot(snap([b_ser]), "linux").slots[0].state, SlotState.fault)
        # LUN appears alongside serial: same disk, generation unchanged, LUN learned.
        svc._observe_smart_disk_identities([b_both])
        self.assertEqual(svc._smart_disk_identities[svc._smart_cache_key(b_both)[:4]][1], gen_before)
        # Later read with only LUN matches the merged fact.
        svc._observe_smart_disk_identities([b_lun])
        self.assertEqual(svc._smart_health_facts.apply_to_snapshot(snap([b_lun]), "linux").slots[0].state, SlotState.fault)
        # Contradicting LUN drops FAILED and bumps generation.
        svc._observe_smart_disk_identities([b_both])
        gen_mid = svc._smart_disk_identities[svc._smart_cache_key(b_both)[:4]][1]
        svc._observe_smart_disk_identities([b_other_lun])
        self.assertEqual(svc._smart_disk_identities[svc._smart_cache_key(b_other_lun)[:4]][1], gen_mid + 1)
        self.assertFalse(bool(svc._smart_health_facts))

        # A to B to A: B ends A's FAILED, so A returning does not resurrect it.
        svc2 = self._service("linux")
        disk_a, disk_b = bay(), bay(serial="SYNSER0002", logical_unit_id="SYNTH-LUN-0002")
        svc2._observe_smart_disk_identities([disk_a])
        svc2._smart_health_facts.record_attempt(disk_a, SmartSummaryView(available=True, smart_health_status="FAILED"))
        svc2._observe_smart_disk_identities([disk_b])
        self.assertFalse(bool(svc2._smart_health_facts))
        svc2._observe_smart_disk_identities([disk_a])
        self.assertEqual(svc2._smart_health_facts.apply_to_snapshot(snap([disk_a]), "linux").slots[0].state, SlotState.unknown)

        # apply_to_runtime_views does not show or drop stored FAILED when view slot has no ID or different disk.
        store = SmartHealthFactStore()
        store.record_attempt(bay(), SmartSummaryView(available=True, smart_health_status="FAILED"))
        view = StorageViewRuntimeView(
            id="v1", label="V1", kind="ses_enclosure", template_id="t1", source="inventory_binding", slots=[
                StorageViewRuntimeSlot(slot_index=0, slot_label="00", row_index=0, column_index=0,
                                       occupied=True, presence_known=True, state="unknown",
                                       snapshot_enclosure_id="shelf-one", snapshot_slot=0, serial=None),
            ],
        )
        store.apply_to_runtime_views([view], "linux", 1000)
        self.assertIsNone(view.slots[0].smart_health)
        self.assertEqual(view.slots[0].state, "unknown")
        self.assertTrue(bool(store))

        # Memory stays bounded: missing bay is kept on incomplete read, pruned on complete shelf read; other shelves stay.
        store = SmartHealthFactStore()
        store.record_attempt(bay(1, "shelf-one", serial="SYNSER0011"), SmartSummaryView(available=True, smart_health_status="FAILED"))
        store.record_attempt(bay(0, "shelf-two", serial="SYNSER0020"), SmartSummaryView(available=True, smart_health_status="FAILED"))
        store.observe_slots([bay(0, "shelf-one")], complete=False)
        self.assertEqual(len(store._by_bay), 2)
        store.observe_slots([bay(0, "shelf-one")], complete=True)
        self.assertEqual(list(store._by_bay.keys()), [("shelf-two", 0)])


if __name__ == "__main__":
    unittest.main()
