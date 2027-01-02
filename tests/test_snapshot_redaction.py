from __future__ import annotations

import asyncio
import io
import json
import re
import typing
import unittest
import zipfile
from dataclasses import asdict, fields
from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel

from app.config import Settings, SystemConfig, TrueNASConfig
from app.models.domain import (
    EnclosureOption,
    EnclosureProfileView,
    InventorySnapshot,
    SasFabricLink,
    SasFabricNode,
    SasFabricSnapshot,
    SmartSummaryView,
    SlotView,
    StorageViewBindingRequest,
    StorageViewRuntimePayload,
    StorageViewRuntimeSlot,
    StorageViewRuntimeView,
    SystemOption,
)
from app.route_support import templates
from app.services.profile_registry import ProfileRegistry
from app.services.snapshot_export import SnapshotExportService, collect_configured_hostnames
from app.services.snapshot_redaction import LAYOUT_FIELDS, SnapshotRedactor
from history_service.domain import MetricSample, SlotStateRecord, build_slot_events, isoformat_utc
from tests.test_snapshot_export import FakeHistoryBackend, build_request, build_snapshot

# The text fields of a snapshot, a saved view, a SMART summary and a History row that stay as they are.
# A new text field fails the test below. If it can hold a serial number, a disk ID, a host or a system, shelf or node
# name, see the *_NAMES lists in app/services/snapshot_redaction.py. If not, add it here.
FIELDS_THAT_STAY = {
    "EnclosureOption": "profile_id",
    "InventorySnapshot": "selected_system_platform warnings stale_notice",
    "InventorySummary": "enclosure_source",
    "MetricSample": "slot_label metric_name device_name model state persistent_id_label",
    "MultipathMember": "device_name state mode controller_label",
    "MultipathView": "name device_name mode state provider_state path_device_name alternate_path_device bus",
    "ObservedBayPaths": "source",
    "PlatformCapability": "label summary sources requirements",
    "SasPortView": "attached_type attached_reason negotiated_link_rate",
    "SlotStateRecord": (
        "slot_label state device_name model pool_name vdev_name health persistent_id_label topology_label multipath_device "
        "multipath_mode multipath_state multipath_primary_path multipath_alternate_path multipath_active_paths "
        "multipath_passive_paths multipath_failed_paths multipath_other_paths multipath_active_controllers "
        "multipath_passive_controllers multipath_failed_controllers metric_observations_json last_seen_at"
    ),
    "SlotView": (
        "slot_label device_name smart_device_names smart_device_type model size_human persistent_id_label pool_name vdev_name "
        "vdev_class topology_label health smart_test_overview last_smart_test_type last_smart_test_status transport_protocol sg_device scsi_hctl "
        "phy_identifier target_port_protocol led_backend led_reason ssh_ses_device mapping_source mapping_reason "
        "mapping_revision mapping_clear_revision notes maximum_link_rate"
    ),
    "SmartSummaryView": (
        "unavailable_since smart_health_status smart_health_words last_test_type last_test_status form_factor firmware_version "
        "protocol_version transport_protocol negotiated_link_rate maximum_link_rate smartctl_status_flags unread_fields message"
    ),
    "SourceStatus": "message",
    "StorageViewBindingRequest": "pool_names pcie_addresses device_names",
    "StorageViewRuntimePayload": "view_order default_selection",
    "StorageViewRuntimeSlot": (
        "slot_label state match_reasons placement_key device_name smart_device_names smart_device_type pool_name vdev_name "
        "vdev_class model bus size_human persistent_id_label health smart_test_overview last_smart_test_type last_smart_test_status description "
        "slot_size"
    ),
    "StorageViewRuntimeView": (
        "id label template_id profile_id profile_label eyebrow summary panel_title edge_label face_style face_variant latch_edge "
        "bay_size template_label notes warnings"
    ),
    "SystemOption": "platform",
}
# Copies and raw rows: they hold what other fields hold, and the test fills them by hand.
FIELDS_FILLED_BY_HAND = {
    "slot_layout", "layout_rows", "search_text", "led_notices", "operator_context", "raw_status", "platform_context",
    "ssh_ses_targets", "candidate_id", "disk_identity_key", "unplaced_drives", "layout_overrides", "render",
    "sata_phy_events",  # A counter name and digits only.
}

DISK_ID = re.compile(r"serial|gptid|lun|logical_unit|sas|wwn|wwid|naa|eui|guid|uuid|scsiId|vpd|transport|identifier$", re.IGNORECASE)


class SharedCopyTests(unittest.TestCase):
    """A finished redacted copy has no identifier of any field in it, in any spelling."""

    def mark(self, name: str) -> str:
        count = len(self.marks)
        text = f"5000C5{count:010x}" if name in {"logical_unit_id", "lunid", "sas_address"} else f"Mark{count:03d}x{count:03d}Zq"
        if DISK_ID.search(name):
            self.disks.append(text)
        self.marks[text] = name
        return text

    def fill(self, model: typing.Any, **given: typing.Any) -> typing.Any:
        """The model with a mark in every text field, and one of the marks so far in the fields that stay."""
        stays = FIELDS_THAT_STAY.get(model.__name__, "").split()
        annotations = ({name: field.annotation for name, field in model.model_fields.items()} if issubclass(model, BaseModel)
                       else {name: hint for name, hint in typing.get_type_hints(model).items() if name in {f.name for f in fields(model)}})
        self.assertLessEqual({*stays, *given}, set(annotations), model.__name__)
        values = dict(given)
        for name, annotation in annotations.items():
            child = None if name in given or name in FIELDS_FILLED_BY_HAND else self.value(annotation, name, name in stays)
            if child is not None:
                values[name] = child
        return model(**values)

    def value(self, annotation: typing.Any, name: str, stays: bool) -> typing.Any:
        if name in LAYOUT_FIELDS and name != "selected_profile":
            return None if annotation is not str and str not in typing.get_args(annotation) else "generic"
        origin, parts = typing.get_origin(annotation), typing.get_args(annotation)
        if annotation is str:
            if not stays:
                return self.mark(name)
            self.mentions += 1
            if self.mentions % 4 == 0:
                return f"see {list(self.marks)[self.mentions % len(self.marks)]}"
            known = self.disks[self.mentions % len(self.disks)]
            return (f"see {known},", f"a_{known.lower()}", f"({known.upper()})")[self.mentions % 3]
        if origin is list:
            child = self.value(parts[0], name, stays)
            return None if child is None else [child]
        if origin is dict:
            child = self.value(parts[1], name, stays)
            return None if child is None else {1 if parts[0] is int else "api": child}
        if origin is typing.Literal:
            return parts[0]
        if parts:
            return self.value(next(part for part in parts if part is not type(None)), name, stays)
        if annotation in (int, bool):
            return annotation(1)
        if isinstance(annotation, type) and issubclass(annotation, BaseModel) and not issubclass(annotation, Enum):
            return self.fill(annotation)
        return None

    def export(self, packaging: str, redact: bool = True) -> tuple[str, SlotView]:
        self.marks: dict[str, str] = {}
        self.disks: list[str] = []
        self.mentions = 0
        serial = self.mark("serial")
        first, second = self.mark("node"), self.mark("node")
        profile = EnclosureProfileView(id="own-layout", label="Own layout", rows=1, columns=1, slot_layout=[[0]])
        snapshot = self.fill(InventorySnapshot, slots=[self.fill(SlotView)], layout_rows=[[0]], selected_profile=profile)
        slot = snapshot.slots[0]
        slot.slot = 0
        snapshot.enclosures[0].slot_layout = [[0]]
        view = self.fill(StorageViewRuntimePayload)
        view.views[0].slot_layout = [[0]]
        view.views[0].slots[0].candidate_id = view.views[0].slots[0].serial
        view.views[0].unplaced_drives = [{"serial": self.mark("serial"), "device_name": "sda"}]
        slot.operator_context = {name: self.mark(name) for name in (
            "selected_view_label", "cluster_master_label", "presented_by_label", "pool_owner_label", "fence_owner_label",
            "pool_device_node_label")} | {"visible_on_labels": [self.mark("label")], "notes": [f"Pool is active on {second}."]}
        snapshot.platform_context = {
            "cluster_id": self.mark("id"), "cluster_node_ids": [first, second], "cluster_node_labels": [self.mark("a"), self.mark("b")],
            "peer_labels": [self.mark("label")], "master_system_id": second, "master_label": self.mark("label"),
            "bmc": {"system_serial": self.mark("serial"), "listed_drives": [{"slot_number": 1, "serial": self.mark("serial")}]},
            "details": {"sections": [{"entries": [
                {"label": label, "value": self.mark(label), "copyable": True} for label in ("Serial Number", "SAS Address", "WWN", "SCSI NAA")
            ]}]},
        }
        saved, reported = self.mark("serial"), self.mark("serial")
        slot.ssh_ses_targets = [{"ssh_host": self.mark("ssh_host"), "ses_device": "/dev/sg1"}]
        slot.raw_status = {
            "quantastor_ssh_hosts_by_system_id": {first: "192.0.2.17", second: self.mark("host")},
            "quantastor_reported_by_system_ids": [first, self.mark("id")],
            "disk_raw": {name: self.mark(name) for name in (
                "serialNumber", "serialNum", "scsiId", "wwid", "sasAddress", "vpd83Id", "storageSystemId", "hostname", "zfs_guid")},
            "bmc_serial": serial, "serial_hint": self.mark("serial"), "gptid_hint": self.mark("gptid"),
            "assignment_warning": f"Bay 1: saved assignment {saved}. Reported here: {reported}. The note was saved for {saved}.",
            "assignment_readings": {"serials": [reported]},
            "saved_assignment": {"serial": saved, "device_name": "sda", "gptid": f"gptid/{self.mark('gptid')}"},
        }
        new = self.fill(SlotStateRecord, present=True, identify_active=False)
        bay = ("system_id", "system_label", "enclosure_key", "enclosure_id", "enclosure_label")
        old = self.fill(SlotStateRecord, present=True, identify_active=True, **{name: getattr(new, name) for name in bay})
        sample = self.fill(MetricSample, observed_at=isoformat_utc(), value_real=None)
        events = [asdict(event) for event in build_slot_events(old, new, isoformat_utc())]
        self.assertEqual(len(events), 4)
        # A name is written in one way. A serial number or disk ID also stands in lower and upper case, as the key of a
        # raw row, and with what other tools write around it.
        slot.raw_status["names"] = [f"{text}: read" for text in self.marks]
        for text in self.disks:
            slot.raw_status[f"note {text}"] = [f"was {text}", f"now ({text.lower()})", f"{text.upper()}: read"]
            slot.raw_status[text.lower()] = 1
            if text.startswith("5000C5"):
                slot.raw_status[f"note {text}"] += [f"wwn-0x{text.lower()}", f"scsi-3{text}", f"naa.{text}"]
        slot.search_text = " ".join(self.marks).lower()

        smart = {"0": self.fill(SmartSummaryView).model_dump(mode="json")}
        return self.finish(snapshot, packaging, [asdict(sample) | {"value": 30}], events, redact, smart, view), slot

    @staticmethod
    def finish(snapshot: InventorySnapshot, packaging: str, samples: list[typing.Any] | None = None,
               events: list[dict[str, typing.Any]] | None = None, redact: bool = True, smart: typing.Any = None,
               view: StorageViewRuntimePayload | None = None) -> str:
        """The file name and everything in the finished file."""
        class Backend(FakeHistoryBackend):
            async def get_slot_history(self, *args: typing.Any) -> dict[str, object]:
                payload = await super().get_slot_history(*args)
                if samples:
                    payload["metrics"]["temperature_c"] = samples  # type: ignore[index]
                return payload | {"events": events or []}

        copy = asyncio.run(SnapshotExportService(Settings(), Backend(), templates).build_enclosure_snapshot_export(  # type: ignore[arg-type]
            request=build_request(), snapshot=snapshot, smart_summary_cache=smart, storage_view_runtime=view,
            selected_slot=0, history_window_hours=24, io_chart_mode="total", redact_sensitive=redact, packaging=packaging))
        text = copy.filename
        if packaging == "zip":
            with zipfile.ZipFile(io.BytesIO(copy.content)) as archive:
                for name in archive.namelist():
                    text += name + archive.read(name).decode()
        else:
            text += copy.content.decode()
        return text

    def left(self, text: str) -> dict[str, str]:
        text = text.lower()
        return {mark: name for mark, name in self.marks.items() if mark.lower() in text}

    def test_no_identifier_is_left_in_a_redacted_copy(self) -> None:
        for packaging in ("html", "zip"):
            with self.subTest(packaging):
                text, slot = self.export(packaging)
                self.assertEqual(self.left(text), {})
                found = re.search(r'"search_text": "([^"]+)"', text)
                assert found is not None and slot.serial is not None
                self.assertIn(f"...{slot.serial[-4:].lower()}", found[1])  # The visible ending still finds the bay.
        # The same search finds every mark in a copy that keeps them.
        text, _ = self.export("html", redact=False)
        self.assertEqual(self.left(text), self.marks)

    def test_the_spellings_of_each_platform(self) -> None:
        wwn, sas0, sas1, other, naa, eui, lun, gone, vmfs = (f"{start}{number * 7:0{size}x}" for number, (start, size) in enumerate((
            ("5000c500aa11", 4), ("5000c500aa22", 4), ("5000c500aa33", 4), ("5000c500cc44", 4), ("6000c29099887766554433", 10),
            ("002538890100", 4), ("5000c500dead", 4), ("5000c5001122", 4), ("5f1e8a3c9d8e7f6a1b2c", 12)), 1001))
        uuid = f"{'550e8400'}-{'e29b'}-{'41d4'}-{'a716'}-{7007:012x}"
        serial, card, single, retired = "SYNPD77553311", "SYNT10SER99887", "SYNONLYLUN88", "SYNOLD5566K45Z"
        snapshot = build_snapshot()
        slot = snapshot.slots[0]
        slot.serial, slot.logical_unit_id, slot.gptid, slot.model = serial, f"0x{wwn}", f"gptid/{uuid}", "SYN16000NM"
        encoded = f"    {retired}SYNTH".encode().hex()
        uids = [f"vml.0200000000{wwn}483732343041", f"vml.0200000000{other}4453543136", f"vml.0100000000{encoded}"]
        slot.smart_device_names = [f"naa.{wwn}", *uids]
        slot.raw_status = {
            "storcli_physical_drive": {"esxi_other_uids": ", ".join(uids), "storcli_physical_drive": {"detail": {
                "SN": serial, "WWN": wwn.upper(), "SAS Address(0)": f"0x{sas0}", "SAS Address(1)": f"0x{sas1}",
                "Inquiry Data": f"SYNTH   SYN16000NM002G   E004{serial}"}}},
            "disk_raw": {"serial_lunid": f"{single}_{lun}"}, "namespace_eui64": f"eui.{eui}"}
        slot.notes = (f"diskid/DISK-{serial}p2 diskid/DISK-{serial}s1 scsi-2{eui} {uuid.replace('-', '')} "
                      f"{wwn[0]} {wwn[1:7]} {wwn[7:]} {':'.join(re.findall('..', wwn))} {single} {lun}")
        snapshot.platform_context = {"details": {"sections": [{"title": "Local Device Context", "groups": [
            {"title": f"Local NVMe Disk (naa.{naa})", "entries": [{"label": "Device", "value": f"naa.{naa}"}]},
            {"title": f"Local ATA Disk (t10.ATA_____SYN8000NM0055________{card})", "entries": [
                {"label": "Device", "value": f"t10.ATA_____SYN8000NM0055________{card}"},
                {"label": "Mount Point", "value": f"/vmfs/volumes/{vmfs[:8]}-{vmfs[8:16]}-{vmfs[16:20]}-{vmfs[20:]}"}]}]}]}}
        changes = {"multipath_device": {"label": "Multipath Device", "previous": f"mpath-{gone}", "current": None}}
        events: list[dict[str, typing.Any]] = [
            {"event_type": "slot_multipath_changed", "previous_value": f"mpath-{gone} / DEGRADED / active da0 / failed da1",
             "current_value": "no multipath", "details_json": json.dumps(changes)},
            {"event_type": "slot_identity_changed", "previous_value": retired, "current_value": serial, "details_json": "{}"}]
        events = [event | {"observed_at": isoformat_utc()} for event in events]
        identifiers = (serial, card, single, retired, wwn, sas0, sas1, other, naa, eui, lun, gone, vmfs, uuid.replace("-", ""),
                       retired.encode().hex())
        for packaging in ("html", "zip"):
            for redact in (True, False):
                with self.subTest(packaging, redact=redact):
                    text = self.finish(snapshot, packaging, events=events, redact=redact)
                    # Also in groups, with or without separators.
                    plain = text.lower() + re.sub(r"(?<=[0-9a-f])[-: ](?=[0-9a-f])", "", text.lower())
                    self.assertEqual({value for value in identifiers if value.lower() in plain}, set() if redact else {*identifiers})
                    if redact:
                        for shown in ("...3311", "...9887", "...UN88", "...K45Z", "SYN16000NM", " / DEGRADED / active da0 / failed da1"):
                            self.assertIn(shown, text)

    def test_an_assignment_warning_names_no_disk_in_a_redacted_copy(self) -> None:
        """The real warnings of real shelves, through the real export."""
        from tests.test_bay_lights import BayLightTests

        shelf = BayLightTests()
        self.addCleanup(shelf.doCleanups)
        wwn, short, word = "5000c500" + "a1b2c3d4", "Q7X31", "SYNTHETICTEST"
        for platform, assigned, setup, secrets, said in (
            *(("core", {0: name}, dict(saved_as="device_name", ses="-B"), [secret], "This bay is shown as empty, but has a saved assignment.")
              for name, secret in ((f"/dev/disk/by-id/ata-SYNDISK_{word}", word), ("/dev/disk/by-id/ata-SYNDISK_704918265337", "704918265337"),
                                   ("/dev/disk/by-id/dm-name-70491", "70491"), (f"/dev/disk/by-id/usb-SYN_{short}-0:0", short),
                                   (f"/dev/disk/by-id/wwn-0x{wwn}", wwn), (f"vml.0200000000{wwn}535432303030", wwn), (f"diskid/DISK-{short}", short),
                                   (f"/dev/disk/by-path/pci-0000:03:00.0-sas-0x{wwn}-lun-0", wwn), (f"multipath/disk-{short}", short),
                                   (f"/dev/mapper/{word}", word), ("/dev/disk/by-uuid/70491-SYN", "70491"),
                                   ("/dev/disk/by-partuuid/0a1b2c3d-01", "0a1b2c3d"), ("gptid/0a1b2c3d-4e5f", "0a1b2c3d"),
                                   (f"{{serial_lunid}}{short}_{wwn}", short))),
            *((platform, {0: saved}, dict(saved_as=saved_as, serials={"A": secret}, **setup), [secret], "This bay reads another disk than the one assigned.")
              for secret in (short, word) for platform, saved_as, saved, setup in (
                  ("core", "device_name", "sdb", {}), ("scale", "gptid", "sdb", {}), ("core", "serial", "SER-B", dict(ses="A ")))),
            *(("core", {0: secret}, dict(saved_as=saved_as, ses="-B"), [secret], "This bay is shown as empty, but has a saved assignment.")
              for secret in (short, word) for saved_as in ("serial", "gptid")),
        ):
            slots = shelf.bays(platform, assigned, bmc=False, **setup)
            snapshot = build_snapshot()
            snapshot.slots, snapshot.warnings, snapshot.layout_rows = slots[:2], list(shelf.warnings), [[0, 1]]
            for packaging in ("html", "zip"):
                with self.subTest(platform=platform, assigned=assigned, secrets=secrets, packaging=packaging):
                    text = self.finish(snapshot, packaging)
                    self.assertEqual([secret for secret in secrets if secret.lower() in text.lower()], [])
                    self.assertGreaterEqual(text.count(f"Bay 00: {said}"), 2)  # On the page and in the details.
                    self.assertNotIn("The note was saved for", text)
                    full = self.finish(snapshot, packaging, redact=False)
                    self.assertTrue(all(secret.lower() in full.lower() for secret in secrets))

    def test_a_saved_device_name_hides_nothing_else(self) -> None:
        for name in ("/dev/disk/by-id/dm-name-nvme0n1", "nvme0n1", "/dev/nvme0n1", "sda", "da1"):
            snapshot = build_snapshot()
            kernel = name.rsplit("/", 1)[-1].removeprefix("dm-name-")
            snapshot.slots[0].device_name = kernel
            snapshot.slots[0].raw_status = {
                "assignment_warning": f"Bay 00: saved assignment {name}.", "saved_assignment": {"serial": None, "device_name": name, "gptid": None}}
            slot = SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot).slots[0]
            self.assertEqual(slot.device_name, kernel)
            self.assertEqual(slot.raw_status["saved_assignment"]["device_name"], "/dev...e0n1" if "by-id" in name else name)

    def test_a_storage_fabric_in_the_copy_is_masked_too(self) -> None:
        serial, wwn = "SYNFABRIC4417", f"{'5000c500'}{4417:08x}"
        fabric = SasFabricSnapshot(available=True, system_id="fabric-host-7", system_label="Fabric Host 7", nodes=[
            SasFabricNode(id=f"disk:{serial}", kind="disk", label=serial.lower(), raw={"serial": serial, "sas_address": wwn}),
            SasFabricNode(id=f"phy:{wwn}", kind="phy", label=f"0x{wwn.upper()}")],
            links=[SasFabricLink(id="a", source=f"disk:{serial}", target=f"phy:{wwn}", kind="sas")])
        for redact in (True, False):
            rendered = asyncio.run(SnapshotExportService(Settings(), FakeHistoryBackend(), templates).build_enclosure_snapshot_html(  # type: ignore[arg-type]
                request=build_request(), snapshot=build_snapshot(), sas_fabric=fabric, selected_slot=0, history_window_hours=None,
                io_chart_mode="total", redact_sensitive=redact))
            left = {text for text in (serial, wwn, "fabric-host-7", "fabric host 7") if text.lower() in rendered.html.lower()}
            self.assertEqual(len(left), 0 if redact else 4)
            if redact:
                self.assertIn('"source": "disk:...4417", "target": "phy:5000...1141"', rendered.html)

    def test_the_layout_never_changes(self) -> None:
        profiles = ProfileRegistry(Settings())
        for profile_id, name in (("supermicro-cse-946-top-60", "top-loader"), ("supermicro-cse-946-top-60", "cse-946"),
                                 ("supermicro-cse-946-top-60", "supermicro"), ("ubiquiti-unvr-pro-front-7", "unvr-pro"),
                                 ("supermicro-aoc-slg4-2h8m2", "supermicro-aoc-slg4-2h8m2")):
            for serial in ("SUPERMICRO", "TOBEFILLEDBYOEM", "DEFAULTSTRING", profile_id.upper(), "20260101"):
                with self.subTest(profile_id, name=name, serial=serial):
                    snapshot = build_snapshot()
                    snapshot.selected_profile = profile = profiles.get(profile_id)
                    assert profile is not None
                    snapshot.enclosures = [EnclosureOption(id=name, label=name, profile_id=profile_id)]
                    snapshot.selected_enclosure_id = snapshot.selected_enclosure_label = name
                    slot = snapshot.slots[0]
                    slot.serial, slot.enclosure_id, slot.enclosure_label, slot.notes = serial, name, name, f"in shelf {name}"
                    view = StorageViewRuntimePayload(views=[StorageViewRuntimeView(
                        id="card", label="Card", kind="nvme_carrier", template_id=name, profile_id=profile_id, face_style=name,
                        face_variant=name, latch_edge=name, bay_size=name, slot_layout=[[0]])])
                    for packaging in ("html", "zip"):
                        text = self.finish(snapshot, packaging, view=view)
                        drawn = json.JSONDecoder().raw_decode(text.split("    snapshot: ", 1)[1])[0]
                        shown = json.JSONDecoder().raw_decode(text.split("    storageViewsRuntime: ", 1)[1])[0]["views"][0]
                        self.assertEqual(drawn["selected_profile"], profile.model_dump(mode="json"))
                        self.assertEqual(drawn["enclosures"][0]["profile_id"], profile_id)
                        self.assertEqual([shown[field] for field in ("profile_id", "template_id", "face_style", "face_variant",
                                                                     "latch_edge", "bay_size")], [profile_id, *[name] * 5])
                        self.assertEqual(drawn["selected_enclosure_id"], "enc-01")
                        self.assertNotIn(f"in shelf {name}", drawn["slots"][0]["notes"])
                        self.assertEqual(drawn["slots"][0]["serial"], f"...{serial[-4:]}")

    def test_the_profile_of_an_unknown_shelf_names_no_shelf_or_system(self) -> None:
        shelf, label, system = f"ses0-{'50030480'}11223344", "Rack Two Shelf", "store-02.corp.example"
        snapshot = build_snapshot()
        snapshot.selected_system_id, snapshot.selected_system_label = "store-id-24", system
        snapshot.enclosures = [EnclosureOption(id=shelf, label=label, profile_id=f"runtime-{shelf}", slot_count=1)]
        snapshot.selected_enclosure_id, snapshot.selected_enclosure_label = shelf, label
        profile = ProfileRegistry(Settings()).get("supermicro-cse-946-top-60")
        assert profile is not None
        snapshot.selected_profile = profile.model_copy(update={
            "id": f"runtime-{shelf}", "label": label, "panel_title": label, "eyebrow": system, "summary": f"On {system} 192.0.2.55"})
        for packaging in ("html", "zip"):
            text = self.finish(snapshot, packaging)
            self.assertEqual([name for name in (shelf, label, system, "192.0.2.55") if name.lower() in text.lower()], [])
            drawn = json.JSONDecoder().raw_decode(text.split("    snapshot: ", 1)[1])[0]["selected_profile"]
            self.assertEqual((drawn["face_style"], drawn["eyebrow"]), (profile.face_style, "host-02"))

    def test_device_names_hide_short_serials_and_words_too(self) -> None:
        wwn = f"{'5000c500'}deadbeef"
        for serial in ("84920173", "2024051901", "S1A2B3C", "WD-ABCDEFGH", "ZFLQKMNP", "7654321", "54321"):
            with self.subTest(serial):
                snapshot = build_snapshot()
                slot = snapshot.slots[0]
                slot.serial, slot.device_name = serial, f"diskid/DISK-{serial}p2"
                slot.smart_device_names = [f"/dev/disk/by-id/ata-SYN8000_{serial}", f"t10.ATA_____SYN8000________{serial}"]
                slot.raw_status = {"serial_lunid": f"{serial}_{wwn}", "Inquiry Data": f"SYNTH SYN8000   E004{serial}"}
                slot.search_text = f"diskid/disk-{serial.lower()}p2"
                for packaging in ("html", "zip"):
                    drawn = json.JSONDecoder().raw_decode(self.finish(snapshot, packaging).split("    snapshot: ", 1)[1])[0]["slots"][0]
                    text = json.dumps(drawn).lower()
                    self.assertEqual([value for value in (serial.lower(), wwn) if value in text], [])
                    self.assertIn(serial[-4:].lower(), drawn["search_text"])
                    self.assertIn("SYN8000", drawn["smart_device_names"][0])

    def test_a_short_serial_breaks_no_other_id_and_other_letters_hide_nothing(self) -> None:
        snapshot = build_snapshot()
        slot = snapshot.slots[0]
        wwn = f"{'5000c500'}00001234"
        slot.serial, slot.logical_unit_id = "00001", f"0x{wwn}"
        slot.device_name = f"/dev/disk/by-id/scsi-3{wwn}"
        other = slot.model_copy(update={"slot": 1, "serial": "84920173", "logical_unit_id": None, "device_name": None,
                                        "notes": "Drive 42\u00b0C \u2014 diskid/DISK-84920173p2"})
        snapshot.slots = [slot, other]
        snapshot.warnings = ["diskid/DISK-SYN123456p1 is offline"]
        drawn_all = json.JSONDecoder().raw_decode(self.finish(snapshot, "html").split("    snapshot: ", 1)[1])[0]
        drawn = drawn_all["slots"]
        self.assertEqual(drawn_all["warnings"], ["diskid/DISK-...3456p1 is offline"])
        self.assertEqual(drawn[0]["device_name"], "/dev/disk/by-id/scsi-5000...1234")
        self.assertEqual(drawn[1]["notes"], "Drive 42\u00b0C \u2014 diskid/DISK-...0173p2")

    def test_short_serial_in_wrapped_id_and_events_is_hidden_in_device_names(self) -> None:
        for gptid, events in (
            ("{serial}S1234", [{"event_type": "slot_identity_changed", "previous_value": "S1234", "current_value": "S9999"}]),
            ("{serial}S1234", []),
            ("diskid/DISK-S1234p2", [{"event_type": "slot_identity_changed", "previous_value": "S1234", "current_value": "S9999"}]),
        ):
            with self.subTest(gptid=gptid, events=bool(events)):
                snapshot = build_snapshot()
                slot = snapshot.slots[0]
                slot.serial, slot.gptid, slot.device_name = None, gptid, "sda"
                slot.smart_device_names = ["/dev/disk/by-id/ata-SYN8000_S1234"]
                redacted = SnapshotRedactor(snapshot, {"0": {"events": events}}, {}).redact_snapshot(snapshot)
                self.assertEqual(redacted.slots[0].smart_device_names, ["/dev/disk/by-id/ata-SYN8000_...1234"])

    def test_health_state_model_and_sentences_stay(self) -> None:
        for serial in ("DEGRADED", "CRITICAL", "HEALTHY", "ONLINE", "SUPERMICRO", "FIRMWARE", "12345", "1234567", "SYN16000NM001G-2KK103"):
            with self.subTest(serial):
                snapshot = build_snapshot()
                slot = snapshot.slots[0]
                slot.serial, slot.model, slot.health = serial, "SYN16000NM001G-2KK103", serial
                slot.notes = f"The {serial.lower()} disk {serial} of SUPERMICRO is healthy, 12345 hours, firmware is critical"
                snapshot.warnings = [f"Pool tank is {serial}.", "SMART: 1234567 LBAs, DEGRADED"]
                snapshot.selected_system_id = snapshot.selected_system_label = "core"
                snapshot.selected_system_platform = "core"
                for packaging in ("html", "zip"):
                    drawn = json.JSONDecoder().raw_decode(self.finish(snapshot, packaging).split("    snapshot: ", 1)[1])[0]
                    bay = drawn["slots"][0]
                    self.assertEqual((bay["health"], bay["model"], bay["notes"], bay["state"]),
                                     (serial, slot.model, slot.notes, slot.state.value))
                    self.assertEqual(drawn["warnings"], snapshot.warnings)
                    self.assertEqual((bay["serial"], drawn["selected_system_platform"]), (f"...{serial[-4:]}", "core"))

    def test_words_and_parts_of_words_stay(self) -> None:
        snapshot = build_snapshot()
        snapshot.slots[0].serial = "UNAVAILABLE"
        snapshot.slots[0].raw_status = {"serial_hint": "AB12", "bmc_serial": "DISK42", "serialNumber": "OFFLINE", "host": "localhost"}
        snapshot.warnings = ["SMART is unavailable in bay ab12 of localhost", "xdisk42 and disk420 are offline", "disk42 and DISK42"]
        redacted = SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot)
        self.assertEqual(redacted.warnings, [*snapshot.warnings[:2], "...SK42 and ...SK42"])

    def test_a_shelf_name_does_not_change_its_layout(self) -> None:
        snapshot = build_snapshot()
        snapshot.enclosures[0].label = "CSE-846"
        snapshot.slots[0].raw_status = {"profile": "supermicro-cse-846-24", "note": "shelf CSE-846"}
        redacted = SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot)
        self.assertEqual(redacted.slots[0].raw_status, {"profile": "supermicro-cse-846-24", "note": "shelf enc-01"})

    def test_spellings_and_nodes_keep_one_name(self) -> None:
        snapshot = build_snapshot()
        snapshot.slots[0].serial = "SYN1234X9Z"
        snapshot.slots[0].raw_status = {
            "serial_hint": "SYN9994X9Z", "quantastor_ssh_hosts_by_system_id": {"node-7a": "192.0.2.17", "node-7b": "192.0.2.18"},
            "syn1234x9z": 1, "SYN1234X9Z": 2}
        snapshot.platform_context = {"cluster_node_ids": ["node-7a", "node-7b"], "cluster_node_labels": ["Left", "Right"]}
        snapshot.warnings = ["node-7b lost syn1234x9z", "Right lost SYN1234X9Z"]
        history = {"0": {"disk_identity_key": "syn1234x9z|gptid|gptid/synthetic-0001"}}
        redactor = SnapshotRedactor(snapshot, history, {})
        redacted = redactor.redact_snapshot(snapshot)
        raw, nodes = redacted.slots[0].raw_status, redacted.platform_context["cluster_node_ids"]
        self.assertEqual(nodes, redacted.platform_context["cluster_node_labels"])
        self.assertEqual(raw["quantastor_ssh_hosts_by_system_id"], dict(zip(nodes, ["x.x.x.17", "x.x.x.18"], strict=True)))
        self.assertEqual((raw["SY...4X9Z"], raw["SY...4X9Z-2"]), (1, 2))
        self.assertEqual(redacted.warnings, [f"{nodes[1]} lost SY...4X9Z"] * 2)
        self.assertEqual(redactor.redact_history_cache(history)["0"]["disk_identity_key"], "sy...4x9z|gptid|gpti...0001")


class SnapshotRedactorIdentifierKeyTests(unittest.TestCase):
    def test_partial_redaction_never_reuses_alias_shaped_system_or_enclosure_ids(self) -> None:
        snapshot = build_snapshot()
        snapshot.selected_system_id = "host-01"
        snapshot.selected_system_label = "host-01"
        snapshot.systems = [
            SystemOption(id="host-01", label="host-01"),
            SystemOption(id="host-02", label="host-02"),
        ]
        snapshot.selected_enclosure_id = "enc-01"
        snapshot.selected_enclosure_label = "enc-01"
        snapshot.enclosures = [
            EnclosureOption(id="enc-01", label="enc-01"),
            EnclosureOption(id="enc-02", label="enc-02"),
        ]
        snapshot.slots[0].enclosure_id = "enc-01"
        snapshot.slots[0].enclosure_label = "enc-01"

        redacted = SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot)

        system_aliases = {system.id for system in redacted.systems}
        enclosure_aliases = {enclosure.id for enclosure in redacted.enclosures}
        self.assertTrue(system_aliases.isdisjoint({"host-01", "host-02"}))
        self.assertTrue(enclosure_aliases.isdisjoint({"enc-01", "enc-02"}))
        self.assertEqual(len(system_aliases), 2)
        self.assertEqual(len(enclosure_aliases), 2)

    def test_partial_redaction_reserves_alias_shaped_ids_from_extra_payloads(self) -> None:
        snapshot = build_snapshot()
        extra_payload = {
            "system_id": "host-01",
            "enclosure_id": "enc-01",
            "detail": "moved from host-01 through enc-01",
        }

        redactor = SnapshotRedactor(snapshot, {}, {}, extra_payloads=[extra_payload])
        redacted_snapshot = redactor.redact_snapshot(snapshot)
        redacted_extra = redactor.redact_object(extra_payload)

        self.assertNotEqual(redacted_snapshot.selected_system_id, "host-01")
        self.assertNotEqual(redacted_snapshot.selected_enclosure_id, "enc-01")
        self.assertNotEqual(redacted_extra["system_id"], "host-01")
        self.assertNotEqual(redacted_extra["enclosure_id"], "enc-01")
        self.assertNotIn("host-01", redacted_extra["detail"])
        self.assertNotIn("enc-01", redacted_extra["detail"])

    def test_partial_redaction_reserves_raw_ids_across_alias_namespaces(self) -> None:
        snapshot = build_snapshot()
        snapshot.selected_system_id = "enc-01"
        snapshot.selected_system_label = "System One"
        snapshot.systems = [SystemOption(id="enc-01", label="System One")]
        snapshot.selected_enclosure_id = "host-01"
        snapshot.selected_enclosure_label = "Enclosure One"
        snapshot.enclosures = [EnclosureOption(id="host-01", label="Enclosure One")]
        snapshot.slots[0].enclosure_id = "host-01"
        snapshot.slots[0].enclosure_label = "Enclosure One"

        redacted = SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot)

        self.assertEqual(redacted.selected_system_id, "host-02")
        self.assertEqual(redacted.selected_enclosure_id, "enc-02")

    def test_partial_redaction_reserves_cross_namespace_ids_case_insensitively(self) -> None:
        snapshot = build_snapshot()
        snapshot.selected_system_id = "ENC-01"
        snapshot.selected_system_label = "System One"
        snapshot.systems = [SystemOption(id="ENC-01", label="System One")]
        snapshot.selected_enclosure_id = "HOST-01"
        snapshot.selected_enclosure_label = "Enclosure One"
        snapshot.enclosures = [EnclosureOption(id="HOST-01", label="Enclosure One")]
        snapshot.slots[0].enclosure_id = "HOST-01"
        snapshot.slots[0].enclosure_label = "Enclosure One"

        redacted = SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot)

        self.assertEqual(redacted.selected_system_id, "host-02")
        self.assertEqual(redacted.selected_enclosure_id, "enc-02")

    def test_partial_redaction_dynamic_aliases_share_raw_id_reservations(self) -> None:
        enclosure_first = SnapshotRedactor(build_snapshot(), {}, {})
        enclosure_first.redact_object({"enclosure_id": "HOST-02"})
        redacted_system = enclosure_first.redact_object({"system_id": "late-system"})

        system_first = SnapshotRedactor(build_snapshot(), {}, {})
        system_first.redact_object({"system_id": "ENC-02"})
        redacted_enclosure = system_first.redact_object({"enclosure_id": "late-enclosure"})

        self.assertEqual(redacted_system["system_id"], "host-03")
        self.assertEqual(redacted_enclosure["enclosure_id"], "enc-03")

    def test_alias_shaped_zero_suffix_ids_are_redacted_in_fields_and_free_text(self) -> None:
        history_cache = {
            "0": {
                "system_id": "host-00",
                "enclosure_id": "enc-00",
                "detail": "moved from host-00 through enc-00",
            }
        }
        redactor = SnapshotRedactor(build_snapshot(), history_cache, {})

        redacted = redactor.redact_history_cache(history_cache)
        system_alias = redacted["0"]["system_id"]
        enclosure_alias = redacted["0"]["enclosure_id"]

        self.assertNotEqual(system_alias, "host-00")
        self.assertNotEqual(enclosure_alias, "enc-00")
        self.assertEqual(
            redacted["0"]["detail"],
            f"moved from {system_alias} through {enclosure_alias}",
        )

    def test_actual_numeric_and_address_zero_sentinels_are_preserved(self) -> None:
        zero_forms = (
            "0",
            "0000",
            "0x0000000000000000",
            "00:00:00:00:00:00",
            "00-00-00-00-00-00",
            "0.0.0.0",
            "::",
        )
        redactor = SnapshotRedactor(build_snapshot(), {}, {})

        for zero_form in zero_forms:
            with self.subTest(zero_form=zero_form):
                payload = {
                    "system_id": zero_form,
                    "enclosure_id": zero_form,
                    "serial": zero_form,
                    "sas_address": zero_form,
                }
                self.assertEqual(redactor.redact_object(payload), payload)

    def test_partial_redaction_does_not_replace_identifier_substrings(self) -> None:
        snapshot = build_snapshot()
        matching_timestamp = datetime(2026, 9, 2, 0, 1, tzinfo=timezone.utc)
        snapshot.last_updated = matching_timestamp
        snapshot.generated_at = matching_timestamp
        snapshot.slots[0].raw_status = {
            "sas_address_hint": "00:01",
            "message": "observed 2026-09-02T00:01:00Z",
        }

        redacted = SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot)

        self.assertNotEqual(redacted.slots[0].raw_status["sas_address_hint"], "00:01")
        self.assertEqual(
            redacted.slots[0].raw_status["message"],
            "observed 2026-09-02T00:01:00Z",
        )

    def test_partial_redaction_does_not_collect_low_entropy_sentinel_tokens(self) -> None:
        snapshot = build_snapshot()
        snapshot.slots[0].raw_status = {
            "sas_address_hint": "0",
            "message": "slot 10 observed at 2026-09-02T00:00:00Z",
        }

        redacted = SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot)

        self.assertEqual(redacted.slots[0].raw_status["sas_address_hint"], "0")
        self.assertEqual(
            redacted.slots[0].raw_status["message"],
            "slot 10 observed at 2026-09-02T00:00:00Z",
        )

    def test_partial_redaction_masks_hint_and_linux_blockdevice_identifier_keys(self) -> None:
        snapshot = build_snapshot()
        slot = snapshot.slots[0]
        slot.serial = "MAINSERIAL0001"
        slot.sas_address = "0x5000c500a1b2c3d4"
        slot.raw_status = {
            # BMC / Quantastor correlation hints carry their own identifiers.
            "serial_hint": "BMCSERIAL9999",
            "sas_address_hint": "5000c500a1b2c3e0",
            # Linux SCALE/generic slots embed the lsblk summary and sysfs transport address.
            "transport_address": "0x5000c500a1b2c3f1",
            "linux_blockdevice": {
                "wwn": "0x5000c500a1b2c3d5",
                "partuuid": "3f2504e0-4f89-11d3-9a0c-0305e82c3301",
                "serial": "MAINSERIAL0001",
            },
        }

        redacted = SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot)
        raw_status = redacted.slots[0].raw_status

        self.assertEqual(raw_status["serial_hint"], "...9999")
        self.assertEqual(raw_status["sas_address_hint"], "5000...c3e0")
        self.assertEqual(raw_status["transport_address"], "0x50...c3f1")
        self.assertEqual(raw_status["linux_blockdevice"]["wwn"], "0x50...c3d5")
        self.assertEqual(raw_status["linux_blockdevice"]["partuuid"], "3f25...3301")
        # Mirrored copies of one serial must not widen the disclosed prefix.
        self.assertEqual(raw_status["linux_blockdevice"]["serial"], "...0001")
        self.assertEqual(redacted.slots[0].serial, "...0001")
        for original in (
            "BMCSERIAL9999",
            "5000c500a1b2c3e0",
            "0x5000c500a1b2c3f1",
            "0x5000c500a1b2c3d5",
            "3f2504e0-4f89-11d3-9a0c-0305e82c3301",
        ):
            self.assertNotIn(original, redacted.model_dump_json())

    def test_partial_redaction_disambiguates_distinct_serials_with_the_same_suffix(self) -> None:
        snapshot = build_snapshot()
        snapshot.slots[0].serial = "FIRSTSERIAL0001"
        snapshot.slots[0].raw_status = {"serial_hint": "SECONDSERIAL0001"}

        redacted = SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot)

        self.assertEqual(redacted.slots[0].serial, "FI...0001")
        self.assertEqual(redacted.slots[0].raw_status["serial_hint"], "SE...0001")

    def test_short_unknown_system_and_enclosure_ids_are_removed_from_free_text(self) -> None:
        history_cache = {
            "0": {
                "system_id": "unvr",
                "enclosure_id": "252",
                "detail": "moved from unvr enclosure 252",
            }
        }
        redactor = SnapshotRedactor(build_snapshot(), history_cache, {})

        redacted = redactor.redact_history_cache(history_cache)
        system_alias = redacted["0"]["system_id"]
        enclosure_alias = redacted["0"]["enclosure_id"]

        self.assertRegex(system_alias, r"^host-\d{2}$")
        self.assertRegex(enclosure_alias, r"^enc-\d{2}$")
        self.assertEqual(
            redacted["0"]["detail"],
            f"moved from {system_alias} enclosure {enclosure_alias}",
        )
        self.assertNotIn("unvr", json.dumps(redacted))
        self.assertNotIn('"252"', json.dumps(redacted))

    def test_storage_view_runtime_identifiers_and_binding_lists_are_redacted(self) -> None:
        snapshot = build_snapshot()
        runtime = StorageViewRuntimePayload(
            system_id="secondary-node-01",
            system_label="Secondary Storage Node",
            views=[
                StorageViewRuntimeView(
                    id="secondary-view",
                    label="Secondary View",
                    kind="nvme_carrier",
                    template_id="nvme-4",
                    slot_layout=[[0]],
                    source="inventory_binding",
                    backing_enclosure_id="offline-shelf-02",
                    backing_enclosure_label="Offline Expansion Shelf",
                    binding=StorageViewBindingRequest(
                        mode="serial",
                        target_system_id="peer-node-03",
                        enclosure_ids=["offline-shelf-02", "secondary-shelf-03"],
                        serials=["ABSENTBOUND9001", "ACTIVEBOUND9002"],
                    ),
                    notes=[
                        "Bound to ABSENTBOUND9001 on offline-shelf-02 / Offline Expansion Shelf for peer-node-03",
                    ],
                    matched_count=1,
                    slot_count=1,
                    slots=[
                        StorageViewRuntimeSlot(
                            slot_index=0,
                            slot_label="Bay 1",
                            target_system_id="peer-node-03",
                            target_system_label="Peer Storage Node",
                            occupied=True,
                            state="matched",
                            source="snapshot_slot",
                            snapshot_slot=0,
                            snapshot_enclosure_id="offline-shelf-02",
                            serial="ACTIVEBOUND9002",
                        ),
                    ],
                ),
            ],
        )
        runtime_payload = runtime.model_dump(mode="json")
        redactor = SnapshotRedactor(snapshot, {}, {}, extra_payloads=[runtime_payload])
        redacted = redactor.redact_object(runtime_payload)
        serialized = json.dumps(redacted)

        for raw_identifier in (
            "secondary-node-01",
            "Secondary Storage Node",
            "offline-shelf-02",
            "Offline Expansion Shelf",
            "secondary-shelf-03",
            "peer-node-03",
            "Peer Storage Node",
            "ABSENTBOUND9001",
            "ACTIVEBOUND9002",
        ):
            self.assertNotIn(raw_identifier, serialized)

        view = redacted["views"][0]
        slot = view["slots"][0]
        self.assertRegex(redacted["system_id"], r"^host-\d{2}$")
        self.assertRegex(redacted["system_label"], r"^host-\d{2}$")
        self.assertRegex(view["backing_enclosure_id"], r"^enc-\d{2}$")
        self.assertRegex(view["backing_enclosure_label"], r"^enc-\d{2}$")
        self.assertEqual(view["binding"]["enclosure_ids"][0], view["backing_enclosure_id"])
        self.assertEqual(slot["snapshot_enclosure_id"], view["backing_enclosure_id"])
        self.assertRegex(view["binding"]["enclosure_ids"][1], r"^enc-\d{2}$")
        self.assertNotEqual(view["binding"]["enclosure_ids"][1], view["backing_enclosure_id"])
        self.assertRegex(view["binding"]["target_system_id"], r"^host-\d{2}$")
        self.assertEqual(slot["target_system_id"], view["binding"]["target_system_id"])
        self.assertRegex(slot["target_system_label"], r"^host-\d{2}$")
        self.assertEqual(view["binding"]["serials"], ["...9001", "...9002"])
        self.assertEqual(slot["serial"], "...9002")
        self.assertEqual(
            view["notes"][0],
            f"Bound to ...9001 on {view['backing_enclosure_id']} / "
            f"{view['backing_enclosure_label']} for {view['binding']['target_system_id']}",
        )

    def test_storage_view_runtime_export_redacts_identifiers_end_to_end(self) -> None:
        snapshot = build_snapshot()
        runtime = StorageViewRuntimePayload(
            system_id="host-01",
            system_label="Offline System Label",
            views=[
                StorageViewRuntimeView(
                    id="offline-view",
                    label="Offline View",
                    kind="nvme_carrier",
                    template_id="nvme-4",
                    slot_layout=[[0, 1]],
                    source="inventory_binding",
                    backing_enclosure_id="enc-01",
                    backing_enclosure_label="Offline Enclosure Label",
                    binding=StorageViewBindingRequest(
                        mode="serial",
                        target_system_id="target-host-99",
                        enclosure_ids=["enc-01", "offline-enc-99"],
                        serials=["ABSENTSERIAL7777", "BOUNDSERIAL8888"],
                    ),
                    matched_count=1,
                    slot_count=2,
                    slots=[
                        StorageViewRuntimeSlot(
                            slot_index=0,
                            slot_label="Bay 1",
                            target_system_id="target-host-99",
                            target_system_label="Target Host Label",
                            occupied=True,
                            state="matched",
                            source="snapshot_slot",
                            snapshot_slot=0,
                            snapshot_enclosure_id="enc-01",
                            serial="BOUNDSERIAL8888",
                        ),
                        StorageViewRuntimeSlot(
                            slot_index=1,
                            slot_label="Bay 2",
                            target_system_label="Offline Enclosure Label",
                            occupied=False,
                            state="empty",
                            source="placeholder",
                        ),
                    ],
                ),
            ],
        )
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)  # type: ignore[arg-type]
        rendered = asyncio.run(
            exporter.build_enclosure_snapshot_html(
                request=build_request(),
                snapshot=snapshot,
                storage_view_runtime=runtime,
                selected_slot=None,
                history_window_hours=None,
                io_chart_mode="total",
                redact_sensitive=True,
            )
        )
        marker = "    storageViewsRuntime: "
        offset = rendered.html.index(marker) + len(marker)
        embedded_runtime = json.JSONDecoder().raw_decode(rendered.html[offset:])[0]

        for raw_identifier in (
            "Offline System Label",
            "Offline Enclosure Label",
            "target-host-99",
            "Target Host Label",
            "offline-enc-99",
            "ABSENTSERIAL7777",
            "BOUNDSERIAL8888",
        ):
            self.assertNotIn(raw_identifier, rendered.html)

        view = embedded_runtime["views"][0]
        slot = view["slots"][0]
        self.assertNotEqual(embedded_runtime["system_id"], "host-01")
        self.assertNotEqual(view["backing_enclosure_id"], "enc-01")
        self.assertEqual(view["binding"]["enclosure_ids"][0], view["backing_enclosure_id"])
        self.assertEqual(slot["snapshot_enclosure_id"], view["backing_enclosure_id"])
        self.assertEqual(slot["target_system_id"], view["binding"]["target_system_id"])
        self.assertEqual(view["binding"]["serials"], ["...7777", "...8888"])
        self.assertEqual(slot["serial"], "...8888")
        self.assertRegex(slot["target_system_label"], r"^host-\d+$")
        self.assertEqual(view["slots"][1]["target_system_label"], view["backing_enclosure_label"])


class SnapshotRedactorHostnameFormTests(unittest.TestCase):
    @staticmethod
    def _redactor_for(config_host: str) -> SnapshotRedactor:
        return SnapshotRedactor(
            build_snapshot(),
            {},
            {},
            configured_hostnames=collect_configured_hostnames(
                SystemConfig(
                    id="archive-core",
                    label="Archive CORE",
                    truenas=TrueNASConfig(host=config_host),
                ).model_dump(mode="json")
            ),
        )

    def test_short_configured_hostname_also_redacts_its_fqdn(self) -> None:
        redactor = self._redactor_for("https://nas206:8443")

        self.assertEqual(
            redactor.redact_object("SSH timed out for nas206.lab.invalid"),
            "SSH timed out for host-01",
        )
        self.assertEqual(
            redactor.redact_object("nas206-mgmt and xnas206 stay literal"),
            "nas206-mgmt and xnas206 stay literal",
        )

    def test_fqdn_configured_hostname_also_redacts_its_short_name(self) -> None:
        redactor = self._redactor_for("https://nas207.lab.invalid:8443/api/v2")

        self.assertEqual(
            redactor.redact_object("collector on nas207 failed"),
            "collector on host-01 failed",
        )
        self.assertEqual(
            redactor.redact_object("collector on nas207.lab.invalid failed"),
            "collector on host-01 failed",
        )

    def test_configured_hostname_redaction_keeps_the_url_port_and_path(self) -> None:
        redactor = self._redactor_for("https://nas208.lab.invalid")

        self.assertEqual(
            redactor.redact_object("see https://nas208.lab.invalid:8443/ui and nas208:22"),
            "see https://host-01:8443/ui and host-01:22",
        )

    def test_unknown_system_id_in_history_rows_gets_a_freshly_minted_alias(self) -> None:
        history_cache = {
            "0": {"system_id": "other-box", "detail": "slot moved from other-box shelf"}
        }
        redactor = SnapshotRedactor(build_snapshot(), history_cache, {})

        redacted = redactor.redact_history_cache(history_cache)
        again = redactor.redact_history_cache(history_cache)
        minted = redacted["0"]["system_id"]

        self.assertNotIn("other-box", json.dumps(redacted))
        self.assertRegex(minted, r"^host-\d{2}$")
        self.assertNotEqual(minted, "host-01")
        self.assertEqual(redacted["0"]["detail"], f"slot moved from {minted} shelf")
        self.assertEqual(again["0"]["system_id"], minted)

    def test_dotted_system_label_is_redacted_with_its_domain_suffix(self) -> None:
        snapshot = build_snapshot()
        snapshot.systems[0].label = "nas209.lab"
        snapshot.selected_system_label = "nas209.lab"
        snapshot.warnings = ["collector on nas209.lab.invalid failed"]
        redactor = SnapshotRedactor(snapshot, {}, {})

        redacted = redactor.redact_snapshot(snapshot)

        self.assertEqual(redacted.warnings, ["collector on host-01 failed"])
