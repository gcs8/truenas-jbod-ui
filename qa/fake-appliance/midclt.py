#!/usr/bin/python3
"""Minimal, fixed-account middleware for the disposable robot container."""
import json
import os
import pwd
import subprocess
import sys
from pathlib import Path


def save_user(user):
    # The fixture runs one middleware call per process. Only the state file
    # needs root; write inside the service home as the fixture user.
    account = pwd.getpwnam("jbodmap")
    assert account.pw_dir == user["home"]
    assert isinstance(user["sshpubkey"], str) and user["sshpubkey"].strip()
    state.write_text(json.dumps(user))
    os.setgroups([])
    os.setgid(account.pw_gid)
    os.setuid(account.pw_uid)
    os.umask(0o077)
    ssh = Path(account.pw_dir) / ".ssh"
    ssh.mkdir(exist_ok=True)
    (ssh / "authorized_keys").write_text(user["sshpubkey"].rstrip("\n") + "\n")
    return user["id"]


state = Path("/run/robot-user.json")
scale = Path("/run/robot-platform").read_text().strip() == "scale"
user = {
    "id": 42, "username": "jbodmap", "uid": 2001, "local": True, "builtin": False,
    "immutable": False, "home": pwd.getpwnam("jbodmap").pw_dir, "group": {"id": 42}, "groups": [],
    "roles": [], "sudo_commands": [], "sudo_commands_nopasswd": [], "sshpubkey": None,
} if scale else None
if state.exists():
    user = json.loads(state.read_text())

_, verb, method, *args = sys.argv
assert verb == "call"
with Path("/run/robot-calls").open("a") as calls:
    print(method, file=calls)
if method == "user.query":
    filters, options = map(json.loads, args)
    assert filters == [["username", "=", "jbodmap"]] + ([["local", "=", True]] if scale else [])
    result = [{key: user[key] for key in options["select"]}] if user else []
elif method == "group.query":
    assert json.loads(args[0]) == [["local", "=", True], ["OR", [["name", "=", "builtin_administrators"], ["id", "in", [42]]]]]
    result = [
        {"id": 99, "name": "builtin_administrators", "sudo_commands": [], "sudo_commands_nopasswd": ["ALL"]},
        {"id": 42, "name": "service", "sudo_commands": [], "sudo_commands_nopasswd": []},
    ]
elif method == "user.get_next_uid":
    result = 2001
elif method == "user.create":
    assert not user and not scale
    data = json.loads(args[0])
    assert data["username"] == "jbodmap" and data["home"] == "/mnt/tank/home/jbodmap"
    assert data["uid"] == 2001 and data["password_disabled"] is True and data["sshpubkey"]
    Path(data["home"]).parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["useradd", "-u", "2001", "-m", "-d", data["home"], "-s", "/bin/sh", "jbodmap"], check=True)
    result = save_user({
        "id": 42, "username": data["username"], "uid": data["uid"], "local": True, "builtin": False,
        "home": data["home"], "sshpubkey": data["sshpubkey"],
        "group": {"bsdgrp_gid": pwd.getpwnam(data["username"]).pw_gid}, "groups": [],
        "sudo": False, "sudo_nopasswd": False, "sudo_commands": [],
    })
elif method == "user.update":
    assert user and args[0] == str(user["id"])
    policy = json.loads(args[1])
    user["sshpubkey"] = policy.pop("sshpubkey")
    if scale:
        assert not policy or set(policy) == {"sudo_commands_nopasswd"}
    elif policy:
        assert set(policy) == {"sudo", "sudo_nopasswd", "sudo_commands"}
        assert policy["sudo"] is True and policy["sudo_nopasswd"] is True
    user.update(policy)
    result = save_user(user)
elif method == "core.get_jobs":
    result = []
else:
    sys.exit(2)
print(json.dumps(result))
