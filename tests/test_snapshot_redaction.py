from __future__ import annotations

import asyncio
import json
import unittest
from datetime import datetime, timezone

from app.config import Settings, SystemConfig, TrueNASConfig
from app.models.domain import (
    EnclosureOption,
    StorageViewBindingRequest,
    StorageViewRuntimePayload,
    StorageViewRuntimeSlot,
    StorageViewRuntimeView,
    SystemOption,
)
from app.route_support import templates
from app.services.snapshot_export import SnapshotExportService, collect_configured_hostnames
from app.services.snapshot_redaction import SnapshotRedactor
from tests.test_snapshot_export import FakeHistoryBackend, build_request, build_snapshot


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
