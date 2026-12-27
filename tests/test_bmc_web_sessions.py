"""Every Supermicro web session the app opens is closed again (#2042).

The real client against a made-up BMC on a local socket that counts sessions.
"""

from __future__ import annotations

import time
import unittest
from unittest.mock import patch

from app.services import supermicro_bmc
from app.services.supermicro_bmc import SupermicroBMCService
from app.services.truenas_ws import TrueNASAPIError
from tests.bmc_fixtures import DRIVES, FakeBMC

LOCATE = "Set_BrcmStorCtrlPhyDrvLocate.XML"
LOGOUT = "/cgi/logout.cgi"


class BMCWebSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bmc = FakeBMC([[0, 1], [2]])
        self.addCleanup(self.bmc.close)
        self.service = SupermicroBMCService(self.bmc.config())

    def assert_closed(self, sessions: int = 1) -> None:
        self.assertEqual(self.bmc.sessions, set())
        self.assertEqual((self.bmc.opened, self.bmc.most_open), (sessions, 1))
        self.assertEqual(self.bmc.operations.count(LOGOUT), sessions)

    def test_each_pass_and_each_light_change_uses_one_session_and_closes_it(self) -> None:
        self.assertEqual(len(self.service.fetch_inventory().drives), 3)
        self.assert_closed()
        self.assertTrue(self.service.set_uid_active(True))
        self.assertTrue(self.service.get_uid_status())
        self.service.set_drive_identify(0, 1, True)
        self.assert_closed(4)

    def test_a_light_follows_its_bay_when_the_controller_renumbered_its_drives(self) -> None:
        first = self.service.fetch_inventory().drives[0]
        bay = (first.slot_number, first.enclosure_id)
        self.service.set_drive_identify(0, first.physical_index, True, bay=bay)
        self.bmc.controllers[0].reverse()
        self.service.set_drive_identify(0, first.physical_index, True, bay=bay)
        self.assertEqual(self.bmc.lights, [("(0,0)", "1"), ("(0,1)", "1")])
        # Without a usable list nothing is lit, but a light still goes off.
        for name, fail, drives in (("no reply", {DRIVES: 500}, [1, 0]), ("no list", {DRIVES: "<IPMI/>"}, [1, 0]), ("drive pulled", {}, [1]),
                                   ("two drives for one bay", {}, [0, 0])):
            with self.subTest(name):
                self.bmc.fail, self.bmc.controllers[0] = fail, drives
                self.bmc.lights.clear()
                with self.assertRaises(TrueNASAPIError) as refused:
                    self.service.set_drive_identify(0, 0, True, bay=bay)
                self.assertTrue(refused.exception.not_dispatched)  # Other callers can use the bay again.
                self.assertEqual(self.bmc.lights, [])
                # It was lit as drive 1, so that is the light that goes off.
                self.service.set_drive_identify(0, 0, False, bay=bay)
                self.assertEqual(self.bmc.lights, [("(0,1)", "0")])
        self.assertEqual(self.bmc.sessions, set())

    def test_the_session_is_closed_after_partial_replies_and_errors(self) -> None:
        cases = (
            ("one controller fails", {f"{DRIVES} (1,0)": 500}, self.service.fetch_inventory, None),
            ("reply is not XML", {DRIVES: "<broken"}, self.service.fetch_inventory, None),
            ("no CSRF token", {"/cgi/url_redirect.cgi": "<html/>"}, self.service.get_uid_status, "CSRF"),
            ("page after sign-in fails", {"/cgi/url_redirect.cgi": 503}, self.service.get_uid_status, "request failed"),
            ("sign-in reply too large", {"/cgi/login.cgi": "x" * 5000}, self.service.get_uid_status, "larger"),
            ("UID status fails", {"GET_UID_STATUS.XML": 500}, self.service.get_uid_status, "request failed"),
            ("UID change not confirmed", {"misc_uid": "no"}, lambda: self.service.set_uid_active(True), "did not confirm"),
            ("UID readback fails", {"GET_UID_STATUS.XML": 500}, lambda: self.service.set_uid_active(True), "request failed"),
            ("locate refused", {LOCATE: "<IPMI/>"}, lambda: self.service.set_drive_identify(0, 1, True), "did not return"),
            ("locate fails", {LOCATE: 500}, lambda: self.service.set_drive_identify(0, 1, True), "request failed"),
        )
        for sessions, (name, fail, call, error) in enumerate(cases, start=1):
            with self.subTest(name), patch.object(supermicro_bmc, "BMC_MAX_RESPONSE_BYTES", 4096):
                self.bmc.fail = fail
                if error:
                    self.assertRaisesRegex(TrueNASAPIError, error, call)
                else:
                    call()
                self.assert_closed(sessions)

    def test_a_failed_or_slow_sign_out_changes_no_result_and_repeats_no_write(self) -> None:
        for name, setup in (("fails", {"fail": {LOGOUT: 500}}), ("hangs", {"sign_out_delay": 30.0})):
            with self.subTest(name), patch.object(supermicro_bmc, "BMC_SIGN_OUT_SECONDS", 0.2):
                self.bmc.fail, self.bmc.sign_out_delay = setup.get("fail", {}), setup.get("sign_out_delay", 0.0)
                self.bmc.operations.clear()
                started = time.monotonic()
                self.assertTrue(self.service.set_uid_active(True))
                self.service.set_drive_identify(0, 1, True)
                self.assertEqual(len(self.service.fetch_inventory().drives), 3)
                self.bmc.fail = {**self.bmc.fail, LOCATE: "<IPMI/>"}
                self.assertRaisesRegex(TrueNASAPIError, "did not return", lambda: self.service.set_drive_identify(0, 1, False))
                self.assertLess(time.monotonic() - started, 4)
                self.assertEqual((self.bmc.operations.count("misc_uid"), self.bmc.operations.count(LOCATE)), (1, 2))


if __name__ == "__main__":
    unittest.main()
