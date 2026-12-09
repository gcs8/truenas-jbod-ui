from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from app.config import (
    BMCConfig,
    Settings,
    SSHConfig,
    SystemConfig,
    TrueNASConfig,
)
from app.models.domain import (
    ManualMapping,
    SlotState,
)
from app.services.inventory import (
    InventoryService,
)
from app.services.mapping_store import (
    MappingStore,
)
from app.services.parsers import (
    ParsedSSHData,
)
from app.services.profile_registry import (
    SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID,
    ProfileRegistry,
)
from app.services.supermicro_bmc import BMCDriveRecord, BMCInventory
from tests.inventory_fixtures import build_inventory_service


class InventoryBmcEnclosureMismatchTests(unittest.TestCase):
    def test_correlate_esxi_host_bmc_enclosure_mismatch_does_not_refetch_rejected_storcli_disk(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = Settings()
            system = SystemConfig(
                id="ft-node-mismatch",
                default_profile_id=SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID,
                truenas=TrueNASConfig(platform="esxi"),
                ssh=SSHConfig(enabled=True, host="esxi-synth-1.example.test", user="root"),
                bmc=BMCConfig(enabled=True, host="192.0.2.20", username="ADMIN", password="synthetic-test-password"),
            )
            service = build_inventory_service(
                settings,
                system,
                AsyncMock(),
                AsyncMock(),
                temp_dir,
                bmc_service=MagicMock(),
            )
            ssh_data = ParsedSSHData(
                esxi_storcli_physical_drives=[
                    {
                        "controller_id": "c0",
                        "enclosure_id": "8",
                        "slot": 2,
                        "slot_key": "8:2",
                        "serial": "SYNTH-STORCLI-E8",
                        "model": "SYNTH-DISK-A",
                        "size": "4 TB",
                        "interface": "SAS",
                        "state": "Onln",
                    },
                    {
                        "controller_id": "c0",
                        "enclosure_id": "252",
                        "slot": 3,
                        "slot_key": "252:3",
                        "serial": "SYNTH-STORCLI-ONLY-3",
                        "model": "SYNTH-DISK-B",
                        "size": "4 TB",
                        "interface": "SAS",
                        "state": "Onln",
                    },
                ],
                esxi_storcli_virtual_drives=[],
            )
            bmc_inventory = BMCInventory(
                system_model="SuperServer SYS-F629P3-RC1B",
                drives=[
                    BMCDriveRecord(
                        controller_id=0,
                        physical_index=0,
                        slot_number=2,
                        enclosure_id="252",
                        model="SYNTH-DISK-BMC",
                        serial="SYNTH-BMC-2",
                        size_bytes=4_000_000_000_000,
                        health="ONLINE",
                    )
                ],
            )

            slot_views, _enclosures, _selected_meta, _layout_rows, _layout_slot_count, _layout_columns = service._correlate_esxi_host(
                ssh_data,
                [],
                None,
                bmc_inventory,
            )

            self.assertIsNone(slot_views[2].serial)
            self.assertFalse(slot_views[2].present)
            self.assertEqual(slot_views[2].state, SlotState.unknown)
            self.assertFalse(slot_views[2].led_supported)
            self.assertEqual(
                slot_views[2].raw_status["bmc_observation"]["admission"],
                "identity-conflict-or-ambiguous",
            )
            self.assertTrue(slot_views[3].present)
            self.assertEqual(slot_views[3].serial, "SYNTH-STORCLI-ONLY-3")

    def test_correlate_esxi_host_bmc_enclosure_mismatch_with_stale_mapping_does_not_fallback_to_slot(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = Settings()
            system = SystemConfig(
                id="ft-node-mismatch-stale",
                default_profile_id=SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID,
                truenas=TrueNASConfig(platform="esxi"),
                ssh=SSHConfig(enabled=True, host="esxi-synth-1.example.test", user="root"),
                bmc=BMCConfig(enabled=True, host="192.0.2.21", username="ADMIN", password="synthetic-test-password"),
            )
            service = build_inventory_service(
                settings,
                system,
                AsyncMock(),
                AsyncMock(),
                temp_dir,
                bmc_service=MagicMock(),
            )
            service.mapping_store.save_mapping(
                ManualMapping(
                    system_id=system.id,
                    enclosure_id=SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID,
                    slot=2,
                    serial="SYNTH-RETIRED-99",
                )
            )
            ssh_data = ParsedSSHData(
                esxi_storcli_physical_drives=[
                    {
                        "controller_id": "c0",
                        "enclosure_id": "8",
                        "slot": 2,
                        "slot_key": "8:2",
                        "serial": "SYNTH-STORCLI-E8",
                        "model": "SYNTH-DISK-A",
                        "size": "4 TB",
                        "interface": "SAS",
                        "state": "Onln",
                    },
                    {
                        "controller_id": "c0",
                        "enclosure_id": "252",
                        "slot": 3,
                        "slot_key": "252:3",
                        "serial": "SYNTH-STORCLI-ONLY-3",
                        "model": "SYNTH-DISK-B",
                        "size": "4 TB",
                        "interface": "SAS",
                        "state": "Onln",
                    },
                ],
                esxi_storcli_virtual_drives=[],
            )
            bmc_inventory = BMCInventory(
                system_model="SuperServer SYS-F629P3-RC1B",
                drives=[
                    BMCDriveRecord(
                        controller_id=0,
                        physical_index=0,
                        slot_number=2,
                        enclosure_id="252",
                        model="SYNTH-DISK-BMC",
                        serial="SYNTH-BMC-2",
                        size_bytes=4_000_000_000_000,
                        health="ONLINE",
                    )
                ],
            )
            warnings: list[str] = []

            slot_views, _enclosures, _selected_meta, _layout_rows, _layout_slot_count, _layout_columns = service._correlate_esxi_host(
                ssh_data,
                warnings,
                None,
                bmc_inventory,
            )

            self.assertFalse(slot_views[2].present)
            self.assertIsNone(slot_views[2].raw_status["present"])
            self.assertEqual(slot_views[2].mapping_source, "unknown")
            self.assertEqual(slot_views[2].raw_status["mapping_resolution_source"], "unknown")
            self.assertEqual(slot_views[2].state, SlotState.unmapped)
            self.assertNotEqual(slot_views[2].serial, "SYNTH-STORCLI-E8")
            self.assertNotEqual(slot_views[2].serial, "SYNTH-BMC-2")
            self.assertEqual(slot_views[2].serial, "SYNTH-RETIRED-99")
            self.assertIsNone(slot_views[2].device_name)
            self.assertFalse(slot_views[2].led_supported)
            self.assertEqual(
                slot_views[2].raw_status["bmc_observation"]["admission"],
                "identity-conflict-or-ambiguous",
            )
            self.assertTrue(any("slot 02" in warning.lower() for warning in warnings), warnings)
            self.assertTrue(slot_views[3].present)
            self.assertEqual(slot_views[3].serial, "SYNTH-STORCLI-ONLY-3")

            # Positive control: an explicit saved mapping naming the actual StorCLI serial still resolves.
            service.mapping_store.save_mapping(
                ManualMapping(
                    system_id=system.id,
                    enclosure_id=SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID,
                    slot=2,
                    serial="SYNTH-STORCLI-E8",
                )
            )
            explicit_views, *_ = service._correlate_esxi_host(ssh_data, [], None, bmc_inventory)
            self.assertTrue(explicit_views[2].present)
            self.assertEqual(explicit_views[2].serial, "SYNTH-STORCLI-E8")
            self.assertEqual(explicit_views[2].mapping_source, "manual")


class QuantastorSmartDeviceRankingTests(unittest.IsolatedAsyncioTestCase):
    def test_build_quantastor_smart_devices_ranks_linux_sd_letters_before_by_path(self) -> None:
        settings = Settings()
        system = SystemConfig(
            id="quantastor-synth",
            label="Quantastor Synthetic",
            default_profile_id="supermicro-ssg-2028r-shared-front-24",
            truenas=TrueNASConfig(platform="quantastor", api_user="jbodmap", api_password="synthetic-test-password"),
            ssh=SSHConfig(enabled=True, host="192.0.2.10", user="jbodmap", commands=[]),
        )
        by_path = "/dev/disk/by-path/pci-0000:01:00.0-sas-phy0-lun-0"
        by_path_key = by_path.removeprefix("/dev/")
        with tempfile.TemporaryDirectory() as temp_dir:
            service = InventoryService(
                settings=settings,
                system=system,
                truenas_client=AsyncMock(),
                ssh_probe=AsyncMock(),
                bmc_service=None,
                mapping_store=MappingStore(Path(temp_dir) / "mappings.json"),
                profile_registry=ProfileRegistry(settings),
            )
            for raw_dev, expected in (("/dev/sdaa", "sdaa"), ("/dev/sdaaaa", "sdaaaa")):
                with self.subTest(raw_dev=raw_dev):
                    smart_devices = service._build_quantastor_smart_devices(
                        disk={"devicePath": by_path, "name": "sdcard"},
                        merged_raw={},
                        cli_hint={"device": raw_dev},
                        hw_hint=None,
                        pool_hint=None,
                    )
                    self.assertEqual(smart_devices, [expected, by_path_key, "sdcard"])

    def test_build_quantastor_smart_devices_preserves_by_id_path_containing_dotted_sd_substring(self) -> None:
        settings = Settings()
        system = SystemConfig(
            id="quantastor-synth-by-id",
            label="Quantastor Synthetic By-ID",
            default_profile_id="supermicro-ssg-2028r-shared-front-24",
            truenas=TrueNASConfig(
                platform="quantastor",
                api_user="jbodmap",
                api_password="synthetic-test-password",
            ),
            ssh=SSHConfig(enabled=True, host="192.0.2.11", user="jbodmap", commands=[]),
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            service = InventoryService(
                settings=settings,
                system=system,
                truenas_client=AsyncMock(),
                ssh_probe=AsyncMock(),
                bmc_service=None,
                mapping_store=MappingStore(Path(temp_dir) / "mappings.json"),
                profile_registry=ProfileRegistry(settings),
            )
            smart_devices = service._build_quantastor_smart_devices(
                disk={
                    "altDevicePath": "/dev/disk/by-id/scsi-SYNTH.sda.123",
                    "devicePath": "/dev/sdb",
                    "name": "SDRAM",
                },
                merged_raw={},
                cli_hint=None,
                hw_hint=None,
                pool_hint=None,
            )

        self.assertEqual(
            smart_devices,
            [
                "disk/by-id/scsi-SYNTH.sda.123",
                "sdb",
                "SDRAM",
            ],
        )
        self.assertNotIn("sda", smart_devices)


if __name__ == "__main__":
    unittest.main()
