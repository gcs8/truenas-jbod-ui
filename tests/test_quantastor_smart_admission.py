"""QuantaStor SMART admission: unsigned readings and node-local SMART paths.

Synthetic fixtures only; no appliance payload or SMART command is used.

#1299: a negative value for an unsigned SMART measurement (block size, rotation
rate, endurance, error counters, byte totals) is not a reading. It stays
unknown and is named in ``unread_fields``; legitimate zeroes and negative
Celsius temperatures stay valid.

#1300: a negative power-on time between -1 and 0 (number or text) is refused
before conversion to whole hours, so it never becomes a measured zero.

#1318: a pool-device row from a peer node can be admitted for the selected
node's disk through a stable shared identity, but its node-local device path
never becomes a SMART candidate on the selected node. SMART read targets are
only the current poll's own-node paths: a saved device name, a saved path list
or a manual mapping's device name is never one, and a saved device name is not
restored. A path counts as the disk's own node's only when the row reporting
it names that node, or names none under an own parent, through one presenting-
node resolution shared by disk, nested and CLI rows; owner fields that disagree
admit no path, and an I/O fence ID does not name the presenting node. Which host
a read goes to is not covered here.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.config import (
    EnclosureProfileConfig,
    HANodeConfig,
    LayoutConfig,
    PathConfig,
    Settings,
    SystemConfig,
    TrueNASConfig,
)
from app.models.domain import ManualMapping, SlotView, SmartSummaryView, StorageViewRuntimeView
from app.services.inventory import InventoryService, _ManualOnlyStorageViewSlots, _SmartIdentityConflict
from app.services.parsers import ParsedSSHData
from app.services.profile_registry import ProfileRegistry
from app.services.slot_detail_store import SlotDetailStore
from app.services.ssh_probe import SSHCommandResult
from app.services.truenas_ws import TrueNASRawData


class _NoMappings:
    def load_lookup_snapshot(self):
        return {}

    def get_mapping(self, *args, **kwargs):
        return None

    def has_legacy_only_mapping(self, *args, **kwargs):
        return False


def _service(platform: str = "quantastor") -> InventoryService:
    profile = EnclosureProfileConfig(
        id="synthetic-2-bay", label="Synthetic bays", rows=1, columns=2, slot_layout=[[0, 1]],
    )
    system = SystemConfig(
        id="synthetic-qs",
        label="Synthetic QuantaStor",
        truenas=TrueNASConfig(platform=platform),
        default_profile_id=profile.id,
    )
    settings = Settings(
        systems=[system],
        profiles=[profile],
        layout=LayoutConfig(slot_count=2, rows=1, columns=2, api_slot_number_base=0),
        # Never read: nothing in these tests touches a store or a config file.
        config_file="/nonexistent/synthetic.yaml",
        paths=PathConfig(**{name: f"/nonexistent/{name}" for name in PathConfig.model_fields}),
    )
    return InventoryService(settings, system, None, None, None, _NoMappings(), ProfileRegistry(settings))


def _summary(service: InventoryService, disk_raw: dict, **slot_fields):
    slot = SlotView(
        slot=0, slot_label="00", row_index=0, column_index=0, present=True,
        raw_status={"disk_raw": disk_raw}, **slot_fields,
    )
    return service._build_quantastor_smart_summary(slot)


DISK_A = {
    "id": "disk-a", "storageSystemId": "node-a", "enclosureId": "shelf-a", "devicePath": "/dev/sda",
    "serialNumber": "SANITIZED-QS-A", "slot": 0, "healthStatus": "ONLINE",
}
POOL = {"id": "pool-a", "name": "SHARED-POOL", "storageSystemId": "node-a"}
# Node B reports the same physical disk, admitted through its stable ID, at
# its own local path.
PEER_ROW = {
    "id": "member-peer", "physicalDiskId": "disk-a", "physicalDiskSerialNumber": "SANITIZED-QS-A",
    "storageSystemId": "node-b", "storagePoolId": "pool-a", "devicePath": "/dev/sdq", "slot": 0,
    "physicalDiskObj": {"id": "disk-a", "devicePath": "/dev/sdq", "storageSystemId": "node-b"},
}
TWO_NODES = ({"id": "node-a"}, {"id": "node-b"})


def _raw(*, disks, pools=(), pool_devices=(), systems=TWO_NODES, hw_disks=()) -> TrueNASRawData:
    return TrueNASRawData(
        enclosures=[], disks=list(disks), pools=list(pools), pool_devices=list(pool_devices),
        systems=list(systems), disk_temperatures={}, smart_test_results=[], hw_disks=list(hw_disks),
    )


READABLE = {"smartHealthTest": "PASSED", "powerOnHours": 100}

# Source key -> published summary field, for every unsigned measurement.
UNSIGNED_FIELDS = {
    "logicalBlockSize": "logical_block_size",
    "physicalBlockSize": "physical_block_size",
    "rotationRate": "rotation_rate_rpm",
    "ssdLifeLeft": "endurance_remaining_percent",
    "mediumErrors": "media_errors",
    "predictiveErrors": "predictive_errors",
    "errCountNonMedium": "non_medium_errors",
    "errCountUncorrectedRead": "uncorrected_read_errors",
    "errCountUncorrectedWrite": "uncorrected_write_errors",
    "bytesRead": "bytes_read",
    "bytesWritten": "bytes_written",
}


class QuantastorSmartIdentityTests(unittest.TestCase):
    def test_inventory_and_smart_use_the_same_disk_identity(self) -> None:
        wwn = "5a" * 8
        scsi = "3" + wwn
        for ids, expected in (
            ({"scsiId": scsi, "wwn": "N/A"}, scsi),
            ({"scsiId": scsi}, scsi),
            ({"scsiId": scsi, "wwn": wwn}, wwn),
            ({"scsiId": "none", "wwn": wwn}, wwn),
            ({"scsiId": "NA", "wwn": wwn}, wwn),
            ({"scsiId": scsi, "wwn": "5b" * 8}, scsi),
            ({"scsiId": "unknown", "wwn": wwn}, wwn),
            ({"scsiId": "0", "wwn": wwn}, wwn),
        ):
            with self.subTest(ids=ids), tempfile.TemporaryDirectory() as tmp:
                service = _service()
                service.system.ssh.enabled = False
                service.slot_detail_store = SlotDetailStore(str(Path(tmp) / "details.json"))
                raw = _raw(disks=[{**DISK_A, **READABLE, **ids}])
                slots, *_ = service._correlate_quantastor(raw, [], "node-a", ParsedSSHData())
                bay = slots[0]
                api = asyncio.run(service._get_slot_smart_summary_for_slot_view(bay))
                self.assertEqual(api.power_on_hours, 100)
                self.assertEqual(bay.logical_unit_id, expected)
                self.assertEqual(api.logical_unit_id, expected)
                service._parse_smart_payload_for_slot(bay, json.dumps({"logical_unit_id": "0x" + wwn}))
                with self.assertRaises(_SmartIdentityConflict):
                    service._parse_smart_payload_for_slot(bay, json.dumps({"logical_unit_id": "0x" + "5b" * 8}))

    def test_scale_sata_lun_must_match_the_ata_wwn(self) -> None:
        service = _service("scale")
        wwn = {"naa": 5, "oui": 0x00ABCD, "id": 0x123456780}
        lun = f"5{wwn['oui']:06x}{wwn['id']:09x}"
        payload = json.dumps({"device": {"protocol": "ATA"}, "wwn": wwn})
        ssh = ParsedSSHData()
        disk = service._build_disk_records([{"name": "sda", "lunid": lun, "bus": "SATA"}], ssh, {}, {})[0]
        bay = service._build_slot_view(0, 0, 0, {}, {}, disk, None, ssh, {}, set())
        self.assertEqual(bay.logical_unit_id, lun)
        service._parse_smart_payload_for_slot(bay, payload)
        bay.logical_unit_id = "synthetic-hba-lun"
        with self.assertRaises(_SmartIdentityConflict):
            service._parse_smart_payload_for_slot(bay, payload)

    def test_unusable_slot_lun_does_not_contradict_a_valid_reading(self) -> None:
        service = _service()
        for value in ("N/A", "unknown", "none", "NA", "0", "0-0", "0" * 16):
            with self.subTest(expected=value):
                bay = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, logical_unit_id=value)
                service._merge_smart_summary(bay, SmartSummaryView(logical_unit_id="5a" * 8))
                service._merge_smart_summary(bay, SmartSummaryView(logical_unit_id="0x0"))

    def test_opaque_lun_still_guards_against_another_disk(self) -> None:
        service = _service("esxi")
        for value in ("mpx.vmhba0:C0:T0:L0", "t10.ATA   SYNTHETIC", "50:00:ab:cd:12:34:56:78", "xyz"):
            with self.subTest(expected=value):
                bay = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, logical_unit_id=value)
                service._merge_smart_summary(bay, SmartSummaryView(logical_unit_id=f" {value.upper()} "))
                with self.assertRaises(_SmartIdentityConflict):
                    service._parse_smart_payload_for_slot(bay, json.dumps({"logical_unit_id": "0x" + "5a" * 8}))
                with self.assertRaises(_SmartIdentityConflict):
                    service._merge_smart_summary(bay, SmartSummaryView(logical_unit_id="mpx.vmhba0:C0:T1:L0"))

    def test_persistent_id_replaces_only_nonempty_placeholders(self) -> None:
        service = _service()
        scsi = "3" + "5a" * 8
        opaque = "50:00:ab:cd:12:34:56:78"
        for fields, persistent_id, lun in (
            ({"wwn": "", "scsiId": ""}, "/dev/sda", None),
            ({"wwn": None, "scsiId": None}, "/dev/sda", None),
            ({"wwn": "N/A", "scsiId": scsi}, scsi, scsi),
            ({"wwn": "N/A", "scsiId": scsi, "devicePath": None}, scsi, scsi),
            ({"wwn": "N/A", "scsiId": scsi, "devicePath": "/dev/sdb"}, scsi, scsi),
            ({"wwn": "N/A", "scsiId": scsi, "devicePath": f"/dev/disk/by-id/scsi-{scsi}"}, f"scsi-{scsi}", scsi),
            ({"eui64": "unknown", "scsiId": scsi}, scsi, scsi),
            ({"wwn": f" {opaque} ", "scsiId": "t10.ATA   SYNTHETIC"}, opaque, opaque),
            ({"wwn": "N/A", "scsiId": "x" * 256}, "x" * 256, "x" * 256),
        ):
            with self.subTest(fields=fields):
                raw = _raw(disks=[{**DISK_A, **fields}])
                bays, *_ = service._correlate_quantastor(raw, [], "node-a", ParsedSSHData())
                self.assertEqual((bays[0].gptid, bays[0].logical_unit_id), (persistent_id, lun))

    def test_serialless_disks_do_not_share_a_placeholder_identity(self) -> None:
        service = _service()
        identities = set()
        # Different occupants can reuse both the bay and the device path.
        for disk_id in ("disk-a", "disk-b"):
            disk = dict(DISK_A, id=disk_id, serialNumber=None, wwn="N/A", scsiId="0-0")
            bays, *_ = service._correlate_quantastor(_raw(disks=[disk]), [], "node-a", ParsedSSHData())
            bay = bays[0]
            self.assertTrue(bay.present)
            self.assertIsNone(bay.logical_unit_id)
            self.assertIsNone(service._build_quantastor_smart_summary(bay).logical_unit_id)
            identities.add(service._smart_disk_identity(bay))
        self.assertEqual(len(identities), 2)


class QuantastorNegativeUnsignedReadingTests(unittest.TestCase):
    """#1299."""

    def test_negative_unsigned_values_are_not_read(self) -> None:
        service = _service()
        for negative in (-1, -1.0, "-1", "-4,096"):
            with self.subTest(value=negative):
                summary = _summary(service, {**READABLE, **{key: negative for key in UNSIGNED_FIELDS}})
                for field_name in UNSIGNED_FIELDS.values():
                    self.assertIsNone(getattr(summary, field_name), field_name)
                    self.assertIn(field_name, summary.unread_fields)
                self.assertIsNone(summary.annualized_bytes_read)
                self.assertIsNone(summary.annualized_bytes_written)
                # The readable lifetime is untouched by the refusals.
                self.assertEqual(summary.power_on_hours, 100)
                self.assertNotIn("power_on_hours", summary.unread_fields)

    def test_each_negative_field_is_refused_on_its_own(self) -> None:
        service = _service()
        for key, field_name in UNSIGNED_FIELDS.items():
            with self.subTest(key=key):
                summary = _summary(service, {**READABLE, key: -1})
                self.assertIsNone(getattr(summary, field_name))
                self.assertEqual(summary.unread_fields, [field_name])

    def test_negative_block_size_does_not_fall_back_to_the_same_negative_slot_value(self) -> None:
        # The disk record reads the same raw field into the slot; a refused raw
        # value must not come back through that fallback.
        service = _service()
        record = service._build_quantastor_disk_records(
            _raw(disks=[{**DISK_A, "logicalBlockSize": -1, "physicalBlockSize": "-512"}]), "node-a",
        )[0]
        self.assertIsNone(record.logical_block_size)
        self.assertIsNone(record.physical_block_size)

    def test_refused_rotation_rate_on_an_ssd_stays_not_read(self) -> None:
        # Behaviour choice: a reported negative rate is refused, not replaced by
        # the solid-state default of zero.
        summary = _summary(_service(), {**READABLE, "rotationRate": -1, "isSsd": True})
        self.assertIsNone(summary.rotation_rate_rpm)
        self.assertIn("rotation_rate_rpm", summary.unread_fields)

    def test_zeroes_and_positive_values_stay_measurements(self) -> None:
        service = _service()
        zeros = {key: 0 for key in UNSIGNED_FIELDS if "BlockSize" not in key}
        summary = _summary(service, {**READABLE, **zeros, "logicalBlockSize": 512, "physicalBlockSize": "4096"})
        for key, field_name in UNSIGNED_FIELDS.items():
            if "BlockSize" in key:
                continue
            self.assertEqual(getattr(summary, field_name), 0, field_name)
        self.assertEqual(summary.logical_block_size, 512)
        self.assertEqual(summary.physical_block_size, 4096)
        self.assertEqual(summary.unread_fields, [])
        self.assertEqual(summary.annualized_bytes_read, 0)

    def test_negative_celsius_stays_a_reading(self) -> None:
        summary = _summary(_service(), {**READABLE, "temperature": -5})
        self.assertEqual(summary.temperature_c, -5)
        self.assertEqual(summary.unread_fields, [])

    def test_slot_fallback_still_supplies_a_refused_block_size(self) -> None:
        # Another source's real reading for the bay still wins over "not read".
        summary = _summary(_service(), {**READABLE, "logicalBlockSize": -1}, logical_block_size=512)
        self.assertEqual(summary.logical_block_size, 512)
        self.assertNotIn("logical_block_size", summary.unread_fields)


class QuantastorFractionalNegativeLifetimeTests(unittest.TestCase):
    """#1300."""

    def test_fractional_negative_power_on_is_not_a_zero_lifetime(self) -> None:
        service = _service()
        for key, value in itertools.product(("powerOnHours", "powerOnTimeHours", "powerOnTime"), (-0.5, "-0.5")):
            with self.subTest(key=key, value=value):
                summary = _summary(service, {"smartHealthTest": "PASSED", key: value})
                self.assertIsNone(summary.power_on_hours)
                self.assertIsNone(summary.power_on_days)
                self.assertEqual(summary.unread_fields, ["power_on_days", "power_on_hours"])

    def test_real_zero_and_positive_lifetimes_and_minus_one_are_unchanged(self) -> None:
        service = _service()
        for key in ("powerOnHours", "powerOnTimeHours", "powerOnTime"):
            with self.subTest(key=key):
                zero = _summary(service, {"smartHealthTest": "PASSED", key: 0})
                self.assertEqual((zero.power_on_hours, zero.power_on_days, zero.unread_fields), (0, 0, []))
                hours = _summary(service, {"smartHealthTest": "PASSED", key: "48"})
                self.assertEqual((hours.power_on_hours, hours.power_on_days, hours.unread_fields), (48, 2, []))
                refused = _summary(service, {"smartHealthTest": "PASSED", key: -1})
                self.assertIsNone(refused.power_on_hours)
                self.assertEqual(refused.unread_fields, ["power_on_days", "power_on_hours"])

    def test_fractional_negative_lifetime_alone_keeps_its_not_read_marker(self) -> None:
        summary = _summary(_service(), {"powerOnHours": "-0.5"})
        self.assertIsNone(summary.power_on_hours)
        self.assertEqual(summary.unread_fields, ["power_on_days", "power_on_hours"])


class QuantastorPeerSmartPathTests(unittest.TestCase):
    """#1318."""

    def test_peer_row_admitted_by_stable_identity_adds_no_smart_path(self) -> None:
        service = _service()
        own_row = {**PEER_ROW, "id": "member-own", "storageSystemId": "node-a", "devicePath": "/dev/sda",
                   "physicalDiskObj": {"id": "disk-a", "devicePath": "/dev/sda", "storageSystemId": "node-a"}}
        for rows in ([PEER_ROW], [PEER_ROW, own_row], [own_row, PEER_ROW]):
            with self.subTest(rows=[row["id"] for row in rows]):
                record = service._build_quantastor_disk_records(
                    _raw(disks=[DISK_A], pools=[POOL], pool_devices=rows), "node-a",
                )[0]
                # The peer row is still admitted for placement.
                self.assertEqual(record.slot, 0)
                self.assertIn("quantastor_pool_device", record.raw)
                self.assertEqual(record.smart_devices, ["sda"])

    def test_peer_row_in_either_disk_order_adds_no_smart_path(self) -> None:
        service = _service()
        disk_b = {**DISK_A, "id": "disk-b", "storageSystemId": "node-b", "devicePath": "/dev/sda",
                  "serialNumber": "SANITIZED-QS-B", "slot": 1}
        for order in (1, -1):
            with self.subTest(order=order):
                records = service._build_quantastor_disk_records(
                    _raw(disks=[DISK_A, disk_b][::order], pools=[POOL], pool_devices=[PEER_ROW]), "node-a",
                )
                self.assertEqual([(record.serial, record.smart_devices) for record in records],
                                 [("SANITIZED-QS-A", ["sda"])])

    def test_peer_hardware_row_adds_no_smart_path(self) -> None:
        # The same rule for the hardware-disk row admitted by serial.
        service = _service()
        disk = {key: value for key, value in DISK_A.items() if key != "devicePath"}
        disk["name"] = "disk-a"
        peer_hw = {"id": "hw-peer", "serialNum": "SANITIZED-QS-A", "storageSystemId": "node-b",
                   "enclosureId": "shelf-a", "slot": 0, "devicePath": "/dev/sdq"}
        record = service._build_quantastor_disk_records(
            _raw(disks=[disk], hw_disks=[peer_hw]), "node-a",
        )[0]
        self.assertNotIn("sdq", record.smart_devices)
        self.assertNotIn("/dev/sdq", record.smart_devices)

    def test_own_node_rows_still_contribute_their_paths(self) -> None:
        service = _service()
        disk = {key: value for key, value in DISK_A.items() if key != "devicePath"}
        own_row = {**PEER_ROW, "storageSystemId": "node-a", "devicePath": "/dev/disk/by-id/scsi-SANITIZED",
                   "physicalDiskObj": {"devicePath": "/dev/sdc"}}
        own_hw = {"id": "hw-own", "serialNum": "SANITIZED-QS-A", "storageSystemId": "node-a",
                  "enclosureId": "shelf-a", "slot": 0, "devicePath": "/dev/sdd"}
        record = service._build_quantastor_disk_records(
            _raw(disks=[disk], pools=[POOL], pool_devices=[own_row], hw_disks=[own_hw]), "node-a",
        )[0]
        self.assertEqual(record.smart_devices, ["disk/by-id/scsi-SANITIZED", "sdd", "sdc"])

    def test_single_node_rows_without_an_owner_still_contribute_their_paths(self) -> None:
        service = _service()
        disk = {key: value for key, value in DISK_A.items() if key not in ("devicePath", "storageSystemId")}
        row = {key: value for key, value in PEER_ROW.items() if key not in ("storageSystemId", "physicalDiskObj")}
        record = service._build_quantastor_disk_records(
            _raw(disks=[disk], pools=[POOL], pool_devices=[row], systems=({"id": "node-a"},)), "node-a",
        )[0]
        self.assertEqual(record.smart_devices, ["sdq"])


def _slot_from_record(record, **overrides) -> SlotView:
    fields = {
        "slot": 0, "slot_label": "00", "row_index": 0, "column_index": 0, "present": True,
        "serial": record.serial, "device_name": record.device_name, "enclosure_id": "shelf-a",
        "logical_block_size": record.logical_block_size, "physical_block_size": record.physical_block_size,
        "raw_status": {"disk_raw": record.raw}, "smart_device_names": list(record.smart_devices),
    }
    fields.update(overrides)
    return SlotView(**fields)


# The key an earlier version of this fix wrote beside saved QuantaStor SMART
# paths. It is no longer written and is ignored when an old file has it.
SMART_NODE_KEY = "quantastor_smart_device_node"
# Node B's hardware row for DISK_A, matched by serial. Merging it fills
# ``storageSystemId=node-b`` into a node-A disk that names its node otherwise.
PEER_HW = {"id": "hw-peer", "serialNum": "SANITIZED-QS-A", "storageSystemId": "node-b",
           "enclosureId": "shelf-a", "slot": 0, "devicePath": "/dev/sdq"}


class QuantastorSavedSlotDetailTests(unittest.TestCase):
    """Saved slot details must not bring a refused value back (#1299, #1318).

    Each test saves an entry, reloads it through a new service and store, and
    reads the consumer after the backfill, as a restart after an upgrade does.
    QuantaStor SMART paths come only from the current poll's own-node data; a
    saved path list is never restored for QuantaStor.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = str(Path(self._tmp.name) / "slot_details.json")

    def _save(self, slot: SlotView, summary: SmartSummaryView | None, *, legacy: bool,
              platform: str = "quantastor", smart_node: str | None = None) -> dict:
        service = _service(platform)
        service.slot_detail_store = SlotDetailStore(self.path)
        entry = service._build_slot_detail_entry(slot, smart_summary=summary, loaded_entries={})
        if entry is None:
            self.fail("the writer saved nothing")
        if legacy:
            # The earlier writer wrote the same fields and no node.
            entry.slot_fields.pop(SMART_NODE_KEY, None)
        if smart_node is not None:
            # As the earlier version of this fix wrote it.
            entry.slot_fields[SMART_NODE_KEY] = smart_node
        service.slot_detail_store.save_entries([entry])
        return dict(entry.slot_fields)

    def _reload(self, raw: TrueNASRawData) -> tuple[InventoryService, SlotView]:
        service = _service()
        service.slot_detail_store = SlotDetailStore(self.path)
        slot = _slot_from_record(service._build_quantastor_disk_records(raw, "node-a")[0])
        service._apply_persisted_slot_details([slot])
        return service, slot

    def test_saved_placeholder_ids_require_independent_disk_identity(self) -> None:
        service = _service()
        raw = _raw(disks=[dict(DISK_A, wwn="N/A", scsiId="3" + "5a" * 8)])
        bays, *_ = service._correlate_quantastor(raw, [], "node-a", ParsedSSHData())
        bay = bays[0]
        old = bay.model_copy(update={"logical_unit_id": "N/A", "gptid": "N/A"})
        self._save(old, SmartSummaryView(available=True, logical_unit_id="N/A", power_on_hours=42), legacy=True)
        service.slot_detail_store = SlotDetailStore(self.path)
        for serial in (None, "SANITIZED-OTHER"):
            self.assertIsNone(service._build_persisted_smart_summary(bay.model_copy(update={"serial": serial})))
        saved = service._build_persisted_smart_summary(bay)
        if saved is None:
            self.fail("Matching serial lost the saved reading")
        self.assertEqual(saved.logical_unit_id, bay.logical_unit_id)
        self.assertEqual(saved.power_on_hours, 42)

    def _loader_reads(self, service: InventoryService, slot: SlotView) -> list[list[str]]:
        """The device lists the real QuantaStor loader hands to the SSH boundary.

        The hosts each call would go to are kept in ``self.loader_hosts`` as a
        record only; which host reads a path is not decided here.
        """
        service.system.ssh.enabled = True
        service.system.ssh.host = service.system.ssh.host or "node-a.invalid"
        key = service._smart_cache_key(slot)
        fetch = AsyncMock(return_value=(None, None))
        with patch.object(service, "_summary_needs_ssh_enrichment", return_value=True), \
                patch.object(service, "_fetch_smart_summary_over_ssh", fetch), \
                patch.object(service, "_store_smart_summary_cache", return_value=False):
            asyncio.run(service._load_uncached_smart_summary(
                slot, cache_key=key, candidates=list(key[4]),
                generation_token=service._smart_cache_generation_token(key), allow_stale_cache=False))
        self.loader_hosts = [call.kwargs.get("hosts") for call in fetch.await_args_list]
        return [list(call.args[0]) for call in fetch.await_args_list]

    def _save_node_b_path(self, *, smart_node: str | None) -> None:
        # Node B's own pool row gives this disk the path sdq on node B.
        disk = {key: value for key, value in DISK_A.items() if key != "devicePath"}
        disk["storageSystemId"] = "node-b"
        record = _service()._build_quantastor_disk_records(
            _raw(disks=[disk], pools=[POOL], pool_devices=[PEER_ROW]), "node-b",
        )[0]
        self.assertEqual(record.smart_devices, ["sdq"])
        saved = self._save(_slot_from_record(record), None, legacy=True, smart_node=smart_node)
        self.assertEqual(saved["smart_device_names"], ["sdq"])

    # A1 (#1318)
    def test_saved_peer_path_from_an_earlier_writer_is_not_a_candidate_after_reload(self) -> None:
        disk = {key: value for key, value in {**DISK_A, **READABLE}.items() if key != "devicePath"}
        raw = _raw(disks=[disk], pools=[POOL], pool_devices=[PEER_ROW])
        record = _service()._build_quantastor_disk_records(raw, "node-a")[0]
        self.assertEqual(record.smart_devices, [])
        # The earlier builder lent node-b's path, and its writer saved it.
        saved = self._save(_slot_from_record(record, smart_device_names=["sdq"]), None, legacy=True)
        self.assertEqual(saved["smart_device_names"], ["sdq"])

        service, slot = self._reload(raw)
        self.assertEqual(slot.smart_device_names, [])
        self.assertEqual(InventoryService._smart_candidate_devices(slot), [])
        self.assertEqual(self._loader_reads(service, slot), [])

    def test_peer_path_is_not_restored_when_hardware_names_the_peer_node(self) -> None:
        # The disk says node A through another owner key, or not at all; node
        # B's hardware row fills storageSystemId=node-b into the merged record.
        for owner_key in ("systemId", "controllerId", None):
            for smart_node in (None, "node-b"):
                with self.subTest(owner_key=owner_key, saved_node=smart_node):
                    self._save_node_b_path(smart_node=smart_node)
                    disk = {key: value for key, value in DISK_A.items()
                            if key not in ("devicePath", "storageSystemId")}
                    if owner_key:
                        disk[owner_key] = "node-a"
                    service, slot = self._reload(_raw(disks=[disk], hw_disks=[PEER_HW]))
                    self.assertEqual(slot.raw_status["disk_raw"].get("storageSystemId"), "node-b")
                    self.assertEqual(slot.smart_device_names, [])
                    self.assertEqual(InventoryService._smart_candidate_devices(slot), [])
                    self.assertEqual(self._loader_reads(service, slot), [])

    def test_saved_same_node_path_is_not_restored_when_the_poll_has_none(self) -> None:
        # No own-node path in the current poll: SMART for the disk is unread,
        # not read through the saved list, even one saved on this node.
        disk = {**DISK_A, **READABLE}
        own_row = {**PEER_ROW, "storageSystemId": "node-a", "devicePath": "/dev/sdc",
                   "physicalDiskObj": {"id": "disk-a", "devicePath": "/dev/sdc", "storageSystemId": "node-a"}}
        current = {key: value for key, value in disk.items() if key != "devicePath"}
        record = _service()._build_quantastor_disk_records(
            _raw(disks=[current], pools=[POOL], pool_devices=[own_row]), "node-a")[0]
        self.assertEqual(record.smart_devices, ["sdc"])
        saved = self._save(_slot_from_record(record), None, legacy=True, smart_node="node-a")
        self.assertEqual(saved["smart_device_names"], ["sdc"])

        service, slot = self._reload(_raw(disks=[current]))
        self.assertIsNone(slot.device_name)
        self.assertEqual(slot.smart_device_names, [])
        self.assertEqual(InventoryService._smart_candidate_devices(slot), [])
        self.assertEqual(self._loader_reads(service, slot), [])

    def test_current_own_node_path_is_still_the_candidate(self) -> None:
        # Control: the current poll reports the disk's own path; a saved peer
        # path and the peer hardware row add nothing to it.
        self._save_node_b_path(smart_node="node-b")
        disk = {key: value for key, value in DISK_A.items() if key != "storageSystemId"}
        disk["systemId"] = "node-a"
        service, slot = self._reload(_raw(disks=[disk], hw_disks=[PEER_HW]))
        self.assertEqual(slot.smart_device_names, ["sda"])
        self.assertEqual(InventoryService._smart_candidate_devices(slot), ["sda"])
        self.assertEqual(self._loader_reads(service, slot), [["sda"]])

    def test_other_platforms_still_restore_saved_paths(self) -> None:
        # Control: the rule is QuantaStor's; another platform's saved path
        # list still fills a poll that omits it.
        slot = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, present=True,
                        serial="SANITIZED-SCALE-A", smart_device_names=["sdq"])
        saved = self._save(slot, None, legacy=False, platform="scale")
        self.assertEqual(saved["smart_device_names"], ["sdq"])
        self.assertNotIn(SMART_NODE_KEY, saved)

        service = _service("scale")
        service.slot_detail_store = SlotDetailStore(self.path)
        current = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, present=True,
                           serial="SANITIZED-SCALE-A")
        service._apply_persisted_slot_details([current])
        self.assertEqual(current.smart_device_names, ["sdq"])
        self.assertEqual(InventoryService._smart_candidate_devices(current), ["sdq"])

    def test_a_file_with_the_earlier_node_key_still_loads(self) -> None:
        # An entry written by the earlier version of this fix: the key is
        # ignored, the other saved fields still fill the bay, and the next
        # write does not carry the key on.
        disk = {**DISK_A, **READABLE, "model": "SANITIZED-MODEL"}
        record = _service()._build_quantastor_disk_records(_raw(disks=[disk]), "node-a")[0]
        self._save(_slot_from_record(record, model="SANITIZED-MODEL"), None, legacy=False, smart_node="node-a")
        stored = json.loads(Path(self.path).read_text(encoding="utf-8"))
        self.assertIn(SMART_NODE_KEY, json.dumps(stored))

        current = {key: value for key, value in disk.items() if key != "devicePath"}
        service, slot = self._reload(_raw(disks=[current]))
        self.assertEqual(slot.model, "SANITIZED-MODEL")
        self.assertEqual(slot.smart_device_names, [])
        entry = service._build_slot_detail_entry(slot, smart_summary=None, loaded_entries={})
        if entry is None:
            self.fail("the writer saved nothing")
        self.assertNotIn(SMART_NODE_KEY, entry.slot_fields)
        fresh = _service()._build_slot_detail_entry(
            _slot_from_record(record), smart_summary=None, loaded_entries={})
        if fresh is None:
            self.fail("the writer saved nothing")
        self.assertEqual(fresh.slot_fields["smart_device_names"], ["sda"])
        self.assertNotIn(SMART_NODE_KEY, fresh.slot_fields)

    def _save_node_b_direct_name(self) -> None:
        # An ordinary node-B poll: the disk's own path is both its device name
        # and its SMART path, and the real writer saves both.
        disk = {**DISK_A, **READABLE, "storageSystemId": "node-b", "devicePath": "/dev/sdq"}
        record = _service()._build_quantastor_disk_records(_raw(disks=[disk]), "node-b")[0]
        saved = self._save(_slot_from_record(record), None, legacy=False)
        self.assertEqual((saved["device_name"], saved["smart_device_names"]), ("sdq", ["sdq"]))

    def test_saved_device_name_is_neither_restored_nor_read(self) -> None:
        # The current node-A poll reports no path for the disk. The saved
        # direct name came from node B; it is not shown and not read.
        for owner_key, peer_hardware in (
            ("storageSystemId", False), ("systemId", True), ("controllerId", True), (None, True),
        ):
            with self.subTest(owner_key=owner_key, peer_hardware=peer_hardware):
                self._save_node_b_direct_name()
                disk = {key: value for key, value in {**DISK_A, **READABLE}.items()
                        if key not in ("devicePath", "storageSystemId")}
                if owner_key:
                    disk[owner_key] = "node-a"
                service, slot = self._reload(_raw(disks=[disk], hw_disks=[PEER_HW] if peer_hardware else []))
                # The page's Device row is null (shown as n/a).
                self.assertIsNone(slot.device_name)
                self.assertNotIn("sdq", slot.search_text or "")
                self.assertEqual(slot.smart_device_names, [])
                self.assertEqual(service._smart_cache_key(slot)[4], ())
                self.assertEqual(self._loader_reads(service, slot), [])

    def test_current_own_node_direct_name_is_still_shown_and_read(self) -> None:
        # Control: a current own-node path is the device name and the target.
        self._save_node_b_direct_name()
        disk = {key: value for key, value in {**DISK_A, **READABLE}.items() if key != "storageSystemId"}
        disk["systemId"] = "node-a"
        service, slot = self._reload(_raw(disks=[disk], hw_disks=[PEER_HW]))
        self.assertEqual(slot.device_name, "sda")
        self.assertEqual(service._smart_cache_key(slot)[4], ("sda",))
        self.assertEqual(self._loader_reads(service, slot), [["sda"]])

    def test_current_pool_only_path_is_still_read_without_the_saved_name(self) -> None:
        # Control: a path the current poll reports only through the disk's own
        # pool row is still a target; the saved direct name is not added.
        self._save_node_b_direct_name()
        current = {key: value for key, value in {**DISK_A, **READABLE}.items() if key != "devicePath"}
        own_row = {**PEER_ROW, "storageSystemId": "node-a", "devicePath": "/dev/sdc",
                   "physicalDiskObj": {"id": "disk-a", "devicePath": "/dev/sdc", "storageSystemId": "node-a"}}
        service, slot = self._reload(_raw(disks=[current], pools=[POOL], pool_devices=[own_row]))
        self.assertIsNone(slot.device_name)
        self.assertEqual(slot.smart_device_names, ["sdc"])
        self.assertEqual(service._smart_cache_key(slot)[4], ("sdc",))
        self.assertEqual(self._loader_reads(service, slot), [["sdc"]])

    def test_other_platforms_still_restore_and_read_a_saved_device_name(self) -> None:
        # Control: another platform keeps both saved fields and reads both.
        slot = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, present=True,
                        serial="SANITIZED-SCALE-A", device_name="sdr", smart_device_names=["sdq"])
        saved = self._save(slot, None, legacy=False, platform="scale")
        self.assertEqual((saved["device_name"], saved["smart_device_names"]), ("sdr", ["sdq"]))

        service = _service("scale")
        service.slot_detail_store = SlotDetailStore(self.path)
        current = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, present=True,
                           serial="SANITIZED-SCALE-A")
        service._apply_persisted_slot_details([current])
        self.assertEqual((current.device_name, current.smart_device_names), ("sdr", ["sdq"]))
        self.assertEqual(service._smart_cache_key(current)[4], ("sdq", "sdr"))

    # A2 (#1299)
    def test_saved_negative_block_sizes_stay_not_read_after_reload(self) -> None:
        disk = {**DISK_A, **READABLE, "logicalBlockSize": -1, "physicalBlockSize": -512}
        raw = _raw(disks=[disk])
        record = _service()._build_quantastor_disk_records(raw, "node-a")[0]
        # The earlier record and summary published the negative sizes, and
        # its writer saved them in both halves of the entry.
        earlier = SmartSummaryView(available=True, logical_block_size=-1, physical_block_size=-512,
                                   rotation_rate_rpm=-1, power_on_hours=100, power_on_days=4)
        saved = self._save(_slot_from_record(record, logical_block_size=-1, physical_block_size=-512),
                           earlier, legacy=True)
        self.assertEqual((saved["logical_block_size"], saved["physical_block_size"]), (-1, -512))

        service, slot = self._reload(raw)
        self.assertIsNone(slot.logical_block_size)
        self.assertIsNone(slot.physical_block_size)
        summary = service._merge_smart_summary(slot, service._build_quantastor_smart_summary(slot))
        self.assertIsNone(summary.logical_block_size)
        self.assertIsNone(summary.physical_block_size)
        self.assertIn("logical_block_size", summary.unread_fields)
        self.assertIn("physical_block_size", summary.unread_fields)
        # The saved SMART half is not a reading of them either.
        persisted = service._build_persisted_smart_summary(slot)
        if persisted is None:
            self.fail("no saved SMART half was served")
        self.assertIsNone(persisted.logical_block_size)
        self.assertIsNone(persisted.physical_block_size)
        self.assertIsNone(persisted.rotation_rate_rpm)
        self.assertEqual(persisted.unread_fields, ["logical_block_size", "physical_block_size", "rotation_rate_rpm"])
        self.assertEqual(persisted.power_on_hours, 100)

    def test_saved_placeholder_ids_are_not_restored_by_a_serial_match(self) -> None:
        raw = _raw(disks=[dict(DISK_A, id=None, devicePath=None)])
        record = _service()._build_quantastor_disk_records(raw, "node-a")[0]
        old = _slot_from_record(record, logical_unit_id="N/A", gptid="N/A", model="SAVED-MODEL")
        self._save(old, None, legacy=True)
        _, bay = self._reload(raw)
        self.assertEqual(bay.model, "SAVED-MODEL")  # The serial admitted the saved row.
        self.assertIsNone(bay.logical_unit_id)
        self.assertIsNone(bay.gptid)

    def test_saved_wwn_matches_after_upgrade_with_equivalent_scsi_id(self) -> None:
        wwn = "0x" + "5A" * 8
        raw = _raw(disks=[{**DISK_A, "wwn": wwn, "scsiId": "3" + "5a" * 8}])
        service = _service()
        bays, *_ = service._correlate_quantastor(raw, [], "node-a", ParsedSSHData())
        # Earlier releases saved the WWN spelling even when scsiId was present.
        before = bays[0].model_copy(update={"logical_unit_id": wwn})
        self._save(before, SmartSummaryView(available=True, logical_unit_id=wwn, power_on_hours=123), legacy=True)
        service.slot_detail_store = SlotDetailStore(self.path)
        persisted = service._build_persisted_smart_summary(bays[0])
        if persisted is None:
            self.fail("the saved WWN no longer matches the same disk")
        self.assertEqual(persisted.power_on_hours, 123)

    def test_saved_non_negative_block_sizes_are_still_shown_after_reload(self) -> None:
        # Control: a real cached reading fills a poll that omits it.
        disk = {**DISK_A, **READABLE, "logicalBlockSize": 512, "physicalBlockSize": 4096}
        record = _service()._build_quantastor_disk_records(_raw(disks=[disk]), "node-a")[0]
        self._save(_slot_from_record(record), SmartSummaryView(
            available=True, logical_block_size=512, physical_block_size=4096), legacy=True)

        current = {key: value for key, value in disk.items() if "BlockSize" not in key}
        service, slot = self._reload(_raw(disks=[current]))
        self.assertEqual((slot.logical_block_size, slot.physical_block_size), (512, 4096))
        summary = service._merge_smart_summary(slot, service._build_quantastor_smart_summary(slot))
        self.assertEqual((summary.logical_block_size, summary.physical_block_size), (512, 4096))
        self.assertEqual(summary.unread_fields, [])
        persisted = service._build_persisted_smart_summary(slot)
        if persisted is None:
            self.fail("no saved SMART half was served")
        self.assertEqual((persisted.logical_block_size, persisted.physical_block_size), (512, 4096))

    def test_merge_does_not_copy_a_negative_slot_block_size(self) -> None:
        # The final merge holds the same rule whatever filled the slot.
        slot = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, present=True,
                        logical_block_size=-1, physical_block_size=-512)
        summary = SmartSummaryView(available=True, power_on_hours=1,
                                   unread_fields=["logical_block_size", "physical_block_size"])
        merged = InventoryService._merge_smart_summary(slot, summary)
        self.assertIsNone(merged.logical_block_size)
        self.assertIsNone(merged.physical_block_size)
        self.assertEqual(merged.unread_fields, ["logical_block_size", "physical_block_size"])
        slot.logical_block_size, slot.physical_block_size = 0, 4096
        merged = InventoryService._merge_smart_summary(slot, SmartSummaryView(available=True))
        self.assertEqual((merged.logical_block_size, merged.physical_block_size), (0, 4096))


class QuantastorManualMappingSmartTargetTests(unittest.TestCase):
    """A saved manual mapping names a bay; on QuantaStor it is not a SMART target."""

    def test_manual_only_bay_without_a_live_disk_forms_no_smart_read(self) -> None:
        service = _service()
        service.system.ssh.enabled = True
        service.system.ssh.host = "node-a.invalid"
        service.system.ssh.ha_nodes = [HANodeConfig(system_id="node-a", host="node-a.invalid"),
                                       HANodeConfig(system_id="node-b", host="node-b.invalid")]
        mapping = ManualMapping(system_id=service.system.id, slot=3, enclosure_id="node-a",
                                serial="SANITIZED-QS-A", device_name="sdq")
        runtime_slot = _ManualOnlyStorageViewSlots(mappings={3: mapping}, live_slots_by_key={}).runtime_slot(
            3, "03", None)
        view = StorageViewRuntimeView(id="manual-view", label="Manual view", kind="manual", template_id="generic",
                                      profile_pinned=True, slots=[runtime_slot])
        slot = service._build_slot_view_from_storage_view_runtime_slot(view, runtime_slot)
        # The saved mapping still labels the bay.
        self.assertEqual(slot.device_name, "sdq")
        key = service._smart_cache_key(slot)
        self.assertEqual(key[4], ())
        fetch = AsyncMock(return_value=(None, None))
        with patch.object(service, "_fetch_smart_summary_over_ssh", fetch), \
                patch.object(service, "_store_smart_summary_cache", return_value=False):
            asyncio.run(service._load_uncached_smart_summary(
                slot, cache_key=key, candidates=list(key[4]),
                generation_token=service._smart_cache_generation_token(key), allow_stale_cache=False))
        self.assertEqual(fetch.await_args_list, [])


class QuantastorPresentingNodePathTests(unittest.TestCase):
    """A path is admitted only from a row whose presenting node is the disk's own.

    One resolution for the disk row, a nested ``physicalDiskObj`` and a CLI
    row: ``storageSystemId``, ``systemId``, ``controllerId``. A foreign value in
    any of them is refused and never inherits an own parent; owner fields that
    disagree are unproven; an I/O fence ID is not the presenting node.
    """

    def _targets(self, disk, *, pool_devices=(), cli_disks=(), systems=TWO_NODES):
        service = _service()
        service.system.ssh.enabled = True
        service.system.ssh.host = "node-a.invalid"
        service.system.ssh.ha_nodes = [HANodeConfig(system_id="node-a", host="node-a.invalid")]
        raw = _raw(disks=[disk], pool_devices=pool_devices, systems=systems)
        raw.cli_disks = list(cli_disks)
        slot = next(s for s in service._correlate_quantastor(raw, [], "node-a", ParsedSSHData())[0] if s.slot == 0)
        service._annotate_quantastor_slot_context([slot], raw, "node-a", {})
        key = service._smart_cache_key(slot)
        commands: list[str] = []

        async def command(cmds, host=None, **kwargs):
            commands.extend(shlex.split(item)[-1] for item in cmds)
            return [SSHCommandResult(command=item, ok=False, exit_code=1, stdout="", stderr="not available")
                    for item in cmds]

        with patch.object(service, "_run_ssh_commands", side_effect=command):
            asyncio.run(service._get_slot_smart_summary_for_slot_view(slot))
        return list(slot.smart_device_names), list(key[4]), sorted(set(commands))

    def _assert_targets(self, expected, disk, **kwargs) -> None:
        names, key, commands = self._targets(disk, **kwargs)
        self.assertEqual(names, expected)
        self.assertEqual(key, expected)
        self.assertEqual(commands, ["/dev/" + name for name in expected])

    @staticmethod
    def _nested(child_owner: dict, parent_owner: dict | None = None) -> dict:
        parent = {key: value for key, value in PEER_ROW.items() if key != "storageSystemId"}
        return {**parent, **(parent_owner or {"storageSystemId": "node-a"}), "devicePath": None,
                "physicalDiskObj": {"id": "disk-a", **child_owner, "devicePath": "/dev/sdq"}}

    def test_nested_row_owned_by_a_peer_under_an_own_parent_is_not_read(self) -> None:
        disk = {**DISK_A, **READABLE, "devicePath": None}
        for field in ("storageSystemId", "systemId", "controllerId"):
            with self.subTest(field=field):
                self._assert_targets([], disk, pool_devices=[self._nested({field: "node-b"})])

    def test_nested_row_of_the_own_node_is_still_read(self) -> None:
        disk = {**DISK_A, **READABLE, "devicePath": None}
        for child in ({"storageSystemId": "node-a"}, {"systemId": "node-a"}, {"controllerId": "node-a"}, {}):
            with self.subTest(child=child):
                self._assert_targets(["sdq"], disk, pool_devices=[self._nested(child)])

    def test_parent_owned_by_a_peer_through_any_owner_field_lends_no_path(self) -> None:
        disk = {**DISK_A, **READABLE, "devicePath": None}
        for field in ("storageSystemId", "systemId", "controllerId"):
            with self.subTest(field=field):
                self._assert_targets([], disk, pool_devices=[self._nested({}, {field: "node-b"})])

    def test_cli_row_of_a_peer_is_not_read_when_the_fence_names_the_peer(self) -> None:
        disk = {**DISK_A, **READABLE, "storageSystemId": None, "controllerId": "node-a",
                "iofenceSystemId": "node-b", "devicePath": None}
        cli = {**DISK_A, **READABLE, "storageSystemId": "node-b", "devicePath": "/dev/sdq"}
        self._assert_targets([], disk, cli_disks=[cli])

    def test_fence_id_does_not_replace_the_disk_owner_for_an_own_cli_row(self) -> None:
        disk = {**DISK_A, **READABLE, "storageSystemId": None, "controllerId": "node-a",
                "iofenceSystemId": "node-b", "devicePath": None}
        cli = {**DISK_A, **READABLE, "storageSystemId": "node-a", "devicePath": "/dev/sdq"}
        self._assert_targets(["sdq"], disk, cli_disks=[cli])

    def test_cli_owner_controls(self) -> None:
        disk = {**DISK_A, **READABLE, "devicePath": None}
        for owner, expected in (("node-a", ["sdq"]), ("node-b", [])):
            with self.subTest(owner=owner):
                cli = {**DISK_A, **READABLE, "storageSystemId": owner, "devicePath": "/dev/sdq"}
                self._assert_targets(expected, disk, cli_disks=[cli])

    def test_conflicting_owner_fields_admit_no_path(self) -> None:
        conflict = {"storageSystemId": "node-a", "systemId": "node-b"}
        disk = {**DISK_A, **READABLE, "devicePath": None}
        with self.subTest(row="disk"):
            self._assert_targets([], {**DISK_A, **READABLE, "controllerId": "node-b"})
        with self.subTest(row="nested"):
            self._assert_targets([], disk, pool_devices=[self._nested(
                {"storageSystemId": "node-a", "controllerId": "node-b"})])
        with self.subTest(row="parent"):
            self._assert_targets([], disk, pool_devices=[self._nested({}, conflict)])
        with self.subTest(row="cli"):
            cli = {**DISK_A, **READABLE, **conflict, "devicePath": "/dev/sdq"}
            self._assert_targets([], disk, cli_disks=[cli])

    def test_own_and_single_node_ownerless_rows_are_unchanged(self) -> None:
        with self.subTest(row="own disk"):
            self._assert_targets(["sda"], {**DISK_A, **READABLE})
        with self.subTest(row="own disk, owner by systemId"):
            disk = {key: value for key, value in DISK_A.items() if key != "storageSystemId"}
            self._assert_targets(["sda"], {**disk, **READABLE, "systemId": "node-a"})
        with self.subTest(row="ownerless, single node"):
            disk = {key: value for key, value in DISK_A.items() if key not in ("storageSystemId", "devicePath")}
            row = {key: value for key, value in PEER_ROW.items() if key not in ("storageSystemId", "physicalDiskObj")}
            self._assert_targets(["sdq"], {**disk, **READABLE}, pool_devices=[row], systems=({"id": "node-a"},))


if __name__ == "__main__":
    unittest.main()
