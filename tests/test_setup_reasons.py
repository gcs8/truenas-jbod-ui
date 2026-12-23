"""Account setup names the real reason for a refusal and a shelf it could not read (#1809, #1821)."""

import unittest
from unittest.mock import Mock, patch

from app.services.ssh_probe import SSHCommandResult
from tests import test_account_bootstrap as bootstrap


class SetupReasonTests(unittest.TestCase):
    def setUp(self) -> None:
        # The SCALE stand-in belongs to this class; borrow it, not its tests.
        owner = next(value for value in vars(bootstrap).values() if "scale_fixture" in getattr(value, "__dict__", {}))
        self.host = owner()
        self.host.setUp()
        self.addCleanup(self.host.doCleanups)

    def test_a_refusal_after_saving_gives_the_checks_reason(self) -> None:
        root, payload, _ = self.host.scale_fixture()
        for drift, words in (
            ({"roles": ["FULL_ADMIN"]}, "without full admin access"), ({"groups": [44]}, "without full admin access"),
            ({"sudo_commands_nopasswd": ["/opt/bin/other"]}, "Offending commands: other"),
            # These reasons say that nothing was changed. That is no longer true here.
            ({"roles": None}, "Unable to verify TrueNAS SCALE sudo policy"), ({"groups": [77]}, "Unable to verify TrueNAS SCALE sudo policy"),
        ):
            with self.subTest(drift=drift):
                (root / "installed").unlink(missing_ok=True)
                self.host.drift = drift
                with self.assertRaisesRegex(ValueError, words) as raised:
                    self.host.service.bootstrap_service_account(payload)
                self.assertTrue((root / "installed").exists())
                self.assertNotIn("Nothing was changed", str(raised.exception))

    def test_a_reply_without_groups_does_not_blame_the_account(self) -> None:
        root, payload, _ = self.host.scale_fixture()
        account = dict(self.host.scale_user)
        for change in ({"groups": None}, {"group": {}}, {"group": None}):
            with self.subTest(change=change):
                self.host.scale_user = account | change
                self.assertEqual(self.host.service.preflight(payload)["code"], "scale_groups_unverified")
                self.assertFalse((root / "installed").exists())

    def test_a_shelf_that_times_out_is_named(self) -> None:
        original = bootstrap.policy_stubs

        def stubs(*args):
            return original(*args) + 'read_aes() { case "$1" in */sg4) return 124 ;; */sg5) return 1 ;; esac; ' \
                "printf '%s\\n' 'Element type: Device slot' 'device slot number: 7'; }\n"

        lines: list[str] = []
        runner = bootstrap.BootstrapPolicyEvidenceTests()
        with patch.object(bootstrap, "policy_stubs", stubs):
            done, _, _ = runner.run_policy("@includedir /etc/sudoers.d\n", banner="Sudo version 1.9.9",
                                           devices=("sg3", "sg4", "sg5"), writes=True, installed=lines)
        self.assertEqual(done.returncode, 0, done.stderr)
        rules = "\n".join(lines)
        self.assertIn("ident /dev/sg3", rules)
        self.assertNotIn("ident /dev/sg4", rules)
        self.assertNotIn("TNJ_", rules)
        answer = SSHCommandResult("x", True, "BOOTSTRAP_SERVICE_USER=jbodmap\n" + done.stdout, exit_code=0)
        payload = runner.payload().model_copy(update={"allow_write_commands": True})
        report = self.host.service._install(payload, "synthetic", "fixture", Mock(return_value=answer))
        self.assertTrue(report["ok"] and report["sudo_warning"])
        self.assertRegex(str(report["detail"]), r"/dev/sg4 did not answer in time")
        self.assertNotIn("/dev/sg5 did", str(report["detail"]))

        answer = SSHCommandResult("x", True, "BOOTSTRAP_SERVICE_USER=jbodmap\n" + done.stdout + "".join(
            f"\nTNJ_SHELF_UNREAD=/dev/sg{n}" for n in range(10, 19)), exit_code=0)
        report = self.host.service._install(payload, "synthetic", "fixture", Mock(return_value=answer))
        self.assertRegex(str(report["detail"]), "/dev/sg16 and 2 more did not answer")
