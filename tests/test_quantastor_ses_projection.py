"""QuantaStor keeps the strength of the SES occupancy evidence it projects (#1214).

QuantaStor correlation copies the selected shelf's SES candidate into its own
slot status. The copy used to keep ``present`` but drop ``presence_source``
and ``presence_conflict``, so a weaker zero SAS hint was re-read as a live
empty report and hid a known disk behind ``mapping_source="ses-empty"``.
Synthetic inputs only; no appliance is contacted.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from app.config import Settings, SystemConfig, TrueNASConfig
from app.models.domain import ManualMapping
from app.services.inventory import InventoryService
from app.services.mapping_store import MappingStore
from app.services.parsers import (
    ParsedSSHData,
    SESMapEnclosure,
    SESMapSlot,
    build_slot_candidates_from_ses_enclosures,
    parse_ssh_outputs,
)
from app.services.profile_registry import ProfileRegistry
from app.services.slot_detail_store import SlotDetailStore
from app.services.truenas_ws import TrueNASRawData

SHELF_ID = "5eeeee10"


def _raw() -> TrueNASRawData:
    return TrueNASRawData(
        enclosures=[],
        systems=[{"id": "node-a"}],
        hw_enclosures=[{"id": SHELF_ID, "storageSystemId": "node-a"}],
        disks=[{"id": "disk-a", "storageSystemId": "node-a", "devicePath": "/dev/sda",
                "serialNumber": "SANITIZED-A", "slot": 0, "healthStatus": "ONLINE"}],
        pools=[],
        disk_temperatures={},
        smart_test_results=[],
    )


def _bay(mode: str) -> SESMapSlot:
    bay = SESMapSlot(slot_number=0, element_id=0, ses_device="/dev/sg2",
                     slot_number_source="ses_device_slot_number",
                     sas_address="0", sas_address_source="sg_ses_aes",
                     sas_device_type="no SAS device attached")
    if mode == "sysfs-present-over-zero-sas":
        bay.present, bay.presence_source = True, "enclosure_sysfs"
        bay.device_names, bay.device_names_source = ["sda"], "enclosure_sysfs"
    elif mode == "equal-strength-presence-conflict":
        bay.present, bay.presence_source, bay.presence_conflict = True, "sg_ses_aes", True
        bay.device_names, bay.device_names_source = ["sda"], "enclosure_sysfs"
    elif mode == "explicit-empty":
        bay.present, bay.presence_source = False, "sg_ses_aes"
    elif mode == "unknown-presence":
        bay.sas_address = bay.sas_address_source = bay.sas_device_type = None
    else:
        raise AssertionError(mode)
    return bay


def _overlay(mode: str) -> tuple[ParsedSSHData, dict]:
    enclosure = SESMapEnclosure(enclosure_id=SHELF_ID, ses_device="/dev/sg2", slots={0: _bay(mode)})
    candidates, _meta = build_slot_candidates_from_ses_enclosures([enclosure], 2, None)
    return ParsedSSHData(ses_enclosures=[enclosure], ses_slot_candidates=candidates), candidates[0]


class QuantastorSesProjectionTests(unittest.TestCase):
    def service(self) -> InventoryService:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        settings = Settings()
        system = SystemConfig(id="quantastor-ses-projection",
                              default_profile_id="supermicro-ssg-2028r-shared-front-24",
                              truenas=TrueNASConfig(platform="quantastor"))
        service = InventoryService(
            settings, system, MagicMock(), MagicMock(), None,
            MappingStore(str(Path(directory.name) / "slot_mappings.json")),
            ProfileRegistry(settings),
            SlotDetailStore(str(Path(directory.name) / "slot_detail_cache.json")),
        )
        service.mapping_store.get_mapping = MagicMock(return_value=None)  # type: ignore[method-assign]
        return service

    def bay_zero(self, service: InventoryService, overlay: ParsedSSHData):
        slots, *_rest = service._correlate_quantastor(_raw(), [], "node-a", overlay)
        return slots[0]

    def test_ha_logical_ids_route_each_bay_only_to_its_own_expander(self):
        service = self.service()
        service.system.ssh.enabled = True
        raw = _raw()
        raw.systems = [{"id": node, "storageSystemClusterId": "ha"} for node in ("node-a", "node-b")]
        raw.hw_enclosures = []
        overlays = []
        for side in ("a", "b"):
            raw.hw_enclosures.append({"id": f"shelf-{side}", "storageSystemId": f"node-{side}",
                                      "sasAddress": f"5eeee1{side}0", "logicalId": f"0x005EEEE2{side.upper()}0"})
            aes = (f"Synthetic shelf\nPrimary enclosure logical identifier (hex): 5eeee2{side}0\n"
                   "Additional element status diagnostic page:\n"
                   "  Element type: Array device slot, subenclosure id: 0 [ti=0]\n")
            for slot in range(24):
                aes += f"    Element index: {slot} eiioe=0\n      device slot number: {slot}\n"
            overlay = parse_ssh_outputs({"sg_ses aes /dev/sg2": aes}, slot_count=24, enclosure_filter=None)
            service._tag_ses_overlay(overlay, f"node-{side}.example.test")
            overlays.append(overlay)

        def check(data, side, matched):
            slots, *_ = service._correlate_quantastor(raw, [], f"node-{side}", data)
            self.assertEqual(len(slots), 24)
            for slot in slots:
                self.assertEqual(slot.led_supported, matched)
                self.assertEqual([(t["ssh_host"], t["ses_slot_number"]) for t in slot.ssh_ses_targets],
                                 [(f"node-{side}.example.test", slot.slot)] if matched else [])
                if not matched:
                    self.assertIn("no SES enclosure target", slot.led_reason or "")
                    self.assertNotIn("rejected", slot.led_reason or "")

        with self.subTest(overlay="single"):
            check(overlays[0], "a", True)
            check(overlays[0], "b", False)
        merged = service._augment_ses_targets_from_redundant_hosts(overlays[0], overlays)
        for side in ("a", "b"):
            with self.subTest(overlay="merged", side=side):
                check(merged, side, True)

        left = raw.hw_enclosures[0]
        with self.subTest(overlay="conflicting logical and port matches"):
            left["sasAddress"] = "5eeee2b0"
            check(merged, "a", False)
        left["sasAddress"] = "5eeee1a0"
        with self.subTest(overlay="separated identifiers"):
            left["logicalId"] = "5E:EE:E2:A0"
            check(merged, "a", True)
        with self.subTest(overlay="snake case"):
            left["logical_id"] = "5E-EE-E2-A0"
            left["logicalId"] = ""
            check(merged, "a", True)
        del left["logical_id"]

        # Older grids may only identify the expander by its reporting SSH host.
        for row in raw.hw_enclosures:
            del row["logicalId"]
        for node in raw.systems:
            node["sshHost"] = f"{node['id']}.example.test"
        check(merged, "b", True)
        check(overlays[1], "a", False)

    def test_shared_shelf_keeps_both_reporting_hosts_after_merge(self):
        service = self.service()
        service.system.ssh.enabled = True
        raw = _raw()
        raw.systems = [{"id": side, "storageSystemClusterId": "ha", "sshHost": f"{side}.example.test"}
                       for side in ("node-a", "node-b")]
        raw.hw_enclosures = [{"id": f"shelf-{s['id']}", "storageSystemId": s["id"]} for s in raw.systems]
        for shelf_id in (SHELF_ID, None):
            overlays = []
            for node in raw.systems:
                bay = _bay("unknown-presence")
                bay.sas_address, bay.attached_sas_address = "5eeee011", "5eeee012"
                bay.control_targets = [{"ses_device": "/dev/sg2", "ses_element_id": 0, "ses_slot_number": 0}]
                shelf = SESMapEnclosure(enclosure_id=shelf_id, ses_device="/dev/sg2", slots={0: bay})
                data = ParsedSSHData(ses_enclosures=[shelf])
                service._tag_ses_overlay(data, node["sshHost"])
                overlays.append(data)
            merged = service._augment_ses_targets_from_redundant_hosts(overlays[0], overlays)
            self.assertEqual(len(merged.ses_enclosures), 1)
            for node in raw.systems:
                with self.subTest(shelf=shelf_id, node=node["id"]):
                    slots, *_ = service._correlate_quantastor(raw, [], node["id"], merged)
                    self.assertTrue(slots[0].led_supported)
                    self.assertEqual({t["ssh_host"] for t in slots[0].ssh_ses_targets},
                                     {s["sshHost"] for s in raw.systems})

    def test_single_node_keeps_single_shelf_fallback_with_unmatched_logical_id(self):
        raw = _raw()
        raw.hw_enclosures = [{"id": "other", "logicalId": "5eeee099", "storageSystemId": "node-a"}]
        data, _ = _overlay("unknown-presence")
        self.assertIn(0, self.service()._select_quantastor_ses_candidates(raw, "node-a", data, 2, "other"))

    def test_ha_node_with_an_unmatched_logical_id_gets_no_light_on_the_shelf_its_host_reports(self):
        service = self.service()
        service.system.ssh.enabled = True
        raw = _raw()
        raw.systems = [{"id": node, "storageSystemClusterId": "ha", "sshHost": f"{node}.example.test"}
                       for node in ("node-a", "node-b")]
        bay = _bay("unknown-presence")
        bay.control_targets = [{"ses_device": "/dev/sg2", "ses_element_id": 0, "ses_slot_number": 0}]
        data = ParsedSSHData(ses_enclosures=[SESMapEnclosure(enclosure_id=SHELF_ID, ses_device="/dev/sg2", slots={0: bay})])
        service._tag_ses_overlay(data, "node-a.example.test")
        for logical_id, lit in ((None, True), ("5eeee099", False)):
            with self.subTest(logical_id=logical_id):
                raw.hw_enclosures = [{"id": "other", "logicalId": logical_id, "storageSystemId": "node-a"}]
                slots, *_ = service._correlate_quantastor(raw, [], "node-a", data)
                self.assertEqual(slots[0].led_supported, lit)

    def test_repeated_address_uses_only_independent_sourced_presence(self):
        # The address alone cannot decide occupancy. One bay has independent
        # sysfs presence, one an explicit AES absence, and one only EC status.
        service = self.service()
        aes = f"Primary enclosure logical identifier (hex): {SHELF_ID}\nElement type: Array device slot\n"
        for bay in range(4):
            aes += f"Element index: {bay}\ndevice slot number: {bay}\nSAS address: 0x5abc\n"
            if bay < 2:
                aes += "SAS device type: no SAS device attached\n"
        ec = (f"Primary enclosure logical identifier (hex): {SHELF_ID}\nElement type: Array device slot\n"
              "Element 2 descriptor:\nPredicted failure=0, Disabled=0, Swap=0, status: OK\n")
        pages = [("sg_ses -p aes /dev/sg2", aes), ("sg_ses ec /dev/sg2", ec)]
        for order in (pages, list(reversed(pages))):
            overlay = parse_ssh_outputs(dict(order), 4, None, enclosure_sysfs_slots={"sg2": {0: ["sda"]}})
            for i, expect in enumerate([(True, "enclosure_sysfs"), (False, "sg_ses_aes"),
                                        (True, "sg_ses_ec"), (None, None)]):
                with self.subTest(first=order[0][0], bay=i):
                    candidate = overlay.ses_slot_candidates[i]
                    self.assertIsNone(candidate.get("sas_address_hint"))
                    self.assertEqual((candidate.get("present"), candidate.get("presence_source")), expect)
            slots, *_ = service._correlate_quantastor(_raw(), [], "node-a", overlay)
            self.assertEqual((slots[0].serial, slots[0].present, slots[0].state.value),
                             ("SANITIZED-A", True, "healthy"))
            self.assertEqual(slots[1].state.value, "empty")
            self.assertTrue(slots[2].present)
            self.assertNotEqual(slots[2].raw_status.get("status"), "Empty")
            self.assertEqual(slots[3].state.value, "unknown")

    def test_disputed_quantastor_bay_places_neither_disk_in_either_order(self):
        raw = _raw()
        first, = raw.disks
        second = {**first, "id": "disk-b", "devicePath": "/dev/sdb", "serialNumber": "SANITIZED-B"}
        for rows in ([first, second], [second, first]):
            raw.disks = rows
            slots, *_ = self.service()._correlate_quantastor(raw, [], "node-a", ParsedSSHData())
            self.assertIsNone(slots[0].device_name)
            self.assertIsNone(slots[0].serial)
            self.assertEqual(slots[0].state.value, "unknown")
            self.assertFalse(slots[0].presence_known)
            self.assertEqual(slots[1].state.value, "empty")

    def test_disputed_api_coordinate_with_sourced_occupancy_stays_unplaced(self):
        raw = _raw()
        first, = raw.disks
        second = {**first, "id": "disk-b", "devicePath": "/dev/sdb", "serialNumber": "SANITIZED-B"}
        for rows in ([first, second], [second, first]):
            for path_order in ((2, 3), (3, 2)):
                raw.disks = rows
                paths = [SESMapEnclosure(enclosure_id=SHELF_ID, ses_device=f"/dev/sg{i}", slots={0: SESMapSlot(
                    slot_number=0, element_id=0, present=(i == 2),
                    presence_source="enclosure_sysfs" if i == 2 else "sg_ses_aes")}) for i in path_order]
                candidates, _ = build_slot_candidates_from_ses_enclosures(paths, 1, None)
                slots, *_ = self.service()._correlate_quantastor(raw, [], "node-a", ParsedSSHData(ses_slot_candidates=candidates))
                self.assertIsNone(slots[0].serial)
                self.assertIsNone(slots[0].device_name)
                self.assertTrue(slots[0].present)
                self.assertEqual(slots[0].raw_status["presence_source"], "enclosure_sysfs")
                self.assertNotEqual(slots[0].state.value, "empty")
                self.assertNotEqual(slots[0].raw_status.get("status"), "Empty")

    def test_shared_exact_sas_alias_does_not_place_or_empty_a_confirmed_bay(self):
        raw = _raw()
        first = {**raw.disks[0], "sasAddress": "5abc"}
        second = {**first, "id": "disk-b", "devicePath": "/dev/sdb", "serialNumber": "SANITIZED-B"}
        for rows in ([first, second], [second, first]):
            raw.disks = rows
            for path_order in ((2, 3), (3, 2)):
                paths = [SESMapEnclosure(enclosure_id=SHELF_ID, ses_device=f"/dev/sg{i}", slots={0: SESMapSlot(
                    slot_number=0, element_id=0, sas_address="5abc", sas_address_source="sg_ses_aes",
                    present=i == 2, presence_source="enclosure_sysfs" if i == 2 else "sg_ses_aes",
                )}) for i in path_order]
                candidates, _ = build_slot_candidates_from_ses_enclosures(paths, 1, None)
                bays, *_ = self.service()._correlate_quantastor(raw, [], "node-a", ParsedSSHData(ses_slot_candidates=candidates))
                self.assertIsNone(bays[0].serial)
                self.assertIsNone(bays[0].device_name)
                self.assertTrue(bays[0].present)
                self.assertEqual(bays[0].raw_status["presence_source"], "enclosure_sysfs")
                self.assertNotEqual(bays[0].raw_status.get("status"), "Empty")

    def test_baseline_without_ses_identifies_the_disk(self) -> None:
        slot = self.bay_zero(self.service(), ParsedSSHData())
        self.assertEqual(slot.serial, "SANITIZED-A")
        self.assertEqual(slot.mapping_source, "api-slot")
        self.assertEqual(slot.state.value, "healthy")

    def test_projection_keeps_presence_strength_and_conflict(self) -> None:
        for mode in ("sysfs-present-over-zero-sas", "equal-strength-presence-conflict"):
            with self.subTest(mode):
                _overlay_data, candidate = _overlay(mode)
                self.assertFalse(InventoryService._slot_has_live_empty_evidence(candidate))
                projected: dict = {}
                InventoryService._merge_quantastor_ses_candidate(projected, candidate)
                self.assertIs(projected["present"], True)
                self.assertEqual(projected.get("presence_source"), candidate["presence_source"])
                self.assertEqual(projected.get("presence_conflict"), candidate["presence_conflict"])
                self.assertEqual(projected.get("sas_address_source"), "sg_ses_aes")
                # One occupancy decision: the projection reaches the same answer.
                self.assertFalse(InventoryService._slot_has_live_empty_evidence(projected))

    def test_stronger_presence_keeps_the_disk_in_its_bay(self) -> None:
        for mode in ("sysfs-present-over-zero-sas", "equal-strength-presence-conflict"):
            with self.subTest(mode):
                overlay, candidate = _overlay(mode)
                slot = self.bay_zero(self.service(), overlay)
                self.assertNotEqual(slot.mapping_source, "ses-empty")
                self.assertEqual(slot.mapping_source, "api-slot")
                self.assertEqual(slot.serial, "SANITIZED-A")
                self.assertEqual(slot.device_name, "sda")
                self.assertTrue(slot.present)
                self.assertEqual(slot.state.value, "healthy")
                self.assertEqual(slot.raw_status.get("presence_source"), candidate["presence_source"])
                self.assertEqual(slot.raw_status.get("presence_conflict"), candidate["presence_conflict"])

    def test_explicit_empty_still_wins(self) -> None:
        # Control: sourced AES absence over a zero SAS hint is a live empty report.
        overlay, candidate = _overlay("explicit-empty")
        projected: dict = {}
        InventoryService._merge_quantastor_ses_candidate(projected, candidate)
        self.assertTrue(InventoryService._slot_has_live_empty_evidence(candidate))
        self.assertTrue(InventoryService._slot_has_live_empty_evidence(projected))
        slot = self.bay_zero(self.service(), overlay)
        self.assertEqual(slot.mapping_source, "ses-empty")
        self.assertIsNone(slot.serial)
        self.assertFalse(slot.present)

    def test_unknown_ses_presence_is_not_empty_evidence(self) -> None:
        # SES reached the bay but decided nothing about occupancy.
        overlay, candidate = _overlay("unknown-presence")
        self.assertIsNone(candidate.get("present"))
        slot = self.bay_zero(self.service(), overlay)
        self.assertNotEqual(slot.mapping_source, "ses-empty")
        self.assertEqual(slot.serial, "SANITIZED-A")
        self.assertEqual(slot.state.value, "healthy")

    def bay_zero_without_api_disk(self, service: InventoryService, overlay: ParsedSSHData):
        raw = _raw()
        raw.disks = []
        slots, *_rest = service._correlate_quantastor(raw, [], "node-a", overlay)
        return slots[0]

    def test_unknown_ses_presence_without_a_disk_stays_unknown_in_the_final_status(self) -> None:
        # The final QuantaStor slot status must not turn undecided SES
        # occupancy into "Empty" because no disk matched the bay.
        for status in (None, "Critical", "Unknown"):
            with self.subTest(status=status):
                bay = _bay("unknown-presence")
                bay.status = status
                enclosure = SESMapEnclosure(enclosure_id=SHELF_ID, ses_device="/dev/sg2", slots={0: bay})
                candidates, _meta = build_slot_candidates_from_ses_enclosures([enclosure], 2, None)
                overlay = ParsedSSHData(ses_enclosures=[enclosure], ses_slot_candidates=candidates)
                self.assertIsNone(candidates[0].get("present"))
                self.assertEqual(candidates[0].get("status"), status)
                slot = self.bay_zero_without_api_disk(self.service(), overlay)
                self.assertIsNone(slot.raw_status.get("present"))
                self.assertNotEqual(slot.raw_status.get("status"), "Empty")
                self.assertNotEqual(slot.mapping_source, "ses-empty")
                self.assertEqual(slot.state.value, "unknown")
                self.assertFalse(slot.raw_status.get("stale_manual_mapping"))

    def test_unknown_ses_presence_with_an_unresolved_mapping_is_unmapped(self) -> None:
        service = self.service()
        service.mapping_store.get_mapping.return_value = ManualMapping(  # type: ignore[attr-defined]
            slot=0, serial="SANITIZED-MAPPED"
        )
        overlay, _candidate = _overlay("unknown-presence")
        slot = self.bay_zero_without_api_disk(service, overlay)
        self.assertIsNone(slot.raw_status.get("present"))
        self.assertNotEqual(slot.mapping_source, "ses-empty")
        self.assertEqual(slot.state.value, "unmapped")
        self.assertFalse(slot.raw_status.get("stale_manual_mapping"))

    def test_explicit_empty_without_a_disk_stays_empty(self) -> None:
        # Control: sourced SES absence still renders the bay empty.
        overlay, _candidate = _overlay("explicit-empty")
        slot = self.bay_zero_without_api_disk(self.service(), overlay)
        self.assertIs(slot.raw_status.get("present"), False)
        self.assertEqual(slot.mapping_source, "ses-empty")
        self.assertEqual(slot.state.value, "empty")

    def test_api_only_bay_without_a_disk_stays_empty(self) -> None:
        # Control: with no SES candidate the appliance disk list is the only
        # occupancy source, and a bay it lists no disk for stays empty.
        slot = self.bay_zero_without_api_disk(self.service(), ParsedSSHData())
        self.assertIs(slot.raw_status.get("present"), False)
        self.assertEqual(slot.raw_status.get("status"), "Empty")
        self.assertEqual(slot.state.value, "empty")


if __name__ == "__main__":
    unittest.main()
