"""Shared account bootstrap setup for offline SSH tests."""
from __future__ import annotations

import contextlib
import fnmatch
import json
import re
import shlex
import tempfile
import unittest
from pathlib import Path

from admin_service.services.account_bootstrap import (
    SUDO_COMMANDS_BY_PLATFORM,
    SUPPLEMENTAL_SUDO_COMMANDS_BY_PLATFORM,
    ServiceAccountBootstrapService,
)
from app.models.domain import SystemSetupBootstrapRequest
from app.services.ssh_probe import SSHCommandResult


SYNTHETIC_PUBLIC_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAABAgMEBQYHCAkKCwwNDg8QERITFBUWFxgZGhscHR4f synthetic-bootstrap"


SCALE_MIDCLT = r"""import json, os, sys
from pathlib import Path
with open('calls', 'a') as log: print(json.dumps(sys.argv[1:]), file=log)
if sys.argv[1:3] == ['call', 'user.query']:
    row = json.loads(os.environ['ACCOUNT'])
    if row and Path('installed').exists():
        row.update(json.loads(Path('installed').read_text()))
        row.update(json.loads(os.environ['DRIFT']))
    print(json.dumps([{k: row[k] for k in json.loads(sys.argv[4])['select'] if k in row}] if row else []))
elif sys.argv[1:3] == ['call', 'group.query']:
    groups = [
        dict(id=17, name='builtin_administrators'),
        dict(id=18, name='truenas_readonly_administrators', gid=951),
        dict(id=42, name='service'),
        dict(id=43, name='operators', sudo_commands=['/usr/bin/id']),
        dict(id=44, name='other', sudo_commands_nopasswd=['ALL']),
        dict(id=45, name='unread', sudo_commands=None),
    ]
    if Path('missing-admin').exists():
        groups.pop(0)
    filters, options = map(json.loads, sys.argv[3:5])
    for field, op, *values in filters:
        if field == 'local':
            assert op == '=' and values == [True]
        elif field == 'OR':
            groups = [g for g in groups if any(g[k] == v if o == '=' else g[k] in v for k, o, v in op)]
        else:
            groups = [g for g in groups if g[field] == values[0]]
    defaults = dict(sudo_commands=[], sudo_commands_nopasswd=[])
    print(json.dumps([{k: (defaults | g)[k] for k in options['select']} for g in groups]))
elif sys.argv[1:4] == ['call', 'user.update', '61']:
    if os.environ['SAVE'] == 'fail': sys.exit(1)
    saved = json.loads(Path('installed').read_text()) if Path('installed').exists() else {}
    Path('installed').write_text(json.dumps(saved | json.loads(sys.argv[4])))
else: sys.exit(1)
"""


class FakeProbe:
    last_config = None
    last_command = None
    last_stdin = None

    def __init__(self, config) -> None:
        type(self).last_config = config

    @contextlib.contextmanager
    def bootstrap_session(self):
        def run(command, *, stdin_data=""):
            if command == "sudo -n true" or "check_host </dev/null" in stdin_data:
                return SSHCommandResult(command, True, "TNJ_ACCOUNT=present\n", exit_code=0)
            return self.run_command_sync(command, stdin_data=stdin_data)
        yield run

    def run_command_sync(
        self,
        command: str,
        *,
        stdin_data: str | None = None,
        timeout_seconds: float | None = None,
    ) -> SSHCommandResult:
        type(self).last_command = command
        type(self).last_stdin = stdin_data
        return SSHCommandResult(
            command=command,
            ok=True,
            stdout=(
                "BOOTSTRAP_SERVICE_USER=jbodmap\n"
                "BOOTSTRAP_SERVICE_HOME=/home/jbodmap\n"
                "BOOTSTRAP_AUTHORIZED_KEYS_PATH=/home/jbodmap/.ssh/authorized_keys\n"
                "BOOTSTRAP_SUDOERS_PATH=/etc/sudoers.d/truenas-jbod-ui-jbodmap\n"
                "BOOTSTRAP_PERMISSION_TARGET=/etc/sudoers.d/truenas-jbod-ui-jbodmap\n"
                "BOOTSTRAP_SUDO_RULES_INSTALLED=1\n"
            ),
            stderr="",
            exit_code=0,
        )


class BootstrapRemoteExecFixture(unittest.TestCase):
    def setUp(self) -> None:
        FakeProbe.last_config = None
        FakeProbe.last_command = None
        FakeProbe.last_stdin = None
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.service = ServiceAccountBootstrapService(
            str(Path(self.temp.name) / "config.yaml"),
            probe_factory=FakeProbe,
        )

    def payload(self, platform: str, bootstrap_user: str = "root", **updates: object) -> SystemSetupBootstrapRequest:
        return SystemSetupBootstrapRequest(
            platform=platform,
            host="bootstrap.example.test",
            bootstrap_user=bootstrap_user,
            bootstrap_password="SYNTHETIC-BOOTSTRAP",
            service_user="jbodmap",
            service_public_key=SYNTHETIC_PUBLIC_KEY,
            **updates,
        )


def sudoers_grant_matches(grant: str, command: str) -> bool:
    """Model how sudoers matches a granted command spec against a real command.

    Sudo joins argv with spaces before matching the argument portion of a
    ``Cmnd_Spec``. Globs can therefore cross argument boundaries; anchored
    regular expressions cannot.
    """

    grant_tokens = shlex.split(grant)
    command_tokens = shlex.split(command)
    if not grant_tokens or not command_tokens or grant_tokens[0] != command_tokens[0]:
        return False
    grant_arguments = grant.split(maxsplit=1)[1] if len(grant_tokens) > 1 else ""
    command_arguments = " ".join(command_tokens[1:])
    if grant_arguments.startswith("^") and grant_arguments.endswith("$"):
        return re.fullmatch(grant_arguments, command_arguments) is not None
    return fnmatch.fnmatchcase(command_arguments, grant_arguments)


def strip_sudo_prefix(command: str) -> str | None:
    """Return the command sudo would match against sudoers, or None if not sudo."""

    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    if not tokens or tokens[0] != "sudo":
        return None
    remainder = tokens[1:]
    while remainder and remainder[0].startswith("-"):
        remainder.pop(0)
    if not remainder:
        return None
    for index, token in enumerate(remainder):
        if token in {"&&", "||", ";"} or token.startswith((">", "2>")):
            remainder = remainder[:index]
            break
    return shlex.join(remainder)


def middleware_stored_grant(grant: str) -> str:
    """Mirror TrueNAS CORE 13.0 ``sudoers.mako``: backslash-escape \\ , : and =."""

    for character in ("\\", ",", ":", "="):
        grant = grant.replace(character, "\\" + character)
    return grant


def core_stored_grant_matches(grant: str, command: str) -> bool:
    """Match a CORE grant the way sudo sees it once the middleware has stored it.

    Python ``re`` stands in for sudo's POSIX ERE. The middleware's backslashes
    reach the regex unchanged, so ``{0\\,2}`` is no longer an interval (#943).
    The sudoers parser removes them from literal arguments.
    """

    stored = middleware_stored_grant(grant)
    path, _, arguments = stored.partition(" ")
    command_tokens = shlex.split(command)
    if not command_tokens or path != command_tokens[0]:
        return False
    command_arguments = " ".join(command_tokens[1:])
    if arguments.startswith("^") and arguments.endswith("$"):
        pattern = arguments.replace("[[]", r"\[").replace("[]]", r"\]")
        try:
            return re.fullmatch(pattern, command_arguments) is not None
        except re.error:
            return False
    return fnmatch.fnmatchcase(command_arguments, re.sub(r"\\(.)", r"\1", arguments))


def grant_covers(platform: str, grants, command: str) -> bool:
    matcher = core_stored_grant_matches if platform in {"core", "scale"} else sudoers_grant_matches
    return any(matcher(grant, command) for grant in grants)


def core_grant_sources() -> dict[str, tuple[str, ...]]:
    payload = json.loads(ServiceAccountBootstrapService._build_core_midclt_user_update_payload())
    return {
        "seeded": SUDO_COMMANDS_BY_PLATFORM["core"],
        "supplemental": SUPPLEMENTAL_SUDO_COMMANDS_BY_PLATFORM["core"],
        "user.update payload": tuple(payload["sudo_commands"]),
    }
