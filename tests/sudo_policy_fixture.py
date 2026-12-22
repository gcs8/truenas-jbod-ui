"""Offline sudo review matrix. Execute the shipped shell and awk, not host sudo."""
import shlex


MANAGED = "truenas-jbod-ui-jbodmap"
RULE = "jbodmap ALL=(root) NOPASSWD: "
ID = RULE + "/usr/bin/id\n"
GLOB = RULE + "/usr/sbin/smartctl -x /dev/sd*\n"


def policy_stubs(root, banner, aes, validator, listing, groups):
    # Model the per-host output of LC_ALL=C sudo -l, not its source syntax.
    text = ("User jbodmap may run the following commands on host:\n    " + listing if listing
            else "User jbodmap is not allowed to run sudo on host.")
    return f"""install_sudo=1; svc_user=jbodmap
sudo() {{
    case "$1" in
      -V) echo {shlex.quote(banner)} ;;
      -l) [ "$2:$3" = -U:jbodmap ] || exit 7; printf '%s\\n' {shlex.quote(text)} ;;
      *) exit 7 ;;
    esac
}}
id() {{ case "$1" in -u) echo 1001;; -Gn) echo {shlex.quote(groups)}; test -n {shlex.quote(groups)};; -G) echo '1001 2000'; test -n {shlex.quote(groups)};; esac; }}
read_aes() {{ echo "probe=$1" >> "{root}/probes"; echo {shlex.quote(aes)}; }}
visudo() {{
    [ '{validator}' != fail ] || return 1
    if [ "$1" = -c ]; then
        if [ -e "{root}/checked" ]; then
            case '{validator}' in final) return 1;; term) kill -TERM $$;; kill) kill -KILL $$;; esac
        fi
        touch "{root}/checked"
        printf '%s: parsed OK\\n' "{root}/etc/sudoers"
        for f in "{root}/etc/sudoers.d"/* "{root}/usr/local/etc/sudoers.d"/*; do
            case "${{f##*/}}" in *.*|*~) continue;; {MANAGED}) [ '{validator}' != omits_target ] || continue;; esac
            [ ! -f "$f" ] || printf '%s: parsed OK\\n' "$f"
        done
    fi
}}
timeout() {{ shift; "$@"; }}
"""


def check_effective_arguments(case):
    from admin_service.services.account_bootstrap import ServiceAccountBootstrapService
    from app.services.ssh_probe import SSHCommandResult

    service = ServiceAccountBootstrapService("unused.yaml")
    for platform in ("linux", "quantastor"):
        for writes in (False, True):
            policy = service._build_sudoers_content("jbodmap", platform, allow_write_commands=writes)
            # Expand the rendered Cmnd_Alias as one sudo -l command list.
            listing = policy.replace("\\\n  ", "").splitlines()[2].split(" = ", 1)[1]
            for version, risk, status in (("1.9.15p5", "review", "pass"), ("1.9.9", "unsafe", "warn")):
                with case.subTest(platform=platform, writes=writes, version=version):
                    done, target, _ = case.run_policy("@includedir /etc/sudoers.d\n", platform=platform, preflight=True,
                                                 banner=f"Sudo version {version}", fragments={MANAGED: policy},
                                                 listing="(root) NOPASSWD: " + listing)
                    case.assertEqual(done.returncode, 0, done.stderr)
                    case.assertIn(f"TNJ_EFFECTIVE={risk}:", done.stdout)
                    if risk == "unsafe":
                        case.assertIn(f"TNJ_GRANT=managed:{target}:unsafe:", done.stdout)
                    result = SSHCommandResult("synthetic", True, done.stdout, exit_code=0)
                    payload = case.payload().model_copy(update={"platform": platform, "allow_write_commands": writes})
                    case.assertEqual(service._preflight_report(payload, result, True)["results"][0]["status"], status)
    for args in ("^a.*$", "^a.+$", "^[[:print:]]*$", r"^.{0\,}$", "a*", "a?", "[ab]", ""):
        with case.subTest(args=args):
            done, _, _ = case.run_policy("@includedir /etc/sudoers.d\n", preflight=True, listing="(root) /bin/id " + args)
            case.assertIn("TNJ_EFFECTIVE=unsafe:id", done.stdout)


def review_matrix(case):
    policy = "@includedir /etc/sudoers.d\n"
    # (source, effective command) including both reviewers' adversarial forms.
    all_commands = {
        "c03": ("%svcgrp ALL=(root) ALL\njbodmap ALL=(ALL) !/bin/sh", "(root) ALL\n    (ALL) !/bin/sh"),
        "c05": ("jbodmap,alice ALL=(root) ALL", "(root) ALL"),
        "c06": (RULE + "ALL", "(root) NOPASSWD: ALL"),
        "c07": (RULE + "/bin/id : ALL=(ALL) ALL", "(root) /bin/id\n    (ALL) ALL"),
        "c16": ("User_Alias JB = jbodmap, alice\nJB ALL=(root) ALL", "(root) ALL"),
        "c20": ("#1001 ALL=(root) ALL", "(root) ALL"),
        "c21": (RULE + "SETENV: ALL", "(root) SETENV: NOPASSWD: ALL"),
        "c22": (RULE + "ALL, !/bin/bash", "(root) ALL, !/bin/bash"),
        "c25": ("%#2000 ALL=(ALL) ALL", "(ALL) ALL"),
        "c27": ("%svcgrp ALL=(ALL) ALL", "(ALL) ALL"),
        "c28": ("User_Alias JB = jbodmap\nJB ALL=(ALL) ALL", "(ALL) ALL"),
        "c29": (RULE + "/bin/id : h1, ALL=(ALL) ALL", "(ALL) ALL"),
        "c30": ("Cmnd_Alias EVERY = ALL\njbodmap ALL=(ALL) EVERY", "(ALL) ALL"),
        "c32": (ID + "alice ALL=(ALL) ALL\njbodmap ALL=(ALL) ALL", "(ALL) ALL"),
        "c40": (RULE + "/bin/id : 192.0.2.0/24=(ALL) ALL", "(ALL) ALL"),
        "A": ("jbodmap ALL=(root, admin) ALL", "(root, admin) ALL"),
        "B": ("jbodmap ALL=(ALL, !other) ALL", "(ALL, !other) ALL"),
        "C": ("jbodmap ALL=(root:root,operators) ALL", "(root : root, operators) ALL"),
        "D": ("%operators ALL=(root, admin) ALL", "(root, admin) ALL"),
        "E": (RULE + "/bin/id : ALL,other=(ALL) ALL", "(ALL) ALL"),
        "F": (RULE + "/bin/id : 0.0.0.0/0=(ALL) ALL", "(ALL) ALL"),
        "H": ("%#1005 ALL=(ALL:ALL) ALL", "(ALL : ALL) ALL"),
        "I": ("jbodmap ALL=(ALL) CWD=/ NOPASSWD: ALL", "(ALL) CWD=/ NOPASSWD: ALL"),
        "J": (RULE + "ALL\r\n", "(root) NOPASSWD: ALL\r"),
        "K": ("jbodmap\t,\tother ALL=(ALL) ALL", "(ALL) ALL"),
        "L": (RULE + "ALL", "(ALL) ALL"),
        "M": (r"jbodmap ALL=(root) CWD=/a\ b NOPASSWD: ALL", "(root) CWD=/a b NOPASSWD: ALL"),
        "N": (r"jbodmap ALL=(root) CHROOT=/a\,b ALL", "(root) CHROOT=/a,b ALL"),
        "O": (r"jbodmap ALL=(root) CWD=/a\ /b NOPASSWD: ALL", "(root) CWD=/a /b NOPASSWD: ALL"),
        "P": (r"jbodmap ALL=(root) CWD=/a\ /b ALL", "(root) CWD=/a /b ALL"),
        "Q": (r"jbodmap ALL=(root) CHROOT=/a\,/b ALL", "(root) CHROOT=/a,/b ALL"),
        "R": (r"jbodmap ALL=(root) CWD=/a\ !b ALL", "(root) CWD=/a !b ALL"),
        "S": (r"jbodmap ALL=(root) ROLE=a\ /b ALL", "(root) ROLE=a /b ALL"),
        "T": (r"jbodmap ALL=(root) APPARMOR_PROFILE=a\,/b ALL", "(root) APPARMOR_PROFILE=a,/b ALL"),
    }
    for label, (source, listing) in all_commands.items():
        with case.subTest(label=label):
            name = MANAGED if label == "L" else "legacy+@"
            files = {name: source, "first": GLOB}
            done, _, _ = case.run_policy(policy, preflight=True, fragments=files, listing=listing)
            case.assertIn("linux_admin", done.stderr)
            case.assertIn("ALL", done.stdout)
            case.assertIn("first", files)
    for command in ("/usr/bin/", "/usr/bin/*", "/usr/bin/i?"):
        with case.subTest(command=command):
            files = {"old": ID}
            done, _, _ = case.run_policy(policy, fragments=files, remove=True,
                                         listing="(root) /bin/id -u, (root) NOPASSWD: " + command)
            case.assertIn("linux_admin", done.stderr)
            case.assertEqual(files, {"old": ID})
    done, _, _ = case.run_policy(policy, listing="(root) !/usr/bin/*, /usr/bin/id -u ALL", preflight=True)
    case.assertEqual(done.returncode, 0, done.stderr)
    case.assertIn("TNJ_EFFECTIVE=review:id:deny=other", done.stdout)
    for tag in ("SETENV", "NOSETENV"):
        with case.subTest(tag=tag):
            files = {"early": RULE + tag + ": /usr/bin/id", "late": ID}
            listing = f"(root) NOPASSWD: {tag}: /usr/bin/id\n    (root) NOPASSWD: /usr/bin/id"
            done, _, _ = case.run_policy(policy, fragments=files, remove=True, listing=listing)
            case.assertEqual(done.returncode, 0, done.stderr)
            case.assertEqual("late" in files, tag == "SETENV")
            if tag == "SETENV":
                case.assertIn("complex_setenv:", done.stdout)
    for label, groups in (("c26", "sudo other"), ("c35", "other sudo"), ("wheel", "wheel"), ("admin", "admin")):
        with case.subTest(label=label):
            done, _, _ = case.run_policy(policy, groups=groups, preflight=True)
            case.assertIn("linux_admin", done.stderr)
    keep = {
        "signed": "#-2 ALL=(root) /bin/ls\n" + ID,
        "c02": ID + "alice ALL=(ALL) ALL\n", "c03b": RULE + "!/bin/id\n",
        "c04": ID.rstrip() + "\ralice ALL=(ALL) ALL\n", "c12.bak": ID, "c12~": ID,
        "c14": ID + "#include /etc/other\n", "c14-at": ID + "@include /etc/other\n",
        "c15": "Defaults:jbodmap !use_pty\n" + ID, "c19": ID.replace("ALL=", "ALL = "),
        "c34": RULE + "/bin/id : web1=(ALL) ALL", "G": RULE + "/bin/id : !other=(ALL) ALL",
        "c38": "jbodmap ALL=(root:svcgrp) /bin/id, (root) /bin/whoami", "c39": "jbodmap ALL=(root) CWD=* /bin/id",
        "team @+": "# comment \\\njbodmap, \\\n alice ALL=(root) SETENV: NOPASSWD: /bin/date\n", "number": "#1001 ALL=(root) /bin/ls\n",
        **{f"opt{i}": RULE + "/bin/id --set=" + value for i, value in enumerate(
            ("", '"one two"', "a,b", "x:y", "a!", "(x)", "x\\y", "x=y", "x#y", "x\\=y", "x\rfoo", "x\vfoo"))},
        **{f"invalid{i}": RULE + "/bin/id " + arg for i, arg in enumerate(
            ("=", "--=x", "-=x", "--a=b \\", r"--set\=", r"--opt\=a=b"))},
        "nonoption": RULE + r"/bin/id name\=value", "escape": RULE + r"/bin/id --set\\=ident",
        **{f"arg{i}": RULE + "/bin/id arg" + c + "data" for i, c in enumerate(",:=!()\\")},
    }
    remove = {"c01": GLOB, "c08": RULE + "/bin/id ^a.*$\n", "c09": "# note \\\n" + ID,
              "led": RULE + "/usr/bin/sg_ses --dev-slot-num=3 --set=ident /dev/sg5\n",
              "escaped": RULE + r"/usr/bin/sg_ses --dev-slot-num\=3 --clear\=ident /dev/sg5",
              "wild": RULE + "/usr/bin/sg_ses --set=* /dev/sg5\n",
              "tabs": RULE + "/usr/bin/sg_ses\t--dev-slot-num=3\t--clear=ident\t/dev/sg5\n",
              "short": RULE + r"/bin/id -o=value -s\=value",
              "c24": "Defaults:jbodmap !requiretty\n" + RULE + "/usr/bin/sg_ses ^-p aes /dev/sg[0-9]+$\n" + ID,
              "c36\tname": ID, "c36<b>x": ID, "c37": ID, "crlf": ID.replace("\n", "\r\n")}
    files = keep | remove
    done, _, _ = case.run_policy(policy + ID, fragments=files, remove=True, groups="",
                                  listing="(root) /bin/id, /bin/date -x private-value")
    case.assertEqual(done.returncode, 0, done.stderr)
    case.assertEqual(set(files) - {MANAGED}, set(keep))
    case.assertIn("team @+:unsafe:date", done.stdout)
    case.assertIn("number:unsafe:ls", done.stdout)
    case.assertIn("etc/sudoers:unsafe:id", done.stdout)  # c18
    case.assertIn("wild:unsafe:sg_ses", done.stdout)
    case.assertIn("c38:unsafe:id,whoami:id,whoami", done.stdout)
    case.assertIn("complex_defaults:", done.stdout)
    case.assertIn("c08:unsafe:id", done.stdout)
    case.assertNotIn("private-value", done.stdout)
    case.assertIn("TNJ_EFFECTIVE=unsafe:id,date", done.stdout)
    for validator in ("final", "term", "kill", "fail"):  # c17, c23, c13
        with case.subTest(validator=validator):
            files = {"old": ID, MANAGED: GLOB}
            done, _, _ = case.run_policy(policy, fragments=files, remove=True, validator=validator)
            case.assertNotEqual(done.returncode, 0)
            if validator != "kill":
                case.assertEqual(files, {"old": ID, MANAGED: GLOB})
    for state in ("links", "stale", "archive"):  # c10, c11, c31, c33
        files = {"old": ID}
        done, _, _ = case.run_policy(policy, fragments=files, remove=True, state=state)
        case.assertEqual(done.returncode, 0, done.stderr)
        if state == "links":
            case.assertTrue({"old", "hard", "link"}.issubset(files))
        elif state == "stale":
            case.assertEqual(done.stdout.count("TNJ_RECOVERED="), 3)
