"""Check the effective Linux grants as the service account, without executing them."""
import json
import os
import pwd
import re
import subprocess
import sys


def verify(listing, user, expected):
    # Non-TTY sudo prints one line per rule, expanding aliases with ", ".
    # Regex intervals and escaped commas have no following space.
    header = rf"^User {re.escape(user)} may run the following commands on [^\n]+:\n"
    _, rules = re.split(header, listing, flags=re.MULTILINE)
    actual = []
    for line in rules.strip().splitlines():
        prefix, sep, commands = line.strip().partition(" NOPASSWD: ")
        if not sep or prefix != "(root)":
            raise ValueError("Unexpected run-as, tag or sudo listing format")
        actual.extend(commands.split(", "))
    if not expected or sorted(actual) != sorted(expected):
        raise ValueError("Effective Linux command list differs from the selected policy")


if __name__ == "__main__":
    account = pwd.getpwuid(os.getuid()).pw_name
    if account != "jbodmap":
        sys.exit("Run only as the fixture service user")
    grants = json.load(sys.stdin)
    output = subprocess.check_output(["/usr/bin/sudo", "-n", "-l"], env={"LC_ALL": "C"}, text=True, timeout=5)
    verify(output, account, grants)
