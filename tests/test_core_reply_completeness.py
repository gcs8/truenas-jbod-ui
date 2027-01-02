"""CORE mprutil replies are complete only when every printed row was understood.

A device list is read whole only when every row carrying a SAS address was
understood, as one of the device types mprutil prints (#1279). A dedicated
list or adapter reply in which the utility reported an error is not read,
exactly as the same text under a `show all` section label is not (#1281). An
adapter PHY table is read whole only when each printed PHY number matches its
position, counting the positions that discovery messages hold (#1282).
"""

import unittest

from app.services.sas_fabric_parsers import parse_mpr_adapter_detail, parse_mpr_device_list, parse_mpr_devices
from tests.test_core_fabric_legacy_controller import (
    DEVICE_ADDRESS,
    DEVICES_HEADING,
    LISTS_MISSING_WARNING,
    PHY_TABLE_WARNING,
    SELECTED_ENCLOSURE,
    _adapter_phy_row,
    _core_fabric,
    _healthy_unit,
    _inventory_slot,
    _printed_adapter,
    _printed_device_row,
    _show_all,
)

# Every device type mprutil's get_device_type() prints, padded to its width.
MPRUTIL_DEVICE_TYPES = (
    "SEP Target",
    "ATAPI Target",
    "SAS Target",
    "STP Target",
    "SMP Target",
    "SATA Target",
    "SAS Initiator",
    "SATA Initiator",
    "No Device",
    "Unknown Device",
)
DEVICE_ERROR = "mprutil: Error retrieving device page: Input/output error\n"
ENCLOSURE_ERROR = "mprutil: Error retrieving enclosure page: Input/output error\n"
EXPANDER_ERROR = "mprutil: Error retrieving expander page 0: Input/output error\n"
ADAPTER_ERROR = "mprutil: Error retrieving SAS IO Unit page 0\n"


def _device_row(kind: str, handle: int = 0x0B, enclosure: str = "0010") -> str:
    row = _printed_device_row(enclosure)
    return row.replace("SAS Target    ", f"{kind:<13} ").replace(" 000b ", f" {handle:04x} ")


def _device_list(*kinds: str) -> str:
    return DEVICES_HEADING + "".join(_device_row(kind, 0x0B + index) for index, kind in enumerate(kinds)) + "\n"


def _fabric(outputs: dict[str, str]):
    return _core_fabric(outputs, slots=[_inventory_slot()], selected=SELECTED_ENCLOSURE)


def _enclosure_metrics(fabric) -> list[dict]:
    return [node.metrics for node in fabric.nodes if node.kind == "mpr-enclosure"]


def _adapter(rows: str) -> str:
    return _printed_adapter([]).replace("Device\n\n", f"Device\n{rows}\n")


DISCOVERY = "Discovery still in progress\n"


class CoreDeviceTypeCompletenessTests(unittest.TestCase):
    """#1279: every device type mprutil prints is a row; a row not understood leaves the list not read."""

    def test_every_printed_device_type_is_a_row(self) -> None:
        for kind in MPRUTIL_DEVICE_TYPES:
            with self.subTest(kind):
                rows = parse_mpr_devices(_device_list(kind))
                self.assertEqual(
                    [(row["device"], row["sas_address"], row["enclosure_handle"]) for row in rows],
                    [(kind, DEVICE_ADDRESS, "0010")],
                )
        self.assertEqual(len(parse_mpr_devices(_device_list(*MPRUTIL_DEVICE_TYPES))), len(MPRUTIL_DEVICE_TYPES))

    def test_mixed_list_counts_every_device_in_the_enclosure(self) -> None:
        for kinds in (("SAS Target", "STP Target"), ("STP Target",), ("SATA Target", "ATAPI Target", "SAS Initiator")):
            with self.subTest(kinds):
                fabric = _fabric({**_healthy_unit(), "mprutil -u 0 show devices": _device_list(*kinds)})
                self.assertEqual(fabric.raw["controller_read"]["lists"]["mpr0"]["devices"], "read")
                [enclosure] = _enclosure_metrics(fabric)
                self.assertEqual(enclosure["device_count"], len(kinds))
                self.assertNotIn("not_read", enclosure)
                self.assertEqual(fabric.warnings, [])

    def test_row_that_is_not_understood_withholds_the_device_count(self) -> None:
        unknown_type = _device_row("Mystery Thing", 0x0C)
        lost_columns = f"00   11    {DEVICE_ADDRESS} 000c    000a      SAS Target\n"
        for name, bad_row in {"unknown type": unknown_type, "lost columns": lost_columns}.items():
            for label, outputs in {
                "dedicated": {**_healthy_unit(), "mprutil -u 0 show devices": DEVICES_HEADING + _device_row("SAS Target") + bad_row + "\n"},
                "show all": {"mprutil -u 0 show all": _show_all().replace(_device_row("SAS Target"), _device_row("SAS Target") + bad_row)},
            }.items():
                with self.subTest(name, source=label):
                    fabric = _fabric(outputs)
                    self.assertEqual(fabric.raw["controller_read"]["lists"]["mpr0"]["devices"], "unreadable")
                    [enclosure] = _enclosure_metrics(fabric)
                    # The surviving row is not published as a whole count.
                    self.assertEqual((enclosure["device_count"], enclosure.get("not_read")), (None, ["device_count"]))

    def test_notice_lines_without_a_device_row_keep_the_list_read(self) -> None:
        # Control: text that is not a device row is not a malformed device row.
        listing = DEVICES_HEADING + _device_row("SAS Target") + "synthetic notice text\n\n"
        fabric = _fabric({**_healthy_unit(), "mprutil -u 0 show devices": listing})
        self.assertEqual(fabric.raw["controller_read"]["lists"]["mpr0"]["devices"], "read")
        self.assertEqual([metrics["device_count"] for metrics in _enclosure_metrics(fabric)], [1])
        self.assertEqual(fabric.warnings, [])


class CoreDedicatedReplyUtilityErrorTests(unittest.TestCase):
    """#1281: a utility error leaves a dedicated reply not read, as it does a `show all` section."""

    def test_dedicated_list_reply_with_a_utility_error_is_not_read(self) -> None:
        healthy = _healthy_unit()
        for subcommand, error in (("enclosures", ENCLOSURE_ERROR), ("expanders", EXPANDER_ERROR), ("devices", DEVICE_ERROR)):
            label = subcommand.capitalize()
            dedicated = {**healthy, f"mprutil -u 0 show {subcommand}": healthy[f"mprutil -u 0 show {subcommand}"] + error}
            composite = {"mprutil -u 0 show all": _show_all().replace(
                f"{label}:\n{healthy[f'mprutil -u 0 show {subcommand}']}",
                f"{label}:\n{healthy[f'mprutil -u 0 show {subcommand}']}{error}",
            )}
            states = {}
            for source, outputs in {"dedicated": dedicated, "show all": composite}.items():
                with self.subTest(subcommand, source=source):
                    fabric = _fabric(outputs)
                    read = fabric.raw["controller_read"]
                    states[source] = (read["lists"], read["counts"], fabric.warnings)
                    self.assertEqual(read["lists"]["mpr0"][subcommand], "not_read")
                    if subcommand == "devices":
                        # An unread device list alone leaves overall status unchanged.
                        [enclosure] = _enclosure_metrics(fabric)
                        self.assertEqual((enclosure["device_count"], enclosure.get("not_read")), (None, ["device_count"]))
                    else:
                        self.assertEqual(read["counts"][subcommand], "partial")
                        self.assertIn(LISTS_MISSING_WARNING, fabric.warnings)
            with self.subTest(subcommand, source="dedicated equals show all"):
                self.assertEqual(states["dedicated"], states["show all"])

    def test_dedicated_adapter_reply_with_a_utility_error_leaves_its_phy_table_not_read(self) -> None:
        adapter = _printed_adapter([True, False]) + ADAPTER_ERROR
        fabric = _fabric({**_healthy_unit(), "mprutil -u 0 show adapter": adapter})
        [controller] = [node.metrics for node in fabric.nodes if node.kind == "controller"]
        self.assertEqual((controller["phy_count"], controller.get("not_read")), (None, ["phy_count", "linked_phy_count"]))
        self.assertIn(PHY_TABLE_WARNING, fabric.warnings)

    def test_dedicated_replies_without_an_error_stay_read(self) -> None:
        # Control: the same replies without the error line read whole.
        fabric = _fabric(_healthy_unit())
        read = fabric.raw["controller_read"]
        self.assertEqual(read["lists"]["mpr0"], {"expanders": "read", "enclosures": "read", "devices": "read"})
        self.assertEqual(read["counts"], {count: "complete" for count in ("controllers", "paths", "expanders", "enclosures")})
        self.assertEqual(fabric.warnings, [])


class CoreAdapterPhyOrderTests(unittest.TestCase):
    """#1282: each printed PHY number must be its own position, discovery lines included."""

    def test_rows_out_of_printed_order_are_not_read_whole(self) -> None:
        row = _adapter_phy_row
        for name, rows in {
            "discovery then 2 then 1": DISCOVERY + row(2, attached=True) + row(1, attached=True),
            "1 then 0": row(1, attached=True) + row(0, attached=True),
            "0, 2, 1": row(0, attached=True) + row(2, attached=True) + row(1, attached=True),
            "1, discovery then 0": row(1, attached=True) + DISCOVERY + row(0, attached=True),
        }.items():
            with self.subTest(name):
                detail = parse_mpr_adapter_detail(_adapter(rows))
                self.assertEqual(
                    (detail["phy_table"], detail["phy_count"], detail["linked_phy_count"]), ("rejected", None, None)
                )
                fabric = _fabric({**_healthy_unit(), "mprutil -u 0 show adapter": _adapter(rows)})
                [controller] = [node.metrics for node in fabric.nodes if node.kind == "controller"]
                self.assertEqual(controller.get("not_read"), ["phy_count", "linked_phy_count"])
                self.assertIn(PHY_TABLE_WARNING, fabric.warnings)

    def test_rows_in_printed_order_with_discovery_positions_are_read(self) -> None:
        # Controls: legal orderings keep their printed rows and add no warning.
        row = _adapter_phy_row
        for name, (rows, counts) in {
            "0, discovery, 2": (row(0, attached=True) + DISCOVERY + row(2, attached=True), (2, 2)),
            "discovery, 1, 2": (DISCOVERY + row(1, attached=True) + row(2, attached=False), (2, 1)),
            "0, 1": (row(0, attached=True) + row(1, attached=True), (2, 2)),
        }.items():
            with self.subTest(name):
                detail = parse_mpr_adapter_detail(_adapter(rows))
                self.assertEqual((detail["phy_table"], detail["phy_count"], detail["linked_phy_count"]), ("read", *counts))
                fabric = _fabric({**_healthy_unit(), "mprutil -u 0 show adapter": _adapter(rows)})
                self.assertEqual(fabric.warnings, [])


class CoreMprutilFixedColumnAndReasonTests(unittest.TestCase):
    """#2337: real FreeBSD mps_show.c fixed-column rows and unread-list reasons."""

    def test_real_mpsutil_fixed_column_row_shapes_are_accepted_without_shifting(self) -> None:
        # Exact `printf("%-10s%-17s%-8s%-10s%-14s%-6s%-5s%-6s%d\n", ...)` rows from mps_show.c.
        def row(bt: str, n: int, h: str, p: str, dev: str, spd: str, enc: str, slt: str, wdt: int) -> str:
            return f"{bt:<10}{f'5{n:015x}':<17}{h:<8}{p:<10}{dev:<14}{spd:<6}{enc:<5}{slt:<6}{wdt}\n"

        cases = [
            ("blank enc and slot", row("", 10, "0009", "0001", "SMP Target", "12 ", "    ", "  ", 4),
             (None, None, f"5{10:015x}", "0009", "0001", "SMP Target", "12", None, None)),
            ("blank speed with enc and slot", row("", 11, "000a", "0009", "SEP Target", "", "0010", "00", 1),
             (None, None, f"5{11:015x}", "000a", "0009", "SEP Target", None, "0010", "00")),
            ("blank speed and blank enc and slot", row("", 12, "000c", "0009", "SEP Target", "", "    ", "  ", 1),
             (None, None, f"5{12:015x}", "000c", "0009", "SEP Target", None, None, None)),
            ("SATA Initiator touching speed", row("00   01", 13, "000d", "0009", "SATA Initiator", "6.0", "0010", "01", 1),
             ("00", "01", f"5{13:015x}", "000d", "0009", "SATA Initiator", "6.0", "0010", "01")),
            ("Unknown Device touching unknown speed", row("00   02", 14, "000e", "0009", "Unknown Device", "???", "0010", "02", 1),
             ("00", "02", f"5{14:015x}", "000e", "0009", "Unknown Device", "???", "0010", "02")),
            ("wide target touching SAS address", row("00   10000", 15, "000f", "0009", "SAS Target", "12 ", "0010", "03", 1),
             ("00", "10000", f"5{15:015x}", "000f", "0009", "SAS Target", "12", "0010", "03")),
            ("wide bus and target touching SAS address", row("100   1000", 16, "0011", "0009", "SAS Target", "12 ", "0010", "04", 1),
             ("100", "1000", f"5{16:015x}", "0011", "0009", "SAS Target", "12", "0010", "04")),
        ]
        for name, line, expected in cases:
            with self.subTest(name):
                rows, rejected = parse_mpr_device_list(DEVICES_HEADING + line)
                self.assertEqual((rejected, len(rows)), (0, 1))
                r = rows[0]
                self.assertEqual(
                    (r["bus"], r["target"], r["sas_address"], r["handle"], r["parent"],
                     r["device_type"], r["speed"], r["enclosure_handle"], r["slot"]),
                    expected,
                )
        fabric = _fabric({**_healthy_unit(), "mprutil -u 0 show devices": DEVICES_HEADING + _device_row("SAS Target") + "".join(c[1] for c in cases)})
        self.assertEqual(fabric.raw["controller_read"]["lists"]["mpr0"]["devices"], "read")
        self.assertNotIn("list_reasons", fabric.raw["controller_read"])

    def test_partial_blank_or_malformed_touching_rows_stay_rejected(self) -> None:
        addr = f"5{20:015x}"
        for name, bad_row in {
            "blank enc with non-blank slot": f"00   01   {addr} 000c    0009      SAS Target    12          01    1\n",
            "non-blank enc with blank slot": f"00   01   {addr} 000c    0009      SAS Target    12    0010       1\n",
            "touching target over uint16 limit": f"00   70000{addr} 000c    0009      SAS Target    12    0010 01    1\n",
            "touching target with unknown device": f"00   10000{addr} 000c    0009      Mystery Thing 12    0010 01    1\n",
        }.items():
            with self.subTest(name):
                rows, rejected = parse_mpr_device_list(DEVICES_HEADING + _device_row("SAS Target") + bad_row)
                self.assertEqual((len(rows), rejected), (1, 1))

    def test_unread_devices_list_reports_reason_without_address(self) -> None:
        addr = f"5{25:015x}"
        bad = f"00   01   {addr} 000c    0009      Mystery Thing 12    0010 01    1\n"
        no_dev = {k: v for k, v in _healthy_unit().items() if k != "mprutil -u 0 show devices"}
        cases = [
            ("not allowed via sudo", no_dev, [{"context": "sas_fabric_mprutil_devices", "controller": "mpr0", "reason": "sudo_password_required"}], {"reason": "not_allowed"}),
            ("not allowed via mprutil error", {**_healthy_unit(), "mprutil -u 0 show devices": "mprutil: mps_open: Permission denied\n"}, None, {"reason": "not_allowed"}),
            ("failed via ssh", no_dev, [{"context": "sas_fabric_mprutil_devices", "controller": "mpr0", "reason": "ssh_command_failed"}], {"reason": "failed"}),
            ("failed via utility error", {**_healthy_unit(), "mprutil -u 0 show devices": DEVICE_ERROR}, None, {"reason": "failed"}),
            ("two rejected rows", {**_healthy_unit(), "mprutil -u 0 show devices": DEVICES_HEADING + _device_row("SAS Target") + bad * 2}, None, {"reason": "rejected_rows", "rejected_rows": 2}),
            ("unreadable reply", {**_healthy_unit(), "mprutil -u 0 show devices": "unexpected text only\n"}, None, {"reason": "unreadable"}),
        ]
        for name, outputs, failures, expected in cases:
            with self.subTest(name):
                fabric = _core_fabric(outputs, slots=[_inventory_slot()], selected=SELECTED_ENCLOSURE, command_failures=failures)
                self.assertEqual(fabric.raw["controller_read"]["list_reasons"]["mpr0"]["devices"], expected)
                self.assertEqual(fabric.controllers[0]["mpr_list_reasons"]["devices"], expected)
                self.assertNotIn(addr, str(fabric.raw["controller_read"]["list_reasons"]))


if __name__ == "__main__":
    unittest.main()
