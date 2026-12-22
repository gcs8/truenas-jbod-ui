"""Offline reader and exact-mode contracts for QuantaStor multipath hosts."""
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from admin_service.services.sudo_sources import grant_notes
from app.models.domain import SlotView
from app.services.inventory import _SmartIdentityConflict
from app.services.smart_read_failure import smart_failure_reason
from app.services.ssh_probe import SSHCommandResult, SSHLocalFailure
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


def physical(root, name, state="running"):
    (root / "dev" / name).touch()
    directory = root / "sys/block" / name / "device"
    directory.mkdir(parents=True)
    (directory / "state").write_text(state + "\n")


def slot(row):
    return SlotView(slot=0, slot_label="00", row_index=0, column_index=0, raw_status={"disk_raw": row},
                    logical_unit_id=row.get("scsiId"), transport_protocol="SAS")


class MultipathPolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run_policy = bootstrap.BootstrapPolicyEvidenceTests().run_policy
        self.service = bootstrap.BootstrapSudoGrantContractTests().build_service(temp.name, "quantastor")
        self.issued = []
        self.enterContext(patch.object(self.service, "_run_ssh_commands", self.record))
        self.row = {"scsiId": "TESTLUN0001"}
        self.lookup_failure = None
        self.refuse = False
        self.smart_identity = {}
        self.lookups = []
        self.roots = {}

    async def record(self, commands, host=None):
        if commands[0].startswith("timeout "):
            self.assertEqual(len(commands), 1)
            return [self.resolve(commands[0], host)]
        self.issued.extend(bootstrap.strip_sudo_prefix(c) for c in commands)
        if self.refuse:
            return [SSHCommandResult(c, False, exit_code=1, smartctl_sudo_failure="sudo_denied") for c in commands]
        payload = {"device": {"protocol": "SCSI"}, "smart_status": {"passed": True}, **self.smart_identity}
        return [SSHCommandResult(c, True, json.dumps(payload) if " -j " in c else "Read Cache is: Enabled", exit_code=0)
                for c in commands]

    def resolve(self, command, host):
        self.lookups.append(host)
        if self.lookup_failure:
            return SSHCommandResult(command, False, local_failure=SSHLocalFailure(self.lookup_failure))
        root = self.roots.get(host, self.root)
        argv = shlex.split(command)
        self.assertEqual(argv[:4], ["timeout", "4", "/bin/sh", "-c"])
        argv[4] = argv[4].replace("cd /dev", f"cd {root}/dev").replace("/sys/block", f"{root}/sys/block")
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
            physical(root, "sdc")
            device(root, "dm-3", "mpath-" + lun, "sdc")
            device(root, "dm-12", "CRYPT-" + lun, "dm-3")
            device(root, "dm-2", "CRYPT-swap", "loop0")
            device(root, "dm-1", "LVM-fixture", "md0")
            device(root, "dm-4", "part1-mpath-" + lun)
            device(root, "dm-5", "mpath-" + lun, "sdc")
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
        grants = [line.removeprefix(RULE) for line in lines if "smartctl" in line]
        for row in [crypt, mpath, *(mpath | {"devicePath": "/dev/" + alias} for alias in aliases)]:
            candidates = self.service._build_quantastor_smart_devices(row, {}, None, None, None, disk_node="node-a")
            for candidate in candidates:
                self.issued.clear()
                if candidate == mpath["name"]:  # a display label, not a /dev link
                    await self.service._fetch_smart_summary_over_ssh([candidate], slot_view=slot(row))
                    self.assertFalse(self.issued)
                    continue
                for binary in self.service._smartctl_binary_candidates():
                    with patch.object(self.service, "_smartctl_binary_candidates", return_value=(binary,)):
                        await self.service._fetch_smart_summary_over_ssh([candidate], slot_view=slot(row))
                self.assertEqual({c.split()[-1] for c in self.issued}, {"/dev/sdc"}, candidate)
                self.assertCountEqual(grants, self.issued)
        self.issued.clear()
        for node in ("dm-2", "dm-6", "dm-7", "dm-9", "dm-5", "mapper/control", "dm-name-wrong-root"):
            summary, error = await self.service._fetch_smart_summary_over_ssh([node], slot_view=slot(crypt))
            self.assertIsNone(summary)
            self.assertEqual(getattr(error, "kind", None), "unsupported_dm")
        self.assertFalse(self.issued)
        paths = self.service._build_quantastor_smart_devices(crypt, {}, None, None, None, disk_node="node-a")
        await self.service._fetch_smart_summary_over_ssh(paths, slot_view=slot(crypt))
        self.assertEqual([c.split()[-1] for c in self.issued], ["/dev/sdc", "/dev/sdc"])
        linux = []
        result, _, _ = self.run_policy(POLICY, banner=EXACT["banner"], prepare=layout, installed=linux)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(line.endswith("/sdc") for line in linux if "smartctl" in line))

    async def test_partner_reused_minor_is_not_the_selected_lun(self):
        disks, _ = retention.QuantaStorNodeScopedRetentionTests._dm_shaped_pair()
        rows = {row["id"]: row for row in disks}
        owner = rows["node-a-crypt-0"]
        (self.root / "dev").mkdir()
        for i in range(3):
            peer = rows[f"node-b-mpath-{i}"]
            node = peer["altDevicePath"].removeprefix("/dev/")
            sd = rows[f"node-b-raw-{i}"]["altDevicePath"].removeprefix("/dev/")
            physical(self.root, sd)
            device(self.root, node, "mpath-" + peer["scsiId"], sd)
            link(self.root, peer["devicePath"].removeprefix("/dev/"), node)
        paths = self.service._build_quantastor_smart_devices(owner, {}, None, None, None, disk_node="node-a")
        _, error = await self.service._fetch_smart_summary_over_ssh(paths, slot_view=slot(owner))
        self.assertIsNotNone(error)
        self.assertFalse(self.issued)
        paths.append(rows["node-b-mpath-0"]["devicePath"])
        await self.service._fetch_smart_summary_over_ssh(paths, slot_view=slot(owner))
        self.assertEqual({c.split()[-1] for c in self.issued}, {"/dev/sdc"})

    async def test_running_physical_slave_selection_is_ordered_and_strict(self):
        (self.root / "dev").mkdir()
        device(self.root, "dm-16", "CRYPT-disk", "dm-6")
        device(self.root, "dm-6", "mpath-TESTLUN0001", "sdg", "sdf", "sde", "sdd", "sdc", "sda1", "sdb")
        for node in ("sda1", "sdb", "sdc", "sdd", "sdf", "sdg"):
            physical(self.root, node)
        physical(self.root, "sde", "offline")
        (self.root / "sys/block/sdc/partition").touch()
        (self.root / "dev/sdd").unlink()
        link(self.root, "sdd", "sdg")
        invalid = self.root / "sys/block/dm-6/slaves/sdb"
        invalid.unlink()
        invalid.touch()
        await self.service._fetch_smart_summary_over_ssh(["dm-16"], slot_view=slot(self.row))
        self.assertEqual({c.split()[-1] for c in self.issued}, {"/dev/sdf"})
        self.issued.clear()
        for node in ("sdf", "sdg"):
            (self.root / f"sys/block/{node}/device/state").write_text("offline\n")
        _, error = await self.service._fetch_smart_summary_over_ssh(["dm-16"], slot_view=slot(self.row))
        self.assertEqual(getattr(error, "kind", None), "unsupported_dm")
        self.assertFalse(self.issued)

    async def test_planned_lookup_preserves_refusals_and_owner_error_on_standby_skip(self):
        pauses = self.service._optional_ssh_backoff_until
        key = self.service._optional_ssh_backoff_key()
        with patch.dict(pauses, {key: datetime.now(UTC) + timedelta(minutes=1)}):
            _, error = await self.service._fetch_smart_summary_over_ssh(["dm-12"], slot_view=slot(self.row))
            self.assertEqual(getattr(error, "kind", None), "retry_backoff")
            self.assertFalse(self.lookups)
        self.lookup_failure = "auth_failed"
        _, error = await self.service._fetch_smart_summary_over_ssh(["dm-12"], slot_view=slot(self.row))
        self.assertEqual(getattr(error, "kind", None), "auth_failed")
        self.assertEqual(smart_failure_reason(error), "refused")
        self.assertFalse(self.issued)
        self.lookup_failure = None
        self.refuse = True
        owner = self.service.system.ssh.host
        standby = "standby.invalid"
        self.service.system.ssh.extra_hosts = [standby]
        self.roots[standby] = self.root / "standby"
        (self.roots[standby] / "dev").mkdir(parents=True)
        (self.root / "dev").mkdir()
        physical(self.root, "sdc")
        device(self.root, "dm-12", "CRYPT-disk", "dm-3")
        device(self.root, "dm-3", "mpath-TESTLUN0001", "sdc")
        _, error = await self.service._fetch_smart_summary_over_ssh(["dm-12"], hosts=[owner, standby], slot_view=slot(self.row))
        self.assertEqual(self.lookups[-2:], [owner, standby])
        self.assertEqual(getattr(error, "kind", None), "sudo_denied")
        self.assertIn("Re-run", getattr(error, "public_message", ""))

    async def test_owner_identity_mismatch_survives_standby_timeout(self):
        async def lookup(commands, host=None):
            self.lookups.append(host)
            if host == self.service.system.ssh.host:
                return [SSHCommandResult(commands[0], True, "OTHERLUN sdc\n", exit_code=0)]
            return [SSHCommandResult(commands[0], False, local_failure=SSHLocalFailure("timeout"))]

        self.service.system.ssh.extra_hosts = ["standby.invalid"]
        with patch.object(self.service, "_run_ssh_commands", lookup):
            _, error = await self.service._fetch_smart_summary_over_ssh(
                ["dm-3"], hosts=[self.service.system.ssh.host, "standby.invalid"], slot_view=slot(self.row))
        self.assertEqual(self.lookups, [self.service.system.ssh.host, "standby.invalid"])
        self.assertEqual(getattr(error, "kind", None), "unverified_dm")

    async def test_opaque_lun_without_a_direct_path_never_starts_ssh(self):
        with patch.object(self.service, "_run_ssh_planned_commands") as run:
            _, error = await self.service._fetch_smart_summary_over_ssh(
                ["dm-3"], slot_view=slot({"scsiId": "50:00:ab:cd:12:34:56:78"}))
        self.assertEqual(getattr(error, "kind", None), "unverified_dm")
        run.assert_not_awaited()

    async def test_lookup_requires_a_complete_reply_and_a_matching_lun(self):
        async def malformed(commands, host=None):
            return [SSHCommandResult(commands[0], True, "TESTLUN0001 sdc\nnoise", exit_code=0)]

        with patch.object(self.service, "_run_ssh_commands", malformed):
            _, error = await self.service._fetch_smart_summary_over_ssh(["dm-3"], slot_view=slot(self.row))
            self.assertEqual(getattr(error, "kind", None), "invalid_map_reply")
        (self.root / "dev").mkdir()
        physical(self.root, "sdab")
        wwn = "5" + "0" * 14 + "1"
        device(self.root, "dm-3", "mpath-3" + wwn, "sdab")
        for value in (None, "0x" + wwn[:-1] + "2"):
            _, error = await self.service._fetch_smart_summary_over_ssh(["dm-3"], slot_view=slot({"scsiId": value}))
            self.assertEqual(getattr(error, "kind", None), "unverified_dm")
        self.assertFalse(self.issued)
        bay = slot({})
        bay.logical_unit_id = "0x" + wwn
        await self.service._fetch_smart_summary_over_ssh(["dm-3"], slot_view=bay)
        self.assertEqual({c.split()[-1] for c in self.issued}, {"/dev/sdab"})

    async def test_scsi_designator_matches_smartctl_wwn_and_rejects_another_disk(self):
        # NAA 5 + 24-bit OUI + 36-bit device id, with a type-3 designator on the map.
        wwn = {"naa": 5, "oui": 0x00ABCD, "id": 0x123456780}
        hex_id = f"5{wwn['oui']:06x}{wwn['id']:09x}"
        row = {"scsiId": "3" + hex_id, "altDevicePath": "/dev/dm-12"}
        (self.root / "dev").mkdir()
        physical(self.root, "sdc")
        device(self.root, "dm-12", "CRYPT-disk", "dm-3")
        device(self.root, "dm-3", "mpath-" + row["scsiId"], "sdc")
        paths = self.service._build_quantastor_smart_devices(row, {}, None, None, None)
        bay = slot(row)
        bay.present = True
        bay.smart_device_names = paths
        self.smart_identity = {"wwn": wwn}
        loaded = await self.service._get_slot_smart_summary_for_slot_view(bay)
        self.assertTrue(loaded.available, loaded.message)
        self.assertEqual(loaded.smart_health_status, "PASSED")
        for identity in ({"wwn": wwn}, {"logical_unit_id": "0x" + hex_id}):
            with self.subTest(identity=next(iter(identity))):
                self.smart_identity = identity
                summary, error = await self.service._fetch_smart_summary_over_ssh(paths, slot_view=bay)
                self.assertIsNone(error)
                self.assertIsNotNone(summary)
                self.assertEqual(summary.logical_unit_id, "0x" + hex_id)
                self.assertTrue(self.service._merge_smart_summary(bay, summary).available)
        self.assertEqual({cmd.split()[-1] for cmd in self.issued}, {"/dev/sdc"})
        for identity in ({"wwn": wwn | {"id": wwn["id"] + 1}}, {"logical_unit_id": "0x" + hex_id[:-1] + "1"}):
            with self.subTest(mismatch=next(iter(identity))), self.assertRaises(_SmartIdentityConflict):
                self.smart_identity = identity
                await self.service._fetch_smart_summary_over_ssh(paths, slot_view=bay)

    def test_smart_lun_keeps_numeric_padding_equivalence_and_significant_three(self):
        padded = "0x00" + "e" * 14
        summary = self.service._parse_smart_payload_for_slot(
            slot({"scsiId": padded}), json.dumps({"logical_unit_id": padded}))
        self.assertEqual(summary.logical_unit_id, "0x" + "e" * 14)
        for width in (16, 32):
            with self.subTest(width=width), self.assertRaises(_SmartIdentityConflict):
                self.service._parse_smart_payload_for_slot(
                    slot({"scsiId": "3" + "a" * (width - 1)}), json.dumps({"logical_unit_id": "a" * (width - 1)}))

    async def test_map_identity_falls_back_only_when_a_stronger_identifier_is_unusable(self):
        (self.root / "dev").mkdir()
        physical(self.root, "sdc")
        for i, (wwid, scsi, wwn, lun) in enumerate((
            ("3" + "5a" * 8, "N/A", "wwn-0x" + "5A" * 8, None),
            ("3" + "6b" * 16, "  ", None, "naa." + "6B" * 16),
            ("3" + "5c" * 8, "N/A", None, "0x" + "5C" * 8),
            ("eui.AbC123", "scsi-EUI.abc123", None, None),
        )):
            device(self.root, f"dm-{i}", "mpath-" + wwid, "sdc")
            bay = slot({"scsiId": scsi, "wwn": wwn, "temperature": 30})
            bay.logical_unit_id = lun or wwn or scsi
            api = self.service._build_quantastor_smart_summary(bay)
            self.assertEqual(self.service._merge_smart_summary(bay, api).temperature_c, 30)
            if wwid.startswith("3"):
                self.smart_identity = {"logical_unit_id": "0x" + wwid[1:]}
            else:
                self.smart_identity = {}
            summary, error = await self.service._fetch_smart_summary_over_ssh([f"dm-{i}"], slot_view=bay)
            self.assertIsNone(error)
            self.assertIsNotNone(summary)
        bay = slot({"scsiId": "3" + "5b" * 8, "wwn": "5a" * 8})
        _, error = await self.service._fetch_smart_summary_over_ssh(["dm-0"], slot_view=bay)
        self.assertEqual(getattr(error, "kind", None), "unverified_dm")

    def test_base_rules_survive_map_overflow_and_only_installed_binaries_count(self):
        def layout(root):
            for i in range(3):
                device(root, f"dm-{i}", f"mpath-lun{i}")
                link(root, f"mapper/map{i}", f"dm-{i}")

        base = [f"disk/by-id/scsi-synthetic{i}" for i in range(1024)]
        lines = []
        done, _, _ = self.run_policy(POLICY, **EXACT, prepare=layout, devices=base, installed=lines)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(lines) - 1, 4096)
        self.assertEqual(sum("/scsi-synthetic" in line for line in lines), 4 * len(base))
        self.assertNotIn("TNJ_DM_SKIPPED", done.stdout)
        lines = []
        done, _, _ = self.run_policy(POLICY, **EXACT, prepare=layout, devices=["sdc"],
                                     binaries=("/usr/sbin/smartctl",), installed=lines)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("/usr/local", "\n".join(lines))
        self.assertEqual(len(lines) - 1, 2)
        done, _, _ = self.run_policy(POLICY, **EXACT, prepare=layout, binaries=())
        self.assertIn("sudo_no_devices", done.stderr)

    def test_continuation_boundaries_preserve_attribution_and_ineligibility(self):
        continued = RULE + "/bin/date * \\"
        files = {"end": continued, "blank": continued + "\n\nalice ALL=(root) /bin/id",
                 "comment": continued + "\n# trailing comment \\\nalice ALL=(root) /bin/id",
                 "overflow": "alice," + " \\\n" * 66 + RULE + "/bin/date *",
                 "bad": RULE + r"/bin/id --set=x\y", "bad2": RULE + r"/bin/id --set\\=ident"}
        before = files.copy()
        done, target, _ = self.run_policy(POLICY, fragments=files, remove=True, listing="(root) /bin/date *")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(files, before | {MANAGED: files[MANAGED]})
        notes = grant_notes(done.stdout.replace(str(Path(target).parents[2]), ""))
        for name in ("end", "blank", "comment"):
            self.assertIn(f"{name}:unsafe:date:date", done.stdout)
            self.assertIn(f"/etc/sudoers.d/{name}", notes.split("Unsafe or unrestricted arguments for date:")[-1])
        self.assertIn("/etc/sudoers.d/overflow", notes)
        self.assertEqual(notes.count("unsupported backslash escape"), 2)

    def test_key_only_preflight_does_not_offer_managed_file_for_removal(self):
        done, _, _ = self.run_policy(POLICY, preflight=True, install=False, fragments={MANAGED: RULE + "/bin/id -u"},
                                     listing="(root) /bin/id -u")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("TNJ_GRANT=eligible", done.stdout)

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