"""Shared account bootstrap setup for offline SSH tests."""
from __future__ import annotations

import contextlib
import tempfile
import unittest
from pathlib import Path

from admin_service.services.account_bootstrap import ServiceAccountBootstrapService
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
