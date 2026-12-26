"""Disposable fake appliances only. Run with python -m scripts.run_admin_robot."""
from __future__ import annotations

import argparse
import http.client
import json
import os
from contextlib import contextmanager
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    sys.path.insert(0, str(ROOT))

PLAN = json.loads((ROOT / "qa/admin-robot-scenarios.json").read_text())
SYSTEM = PLAN["system"]
HOST = "127.0.0.1"
SETUP = "/api/admin/system-setup"


def request(port, route, body=None, status=200, *, timeout=25):
    # Loopback only, no redirects, proxies or response-body diagnostics.
    conn = http.client.HTTPConnection(HOST, port, timeout=timeout)
    try:
        conn.request("GET" if body is None else "POST", route, None if body is None else json.dumps(body),
                     {"Content-Type": "application/json", "Origin": f"http://{HOST}:{port}"})
        response = conn.getresponse()
        if response.status != status:
            raise RuntimeError(f"{route}: HTTP {response.status}, expected {status}")
        return json.loads(response.read())
    finally:
        conn.close()


def wait_for_startup(proc, port, stderr):
    deadline = time.monotonic() + 25
    while proc.poll() is None and time.monotonic() < deadline:
        try:
            request(port, "/livez", timeout=0.5)
        except OSError:
            continue
        if proc.poll() is None:
            return
    # Only startup diagnostics, before any credential-bearing POST. Read
    # the tail without changing the child's file position or filling a pipe.
    fd = stderr.fileno()
    tail = os.pread(fd, 1024, max(0, os.fstat(fd).st_size - 1024)).decode(errors="replace")
    reason = "timed out" if proc.returncode is None else f"exited {proc.returncode}"
    raise RuntimeError(f"uvicorn startup {reason}: {tail.strip()}")


@contextmanager
def server(directory, module):
    with socket.socket() as listener, tempfile.TemporaryFile(dir=directory) as stderr:
        listener.bind((HOST, 0))
        listener.listen()
        port = listener.getsockname()[1]
        env = {
            "PATH": os.environ["PATH"], "HOME": str(directory), "TMPDIR": str(directory),
            "PYTHONDONTWRITEBYTECODE": "1", "APP_CONFIG_PATH": str(directory / "config.yaml"),
            "ADMIN_DOCKER_SOCKET_PATH": str(directory / "absent.sock"),
            "HISTORY_SQLITE_PATH": str(directory / "history.db"), "ADMIN_AUTO_STOP_SECONDS": "0",
            "ADMIN_PUBLIC_ORIGIN": f"http://{HOST}:{port}",
            **{f"ADMIN_CONTAINER_{name}_LIVEZ_URL": f"http://{HOST}:9/livez" for name in ("ADMIN", "HISTORY", "UI")},
        }
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", module, "--fd", str(listener.fileno()), "--no-access-log"],
            cwd=ROOT, env=env, pass_fds=(listener.fileno(),), stdout=subprocess.DEVNULL, stderr=stderr,
        )
        try:
            listener.close()  # Only the child should keep the port alive.
            wait_for_startup(proc, port, stderr)
            yield port
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def configure(directory):
    import yaml

    config = yaml.safe_load((ROOT / "qa/fixtures/admin-cleanroom-config.yaml").read_text())
    config["truenas"]["host"] = ""  # No legacy single-system target.
    config["paths"] = {k: str(directory / Path(v).name) for k, v in config["paths"].items()}
    (directory / "config.yaml").write_text(yaml.safe_dump(config))


def add_system(admin, directory, platform, port):
    key = request(admin, "/api/admin/ssh-keys/generate", {"name": SYSTEM["key"]})["key"]
    assert key["fingerprint"] and key["name"] == SYSTEM["key"]
    saved = request(admin, SETUP, {
        "label": "Robot", "system_id": SYSTEM["id"], "platform": platform,
        "truenas_host": f"http://{HOST}:9", "ssh_enabled": True, "ssh_host": HOST,
        "ssh_port": port, "ssh_user": SYSTEM["user"], "ssh_strict_host_key_checking": True,
        "ssh_key_path": str(directory / "ssh" / SYSTEM["key"]), "ssh_timeout_seconds": 3,
        "ssh_commands": ["lsblk -OJ"], "ssh_commands_action": "replace",
    })
    assert saved["ok"] and saved["system"]["id"] == SYSTEM["id"]
    return key["public_key"]


def capability(ui):
    snapshot = request(ui, f"/api/inventory?force=true&system_id={SYSTEM['id']}")
    assert snapshot["selected_system_id"] == SYSTEM["id"]
    return snapshot["capabilities"]["write_rules_installed"]


def docker(*args, stdin=None, timeout=12):
    # Never use a shared remote context, registry login or an ambient builder.
    result = subprocess.run(
        ["docker", "--host=unix:///var/run/docker.sock", *args],
        env={"PATH": os.environ["PATH"], "HOME": os.environ["TMPDIR"]},
        input=stdin, capture_output=True, text=True, timeout=timeout,
    )
    if result.returncode:
        raise RuntimeError(f"Docker {args[0]} failed ({result.returncode})")
    return result.stdout.strip()


@contextmanager
def image(suite):
    assert suite in {"jammy", "noble"}
    tag = f"admin-robot-{secrets.token_hex(10)}"
    try:
        docker("build", "--build-arg", f"SUITE={suite}", "-t", tag, str(ROOT / "qa/fake-appliance"), timeout=120)
        yield tag
    finally:
        if docker("image", "ls", "-q", tag):
            docker("image", "rm", tag)
        assert not docker("image", "ls", "-q", tag)


@contextmanager
def appliance(tag, platform):
    label = f"tnj-robot={secrets.token_hex(16)}"

    def owned():
        ids = docker("ps", "-aq", "--no-trunc", "--filter", f"label={label}").splitlines()
        assert len(ids) <= 1 and all(re.fullmatch("[0-9a-f]{64}", item) for item in ids)
        return ids

    assert not owned()
    try:
        # The old-sudo path enumerates character devices. Alias /dev/null only,
        # never pass through a disk or an enclosure, even on the disposable VM.
        devices = ["--device=/dev/null:/dev/sg900000:r"] if platform == "linux" else []
        cid = docker("run", "-d", "--label", label, "-p", "127.0.0.1::22", *devices, tag, platform)
        assert owned() == [cid]
        address = docker("port", cid, "22/tcp")
        assert re.fullmatch(r"127\.0\.0\.1:[0-9]+", address)
        port = int(address.split(":")[1])
        # Wait for the fixture entrypoint to finish creating accounts before
        # chpasswd, and for sshd to report that it actually opened the port.
        docker("exec", cid, "timeout", "8", "sh", "-c",
               "until grep -q 'Server listening on 0.0.0.0' /run/robot.log 2>/dev/null; do sleep 0.1; done")
        password = secrets.token_urlsafe(32)
        docker("exec", "-i", cid, "chpasswd", stdin=f"root:{password}\n")
        yield cid, port, password
    finally:
        for item in owned():
            docker("rm", "-f", item)
        assert not owned()


def verify_policy(cid, platform, writes, mode, iteration, public_key):
    from admin_service.services.account_bootstrap import READ_SUDO_COMMANDS_BY_PLATFORM, WRITE_SUDO_COMMANDS_BY_PLATFORM

    expected = list(READ_SUDO_COMMANDS_BY_PLATFORM[platform])
    if writes:
        expected.extend(WRITE_SUDO_COMMANDS_BY_PLATFORM[platform])
    if platform != "linux":
        calls = docker("exec", cid, "cat", "/run/robot-calls").splitlines()
        assert calls.count("user.update") == iteration
        assert calls.count("user.create") == int(platform == "core")
        account = json.loads(docker("exec", cid, "cat", "/run/robot-user.json"))
        assert account["sudo_commands_nopasswd" if platform == "scale" else "sudo_commands"] == expected
        # Both grants use the same generated key. A duplicate must fail even if login succeeds.
        assert account["sshpubkey"] == public_key
        path = f"{account['home']}/.ssh/authorized_keys"
        assert docker("exec", "-u", SYSTEM["user"], cid, "cat", path) == public_key
        return
    docker("exec", cid, "visudo", "-c")
    if mode == "exact":
        expected = ["/usr/sbin/mdadm --detail --scan"] + [
            f"/usr/bin/sg_ses {args} /dev/sg900000" for args in ("-p aes", "-p ec", "--join --filter")
        ]
    # List only. Verify the grant as the account, not merely the file syntax.
    user = SYSTEM["user"]
    docker("exec", "-i", "-u", user, cid, "python3", "-I", "/opt/fixture/check_policy.py", stdin=json.dumps(expected))
    print(f"Linux {mode}: sudo -n -l matched all {len(expected)} commands", flush=True)
    docker("exec", "-u", user, cid, "sudo", "-n", "-l", "/usr/bin/sg_ses", "-p", "aes", "/dev/sg900000")
    # The same question about commands outside the policy. Still a listing: nothing runs.
    for refused in (
        "/usr/bin/sg_ses -p aes /dev/sg900000 /dev/sg900001", "/usr/bin/sg_ses -p aes /dev/sda",
        "/usr/bin/sg_ses --control -p ec /dev/sg900000", "/usr/bin/sg_ses", "/usr/bin/id",
        *(() if writes else ("/usr/bin/sg_ses --dev-slot-num=1 --set=ident /dev/sg900000",)),
        *(("/usr/bin/sg_ses -p aes /dev/sg900001",) if mode == "exact" else ()),
    ):
        answer = docker("exec", "-u", user, cid, "sh", "-c", f"sudo -n -l {refused} >/dev/null 2>&1; echo $?")
        assert answer == "1", f"sudo should refuse {refused}"
    fragment = docker("exec", cid, "cat", f"/etc/sudoers.d/truenas-jbod-ui-{user}")
    if mode == "exact":
        actual = [line.split("NOPASSWD: ", 1)[1] for line in fragment.splitlines() if "NOPASSWD: " in line]
    else:
        commands = fragment.split("Cmnd_Alias JBODMAP_LINUX_CMDS = ", 1)[1].split(f"\n{user} ALL=", 1)[0]
        actual = commands.split(", \\\n  ")
    assert actual == expected, "Installed Linux command list differs from the selected policy"


def exercise(profile, directory, cid, ssh_port, password, admin):
    from admin_service.services.account_bootstrap import CORE_SERVICE_HOME_EXAMPLE
    from app.services.bootstrap_grants import _receipt

    platform, mode = profile["platform"], profile.get("mode")
    public_key = add_system(admin, directory, platform, ssh_port)
    payload = {
        "host": HOST, "port": ssh_port, "platform": platform, "bootstrap_user": "root",
        "bootstrap_password": password, "bootstrap_strict_host_key_checking": True,
        "service_user": SYSTEM["user"], "service_key_name": SYSTEM["key"], "install_sudo_rules": True,
        "allow_write_commands": False, "timeout_seconds": 6,
    }
    receipt = _receipt(str(directory / "config.yaml"), HOST, ssh_port, SYSTEM["user"])
    unknown, disabled, wrong = profile["checks"]

    def refusal(report, code):
        assert not report["ok"] and report["results"][0]["status"] == "fail"
        assert report["code"] == code, f"expected {code}, got {report.get('code')}"
        assert report["results"][0]["guidance"]
        assert not receipt.exists()

    def confirm_host_key(previous=None):
        report = request(admin, SETUP + "/preflight", payload)
        refusal(report, unknown)
        row = report["results"][0]
        assert (row["host"], row["port"], row["previous_fingerprint"]) == (HOST, ssh_port, previous)
        # Verify the fingerprint independently inside this disposable container.
        fingerprint = row["fingerprint"]
        assert fingerprint != previous
        assert fingerprint == docker("exec", cid, "ssh-keygen", "-lf", "/run/robot_host.pub").split()[1]
        action = "replace" if previous else "trust"
        saved = request(admin, "/api/admin/ssh-keys/trust-host", {
            "host": HOST, "port": ssh_port, "system_id": SYSTEM["id"], "action": action,
            "fingerprint": fingerprint, "previous_fingerprint": previous,
        })
        assert saved["ok"] and saved["action"] == action and saved["fingerprint"] == fingerprint
        assert not receipt.exists()
        return fingerprint

    first_key = confirm_host_key()
    refusal(request(admin, SETUP + "/bootstrap", payload, 400), disabled)
    refusal(request(admin, SETUP + "/preflight", payload), disabled)
    assert not docker("exec", cid, "cat", "/run/robot-calls")
    log = docker("exec", cid, "cat", "/run/robot.log")
    assert "method none" in log and "method password" not in log
    docker("exec", cid, "/opt/fixture/appliance.sh", "enable")
    # Wait for sshd's reload, not just the signal acknowledgement.
    deadline = time.monotonic() + 10
    while docker("exec", cid, "cat", "/run/robot.log").count("Server listening on 0.0.0.0") < 2:
        if time.monotonic() >= deadline:
            raise RuntimeError("sshd did not reload")
        time.sleep(0.1)
    confirm_host_key(first_key)
    bad = {**payload, "platform": "core"} if platform == "scale" else payload
    refusal(request(admin, SETUP + "/preflight", bad), wrong)
    if platform == "linux":
        docker("exec", cid, "/opt/fixture/appliance.sh", "includedir")
    if platform == "core":
        payload["service_home"] = CORE_SERVICE_HOME_EXAMPLE
    print(f"{platform}: {unknown}, trust, {disabled}, changed key refusal, replace, {wrong} verified", flush=True)
    with server(directory, "qa.admin_robot_ui:app") as ui:
        for iteration, grant in enumerate(profile["grants"], 1):
            row = next(item for item in PLAN["scenarios"] if item.get("id") == grant)
            payload["allow_write_commands"] = row["writes"]
            check = request(admin, SETUP + "/preflight", payload)
            assert check["ok"], check.get("code")
            result = check["results"][0]
            assert result["sudo_path"] == ("includedir" if mode else "middleware")
            if mode:
                assert result["sudo_mode"] == mode
                if mode == "exact":
                    assert result["sudo_version"].startswith("1.9.9")
            create = platform in {"core", "linux"} and iteration == 1
            assert result["status"] == ("warn" if create else "pass")
            installed = request(admin, SETUP + "/bootstrap", payload)
            writes = row["status"] == "available"
            assert installed["ok"] and installed["sudo_rules_installed"] and installed["account_created"] == create
            assert installed["write_rules_installed"] == writes and installed["write_unavailable_reason"] == row.get("reason")
            expected = f"{platform}:{'write' if writes else 'read'}"
            assert receipt.read_text() == expected + "\n"
            verify_policy(cid, platform, writes, mode, iteration, public_key)
            status = capability(ui)
            assert status["label"] == "SSH sudo writes" and status["status"] == row["status"]
            assert row["summary"] in status["summary"]
            print(f"{expected} {mode or 'middleware'}: policy, receipt and UI {status['status']} verified", flush=True)


def main():
    if not __debug__ or os.getenv("ROBOT_TARGET") != "fake" or os.getenv("ROBOT_RUNNER") != "github-hosted":
        sys.exit("Use the hosted Admin clean-room job with ROBOT_TARGET=fake and assertions enabled")
    assert {row["suite"] for row in PLAN["fake"]} == {"jammy", "noble"}
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["TMPDIR"] = tmp
        for suite in ("jammy", "noble"):
            with image(suite) as tag:
                for profile in PLAN["fake"]:
                    if profile["suite"] != suite:
                        continue
                    platform = profile["platform"]
                    directory = Path(tmp) / f"{suite}-{platform}"
                    directory.mkdir(mode=0o700)
                    configure(directory)
                    with appliance(tag, platform) as args, server(directory, "admin_service.main:app") as admin:
                        exercise(profile, directory, *args, admin)
                    print(f"{suite} {platform}: container removed", flush=True)
    assert not Path(tmp).exists()


if __name__ == "__main__":
    main()
