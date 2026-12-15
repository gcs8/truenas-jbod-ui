"""Offline reader and exact-mode contracts for QuantaStor multipath hosts."""
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from admin_service.services.sudo_sources import grant_notes
from app.services.ssh_probe import SSHCommandResult
from tests import test_account_bootstrap as bootstrap
from tests import test_disk_retention_accounting as retention
from tests.sudo_policy_fixture import MANAGED, RULE


POLICY = "@includedir /etc/sudoers.d\n"
EXACT = dict(platform="quantastor", banner="Sudo version 1.9.9")


def device(root, node, uuid, *slaves):
    (root / "dev" / node).touch()
    directory = root / "sys/block" / node
    (directory / "dm").mkdir(parents=True)
    (directory / "dm/uuid").write_text(uuid + "\n")
    (directory / "slaves").mkdir()
    for slave in slaves:
        (directory / "slaves" / slave).symlink_to("../../" + slave)


def link(root, name, node):
    alias = root / "dev" / name
    alias.parent.mkdir(parents=True, exist_ok=True)
    alias.symlink_to(root / "dev" / node)


class MultipathPolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run_policy = bootstrap.BootstrapPolicyEvidenceTests().run_policy
        self.service = bootstrap.BootstrapSudoGrantContractTests().build_service(temp.name, "quantastor")
        self.issued = []
        self.enterContext(patch.object(self.service, "_run_ssh_commands", self.record))
        self.enterContext(patch.object(self.service, "_run_ssh_command", self.resolve))

    async def record(self, commands, host=None):
        self.issued.extend(bootstrap.strip_sudo_prefix(c) for c in commands)
        return [SSHCommandResult(c, True, '{"device":{"protocol":"SCSI"},"smart_status":{"passed":true}}',
                                 exit_code=0) for c in commands]

    async def resolve(self, command, host=None, *, timeout_seconds):
        self.assertLessEqual(timeout_seconds, 5)
        argv = shlex.split(command)
        self.assertEqual(argv[:4], ["timeout", "4", "/bin/sh", "-c"])
        argv[4] = argv[4].replace("cd /dev", f"cd {self.root}/dev").replace("/sys/block", f"{self.root}/sys/block")
        argv[4] = argv[4].replace('-b "$node"', '-f "$node"')
        result = subprocess.run(argv, capture_output=True, text=True, timeout=5, env={"PATH": "/usr/bin:/bin"})
        self.assertEqual(result.returncode, 0, result.stderr)
        return SSHCommandResult(command, True, result.stdout, exit_code=0)

    async def test_exact_multipath_policy_matches_reader_commands(self):
        disks, _ = retention.QuantaStorNodeScopedRetentionTests._dm_shaped_pair()
        rows = {row["id"]: row for row in disks}
        crypt, mpath = rows["node-a-crypt-0"], rows["node-a-mpath-0"]
        lun = mpath["scsiId"]
        aliases = ["mapper/mpatha", f"disk/by-dmuuid/mpath-{lun}", f"disk/by-id/dm-uuid-mpath-{lun}",
                   "disk/by-id/dm-name-mpatha", "dm-name-mpatha"]

        def layout(root):
            (root / "dev").mkdir(exist_ok=True)
            (root / "dev/sdc").touch()
            device(root, "dm-3", "mpath-" + lun, "sdc")
            device(root, "dm-12", "CRYPT-" + lun, "dm-3")
            device(root, "dm-2", "CRYPT-swap", "loop0")
            device(root, "dm-1", "LVM-fixture", "md0")
            device(root, "dm-4", "part1-mpath-" + lun)
            device(root, "dm-5", "mpath-partition")
            (root / "sys/block/dm-5/partition").touch()
            device(root, "dm-6", "CRYPT-multiple", "dm-3", "dm-1")
            device(root, "dm-7", "CRYPT-other", "dm-1")
            device(root, "dm-9", "CRYPT-empty")
            for name in aliases:
                link(root, name, "dm-3")
            for name in (crypt["name"], crypt["devicePath"].removeprefix("/dev/")):
                link(root, name, "dm-12")
            for name in ("dm-8", "mapper/bad-part1", "dm-name-bad,ALL", "dm-name-bad\ndm-3"):
                link(root, name, "dm-3")
            link(root, "mapper/control", "dm-1")
            (root / "dev/dm-name-regular").touch()
            (root / "dev/other").mkdir()
            (root / "dev/other/dm-3").touch()
            link(root, "dm-name-wrong-root", "other/dm-3")

        layout(self.root)
        lines = []
        result, _, _ = self.run_policy(POLICY, **EXACT, prepare=layout, installed=lines)
        self.assertEqual(result.returncode, 0, result.stderr)
        grants = [line.removeprefix(RULE) for line in lines if "smartctl" in line and not line.endswith("/sdc")]
        for row in [crypt, mpath, *(mpath | {"devicePath": "/dev/" + alias} for alias in aliases)]:
            candidates = self.service._build_quantastor_smart_devices(row, {}, None, None, None, disk_node="node-a")
            for candidate in candidates:
                start = len(self.issued)
                for binary in self.service._smartctl_binary_candidates():
                    with patch.object(self.service, "_smartctl_binary_candidates", return_value=(binary,)):
                        await self.service._fetch_smart_summary_over_ssh([candidate])
                if row is crypt:
                    self.assertEqual({c.split()[-1] for c in self.issued[start:]}, {"/dev/dm-3"}, candidate)
        self.assertEqual({c.split()[-1] for c in self.issued}, {"/dev/" + n for n in ["dm-3", *aliases]})
        self.assertCountEqual(grants, set(self.issued))
        self.issued.clear()
        for node in ("dm-2", "dm-6", "dm-7", "dm-9", "dm-5", "mapper/control", "dm-name-wrong-root"):
            summary, error = await self.service._fetch_smart_summary_over_ssh([node])
            self.assertIsNone(summary)
            self.assertIn("multipath", getattr(error, "public_message", ""))
        self.assertFalse(self.issued)
        # All three names in the selected crypt row should coalesce into one read.
        paths = self.service._build_quantastor_smart_devices(crypt, {}, None, None, None, disk_node="node-a")
        await self.service._fetch_smart_summary_over_ssh(paths)
        self.assertEqual([c.split()[-1] for c in self.issued], ["/dev/dm-3", "/dev/dm-3"])
        linux = []
        result, _, _ = self.run_policy(POLICY, banner=EXACT["banner"], prepare=layout, installed=linux)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(line.endswith("/sdc") for line in linux if "smartctl" in line))

    def test_base_rules_survive_map_overflow_and_only_installed_binaries_count(self):
        def layout(root):
            for i in range(3):
                device(root, f"dm-{i}", f"mpath-lun{i}")
                link(root, f"mapper/map{i}", f"dm-{i}")

        # Two maps fit after 1022 base paths; no alias may displace either one.
        base = [f"disk/by-id/scsi-synthetic{i}" for i in range(1022)]
        lines = []
        done, _, _ = self.run_policy(POLICY, **EXACT, prepare=layout, devices=base, installed=lines)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(lines) - 1, 4096)
        self.assertEqual(sum("/scsi-synthetic" in line for line in lines), 4 * len(base))
        self.assertNotIn("mapper/", "\n".join(lines))
        self.assertIn("1 map", grant_notes(done.stdout))
        self.assertIn("3 alias", grant_notes(done.stdout))
        lines = []
        done, _, _ = self.run_policy(POLICY, **EXACT, prepare=layout, binaries=("/usr/sbin/smartctl",), installed=lines)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("/usr/local", "\n".join(lines))
        self.assertEqual(len(lines) - 1, 12)
        done, _, _ = self.run_policy(POLICY, **EXACT, prepare=layout, binaries=())
        self.assertIn("sudo_no_devices", done.stderr)

    def test_sources_follow_runas_tags_and_logical_lines_without_widening_removal(self):
        files = {"runas": RULE + "/bin/id -u,(root, daemon) /bin/whoami,NOPASSWD: /bin/ls",
                 "wrap": RULE + "/bin/id -u, \\\n  NOPASSWD: /bin/date *, \\\n  (root) /bin/true",
                 "args": RULE + "/bin/smartctl \\\n  *", "safe": RULE + "/bin/cat \\\n  /dev/sda",
                 "empty": RULE + r"/bin/id --set\=", MANAGED: RULE + "/bin/id -u"}
        done, target, _ = self.run_policy(POLICY + "@includedir /usr/local/etc/sudoers.d\n", both=True,
                                         active="local", fragments=files, remove=True,
                                         listing="(root) /bin/id -u,(root) /bin/whoami,/bin/ls,/bin/date *,/bin/true,/bin/smartctl *")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn(MANAGED, files)
        self.assertIn("safe:review:cat", done.stdout)
        notes = grant_notes(done.stdout.replace(str(Path(target).parents[4]), ""))
        self.assertIn("nonempty value", notes)
        for command, file in [("whoami", "runas"), ("ls", "runas"), ("date", "wrap"), ("true", "wrap"), ("smartctl", "args")]:
            self.assertIn(f"{command}: /etc/sudoers.d/{file}", notes)
