"""ESXi missing-StorCLI capability qualification and SMART availability tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.config import BMCConfig, SSHConfig, Settings, SystemConfig, TrueNASConfig
from app.services.profile_registry import SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID
from app.services.ssh_probe import SSHCommandResult
from app.services.supermicro_bmc import BMCDriveRecord, BMCInventory
from tests.inventory_fixtures import build_inventory_service


class EsxiStorCLICapabilityTests(unittest.IsolatedAsyncioTestCase):
    STORCLI_MISSING = "sh: /opt/lsi/storcli64/storcli64: not found"

    async def _bundle(self, platform, results=None, *, error=None):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        system = SystemConfig(
            id=f"synthetic-{platform}",
            truenas=TrueNASConfig(platform=platform),
            ssh=SSHConfig(enabled=True, host="192.0.2.10", commands=[result.command for result in results or []]),
        )
        ssh = AsyncMock()
        if error is not None:
            ssh.run_planned_commands.side_effect = error
        else:
            ssh.run_planned_commands.return_value = results
        service = build_inventory_service(Settings(), system, AsyncMock(), ssh, directory.name)
        with patch("app.services.inventory.logger.exception"):
            return await service._collect_inventory_source_bundle()

    async def test_esxi_storcli_gap_requires_package_evidence(self):
        missing = SSHCommandResult(command="storcli /c0/eall/sall show all J", ok=False,
                                   stderr=self.STORCLI_MISSING, exit_code=127)
        plugin_missing = SSHCommandResult(
            command="esxcli storcli physicaldrive show all --eid=all --id=0 --json --nolog --sid=all",
            ok=False, stderr="Error: Unknown command or namespace storcli", exit_code=1,
        )
        drivers = "lsi-mr3 BCM VMwareCertified"
        for packages, failure, expected, status in (
            (drivers, missing, "storcli_missing", "StorCLI commands unavailable."),
            (drivers + "\nvmware-storcli64 BCM", missing, None, "Some SSH commands failed."),
            (drivers + "\nperccli BCM", missing, None, "StorCLI commands unavailable."),
            (drivers, plugin_missing, "storcli_missing", "StorCLI commands unavailable."),
            (drivers + "\nvmware-storcli64 BCM", plugin_missing, None, "Some SSH commands failed."),
            (None, plugin_missing, None, "Some SSH commands failed."),
        ):
            with self.subTest(packages=packages, cmd=failure.command):
                results = [failure] if packages is None else [
                    SSHCommandResult(command="esxcli software vib list", ok=True, stdout=packages, exit_code=0),
                    failure,
                ]
                bundle = await self._bundle("esxi", results)
                ssh = bundle.sources["ssh"].model_dump(mode="json")
                self.assertIs(ssh["required_ok"], False)
                self.assertEqual(ssh.get("unavailable_reason"), expected)
                self.assertEqual(ssh["message"], status)
                if packages == drivers + "\nperccli BCM":
                    self.assertTrue(any("StorCLI is not installed" in w for w in bundle.warnings))

    async def test_esxi_missing_storcli_marks_bmc_and_empty_bays_smart_unavailable(self) -> None:
        binary = "/opt/lsi/storcli64/storcli64 /c0 show all J"
        with tempfile.TemporaryDirectory() as temp_dir:
            system = SystemConfig(
                id="esxi-no-storcli",
                default_profile_id=SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID,
                bmc=BMCConfig(enabled=True, host="bmc.example.test"),
                truenas=TrueNASConfig(platform="esxi"),
                ssh=SSHConfig(enabled=True, host="192.0.2.31", user="root",
                              commands=["vmware -v", "esxcli software vib list", binary]),
            )
            probe = AsyncMock()

            async def run_planned_commands(planner, *, initial_commands=None):
                results = [
                    SSHCommandResult(command="vmware -v", ok=True, stdout="VMware ESXi 8.0.3 build-24022510",
                                     exit_code=0),
                    SSHCommandResult(command="esxcli software vib list", ok=True,
                                     stdout="lsi-mr3 7.728.02.00-1OEM BCM VMwareCertified\n", exit_code=0),
                    SSHCommandResult(command=binary, ok=False, stderr="sh: storcli64: not found", exit_code=127),
                ]
                self.assertEqual(list(initial_commands), ["vmware -v", "esxcli software vib list", binary])
                self.assertEqual(planner(results), [])
                return results

            probe.run_planned_commands = AsyncMock(side_effect=run_planned_commands)
            bmc = MagicMock()
            bmc.fetch_inventory.return_value = BMCInventory(drives=[
                BMCDriveRecord(controller_id=0, physical_index=0, slot_number=0, serial="SANITIZED-BMC-01"),
            ])
            service = build_inventory_service(Settings(systems=[system]), system, AsyncMock(), probe, temp_dir, bmc)

            bundle = await service._get_inventory_source_bundle(force_refresh=True)
            snapshot = await service.get_snapshot()
            self.assertEqual(snapshot.slots[0].serial, "SANITIZED-BMC-01")
            summaries = await service.get_slot_smart_summaries([0, 1])
            self.assertEqual([item.slot for item in summaries], [0, 1])
            for item in summaries:
                self.assertFalse(item.summary.available)
                self.assertIn("StorCLI is not installed", item.summary.message or "")

            self.assertEqual(len(bundle.warnings), 1)
            self.assertIn("install the Broadcom StorCLI VIB", bundle.warnings[0])
            self.assertIn("ESXi 8 needs Broadcom's ESXi 8 StorCLI package and a host reboot", bundle.warnings[0])

    async def test_esxi_storcli_plugin_removal_resets_remembered_form_until_reinstalled(self) -> None:
        binary = "/opt/lsi/storcli64/storcli64 /c0/eall/sall show all J"
        plugin = "esxcli storcli physicaldrive show all --eid=all --id=0 --json --nolog --sid=all"
        vib = "esxcli software vib list"
        vib_with = "lsi-mr3 7.728.02.00 BCM\nvmware-storcli64 007.2414.0000.0000-01 BCM\n"
        vib_without = "lsi-mr3 7.728.02.00 BCM\n"
        drives = json.dumps({"Controllers": [{"Response Data": {"Drive Information": [
            {"EID:Slt": "252:2", "State": "UGood", "Size": "1 TB", "Intf": "SAS", "Med": "HDD", "SN": "SYN-1"},
        ]}}]})
        answers: dict[str, tuple[int, str]] = {}
        probe = AsyncMock()

        async def run_planned_commands(planner, *, initial_commands=None):
            results: list[SSHCommandResult] = []
            batch = list(initial_commands or [])
            while batch:
                for cmd in batch:
                    code, out = answers[cmd]
                    results.append(SSHCommandResult(command=cmd, ok=code == 0, stdout=out, exit_code=code))
                batch = list(planner(list(results)))
            return results

        probe.run_planned_commands = AsyncMock(side_effect=run_planned_commands)
        with tempfile.TemporaryDirectory() as temp_dir:
            system = SystemConfig(
                id="esxi-plugin-removed", truenas=TrueNASConfig(platform="esxi"),
                ssh=SSHConfig(enabled=True, host="192.0.2.34", user="root", commands=[vib, binary]),
            )
            service = build_inventory_service(Settings(systems=[system]), system, AsyncMock(), probe, temp_dir)
            answers.update({vib: (0, vib_with), binary: (0, "<?xml version='1.0'?>"), plugin: (0, drives)})
            b1 = await service._get_inventory_source_bundle(force_refresh=True)
            self.assertTrue(b1.sources["ssh"].ok and service._esxi_storcli_swapped)
            answers.update({vib: (0, vib_without), binary: (127, ""), plugin: (1, "")})
            b2 = await service._get_inventory_source_bundle(force_refresh=True)
            self.assertEqual(b2.sources["ssh"].unavailable_reason, "storcli_missing")
            self.assertFalse(service._esxi_storcli_swapped)
            # The removed package left its binary, which prints XML and exits 0 on ESXi 8 (#1918).
            answers.update({binary: (0, "<?xml version='1.0'?>")})
            left_behind = await service._get_inventory_source_bundle(force_refresh=True)
            self.assertEqual(left_behind.sources["ssh"].unavailable_reason, "storcli_missing")
            self.assertTrue(any("StorCLI is not installed" in warning for warning in left_behind.warnings))
            answers.update({vib: (0, vib_with), binary: (0, drives), plugin: (1, "")})
            b3 = await service._get_inventory_source_bundle(force_refresh=True)
            self.assertTrue(b3.sources["ssh"].ok and not service._esxi_storcli_swapped)
            answers.update({vib: (0, vib_with), binary: (0, "<?xml version='1.0'?>"), plugin: (1, "")})
            b4 = await service._get_inventory_source_bundle(force_refresh=True)
            self.assertIsNone(b4.sources["ssh"].unavailable_reason)


if __name__ == "__main__":
    unittest.main()
