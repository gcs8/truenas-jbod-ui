"""What a CORE controller line counts as, and which BMC controller a map names (#2040, #1996).

The controller texts are the ones FreeBSD's mpr(4) driver prints (sys/dev/mpr,
releases 11.3 to 14.1) with made-up values.
"""

from __future__ import annotations

import json
import unittest

from app.config import SystemConfig, TrueNASConfig
from app.models.domain import InventorySnapshot, SasFabricSnapshot, SlotState, SlotView
from app.services.sas_fabric import build_sas_fabric_snapshot
from app.services.sas_fabric_parsers import parse_mpr_dmesg_events

NORMAL = (
    "<Avago Technologies (LSI) SAS3008> port 0xe000-0xe0ff mem 0xfb240000-0xfb24ffff irq 26 at device 0.0 on pci1",
    "<Broadcom Inc. (LSI) SAS3816> mem 0xfb000000-0xfb0fffff at device 0.0 numa-domain 1 on pci9",
    "Firmware: 16.00.12.00, Driver: 23.00.00.00-fbsd",
    "IOCCapabilities: 7a85c<ScsiTaskFull,DiagTrace,SnapBuf,EEDP,TransRetry,EventReplay,MSIXIndex,HostDisc>",
    "HBA is in Configurable Secure mode",
    "Found device <401<SspTarg>,End Device> <12.0Gbps> handle<0x000b> enclosureHandle<0x0002> slot 3",
    "Found PCIe device <20<NvmeDev>,End Device> <8.0GT/s> handle<0x0011> enclosureHandle<0x0002> slot 1",
    "At enclosure level 0 and connector name (    )",
    "SAS Address for SATA device = 112233445566778",
    "LUN 0 for target ID 4 is formatted for EEDP support.",
    "Sending StopUnit: path (xpt0:mpr0:0:4:ffffffff):  handle 11",
    "Incrementing SSU count",
    "Completing stop unit for (xpt0:mpr0:0:4:ffffffff):",
    "Decrementing SSU count.",
)
FAULTS = (
    "IOC Fault 0x40002651, Resetting",
    "IOC in unknown state 0x50000000",
    "Failed to get IOC Facts with error 6, exit",
    "Doorbell handshake failed",
    "Temperature Threshold flags 0     exceeded for Sensor: 0 !!!",
    "Current Temp in Celsius: 106",
    "Reinitializing controller",
    "Calling Reinit from mpr_wait_command, timeout=60, elapsed=60",
    "Command timeout on target 4(0x000b), 60000 set, 60.1 elapsed",
    "Sending logical unit reset to target 4 lun 0",
    "mprsas_prepare_remove: Sending reset for target ID 4",
    "clearing target 4 handle 0x000b",
    "No pending commands: starting remove_device",
    "SMP command timed out during discovery for expander with SAS Address 112233445566778 and handle 0x9.",
    "PCIe Host Reset failed on DevHandle 0x11",
    "HBA is in Non Secure mode",
    "Controller reported scsi ioc terminated tgt 4 SMID 1021 loginfo 31080000",
    "log_info(0x31120303): originator(PL), code(0x12), sub_code(0x0303)",
    # A normal beginning does not hide a fault behind it.
    "Found device <401<SspTarg>,End Device> <Speed Negotiation Failed> handle<0x000b> enclosureHandle<0x0002> slot 3",
    "Firmware: 16.00.12.00, Driver: 23.00.00.00-fbsd failed to start",
)
UNKNOWN = (
    "a text no list knows",
    "Out of chain frames, consider increasing hw.mpr.max_chains.",
    "Found device <401<SspTarg>,End Device> <LinkRate Unknown> handle<0x000b> enclosureHandle<0x0002> slot 3",
    "Firmware: 16.00.12.00, Driver: 23.00.00.00-fbsd and something else",
)

# The same for the lines about one disk (sys/cam).
DISK_NORMAL = (
    "CAM status: CCB request completed without error",
    "SCSI status: OK",
    "SCSI sense: NO SENSE asc:0,0 (No additional sense information)",
    "SCSI sense: UNIT ATTENTION asc:2a,1 (Mode parameters changed)",
    "READ(10). CDB: 28 00 00 00 10 00 00 00 08 00 ",
    "Info: 0x1000",
    "Field Replaceable Unit: 2",
)
DISK_ERRORS = (
    # The disk is gone.
    "CAM status: Device Not Present",
    "CAM status: Selection Timeout",
    "CAM status: Initiator/Target Nexus Lost",
    "Invalidating pack",
    "Periph destroyed",
    "SCSI sense: NOT READY asc:5,0 (Logical unit does not respond to selection)",
    "SCSI sense: ILLEGAL REQUEST asc:25,0 (Logical unit not supported)",
    "SCSI sense: UNIT ATTENTION asc:29,7 (I_T nexus loss occurred)",
    "Error 5, Periph was invalidated",
    # The kernel's own name of the key; no rule knows the code.
    "SCSI sense: HARDWARE FAILURE asc:7f,7e (Unknown text)",
    # A command line with more behind it is not only the command.
    "READ(10). CDB: 28 00 00 00 10 00 00 00 08 00 length 4096 SMID 9 Command timeout on target 11(0x000b)",
)
DISK_WARNINGS = (
    # Printed only when the kernel did not requeue the command.
    "CAM status: Unconditionally Re-queue Request",
    "CAM status: Auto-Sense Retrieval Failed",
    "CAM status: SCSI Bus Reset Sent/Received",
    "CAM status: Unknown (0x1f)",
    "SCSI status: Queue Full",
    "SCSI status: Unknown 0x1f",
    "SCSI sense: NOT READY asc:3a,0 (Medium not present)",
    "SCSI sense: ILLEGAL REQUEST asc:24,0 (Invalid field in CDB)",
    "SCSI sense: UNIT ATTENTION asc:29,1 (Power on occurred)",
    "SCSI sense: No sense data present",
    "SCSI sense: NO SENSE asc:zz,0 (No additional sense information)",
    "SCSI sense: NO SENSE asc:38,7 (Thin provisioning soft threshold reached)",
    "Attempting to start unit",
    "a text no list knows",
)


def severities(line: str) -> tuple[str, str, str, dict]:
    """The severity of one line in each place that shows it, and its controller's summary."""
    parsed = parse_mpr_dmesg_events(line)
    summary = parsed["by_controller"]["mpr0"]
    return (
        parsed["recent_events"][0]["severity"],
        summary["recent_events"][0]["severity"],
        summary["event_table"]["rows"][0]["severity"],
        summary,
    )


class ControllerMessageTests(unittest.TestCase):
    def assert_counts_as(self, line: str, severity: str) -> dict:
        *shown, summary = severities(line)
        self.assertEqual(shown, [severity] * 3)
        self.assertEqual(summary["error_count"], int(severity == "error"))
        self.assertEqual(summary["warning_count"], int(severity == "warning"))
        return summary

    def test_a_controller_line_counts_as_what_it_says(self) -> None:
        for severity, messages in (("info", NORMAL), ("error", FAULTS), ("warning", UNKNOWN)):
            for message in messages:
                with self.subTest(severity=severity, message=message):
                    self.assert_counts_as(f"mpr0: {message}", severity)

    def test_a_disk_line_is_quiet_only_when_it_is_known_to_be_normal(self) -> None:
        for severity, messages in (("info", DISK_NORMAL), ("error", DISK_ERRORS), ("warning", DISK_WARNINGS)):
            for message in messages:
                with self.subTest(severity=severity, message=message):
                    self.assert_counts_as(f"(da3:mpr0:0:11:0): {message}", severity)

    def test_the_summary_line_says_how_many_controller_lines_are_errors(self) -> None:
        start = "\n".join(f"mpr0: {message}" for message in NORMAL[2:4])
        healthy = parse_mpr_dmesg_events(start)["by_controller"]["mpr0"]
        faulty = parse_mpr_dmesg_events(f"{start}\nmpr0: {FAULTS[0]}")["by_controller"]["mpr0"]
        unknown = parse_mpr_dmesg_events(f"{start}\nmpr0: {UNKNOWN[0]}")["by_controller"]["mpr0"]
        self.assertEqual(healthy["operator_summary"], "Kernel reported 2 MPR/CAM events")
        self.assertEqual(unknown["operator_summary"], "Kernel reported 3 MPR/CAM events: 1 warning")
        self.assertEqual(faulty["operator_summary"], "Kernel reported 3 MPR/CAM events: 1 error")

    def test_a_line_under_the_scan_or_pass_name_counts_for_its_disk(self) -> None:
        healthy = (
            "REPORT LUNS. CDB: a0 00 00 00 00 00 00 00 00 10 00 00", "CAM status: SCSI Status Error",
            "SCSI status: Check Condition", "SCSI sense: UNIT ATTENTION asc:29,0 (Power on, reset, or bus device reset occurred)",
            "Retrying command (per sense data)",
            # A healthy disk that still spins up.
            "SCSI sense: NOT READY asc:4,1 (Logical unit is in process of becoming ready)",
            "Retrying command, 3 more tries remain",
            # A healthy disk that does not know an optional command.
            "SCSI sense: ILLEGAL REQUEST asc:20,0 (Invalid command operation code)", "Error 22, Unretryable error",
        )
        lines = [f"(probe0:mpr0:0:11:0): {message}" for message in healthy] + [
            "(pass3:mpr0:0:11:0): passmemsetup: data length 131072 > max allowed 65536 bytes",
            "(pass4:mpr0:0:12:0): INQUIRY. CDB: 12 00 00 00 24 00 length 36 SMID 9 Command timeout on target 12(0x000c)",
            "(probe1:mpr0:0:13:0): SCSI sense: HARDWARE FAILURE asc:44,0 (Internal target failure)",
        ]
        # The enclosure behind the same target is not the disk.
        lines.append("(pass7:mpr0:0:11:1): SCSI sense: HARDWARE FAILURE asc:44,0 (Internal target failure)")
        parsed = parse_mpr_dmesg_events("\n".join(lines), {"mpr0:0:11:0": "da3", "mpr0:0:12:0": "da4"})
        by_device = parsed["by_device"]
        counts = {name: (item["error_count"], item["warning_count"]) for name, item in by_device.items()}
        # No disk is known at target 13: the kernel's own name stays.
        self.assertEqual(counts, {"da3": (0, 0), "da4": (1, 0), "probe1": (1, 0), "pass7": (1, 0)})
        targets = {key: item["error_count"] for key, item in parsed["by_controller_target"].items()}
        self.assertEqual(targets, {"mpr0:11:da3": 0, "mpr0:12:da4": 1})

    def test_a_sense_event_has_its_decoded_severity_everywhere(self) -> None:
        cases = {
            "UNIT ATTENTION asc:29,7 (I_T nexus loss occurred)": "error",
            "UNIT ATTENTION asc:29,1 (Power on occurred)": "warning",
            # No rule for the code: the disk's own word stands.
            "HARDWARE ERROR asc:7f,7e (Unknown hardware fault)": "error",
            "NO SENSE asc:0,0 (No additional sense information)": "info",
        }
        for sense, severity in cases.items():
            with self.subTest(sense=sense):
                self.assert_counts_as(f"(da3:mpr0:0:11:0): SCSI sense: {sense}", severity)


class BmcControllerNumberTests(unittest.TestCase):
    def fabric(self, *controller_ids: int | None) -> SasFabricSnapshot:
        slots = [
            SlotView(
                slot=index, slot_label=f"{index:02d}", row_index=0, column_index=index, present=True,
                state=SlotState.healthy, raw_status={"bmc_physical_index": index, "bmc_controller_id": number},
            )
            for index, number in enumerate(controller_ids)
        ]
        return build_sas_fabric_snapshot(
            system=SystemConfig(id="bmc", label="BMC", truenas=TrueNASConfig(platform="ipmi")),
            snapshot=InventorySnapshot(slots=slots, refresh_interval_seconds=30),
            ssh_outputs={},
        )

    def test_any_mix_of_bmc_controller_numbers_draws_the_map(self) -> None:
        cases = {
            (None,): ("ipmi", {"BMC slot inventory": [0]}),
            (0,): ("0", {"BMC controller 0": [0]}),
            (1,): ("1", {"BMC controller 1": [0]}),
            (1, 0): ("0, 1", {"BMC controller 0": [1], "BMC controller 1": [0]}),
            (None, 0, 10, 2): (
                "0, 2, 10",
                {"BMC slot inventory": [0], "BMC controller 0": [1], "BMC controller 10": [2], "BMC controller 2": [3]},
            ),
        }
        for numbers, (name, paths) in cases.items():
            with self.subTest(controller_ids=numbers):
                # Through the JSON the page and the API are given.
                payload = json.loads(self.fabric(*numbers).model_dump_json())
                controllers = [node for node in payload["nodes"] if node["kind"] == "controller"]
                self.assertEqual([node["raw_id"] for node in controllers], [name])
                self.assertEqual(controllers[0]["raw"]["device"], name)
                self.assertEqual({path["label"]: path["slots"] for path in payload["paths"]}, paths)
                bays = {node["slot"]: node["raw"]["bmc_controller_id"] for node in payload["nodes"] if node["kind"] == "bay"}
                self.assertEqual(bays, dict(enumerate(numbers)))


if __name__ == "__main__":
    unittest.main()
