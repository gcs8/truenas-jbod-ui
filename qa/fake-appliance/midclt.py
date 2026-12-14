#!/usr/bin/python3
"""Minimal, fixed-account middleware for the disposable robot container."""
import json
import pwd
import subprocess
import sys
from pathlib import Path


state = Path("/run/robot-user.json")
scale = Path("/run/robot-platform").read_text().strip() == "scale"
user = {
    "id": 42, "username": "jbodmap", "uid": 2001, "local": True, "builtin": False,
    "immutable": False, "home": pwd.getpwnam("jbodmap").pw_dir, "group": {"id": 42}, "groups": [],
    "sudo_commands": [], "sudo_commands_nopasswd": [],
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
    assert json.loads(args[0]) == [["name", "=", "builtin_administrators"], ["local", "=", True]]
    result = [{"id": 99}]
elif method == "user.get_next_uid":
    result = 2001
elif method == "user.create":
    assert not user and not scale
    data = json.loads(args[0])
    assert data["username"] == "jbodmap" and data["home"] == "/mnt/tank/home/jbodmap"
    assert data["uid"] == 2001 and data["password_disabled"] is True and data["sshpubkey"]
    Path(data["home"]).parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["useradd", "-u", "2001", "-m", "-d", data["home"], "-s", "/bin/sh", "jbodmap"], check=True)
    user = {"id": 42, "username": data["username"], "home": data["home"]}
    state.write_text(json.dumps(user))
    result = user["id"]
elif method == "user.update":
    assert user and args[0] == str(user["id"])
    policy = json.loads(args[1])
    if scale:
        assert set(policy) == {"sudo_commands_nopasswd"}
    else:
        assert set(policy) == {"sudo", "sudo_nopasswd", "sudo_commands"}
        assert policy["sudo"] is True and policy["sudo_nopasswd"] is True
    user.update(policy)
    state.write_text(json.dumps(user))
    result = user["id"]
elif method == "core.get_jobs":
    result = []
else:
    sys.exit(2)
print(json.dumps(result))
