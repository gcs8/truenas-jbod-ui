"""What a BMC answers when it is asked for its RAID controllers (#1979).

NONE: a clear "none", so its Redfish list is the whole list. UNREAD: any other
answer or failure before the count; Redfish disks are placed as ever, but the
open bays are unknown. GAP: controllers were counted and one of them wasn't
read; only then does the order of the disks number no bay.
Made-up BMC on a local socket, made-up SSH replies.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.models.domain import slot_occupancy
from app.services import supermicro_bmc
from app.services.snapshot_redaction import SnapshotRedactor
from tests.bmc_fixtures import DRIVES, FakeBMC
from tests.test_bmc_unread_bays import FATTWIN, GENERIC, BmcHistoryHost, BmcHost

LOGIN, PAGE, COUNT = "/cgi/login.cgi", "/cgi/url_redirect.cgi", "Get_BrcmStorCtrlAttr.XML"
REDFISH_1, REDFISH_2 = (f"/redfish/v1/Systems/1/SimpleStorage/{number}" for number in (1, 2))
REDFISH = [{"Name": f"Physical Drive {slot}", "Model": "SYN-DISK"} for slot in (4, 5)]
NONE = {
    "sign-in page is not there": {LOGIN: 404},
    "sign-in page takes no POST": {LOGIN: 405},
    "storage page is gone": {PAGE: 410},
    "request is not implemented": {COUNT: 501},
    "answer without the element": {COUNT: "<IPMI/>"},
    "count of 0": {COUNT: '<IPMI>\n<BrcmStorCtrlAttr ctrl_found_num="0"/>\n</IPMI>'},
    "status without an error": {COUNT: '<IPMI><STATUS ERROR="0"/></IPMI>'},
}
UNREAD = {
    "server error": {LOGIN: 503},
    "connection dropped": {LOGIN: None},
    "timeout": {COUNT: 1.0},
    "sign-in refused": {LOGIN: "Invalid Username or Password"},
    "sign-in forbidden": {LOGIN: 403},
    "storage page without a token": {PAGE: "<html/>", COUNT: "<IPMI/>"},
    "sign-in page instead of XML": {COUNT: '<html xmlns="http://www.w3.org/1999/xhtml"><body/></html>'},
    "cut XML": {COUNT: "<IPMI><BrcmStorCtrl"},
    "empty answer": {COUNT: ""},
    "error answer": {COUNT: '<IPMI><STATUS ERROR="1"/></IPMI>'},
    "count of 0 with an error": {COUNT: '<IPMI><BrcmStorCtrlAttr ctrl_found_num="0"/><STATUS ERROR="1"/></IPMI>'},
    "failed result": {COUNT: '<IPMI><RESULT STATUS="FAIL"/></IPMI>'},
    "status text": {COUNT: "<IPMI><STATUS>FAIL</STATUS></IPMI>"},
    "text": {COUNT: "<IPMI>Unauthorized</IPMI>"},
    "other XML": {COUNT: "<SESSION_EXPIRED/>"},
    "answer without a count": {COUNT: "<IPMI><BrcmStorCtrlAttr/></IPMI>"},
    "unreadable count": {COUNT: '<IPMI><BrcmStorCtrlAttr ctrl_found_num="x"/></IPMI>'},
    "too many controllers": {COUNT: '<IPMI><BrcmStorCtrlAttr ctrl_found_num="65"/></IPMI>'},
    "reply over the limit": {COUNT: "<IPMI>" + " " * 5000 + "</IPMI>"},
    "Redfish incomplete": {LOGIN: 404, REDFISH_2: 500},
}
GAP = {
    "counted controller fails": {f"{DRIVES} (0,0)": 500},
    "counted controller is not there": {f"{DRIVES} (0,0)": 404},
    "status light request fails after the count": {"GET_UID_STATUS.XML": 500},
}


class BmcAnswerKindTests(BmcHost):
    def fake(self, fail=None, controllers=((0, 1), (4, 5))) -> FakeBMC:
        self.root = Path(tempfile.mkdtemp(dir=self.root))
        bmc = FakeBMC(list(controllers), redfish_devices=REDFISH)
        bmc.fail = dict(fail or {})
        return bmc

    async def test_each_answer_draws_the_right_bays_on_both_platforms_and_both_kinds_of_layout(self) -> None:
        # Main draws the disks of the first column for every answer.
        layouts = (("ipmi", FATTWIN, None, "----DD", "????DD", "????DD"), ("ipmi", GENERIC, None, "DD????", "DD????", "??????"),
                   ("esxi", FATTWIN, [0], "D---DD", "D???DD", "D???DD"), ("esxi", GENERIC, [0], *["D?????"] * 3))
        for kind, answers in enumerate((NONE, UNREAD, GAP)):
            for name, fail in answers.items():
                for platform, profile, storcli, *expected in layouts:
                    with (self.subTest(name, platform=platform, profile=profile),
                          patch.object(supermicro_bmc, "BMC_MAX_RESPONSE_BYTES", 4096)):
                        service = self.build(platform, self.fake(fail), profile=profile, storcli=storcli)
                        service.bmc_service.config.timeout_seconds = 0.3 if name == "timeout" else 5
                        bays, snapshot = await self.read(service)
                        self.assertEqual(bays, expected[kind])
                        self.assertIs(snapshot.sources["bmc"].ok, True)
                        if answers is not NONE and platform == "ipmi":
                            self.assert_warns(snapshot, "unknown, not empty")
                        self.assertEqual(any("not drawn" in text for text in snapshot.warnings), expected[kind] == "??????")
                        if expected[kind] == "??????":
                            self.assert_warns(snapshot, "2 disks listed by the BMC", "number 4, number 5",
                                              "layout with BMC bay numbers")

    async def test_a_web_page_in_reply_to_the_status_light_hides_no_disk(self) -> None:
        bays, snapshot = await self.read(self.build("ipmi", self.fake({"GET_UID_STATUS.XML": "<html/>"})))
        self.assertEqual((bays, snapshot.slots[0].serial), ("DD--DD", "SANITIZED-0"))

    async def test_a_raid_card_list_with_a_gap_is_not_covered_by_a_bmc_without_one(self) -> None:
        for name, fail, complete, expected in (
            ("card read", {LOGIN: 404}, True, "D---DD"),
            ("card list cut short", {LOGIN: 404}, False, "D???DD"),
            ("BMC has no disk list, card read", {LOGIN: 404, REDFISH_1: 404}, True, "D-----"),
            ("BMC has no disk list, card list cut short", {LOGIN: 404, REDFISH_1: 404}, False, "D?????"),
        ):
            with self.subTest(name):
                bays, _snapshot = await self.read(self.build("esxi", self.fake(fail), storcli=[0], complete=complete))
                self.assertEqual(bays, expected)

    async def test_an_undrawn_disk_is_named_with_its_serial_and_a_redacted_export_masks_it(self) -> None:
        bmc = self.fake({f"{DRIVES} (1,0)": 500}, controllers=([4, 5], [0, 1]))
        _bays, snapshot = await self.read(self.build("ipmi", bmc, profile=GENERIC))
        self.assert_warns(snapshot, "number 4 (serial SANITIZED-4), number 5 (serial SANITIZED-5)")
        self.assertNotIn("SANITIZED-4", SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot).model_dump_json())


class BmcAnswerHistoryTests(BmcHistoryHost):
    async def test_bays_that_go_unread_between_two_readings_keep_their_disks(self) -> None:
        for name, fail in (("sign-in fails", {LOGIN: 503}), ("controller fails", {f"{DRIVES} (1,0)": 500})):
            for platform, storcli in (("ipmi", None), ("esxi", [])):
                with self.subTest(name, platform=platform):
                    self.root = Path(tempfile.mkdtemp(dir=self.root))
                    bmc = FakeBMC([[0, 1], [4, 5]])
                    recorded, events, _page = await self.history(
                        self.build(platform, bmc, storcli=storcli),
                        *(lambda bmc=bmc, fail=fail: setattr(bmc, "fail", fail) for fail in (fail, {}, fail)),
                    )
                    self.assertEqual(sum(present for present, _serial in recorded["good"].values()), 4)
                    self.assertEqual((recorded["broken"], events), (recorded["good"], []))

    async def test_a_rear_bay_that_only_the_raid_card_lists_is_not_recorded_as_removed(self) -> None:
        zero = {COUNT: NONE["count of 0"][COUNT]}
        for name, bmc_slots, redfish, fail in (
            ("BMC lists the front only", [0], None, {}),
            ("BMC has no list", [0, 6], None, zero),
            ("BMC lists the front only through Redfish", [0, 6], [{"Name": "Physical Drive 0"}], zero),
        ):
            with self.subTest(name):
                self.root = Path(tempfile.mkdtemp(dir=self.root))
                bmc = FakeBMC([[0, 6]], redfish_devices=redfish)
                service = self.build("esxi", bmc, storcli=[0, 6])

                def change(bmc=bmc, bmc_slots=bmc_slots, fail=fail) -> None:
                    bmc.controllers, bmc.fail = [bmc_slots], fail

                recorded, events, _page = await self.history(service, change)
                rear = next(view for view in (await service.get_storage_view_runtime()).views if view.id == "fat-twin-rear")
                self.assertEqual([slot_occupancy(slot) for slot in rear.slots], ["unknown"] * 2)
                self.assertIn("the RAID card lists a disk there", " ".join(rear.warnings))
                self.assertEqual((recorded["broken"], events), (recorded["good"], []))


if __name__ == "__main__":
    unittest.main()
