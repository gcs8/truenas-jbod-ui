"""Check setup against setup on a pretend host, and what a stopped setup leaves (#2064).

The shipped scripts run in /bin/sh with every host path moved into a temporary
folder. Account and sudo commands are stand-ins that edit files in that folder.
"""
from __future__ import annotations

import contextlib
import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from admin_service.services import account_bootstrap
from admin_service.services.account_bootstrap import BootstrapRefused
from admin_service.services.linux_account import setup_notes
from app.models.domain import SystemSetupBootstrapRequest
from app.services.ssh_probe import SSHCommandResult
from tests import test_account_bootstrap as bootstrap
from tests.account_bootstrap_fixture import SYNTHETIC_PUBLIC_KEY, BootstrapRemoteExecFixture

PLATFORMS = ("linux", "quantastor")
MANAGED = "etc/sudoers.d/truenas-jbod-ui-jbodmap"
# The check cannot resolve a User_Alias, so only setup finds this rule.
HIDDEN_RULE = "User_Alias JB = jbodmap\nJB ALL=(ALL) ALL\n"
PATHS = ("/usr/local/etc/", "/usr/etc/", "/etc/", "/dev", "/sys/class/", "/var/mail/", "/var/spool/mail/",
         "/var/lib/truenas-jbod-ui")

HOST = r'''
import os, re, shutil, signal, sys
from pathlib import Path
name, args, root = Path(sys.argv[0]).name, sys.argv[1:], Path(os.environ["ROOT"])
faults = os.environ["FAULTS"].split()
passwd, group = root / "etc/passwd", root / "etc/group"
def rows(path): return [line.split(":") for line in path.read_text().splitlines()]
def save(path, lines): path.write_text("".join(":".join(line) + "\n" for line in lines))
def account(user): return next((row for row in rows(passwd) if row[0] == user), None)
def member_of(user):
    row = account(user)
    return [g for g in rows(group) if g[2] == row[3] or user in g[3].split(",")]
if name == "uname": print("Linux")
elif name == "runuser":
    assert args[:5] == ["-u", "jbodmap", "--", "/bin/sh", "-c"]
    os.environ["AS_USER"] = args[1]
    os.execv(args[3], args[3:])
elif name == "chmod":
    if args[0] == "600":
        if "chmod" in faults: sys.exit(1)
        if "term" in faults: os.kill(os.getppid(), signal.SIGTERM)
    os.chmod(args[1], int(args[0], 8))
elif name == "getent": print(group.read_text(), end="")
elif name == "id":
    user = args[-1] if len(args) > 1 else os.environ.get("AS_USER", "root")
    if not account(user): sys.exit(1)
    groups = member_of(user)
    print({"-u": account(user)[2], "-Gn": " ".join(g[0] for g in groups), "-gn": groups[0][0],
           "-G": " ".join(g[2] for g in groups)}[args[0]])
elif name == "useradd":
    if args == ["-D"]:
        print(f"GROUP=100\nHOME={root}/home{'/' * ('slash' in faults)}\nSKEL=/etc/skel"); sys.exit()
    user, home = args[-1], root / "home" / args[-1]
    gid = "100"
    if "USERGROUPS_ENAB yes" in (root / "etc/login.defs").read_text():
        gid = "1001"
        save(group, rows(group) + [[user, "x", gid, ""]])
    save(passwd, rows(passwd) + [[user, "x", "1001", gid, "", str(home), "/bin/sh"]])
    if "useradd" in faults: sys.exit(12)
    if not home.exists():
        home.mkdir()
        (home / ".profile").write_text("skel\n")
elif name == "userdel":
    if "userdel" in faults: sys.exit(8)
    user, = args
    save(passwd, [row for row in rows(passwd) if row[0] != user])
    save(group, [[*row[:3], ",".join(m for m in row[3].split(",") if m != user)] for row in rows(group) if row[0] != user])
elif name == "visudo":
    if args == ["-c"]:
        fragments = sorted(p for p in (root / "etc/sudoers.d").glob("*") if "." not in p.name)
        if "visudo" in faults and any("jbodmap" in p.name for p in fragments): sys.exit(1)
        for path in (root / "etc/sudoers", *fragments): print(f"{path}: parsed OK")
elif name == "sudo":
    if args == ["-V"]: print("Sudo version " + os.environ["SUDO"]); sys.exit()
    user = args[-1]
    if "home" in faults: (Path(account(user)[5]) / "new-file").write_text("someone else\n")
    names = {user, "ALL", *("%" + g[0] for g in member_of(user))}
    text = "".join(p.read_text() for p in (root / "etc/sudoers", *(root / "etc/sudoers.d").glob("[!.]*")))
    names |= {a for a, users in re.findall(r"User_Alias (\w+) = (.*)", text) if user in users}
    listed = [m[2] for m in re.finditer(r"(?m)^(\S+) ALL=(.*)$", text) if m[1] in names and "JBODMAP" not in m[2]]
    print(f"User {user} may run the following commands on host:" if listed else f"User {user} is not allowed to run sudo on host.")
    print("".join(f"    {line}\n" for line in listed), end="")
'''


class PretendHost(BootstrapRemoteExecFixture):
    def build(self, platform="linux", *, sudo="1.9.15p5", own_group=True, sudoers="", fragment="", member="", disk=True,
              account=False, keys=None, home=False, faults="", useradd=True, include=True):
        temp = tempfile.TemporaryDirectory(dir=self.temp.name)
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name)
        for folder in ("bin", "home", "etc/sudoers.d", "dev", "var/mail", "usr/local/etc", "usr/sbin"):
            (root / folder).mkdir(parents=True)
        (root / "host.py").write_text(f"#!{sys.executable} -IS\n" + HOST)
        (root / "host.py").chmod(0o755)
        for name in ("uname", "runuser", "chmod", "getent", "id", "visudo", "sudo", *(("useradd", "userdel") if useradd else ()),
                     *(("qs",) if platform == "quantastor" else ())):
            (root / "bin" / name).symlink_to(root / "host.py")
        (root / "etc/passwd").write_text("root:x:0:0::/root:/bin/sh\n")
        (root / "etc/group").write_text(f"root:x:0:\nsudo:x:27:{member}\ndisk:x:6:\nusers:x:100:\n")
        (root / "etc/login.defs").write_text(f"USERGROUPS_ENAB {'yes' if own_group else 'no'}\n")
        (root / "etc/sudoers").write_text(f"root ALL=(ALL) ALL\n{sudoers}@includedir {root}/etc/sudoers.d\n")
        if not include:
            (root / "etc/sudoers.d").rmdir()
        if fragment:
            (root / "etc/sudoers.d/site").write_text(fragment)
        if disk:
            (root / "dev/sda").touch()
            (root / "usr/sbin/smartctl").touch(mode=0o755)
        # Keep the simulated owner independent of the UID running this test.
        (root / "bin/stat").write_text(
            '#!/bin/sh\ncase "$2:$3" in\n'
            '  %u:*/authorized_keys) if [ "$FAULTS" = root-file ]; then echo 0; else echo 1001; fi ;;\n'
            '  %u:*/.ssh) echo 1001 ;;\n'
            '  %u:%a:*) if [ "$FAULTS" = missing ]; then echo 0:755; else echo 1001:700; fi ;;\n'
            '  *) exec /usr/bin/stat "$@" ;;\nesac\n')
        (root / "bin/stat").chmod(0o755)
        (root / "bin/chown").symlink_to("/bin/true")
        self.home = root / "home/jbodmap"
        if home or account:
            self.home.mkdir()
            (self.home / "data").write_text("keep\n")
        if account:
            with (root / "etc/passwd").open("a") as passwd:
                passwd.write(f"jbodmap:x:1001:100::{self.home}:/bin/sh\n")
        if keys is not None:
            (self.home / ".ssh").mkdir()
            (self.home / ".ssh/authorized_keys").write_text(keys)
        self.platform, self.sudo, self.faults = platform, sudo, faults
        self.service.probe_factory = lambda config: SimpleNamespace(bootstrap_session=lambda: contextlib.nullcontext(self.run_script))

    def run_script(self, command, *, stdin_data=""):
        root = str(self.root)
        for index, path in enumerate(PATHS):
            stdin_data = stdin_data.replace(path, f"\0{index}\0") if path != "/dev" else stdin_data.replace("cd /dev", f"cd {root}/dev")
        for index, path in enumerate(PATHS):
            stdin_data = stdin_data.replace(f"\0{index}\0", root + path)
        stdin_data = stdin_data.replace(f"2>{root}/dev/null", "2>/dev/null").replace('"$binary"', f'"{root}$binary"')
        stdin_data = stdin_data.replace('-b "$node"', '-f "$node"')
        done = subprocess.run(
            shlex.split(command), input=stdin_data, capture_output=True, text=True, timeout=30,
            env={"PATH": f"{root}/bin:/usr/bin:/bin", "ROOT": root, "SUDO": self.sudo, "FAULTS": self.faults},
        )
        self.output = done.stdout + done.stderr
        return SSHCommandResult(command, done.returncode == 0, done.stdout.replace(root, ""), done.stderr.replace(root, ""),
                                exit_code=done.returncode)

    def tree(self):
        files = {}
        for path in sorted(self.root.rglob("*")):
            info = path.lstat()
            files[str(path.relative_to(self.root))] = (oct(info.st_mode), path.read_bytes() if path.is_file() else None)
        return files

    def request(self) -> SystemSetupBootstrapRequest:
        return self.payload(self.platform)

    def stopped(self):
        """Pass the check, let setup stop, and return its message with the files before and after."""
        before = self.tree()
        report = self.service.preflight(self.request())
        self.assertTrue(report["ok"], report)
        self.assertEqual(self.tree(), before)
        with self.assertRaises(ValueError) as caught:
            self.service.bootstrap_service_account(self.request())
        self.assertNotIsInstance(caught.exception, BootstrapRefused, self.output)
        return str(caught.exception), before, self.tree()


class CheckMatchesSetupTests(PretendHost):
    def test_check_finds_what_setup_would_refuse_and_nothing_changes(self):
        old = "1.9.9"
        cases = {
            "rule for its group": ({"own_group": False, "sudoers": "%users ALL=(ALL) ALL\n"}, "linux_admin", "an existing sudo rule"),
            "rule for its group ID": ({"own_group": False, "sudoers": "%#100 ALL=(ALL) ALL\n"}, "linux_admin", "an existing sudo rule"),
            "rule for everyone": ({"sudoers": "ALL ALL=(ALL) ALL\n"}, "linux_admin", "an existing sudo rule"),
            "old rule for its name": ({"fragment": "jbodmap ALL=(root) NOPASSWD: ALL\n"}, "linux_admin", "an existing sudo rule"),
            "still a member of sudo": ({"member": "alice,jbodmap"}, "linux_admin", "the group sudo"),
            "old sudo, no disks, new account": ({"sudo": old, "disk": False}, "sudo_no_devices", "No supported devices"),
            "old sudo, no disks, old account": (
                {"sudo": old, "disk": False, "account": True, "keys": "ssh-ed25519 OTHER me\n"}, "sudo_no_devices", "No supported devices"),
            "old sudo, no disks, no sudoers.d": ({"sudo": old, "disk": False, "include": False}, "sudo_no_devices", "No supported devices"),
            "no useradd": ({"useradd": False}, "user_management_unavailable", "Install useradd"),
        }
        for platform in PLATFORMS:
            for label, (host, code, text) in cases.items():
                with self.subTest(platform=platform, case=label):
                    self.build(platform, **host)
                    before = self.tree()
                    report = self.service.preflight(self.request())
                    self.assertEqual((report["ok"], report.get("code")), (False, code), report)
                    self.assertIn(text, str(report["detail"]))
                    self.assertEqual(self.tree(), before)
                    with self.assertRaises(BootstrapRefused) as refused:
                        self.service.bootstrap_service_account(self.request())
                    self.assertEqual(refused.exception.report["code"], code)
                    self.assertEqual(self.tree(), before)

    def test_key_paths_stay_in_the_service_home(self):
        for platform, path in zip(PLATFORMS, (".ssh", ".ssh/authorized_keys")):
            with self.subTest(path=path):
                self.build(platform, account=True)
                target = self.root / "elsewhere"
                link = self.home / path
                if path == ".ssh":
                    target.mkdir(mode=0o755)
                else:
                    link.parent.mkdir(mode=0o755)
                    target.write_bytes(b"keep this line")
                link.symlink_to(target)
                before = self.tree()
                check = self.service.preflight(self.request())
                self.assertEqual(self.tree(), before)
                script = self.service._build_remote_script(self.request(), SYNTHETIC_PUBLIC_KEY)
                result = self.run_script("/bin/sh -s", stdin_data=script + "\n")
                self.assertEqual(self.tree(), before)
                self.assertFalse(result.ok)
                self.assertFalse(check["ok"])
                self.assertIn(path, check["detail"])

    def test_nothing_that_appears_while_a_home_is_made_is_used(self):
        for planted in ('ln -s "$ROOT/elsewhere"', '/usr/bin/mkdir'):
            with self.subTest(planted):
                self.build(account=True, faults="missing")
                elsewhere = self.root / "elsewhere"
                elsewhere.mkdir()
                passwd = self.root / "etc/passwd"
                passwd.write_text(passwd.read_text().replace(str(self.home), str(self.root / "home/new/jbodmap")))
                (self.root / "bin/mkdir").write_text(
                    '#!/bin/sh\n/usr/bin/mkdir "$@" || exit\nfor path; do :; done\ncase $path in\n'
                    f'  */new) {planted} "$path/jbodmap" ;;\n'
                    '  */jbodmap/.ssh) touch "$path/theirs" ;;\nesac\n')
                (self.root / "bin/mkdir").chmod(0o755)
                self.assertTrue(self.service.preflight(self.request())["ok"])
                with self.assertRaises(ValueError):
                    self.service.bootstrap_service_account(self.request())
                self.assertEqual(list(elsewhere.iterdir()), [])
                self.assertEqual(list((self.root / "home/new/jbodmap").iterdir()), [])

    def test_reuse_keys_and_create_a_missing_home(self):
        other = "ssh-ed25519 OtherSynthetic\n"
        for case in ("root-file", "missing"):
            with self.subTest(case=case):
                self.build(account=True, keys=other if case == "root-file" else None, faults=case)
                if case == "missing":
                    (self.home / "data").unlink()
                    self.home.rmdir()
                before = self.tree()
                report = self.service.preflight(self.request())
                self.assertEqual(self.tree(), before)
                self.assertTrue(report["ok"], report)
                self.assertIn("Setup will", report["detail"])
                result = self.service.bootstrap_service_account(self.request())
                self.assertTrue(result["ok"], result)
                keys = self.home / ".ssh/authorized_keys"
                if case == "root-file":
                    saved, = keys.parent.glob("authorized_keys.before-tnj-*")
                    self.assertIn(saved.name, result["detail"])
                    self.assertEqual(saved.read_text(), other)
                self.assertEqual(keys.read_text(), (other if case == "root-file" else "") + SYNTHETIC_PUBLIC_KEY + "\n")

    def test_good_hosts_still_pass_both(self):
        limited = "%users web1=(ALL) ALL\n%operators ALL=(ALL) ALL\n%sudo ALL=(ALL) ALL\n"
        for platform in PLATFORMS:
            for host in ({}, {"account": True}, {"sudo": "1.9.9"}, {"own_group": False, "sudoers": limited}, {"include": False}):
                with self.subTest(platform=platform, host=host):
                    self.build(platform, **host)
                    self.assertTrue(self.service.preflight(self.request())["ok"])
                    result = self.service.bootstrap_service_account(self.request())
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(result["account_created"], not host.get("account"))
                    self.assertEqual((self.home / ".ssh/authorized_keys").read_text(), SYNTHETIC_PUBLIC_KEY + "\n")
                    self.assertIn("NOPASSWD", (self.root / MANAGED).read_text())
                    self.assertEqual([p.name for p in (self.root / "etc/sudoers.d").iterdir()], ["truenas-jbod-ui-jbodmap"])

    def test_only_a_rule_that_surely_applies_refuses_a_new_account(self):
        # What sudo makes of these lines was read with visudo -cf and cvtsudoers 1.9.15.
        sure = ("  jbodmap ALL=ALL", "%users ALL=(ALL:ALL) NOPASSWD:SETENV: ALL, !/bin/su", "%users ALL=(root) /bin/ls, (bob) NOEXEC: ALL",
                "%users ALL=(root) NOPASSWD: /usr/bin/*", "jbodmap ALL=(root) NOPASSWD: /usr/local/bin/")
        notes = (
            "alice ALL=(root, jbodmap, staff) ALL",
            "root ALL=(ALL:ALL) ALL # jbodmap",
            "alice ALL=(root) NOPASSWD: /usr/local/bin/check jbodmap, /usr/local/bin/",
            "jbodmap ALL=(root) /bin/ls : otherhost=(ALL) /bin/id, ALL",
            "jbodmap ALL=(root) NOPASSWD: /usr/sbin/smartctl -x /dev/sda # disk 1, ALL others",
            "+jbodmap ALL=(ALL) ALL", "#100 ALL=(ALL) ALL", "%:users ALL=(ALL) ALL", "%#1000 ALL=(ALL) ALL", "ALL, !jbodmap ALL=(ALL) ALL",
            "jbodmap ALL, !thishost=(ALL) ALL", "jbodmap ALL=(ALL) !ALL", "jbodmap ALL=(root) /bin/echo x\\, /usr/bin/",
            "jbodmap ALL=(ALL) NOTAFTER=20200101000000Z ALL", "alice ALL=(ALL) \\\n ALL\njbodmap ALL=(root) /bin/ls",
        )
        for lines, refused in ((sure, True), (notes, False)):
            for line in lines:
                with self.subTest(line=line):
                    # Main refuses a continued line in /etc/sudoers itself, so that one goes into sudoers.d.
                    self.build(own_group=False, **{"fragment" if "\\\n" in line else "sudoers": line + "\n"})
                    report = self.service.preflight(self.request())
                    self.assertEqual(report.get("code"), "linux_admin" if refused else None, report)

    def test_scale_23_10_leaves_out_an_empty_key(self):
        scale = bootstrap.BootstrapRemoteExecTests("test_bare_version_number_on_linux_is_not_mistaken_for_scale")
        scale.setUp()
        self.addCleanup(scale.doCleanups)
        root, payload, _ = scale.scale_fixture()
        del scale.scale_user["sshpubkey"]
        self.assertTrue(scale.service.preflight(payload)["ok"])
        self.assertFalse((root / "installed").exists())
        self.assertTrue(scale.service.bootstrap_service_account(payload)["ok"])
        self.assertEqual(json.loads((root / "installed").read_text())["sshpubkey"], SYNTHETIC_PUBLIC_KEY)

    def test_a_missing_key_field_never_replaces_an_existing_key_file(self):
        home = Path(self.temp.name) / "reader"
        (home / ".ssh").mkdir(parents=True)
        keys = home / ".ssh/authorized_keys"
        for content, field, merged in (("", {}, True), ("ssh-ed25519 OTHER me\n", {}, False),
                                       ("ssh-ed25519 OTHER me\n", {"sshpubkey": "ssh-ed25519 OTHER me"}, True)):
            with self.subTest(content=content, field=field):
                keys.write_text(content)
                reply = json.dumps([{"id": 61, "username": "jbodmap", "home": str(home), **field}])
                done = subprocess.run(
                    [sys.executable, "-I", "-c", account_bootstrap._MERGE_KEYS, "61", "jbodmap", str(home), SYNTHETIC_PUBLIC_KEY, "{}"],
                    input=reply, capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(done.returncode == 0, merged, done.stderr)
                if merged:
                    self.assertEqual(json.loads(done.stdout)["sshpubkey"], content + SYNTHETIC_PUBLIC_KEY)

    def test_core_names_the_account_it_made_before_it_stopped(self):
        core = bootstrap.BootstrapRemoteExecTests("test_bare_version_number_on_linux_is_not_mistaken_for_scale")
        core.setUp()
        self.addCleanup(core.doCleanups)
        done, _, _ = core.run_core_script("[]", service_home=bootstrap.SYNTHETIC_CORE_HOME,
                                          created_output=json.dumps([{"id": 61, "home": bootstrap.SYNTHETIC_CORE_HOME, "uid": 0}]))
        self.assertIn("core_account_unsafe", done.stderr)
        notes = setup_notes(done.stdout, "core", "jbodmap", refused=True, home=bootstrap.SYNTHETIC_CORE_HOME)
        self.assertIn(f"The account jbodmap and its home folder {bootstrap.SYNTHETIC_CORE_HOME}, made by this run.", notes)
        self.assertNotIn("Nothing from this run", notes)

    def test_scale_says_what_an_unverified_setup_already_saved(self):
        scale = bootstrap.BootstrapRemoteExecTests("test_bare_version_number_on_linux_is_not_mistaken_for_scale")
        scale.setUp()
        self.addCleanup(scale.doCleanups)
        _, payload, _ = scale.scale_fixture()
        self.assertNotIn("sudo", setup_notes("TNJ_LEFT=saved_key", "scale", "jbodmap", refused=True))
        script = scale.service._build_remote_script(payload.model_copy(update={"install_sudo_rules": False}), SYNTHETIC_PUBLIC_KEY)
        self.assertIn("echo TNJ_LEFT=saved_key\n", script)
        scale.drift = {"sudo_commands_nopasswd": []}
        with self.assertRaisesRegex(ValueError, "Still on the host:\n- The SSH key and the sudo commands, already saved for jbodmap"):
            scale.service.bootstrap_service_account(payload)


class StoppedSetupTests(PretendHost):
    def test_removes_exactly_what_this_run_made(self):
        hosts = {
            "new account": {"fragment": HIDDEN_RULE},
            "home folder was there": {"fragment": HIDDEN_RULE, "home": True, "faults": "slash"},
            "last sudo check fails": {"faults": "visudo"},
            "last sudo check fails, account was there": {"faults": "visudo", "account": True, "keys": "ssh-ed25519 OTHER me\n"},
            "last sudo check fails, no sudoers.d": {"faults": "visudo", "account": True, "include": False},
            "key step fails": {"faults": "chmod"},
            "key step fails, account was there": {"faults": "chmod", "account": True},
            "stopped by a signal": {"faults": "term"},
        }
        for index, (label, host) in enumerate(hosts.items()):
            with self.subTest(case=label):
                self.build(PLATFORMS[index % 2], **host)
                message, before, after = self.stopped()
                self.assertEqual(after, before, self.output)
                self.assertIn("Nothing from this run is left on the host.", message)
                self.assertEqual("removed the new account jbodmap" in message, not host.get("account"))

    def test_leaves_and_names_what_it_cannot_prove(self):
        account, home = "run as root: userdel jbodmap", "run as root: rm -r /home/jbodmap"
        cases = {
            # userdel would also take the older membership away.
            "name was in a group": ({"fragment": HIDDEN_RULE}, ("userdel would drop those entries too", account, home), "disk:x:6:jbodmap"),
            "home folder changed": ({"fragment": HIDDEN_RULE, "faults": "home"}, (account, home), None),
            "userdel fails": ({"fragment": HIDDEN_RULE, "faults": "userdel"}, (account, home), None),
            "useradd fails late": ({"faults": "useradd"}, ("could not create the service account", account), None),
        }
        for label, (host, texts, group) in cases.items():
            with self.subTest(case=label):
                self.build(**host)
                if group:
                    path = self.root / "etc/group"
                    path.write_text(path.read_text().replace("disk:x:6:", group))
                message, before, after = self.stopped()
                for text in ("Still on the host:", *texts):
                    self.assertIn(text, message)
                self.assertTrue(message.endswith("\nThen run Check setup again."), message)
                self.assertNotIn("Nothing from this run", message)
                self.assertNotIn("removed the new account", message)
                self.assertIn("jbodmap:", (self.root / "etc/passwd").read_text())
                self.assertEqual({k: v for k, v in after.items() if k in before and not k.startswith("etc/")},
                                 {k: v for k, v in before.items() if not k.startswith("etc/")})
                if group:
                    self.assertIn(group, (self.root / "etc/group").read_text())

    def test_never_rewrites_a_key_file_that_was_there(self):
        other = "ssh-ed25519 OTHER me\n"
        self.build(account=True, keys=other, faults="chmod")
        message, _, _ = self.stopped()
        self.assertIn("This app's SSH key. Delete its line in /home/jbodmap/.ssh/authorized_keys", message)
        self.assertEqual((self.home / ".ssh/authorized_keys").read_text(), other + SYNTHETIC_PUBLIC_KEY + "\n")
        self.assertFalse((self.root / MANAGED).exists())

    def test_a_lost_connection_is_not_reported_as_clean(self):
        self.build()
        real = self.run_script

        def lost(command, *, stdin_data=""):
            done = real(command, stdin_data=stdin_data)
            return done if "check_host" in stdin_data else SSHCommandResult(command, False, "", "", exit_code=None)

        self.run_script = lost
        message, _, _ = self.stopped()
        self.assertIn("Setup may have stopped halfway", message)
        # Killed between the refusal and the end of the undo.
        self.assertIn("Setup may have stopped halfway", setup_notes("", "linux", "jbodmap", refused=True))
        self.assertNotIn("Nothing from this run", message)


if __name__ == "__main__":
    unittest.main()
