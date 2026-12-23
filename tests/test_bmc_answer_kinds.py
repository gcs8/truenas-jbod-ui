"""A BMC without a RAID controller list is not a BMC that could not be read (#1979).

A: it answered and has no such list, so its Redfish list stands alone and is
drawn. B: the read failed, so the order of the Redfish disks numbers no bay.
Made-up BMC on a local socket, made-up SSH replies.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.models.domain import slot_occupancy
from app.services import supermicro_bmc
from app.services.snapshot_redaction import SnapshotRedactor
from history_service.scope_enumeration import scope_skip_reason
from tests.bmc_fixtures import DRIVES, FakeBMC
from tests.test_bmc_unread_bays import FATTWIN, GENERIC, BmcHistoryHost, BmcHost

LOGIN, PAGE, COUNT = "/cgi/login.cgi", "/cgi/url_redirect.cgi", "Get_BrcmStorCtrlAttr.XML"
REDFISH_1, REDFISH_2 = (f"/redfish/v1/Systems/1/SimpleStorage/{number}" for number in (1, 2))
REDFISH = [{"Name": f"Physical Drive {slot}", "Model": "SYN-DISK"} for slot in (4, 5)]
OLD_PAGE = "<html>a storage page without a token</html>"
A = {
    "sign-in page is not there": {LOGIN: 404},
    "storage page is not there": {PAGE: 404},
    "storage page is gone": {PAGE: 410},
    "request is not implemented": {COUNT: 501},
    "answer without the element": {COUNT: "<IPMI/>"},
    "answer without a count": {COUNT: "<IPMI><BrcmStorCtrlAttr/></IPMI>"},
    "count of 0": {COUNT: '<IPMI><BrcmStorCtrlAttr ctrl_found_num="0"/></IPMI>'},
    "older page without a token": {PAGE: OLD_PAGE, COUNT: "<IPMI/>"},
}
B = {
    "server error": {LOGIN: 503},
    "connection dropped": {LOGIN: None},
    "timeout": {COUNT: 1.0},
    "sign-in refused": {LOGIN: "Invalid Username or Password"},
    "sign-in forbidden": {LOGIN: 403},
    "sign-in page instead of XML": {COUNT: '<html xmlns="http://www.w3.org/1999/xhtml"><body/></html>'},
    "cut XML": {COUNT: "<IPMI><BrcmStorCtrl"},
    "empty answer": {COUNT: ""},
    "error answer": {COUNT: '<IPMI><STATUS ERROR="1"/></IPMI>'},
    "unreadable count": {COUNT: '<IPMI><BrcmStorCtrlAttr ctrl_found_num="x"/></IPMI>'},
    "too many controllers": {COUNT: '<IPMI><BrcmStorCtrlAttr ctrl_found_num="65"/></IPMI>'},
    "reply over the limit": {COUNT: "<IPMI>" + " " * 5000 + "</IPMI>"},
    "counted controller answers 404": {f"{DRIVES} (0,0)": 404},
    "Redfish incomplete": {LOGIN: 404, REDFISH_2: 500},
}


class BmcAnswerKindTests(BmcHost):
    def fake(self, fail=None, controllers=((0, 1), (4, 5))) -> FakeBMC:
        self.root = Path(tempfile.mkdtemp(dir=self.root))
        bmc = FakeBMC(list(controllers), redfish_devices=REDFISH)
        bmc.fail = dict(fail or {})
        return bmc

    async def test_each_answer_draws_the_right_bays_on_both_platforms_and_both_kinds_of_layout(self) -> None:
        layouts = (("ipmi", FATTWIN, None, "----DD", "????DD"), ("ipmi", GENERIC, None, "DD????", "??????"),
                   ("esxi", FATTWIN, [0], "D---DD", "D???DD"), ("esxi", GENERIC, [0], "D?????", "D?????"))
        for kind, answers in (("A", A), ("B", B)):
            for name, fail in answers.items():
                for platform, profile, storcli, alone, failed in layouts:
                    with (self.subTest(f"{kind}: {name}", platform=platform, profile=profile),
                          patch.object(supermicro_bmc, "BMC_MAX_RESPONSE_BYTES", 4096)):
                        service = self.build(platform, self.fake(fail), profile=profile, storcli=storcli)
                        service.bmc_service.config.timeout_seconds = 0.3 if name == "timeout" else 5
                        bays, snapshot = await self.read(service)
                        self.assertEqual(bays, alone if kind == "A" else failed)
                        self.assertIs(snapshot.sources["bmc"].ok, True)
                        named = [text for text in snapshot.warnings if "not drawn" in text]
                        self.assertEqual(len(named), int(failed == "??????" and kind == "B"))
                        if named:
                            self.assert_warns(snapshot, "2 disks listed by the BMC", "number 4, number 5",
                                              "Check the BMC account", "layout with BMC bay numbers")

    async def test_a_bmc_that_once_counted_controllers_never_loses_them_by_its_answer(self) -> None:
        for name, fail in A.items():
            with self.subTest(name):
                bmc = self.fake()
                service = self.build("ipmi", bmc, profile=GENERIC)
                self.assertEqual((await self.read(service))[0], "DDDD??")
                bmc.fail = fail
                self.assertEqual((await self.read(service))[0], "??????")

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

    async def test_both_spellings_of_the_token_and_none_at_all_reach_the_disk_list(self) -> None:
        for page in ('SmcCsrfInsert ("CSRF_TOKEN", "synthetic");', OLD_PAGE):
            with self.subTest(page):
                bays, snapshot = await self.read(self.build("ipmi", self.fake({PAGE: page})))
                self.assertEqual((bays, snapshot.slots[0].serial), ("DD--DD", "SANITIZED-0"))

    async def test_an_undrawn_disk_is_named_with_its_serial_and_a_redacted_export_masks_it(self) -> None:
        bmc = self.fake({f"{DRIVES} (1,0)": 500}, controllers=([4, 5], [0, 1]))
        _bays, snapshot = await self.read(self.build("ipmi", bmc, profile=GENERIC))
        self.assert_warns(snapshot, "number 4 (serial SANITIZED-4), number 5 (serial SANITIZED-5)")
        self.assertNotIn("SANITIZED-4", SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot).model_dump_json())


class BmcAnswerHistoryTests(BmcHistoryHost):
    async def test_switching_between_answers_records_no_disk_as_removed_or_moved(self) -> None:
        gone, down, partial = {LOGIN: 404}, {LOGIN: 503}, {f"{DRIVES} (1,0)": 500}
        for platform, storcli in (("ipmi", None), ("esxi", [])):
            for profile in (FATTWIN, GENERIC):
                for name, passes in (
                    ("A B A B", (gone, down, gone, down)),
                    ("read, B, A answer, B, read", ({}, down, gone, partial, {})),
                    ("read, A answer, count of 0, read", ({}, gone, A["count of 0"], {})),
                ):
                    with self.subTest(name, platform=platform, profile=profile):
                        self.root = Path(tempfile.mkdtemp(dir=self.root))
                        bmc = FakeBMC([[0, 1], [4, 5]], redfish_devices=REDFISH)
                        bmc.fail = passes[0]
                        recorded, events, _page = await self.history(
                            self.build(platform, bmc, storcli=storcli, profile=profile),
                            *(lambda bmc=bmc, fail=fail: setattr(bmc, "fail", fail) for fail in passes[1:]),
                        )
                        self.assertEqual((recorded["broken"], events), (recorded["good"], []))
                        if platform == "ipmi" or profile == FATTWIN:
                            self.assertTrue(any(present for present, _serial in recorded["good"].values()))

    async def test_history_records_a_bmc_that_never_gives_serials_as_before(self) -> None:
        for fail in ({LOGIN: 404}, {LOGIN: 503}):
            bmc = FakeBMC([[0, 1], [4, 5]], redfish_devices=REDFISH)
            bmc.fail = fail
            service = self.build("ipmi", bmc)
            _bays, snapshot = await self.read(service)
            self.assertIsNone(scope_skip_reason(json.loads(snapshot.model_dump_json())))
            self.assertEqual([slot_occupancy(bay) for bay in snapshot.slots[4:]], ["present"] * 2)


if __name__ == "__main__":
    unittest.main()
