from __future__ import annotations

import asyncio
import gc
import os
import socket
import stat
import threading
import weakref
import time
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import paramiko
from paramiko.client import SSHClient as RealSSHClient

from app.config import ENV_OVERRIDES, SSHConfig, get_settings
from app.services import ssh_probe
from app.services.ssh_probe import AutoPinHostKeyPolicy, SSHCommandResult, SSHProbe, redact_ssh_command
from tests.wait_bounds import HANG_TIMEOUT_SECONDS


def _memory_streams(output=b"ok", error=b"", status=0):
    wire = MemorySSHWire(lambda channel, _command: MemorySSHWire.feed(
        channel, output, error, eof=True, status=status,
    ))
    _stdin, stdout, stderr = wire.client.exec_command("synthetic")
    # Existing input tests assert exact writes without copying synthetic secrets
    # into channel internals; deadline/output tests use real stdin too.
    return MagicMock(), stdout, stderr


class SSHProbeTests(unittest.TestCase):
    @contextmanager
    def _loopback_server(self, key):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.settimeout(10)
            listener.listen(1)

            def serve():
                connection, _ = listener.accept()
                with connection, paramiko.Transport(connection) as transport:
                    transport.add_server_key(key)
                    # A refused client may close immediately after key exchange.
                    transport.start_server(event=threading.Event(), server=paramiko.ServerInterface())
                    transport.join(timeout=10)

            with ThreadPoolExecutor(max_workers=1) as pool:
                finished = pool.submit(serve)
                yield listener.getsockname()
                finished.result(timeout=15)

    def test_replace_changed_host_key_on_nondefault_port_over_loopback(self):
        old, new = paramiko.ECDSAKey.generate(), paramiko.ECDSAKey.generate()
        with tempfile.TemporaryDirectory() as directory, self._loopback_server(new) as (host, port):
            endpoint = f"[{host}]:{port}"
            path = Path(directory) / "known_hosts"
            pins = paramiko.HostKeys()
            pins.add(host, old.get_name(), old)
            pins.add(endpoint, old.get_name(), old)
            pins.save(str(path))
            probe = SSHProbe(SSHConfig(host=host, port=port, known_hosts_path=str(path)))
            with patch.object(probe, "_connect_socket", wraps=probe._connect_socket) as dial:
                probe.trust_host_key(new.fingerprint, old.fingerprint)
            dial.assert_called_once_with(host, None)
            saved = paramiko.HostKeys(str(path))
            self.assertEqual(saved.lookup(host)[old.get_name()], old)
            self.assertEqual(saved.lookup(endpoint)[new.get_name()], new)

    def test_loopback_accepts_second_separately_hashed_host_key_algorithm(self):
        rsa, ecdsa = paramiko.RSAKey.generate(2048), paramiko.ECDSAKey.generate()
        with tempfile.TemporaryDirectory() as directory, self._loopback_server(ecdsa) as (_, port):
            path = Path(directory) / "known_hosts"
            pins = paramiko.HostKeys()
            for key in (rsa, ecdsa):
                pins.add(pins.hash_host(f"[LocalHost]:{port}"), key.get_name(), key)
            pins.save(str(path))
            probe = SSHProbe(SSHConfig(host="LocalHost", port=port, known_hosts_path=str(path)))
            # Stop at authentication, after Paramiko has verified the server key.
            with patch.object(RealSSHClient, "_auth"), probe._client() as client:
                self.assertEqual(client.get_transport().get_remote_server_key(), ecdsa)

    def test_plain_aliases_keep_first_key_per_algorithm_and_ignore_unicode(self):
        pins = paramiko.HostKeys()
        first, other = paramiko.ECDSAKey.generate(), paramiko.ECDSAKey.generate()
        pins.add("\N{KELVIN SIGN}ey.test", other.get_name(), other)
        pins.add("Key.test", first.get_name(), first)
        pins.add("KEY.test", other.get_name(), other)
        keys = ssh_probe._load_endpoint_pins(pins, "key.test", "Key.test")
        self.assertEqual(keys[first.get_name()], first)

    def test_failed_host_key_preparation_closes_and_unregisters_the_client(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "known_hosts"
            path.touch()
            probe = SSHProbe(SSHConfig(host="nas.test", known_hosts_path=str(path)))
            for source, step in ((RealSSHClient, "load_host_keys"), (ssh_probe, "_load_endpoint_pins")):
                cancel = ssh_probe._WorkerCancellation()
                with (self.subTest(step=step), patch.object(source, step, side_effect=OSError("bad pins")),
                      patch.object(RealSSHClient, "close") as close, patch.object(RealSSHClient, "connect") as dial):
                    with self.assertRaisesRegex(OSError, "bad pins"):
                        probe._client(_cancel=cancel)
                    close.assert_called_once()
                    cancel.interrupt()
                    close.assert_called_once()
                    dial.assert_not_called()

    def test_malformed_pin_contents_stay_out_of_logs(self):
        with self.assertNoLogs("paramiko.hostkeys", level="INFO"):
            ssh_probe._snapshot_pins(b"synthetic-marker\n", paramiko.HostKeys())

    def test_first_trust_uses_runtime_owner_and_mode_even_under_private_umask(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "known_hosts"
            key = paramiko.ECDSAKey.generate()
            probe = SSHProbe(SSHConfig(host="nas.test", known_hosts_path=str(path)))
            review = ssh_probe.HostKeyReview("nas.test", key)
            owner = os.geteuid() + 1, os.getegid() + 1
            self.addCleanup(os.umask, os.umask(0o077))
            with (patch.object(probe, "_client", side_effect=review), patch("os.geteuid", return_value=0),
                  patch.dict(os.environ, APP_UID=str(owner[0]), APP_GID=str(owner[1])),
                  patch("os.fchown") as chown):
                probe.trust_host_key(key.fingerprint, None)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
            self.assertEqual(chown.call_args.args[1:], owner)
            self.assertTrue(paramiko.HostKeys(str(path)).check("nas.test", key))

    def test_trust_refuses_to_drop_group_read_when_chown_is_denied(self):
        staged = MagicMock(st_uid=1001, st_gid=1001)
        existing = MagicMock(st_uid=1001, st_gid=1002, st_mode=0o640)
        with (tempfile.TemporaryFile() as stage, patch("os.geteuid", return_value=1001),
              patch("os.fchown", side_effect=PermissionError)):
            with self.assertRaises(PermissionError):
                ssh_probe._set_trust_permissions(stage.fileno(), staged, existing, None)
            existing.st_mode = 0o664
            ssh_probe._set_trust_permissions(stage.fileno(), staged, existing, None)
            self.assertEqual(stat.S_IMODE(os.fstat(stage.fileno()).st_mode), 0o644)

    def test_trust_refuses_linked_or_oversized_files_without_changing_them(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "known_hosts"
            path.touch()
            alias = path.with_name("alias")
            alias.hardlink_to(path)
            with self.subTest("hardlink"), self.assertRaisesRegex(ValueError, "Invalid trust file"):
                with ssh_probe._trust_snapshot(None, path):
                    pass
            alias.unlink()
            with path.open("wb") as stream:
                stream.truncate(4 * 1024 * 1024 + 1)
            with self.subTest("size"), self.assertRaisesRegex(ValueError, "too large"):
                with ssh_probe._trust_snapshot(None, path):
                    pass

    def test_trust_preserves_existing_owner_and_mode_before_replace(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "known_hosts"
            path.touch()
            path.chmod(0o640)
            original = path.stat()
            key = paramiko.ECDSAKey.generate()
            probe = SSHProbe(SSHConfig(host="nas.test", known_hosts_path=str(path)))
            review = ssh_probe.HostKeyReview("nas.test", key)
            fstat = os.fstat
            owner = original.st_uid + 1, original.st_gid + 1
            reads = []

            def metadata(fd):
                info = fstat(fd)
                if os.path.samestat(info, original):
                    reads.append(fd)
                    return MagicMock(wraps=info, st_dev=info.st_dev, st_ino=info.st_ino,
                                     st_mode=info.st_mode, st_nlink=info.st_nlink, st_uid=owner[0], st_gid=owner[1])
                return info

            def transfer(fd, uid, gid):
                self.assertGreaterEqual(len(set(reads)), 2)
                self.assertEqual((uid, gid), owner)
                self.assertEqual(stat.S_IMODE(fstat(fd).st_mode), 0o600)
                self.assertFalse(os.path.samestat(fstat(fd), original))

            with (patch.object(probe, "_client", side_effect=review),
                  patch("os.fstat", side_effect=metadata), patch("os.fchown", side_effect=transfer) as fchown):
                probe.trust_host_key(key.fingerprint, None)
            fchown.assert_called_once()
            self.assertEqual(path.stat().st_mode, original.st_mode)
            self.assertEqual(paramiko.HostKeys(str(path)).lookup("nas.test")[key.get_name()], key)

    def test_trust_reads_the_open_inode_if_target_becomes_a_symlink_before_read(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path, secret = root / "known_hosts", root / "private"
            path.write_bytes(b"# original\n")
            secret.write_bytes(b"# synthetic private marker\n")
            secret.chmod(0o600)
            original = path.stat()
            key = paramiko.ECDSAKey.generate()
            probe = SSHProbe(SSHConfig(host="nas.test", known_hosts_path=str(path)))
            review = ssh_probe.HostKeyReview("nas.test", key)
            fstat, fsync = os.fstat, os.fsync
            swaps, writes = [], []

            def swap_after_open(fd):
                info = fstat(fd)
                self.assertFalse(os.path.samestat(info, secret.stat()))
                if not swaps and os.path.samestat(info, original):
                    swaps.append(fd)
                    path.unlink()
                    path.symlink_to(secret)
                return info

            def inspect_stage(fd):
                fsync(fd)
                info = fstat(fd)
                if stat.S_ISREG(info.st_mode):
                    stage, = root.glob("*.tmp")
                    self.assertTrue(os.path.samestat(info, stage.stat()))
                    self.assertEqual((info.st_uid, stat.S_IMODE(info.st_mode)), (os.geteuid(), 0o600))
                    writes.append(stage.read_bytes())

            with (patch.object(probe, "_client", side_effect=review),
                  patch("os.fstat", side_effect=swap_after_open), patch("os.fsync", side_effect=inspect_stage),
                  patch("os.fchown") as chown, self.assertRaises((ValueError, OSError))):
                probe.trust_host_key(key.fingerprint, None)
            self.assertEqual(len(swaps), 1)
            self.assertEqual(len(writes), 1)
            self.assertTrue(writes[0].startswith(b"# original\n"))
            self.assertNotIn(secret.read_bytes(), writes[0])
            chown.assert_not_called()
            self.assertTrue(path.is_symlink())
            self.assertEqual(set(root.iterdir()), {path, secret})

    def test_trust_refuses_swapped_target_before_releasing_staging_permissions(self):
        key = paramiko.ECDSAKey.generate()
        for change in ("same bytes, new inode", "changed bytes", "changed mode"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / "known_hosts"
                path.write_bytes(b"# original\n")
                path.chmod(0o640)
                probe = SSHProbe(SSHConfig(host="nas.test", known_hosts_path=str(path)))
                review = ssh_probe.HostKeyReview("nas.test", key)
                fsync = os.fsync

                def swap_before_guard(fd):
                    fsync(fd)
                    info = os.fstat(fd)
                    self.assertEqual((info.st_uid, stat.S_IMODE(info.st_mode)), (os.geteuid(), 0o600))
                    if change == "same bytes, new inode":
                        other = root / "other"
                        other.write_bytes(path.read_bytes())
                        other.chmod(0o640)
                        other.replace(path)
                    elif change == "changed mode":
                        path.chmod(0o600)
                    else:
                        path.write_bytes(b"# different\n")

                with (patch.object(probe, "_client", side_effect=review),
                      patch("os.fsync", side_effect=swap_before_guard) as sync, patch("os.fchown") as chown,
                      patch("os.fchmod", wraps=os.fchmod) as chmod, self.assertRaisesRegex(ValueError, "Trust file changed")):
                    probe.trust_host_key(key.fingerprint, None)
                sync.assert_called_once()
                chown.assert_not_called()
                chmod.assert_not_called()
                self.assertEqual(list(root.iterdir()), [path])

    def test_tofu_pinning_serializes_reload_add_save_for_shared_known_hosts(self) -> None:
        shared_hosts: set[str] = set()
        active_saves = 0
        peak_saves = 0
        state_lock = threading.Lock()
        start = threading.Barrier(2)
        errors: list[BaseException] = []

        class FakeHostKeys:
            def __init__(self) -> None:
                self.hosts: set[str] = set()

            def add(self, hostname: str, _key_type: str, _key) -> None:
                self.hosts.add(hostname)

            def keys(self):
                return self.hosts

            def lookup(self, _hostname: str) -> None:
                return None

        class FakeClient:
            def __init__(self) -> None:
                self._host_keys = FakeHostKeys()

            def load_host_keys(self, _path: str) -> None:
                self._host_keys.hosts = set(shared_hosts)

            def get_host_keys(self) -> FakeHostKeys:
                return self._host_keys

            def save_host_keys(self, _path: str) -> None:
                nonlocal active_saves, peak_saves
                with state_lock:
                    active_saves += 1
                    peak_saves = max(peak_saves, active_saves)
                time.sleep(0.02)
                shared_hosts.clear()
                shared_hosts.update(self._host_keys.hosts)
                with state_lock:
                    active_saves -= 1

        def pin(hostname: str) -> None:
            try:
                client = FakeClient()
                key = MagicMock()
                key.get_name.return_value = "ssh-rsa"
                start.wait()
                AutoPinHostKeyPolicy("/tmp/shared-known-hosts").missing_host_key(
                    cast(paramiko.SSHClient, client),
                    hostname,
                    key,
                )
            except BaseException as exc:  # noqa: BLE001 - surface thread failures below.
                errors.append(exc)

        threads = [
            threading.Thread(target=pin, args=("host-a.example.test",)),
            threading.Thread(target=pin, args=("host-b.example.test",)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2)

        self.assertEqual(errors, [])
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(shared_hosts, {"host-a.example.test", "host-b.example.test"})
        self.assertEqual(peak_saves, 1)

    def _pin_with_real_known_hosts(self, known_hosts: Path, hostname: str, key: paramiko.PKey) -> None:
        client = RealSSHClient()
        client.load_host_keys(str(known_hosts))
        AutoPinHostKeyPolicy(str(known_hosts)).missing_host_key(client, hostname, key)

    def test_tofu_pinning_never_replaces_a_pin_established_by_a_competing_session(self) -> None:
        # #737: both sessions loaded an empty file, then one pinned first.
        with tempfile.TemporaryDirectory() as raw:
            known_hosts = Path(raw) / "known_hosts"
            known_hosts.touch()
            first_key = paramiko.ECDSAKey.generate()
            competing_key = paramiko.ECDSAKey.generate()
            late_client = RealSSHClient()
            late_client.load_host_keys(str(known_hosts))

            self._pin_with_real_known_hosts(known_hosts, "nas.example.test", first_key)
            with self.assertRaises(paramiko.BadHostKeyException):
                AutoPinHostKeyPolicy(str(known_hosts)).missing_host_key(
                    late_client, "nas.example.test", competing_key,
                )

            stored = paramiko.HostKeys(str(known_hosts))
            self.assertEqual(stored.lookup("nas.example.test"), {first_key.get_name(): first_key})

    def test_tofu_pinning_rejects_a_different_key_type_beside_an_existing_pin(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            known_hosts = Path(raw) / "known_hosts"
            known_hosts.touch()
            first_key = paramiko.ECDSAKey.generate()
            other_type_key = paramiko.ECDSAKey.generate(bits=384)
            late_client = RealSSHClient()
            late_client.load_host_keys(str(known_hosts))

            self._pin_with_real_known_hosts(known_hosts, "nas.example.test", first_key)
            with self.assertRaises(paramiko.BadHostKeyException):
                AutoPinHostKeyPolicy(str(known_hosts)).missing_host_key(
                    late_client, "nas.example.test", other_type_key,
                )

            stored = paramiko.HostKeys(str(known_hosts))
            self.assertEqual(stored.lookup("nas.example.test"), {first_key.get_name(): first_key})

    def test_tofu_pinning_accepts_the_same_key_a_competing_session_pinned(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            known_hosts = Path(raw) / "known_hosts"
            known_hosts.touch()
            key = paramiko.ECDSAKey.generate()
            late_client = RealSSHClient()
            late_client.load_host_keys(str(known_hosts))

            self._pin_with_real_known_hosts(known_hosts, "nas.example.test", key)
            pinned_bytes = known_hosts.read_bytes()
            AutoPinHostKeyPolicy(str(known_hosts)).missing_host_key(late_client, "nas.example.test", key)

            self.assertEqual(known_hosts.read_bytes(), pinned_bytes)

    def test_redact_ssh_command_masks_inline_quantastor_server_secret(self) -> None:
        command = "/usr/bin/qs disk-list --json '--server=localhost,jbodmap,super-secret'"

        redacted = redact_ssh_command(command)

        self.assertIn("--server=localhost,jbodmap,***", redacted)
        self.assertNotIn("super-secret", redacted)

    def test_redact_ssh_command_masks_common_secret_arguments(self) -> None:
        command = "tool --password secret-pass token=abc123 --api-key=key-value"

        redacted = redact_ssh_command(command)

        self.assertNotIn("secret-pass", redacted)
        self.assertNotIn("abc123", redacted)
        self.assertNotIn("key-value", redacted)
        self.assertIn("--password", redacted)
        self.assertIn("token=***", redacted)
        self.assertIn("--api-key=***", redacted)

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_client_rejects_unknown_host_keys_by_default(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        ssh_client = MagicMock()
        ssh_client_cls.return_value = ssh_client
        ssh_client.connect.return_value = None

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(SSHProbe, "_prepare_known_hosts_path") as prepare_known_hosts_path:
                probe = SSHProbe(
                    SSHConfig(
                        enabled=True,
                        host="archive-core.example.test",
                        user="jbodmap",
                        key_path="/run/ssh/id_truenas",
                        known_hosts_path=f"{temp_dir}/missing-known-hosts",
                    )
                )

                probe._client()

        prepare_known_hosts_path.assert_not_called()
        ssh_client.load_host_keys.assert_not_called()
        policy = ssh_client.set_missing_host_key_policy.call_args.args[0]
        self.assertIsInstance(policy, paramiko.RejectPolicy)

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_client_uses_password_auth_when_configured(self, ssh_client_cls: MagicMock) -> None:
        ssh_client = MagicMock()
        ssh_client_cls.return_value = ssh_client
        ssh_client.connect.return_value = None

        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="unvr.example.test",
                user="root",
                key_path="",
                password="secret-pass",
                strict_host_key_checking=False,
            )
        )

        client = probe._client()

        self.assertIs(client, ssh_client)
        ssh_client.connect.assert_called_once_with(
            hostname="unvr.example.test",
            port=22,
            username="root",
            key_filename=None,
            password="secret-pass",
            look_for_keys=False,
            allow_agent=False,
            timeout=16,
            banner_timeout=15,
            auth_timeout=15,
            transport_factory=ssh_probe._ProbeTransport,
        )

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_client_uses_tofu_pinning_when_strict_host_key_checking_disabled(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        ssh_client = MagicMock()
        ssh_client_cls.return_value = ssh_client
        ssh_client.connect.return_value = None
        default_known_hosts_path = SSHConfig().known_hosts_path

        with patch.object(SSHProbe, "_prepare_known_hosts_path", return_value=default_known_hosts_path) as prepare_known_hosts_path:
            probe = SSHProbe(
                SSHConfig(
                    enabled=True,
                    host="unvr.example.test",
                    user="root",
                    key_path="",
                    password="secret-pass",
                    strict_host_key_checking=False,
                )
            )

            probe._client()

        prepare_known_hosts_path.assert_called_once_with(default_known_hosts_path)
        ssh_client.load_host_keys.assert_called_once_with(default_known_hosts_path)
        policy = ssh_client.set_missing_host_key_policy.call_args.args[0]
        self.assertIsInstance(policy, AutoPinHostKeyPolicy)
        self.assertEqual(policy.known_hosts_path, default_known_hosts_path)
        self.assertNotIsInstance(policy, paramiko.WarningPolicy)
        self.assertNotIsInstance(policy, paramiko.AutoAddPolicy)

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_client_rejects_unknown_keys_when_strict_mode_has_no_known_hosts_path(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        ssh_client = MagicMock()
        ssh_client_cls.return_value = ssh_client
        ssh_client.connect.return_value = None

        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="archive-core.example.test",
                user="jbodmap",
                known_hosts_path=None,
                strict_host_key_checking=True,
            )
        )

        probe._client()

        policy = ssh_client.set_missing_host_key_policy.call_args.args[0]
        self.assertIsInstance(policy, paramiko.RejectPolicy)

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_client_keeps_key_auth_when_key_path_present(self, ssh_client_cls: MagicMock) -> None:
        ssh_client = MagicMock()
        ssh_client_cls.return_value = ssh_client
        ssh_client.connect.return_value = None

        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="archive-core.example.test",
                user="jbodmap",
                key_path="/run/ssh/id_truenas",
                password="",
                strict_host_key_checking=False,
            )
        )

        probe._client()

        ssh_client.connect.assert_called_once_with(
            hostname="archive-core.example.test",
            port=22,
            username="jbodmap",
            key_filename="/run/ssh/id_truenas",
            password=None,
            look_for_keys=False,
            allow_agent=False,
            timeout=16,
            banner_timeout=15,
            auth_timeout=15,
            transport_factory=ssh_probe._ProbeTransport,
        )

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_client_falls_back_to_keyboard_interactive_when_password_auth_is_rejected(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        ssh_client = MagicMock()
        transport = MagicMock()
        transport.is_authenticated.return_value = True
        ssh_client.get_transport.return_value = transport
        ssh_client_cls.return_value = ssh_client
        ssh_client.connect.side_effect = paramiko.BadAuthenticationType(
            "bad auth type",
            ["publickey", "keyboard-interactive"],
        )

        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="192.0.2.74",
                user="root",
                key_path="",
                password="secret-pass",
                strict_host_key_checking=False,
            )
        )

        client = probe._client()

        self.assertIs(client, ssh_client)
        ssh_client.connect.assert_called_once()
        transport.auth_interactive.assert_called_once()
        handler = transport.auth_interactive.call_args.args[1]
        self.assertEqual(
            handler("", "", [("Password: ", False)]),
            ["secret-pass"],
        )

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_run_command_sync_returns_failure_result_when_connection_setup_fails(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        ssh_client = MagicMock()
        ssh_client_cls.return_value = ssh_client
        ssh_client.connect.side_effect = TimeoutError("timed out")

        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="192.0.2.74",
                user="root",
                password="secret-pass",
                strict_host_key_checking=False,
            )
        )

        result = probe._run_command_sync("sudo -n smartctl -x -j /dev/sda")

        self.assertFalse(result.ok)
        self.assertEqual(result.exit_code, 255)
        self.assertIn("timed out", result.stderr)
        ssh_client.close.assert_called_once_with()

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_run_command_sync_can_extend_only_the_remote_command_timeout(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        ssh_client = MagicMock()
        ssh_client.__enter__.return_value = ssh_client
        ssh_client_cls.return_value = ssh_client
        ssh_client.exec_command.return_value = _memory_streams(b"null\n")
        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="archive-core.example.test",
                user="jbodmap",
                timeout_seconds=7,
                strict_host_key_checking=False,
            )
        )

        result = probe._run_command_sync(
            "sudo -n /usr/local/bin/midclt call disk.multipath_sync",
            timeout_seconds=180,
        )

        self.assertTrue(result.ok)
        self.assertEqual(ssh_client.connect.call_args.kwargs["timeout"], 8)
        self.assertEqual(ssh_client.connect.call_args.kwargs["banner_timeout"], 7)
        self.assertEqual(ssh_client.connect.call_args.kwargs["auth_timeout"], 7)
        ssh_client.exec_command.assert_called_once_with(
            "sudo -n /usr/local/bin/midclt call disk.multipath_sync",
            timeout=180,
        )

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_run_commands_sync_returns_failure_results_for_each_command_when_connection_setup_fails(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        ssh_client = MagicMock()
        ssh_client_cls.return_value = ssh_client
        ssh_client.connect.side_effect = TimeoutError("timed out")

        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="192.0.2.74",
                user="root",
                password="secret-pass",
                strict_host_key_checking=False,
                commands=["lsblk -OJ", "sudo -n smartctl -x -j /dev/sda"],
            )
        )

        results = probe._run_commands_sync()

        self.assertEqual(len(results), 2)
        self.assertTrue(all(not item.ok for item in results))
        self.assertTrue(all(item.exit_code == 255 for item in results))
        self.assertTrue(all("timed out" in item.stderr for item in results))

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_run_commands_accepts_explicit_command_batch_on_one_connection(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        ssh_client = MagicMock()
        ssh_client.__enter__.return_value = ssh_client
        ssh_client_cls.return_value = ssh_client
        ssh_client.connect.return_value = None

        def exec_command(command: str, timeout: int):
            stdin, stdout, stderr = _memory_streams(f"{command} output".encode())
            return stdin, stdout, stderr

        ssh_client.exec_command.side_effect = exec_command
        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="archive-core.example.test",
                user="jbodmap",
                commands=["configured command"],
                strict_host_key_checking=False,
            )
        )

        results = probe._run_commands_sync(["dynamic one", "dynamic two"])

        self.assertEqual([item.command for item in results], ["dynamic one", "dynamic two"])
        self.assertTrue(all(item.ok for item in results))
        ssh_client.connect.assert_called_once()
        self.assertEqual(ssh_client.exec_command.call_count, 2)

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_run_commands_writes_shared_stdin_data_for_each_command(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        ssh_client = MagicMock()
        ssh_client.__enter__.return_value = ssh_client
        ssh_client_cls.return_value = ssh_client
        ssh_client.connect.return_value = None
        streams: list[MagicMock] = []

        def exec_command(command: str, timeout: int):
            stdin, stdout, stderr = _memory_streams(b"ok")
            streams.append(stdin)
            return stdin, stdout, stderr

        ssh_client.exec_command.side_effect = exec_command
        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="synthetic.example.test",
                user="operator",
                strict_host_key_checking=False,
            )
        )
        stdin_data = "c3ludGhldGljLXNlcnZlci1zcGVj\n"

        results = probe._run_commands_sync(["first command", "second command"], stdin_data=stdin_data)

        self.assertTrue(all(result.ok for result in results))
        self.assertEqual(len(streams), 2)
        for stream in streams:
            stream.write.assert_called_once_with(stdin_data)
            stream.flush.assert_called_once_with()
            stream.channel.shutdown_write.assert_called_once_with()
            stream.close.assert_called_once_with()
        for call in ssh_client.exec_command.call_args_list:
            self.assertNotIn(stdin_data.strip(), call.args[0])

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_run_commands_rejects_stdin_data_with_sudo_password(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        ssh_client = MagicMock()
        ssh_client.__enter__.return_value = ssh_client
        ssh_client_cls.return_value = ssh_client
        ssh_client.connect.return_value = None
        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="synthetic.example.test",
                user="operator",
                sudo_password="synthetic-sudo-password",
                strict_host_key_checking=False,
            )
        )

        results = probe._run_commands_sync(["sudo -n /usr/bin/id"], stdin_data="synthetic-input\n")

        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].ok)
        self.assertEqual(results[0].exit_code, 255)
        self.assertIn("cannot be combined", results[0].stderr)
        self.assertNotIn("synthetic-input", results[0].stderr)
        self.assertNotIn("synthetic-sudo-password", results[0].stderr)
        ssh_client.exec_command.assert_not_called()

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_run_commands_sync_preserves_completed_results_when_batch_aborts(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        ssh_client = MagicMock()
        ssh_client.__enter__.return_value = ssh_client
        ssh_client_cls.return_value = ssh_client
        ssh_client.connect.return_value = None
        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="archive-core.example.test",
                user="jbodmap",
                strict_host_key_checking=False,
            )
        )

        with patch.object(
            probe,
            "_run_single_command",
            side_effect=[
                SSHCommandResult(command="first", ok=True, stdout="first output", exit_code=0),
                RuntimeError("transport reset"),
            ],
        ):
            results = probe._run_commands_sync(["first", "second"])

        self.assertEqual([item.command for item in results], ["first", "second"])
        self.assertTrue(results[0].ok)
        self.assertEqual(results[0].stdout, "first output")
        self.assertFalse(results[1].ok)
        self.assertIn("transport reset", results[1].stderr)

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_run_commands_logs_connection_count_for_batch(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        ssh_client = MagicMock()
        ssh_client.__enter__.return_value = ssh_client
        ssh_client_cls.return_value = ssh_client
        ssh_client.connect.return_value = None

        def exec_command(command: str, timeout: int):
            stdin, stdout, stderr = _memory_streams(b"ok")
            return stdin, stdout, stderr

        ssh_client.exec_command.side_effect = exec_command
        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="archive-core.example.test",
                user="jbodmap",
                strict_host_key_checking=False,
            )
        )

        with self.assertLogs("app.services.ssh_probe", level="INFO") as logs:
            probe._run_commands_sync(["uptime"])

        self.assertIn("connections=1", "\n".join(logs.output))

    def test_single_command_rejects_oversized_stdout_with_a_bounded_read(self) -> None:
        client = MagicMock()
        stdin, stdout, stderr = _memory_streams(b"x" * (ssh_probe.MAX_SSH_OUTPUT_BYTES + 1))
        client.exec_command.return_value = stdin, stdout, stderr
        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="synthetic.example.test",
                user="operator",
                strict_host_key_checking=False,
            )
        )

        result = probe._run_single_command(client, "synthetic command")

        self.assertFalse(result.ok)
        self.assertEqual(result.stdout, "")
        self.assertIn("output exceeded", result.stderr)
        self.assertTrue(stdout.channel.closed)
        self.assertTrue(stdout.closed)
        self.assertTrue(stderr.closed)

    def test_expander_counter_commands_have_a_small_output_cap(self) -> None:
        """Codex security P2 on #1088: chunked counter reads must not retain 4 MiB each."""
        from app.services import core_expander_counters as counters

        target = counters.SmpTarget(0, f"{1:016x}", "pass10", 4)
        command = counters.build_phy_error_log_commands(target)[0]
        cap = counters.SMP_MAX_OUTPUT_BYTES_PER_COMMAND
        # The whole refresh's counter output stays small, whatever the server sends.
        self.assertLessEqual(counters.SMP_MAX_COMMANDS_PER_REFRESH * cap, 16 * 1024 * 1024)
        probe = SSHProbe(
            SSHConfig(enabled=True, host="synthetic.example.test", user="operator", strict_host_key_checking=False)
        )

        def run(command_text: str, size: int):
            client = MagicMock()
            client.exec_command.return_value = _memory_streams(b"0" * size)
            return probe._run_single_command(client, command_text)

        oversized = run(command, cap + 1)
        self.assertFalse(oversized.ok)
        self.assertEqual(oversized.stdout, "")
        self.assertIn(f"{cap}-byte limit", oversized.stderr)
        self.assertTrue(run(command, cap).ok)
        # Other commands keep the general limit.
        self.assertTrue(run("synthetic command", cap + 1).ok)
        # A real chunk's worst legitimate answer (a long error text per PHY,
        # hex-dumped by od) fits with room to spare.
        self.assertLess(4 * 3 * 2048, cap)

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_run_planned_commands_reuses_one_connection_for_dynamic_batches(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        ssh_client = MagicMock()
        ssh_client.__enter__.return_value = ssh_client
        ssh_client_cls.return_value = ssh_client
        ssh_client.connect.return_value = None

        def exec_command(command: str, timeout: int):
            stdin, stdout, stderr = _memory_streams(f"{command} output".encode())
            return stdin, stdout, stderr

        ssh_client.exec_command.side_effect = exec_command
        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="archive-core.example.test",
                user="jbodmap",
                commands=["configured command"],
                strict_host_key_checking=False,
            )
        )

        def planner(results: list[SSHCommandResult]) -> list[str]:
            if len(results) == 1:
                return ["dynamic one", "dynamic two"]
            return []

        results = probe._run_planned_commands_sync(planner)

        self.assertEqual(
            [item.command for item in results],
            ["configured command", "dynamic one", "dynamic two"],
        )
        self.assertTrue(all(item.ok for item in results))
        ssh_client.connect.assert_called_once()
        self.assertEqual(ssh_client.exec_command.call_count, 3)

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_run_planned_commands_preserves_completed_results_when_session_aborts(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        ssh_client = MagicMock()
        ssh_client.__enter__.return_value = ssh_client
        ssh_client_cls.return_value = ssh_client
        ssh_client.connect.return_value = None
        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="archive-core.example.test",
                user="jbodmap",
                strict_host_key_checking=False,
            )
        )

        with patch.object(
            probe,
            "_run_single_command",
            side_effect=[
                SSHCommandResult(command="seed", ok=True, stdout="seed output", exit_code=0),
                RuntimeError("session closed"),
            ],
        ):
            results = probe._run_planned_commands_sync(
                lambda _results: [],
                initial_commands=["seed", "dynamic"],
                max_parallel_channels=1,
            )

        self.assertEqual([item.command for item in results], ["seed", "dynamic"])
        self.assertTrue(results[0].ok)
        self.assertEqual(results[0].stdout, "seed output")
        self.assertFalse(results[1].ok)
        self.assertIn("session closed", results[1].stderr)

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_run_planned_commands_returns_failure_for_planned_commands_when_connection_setup_fails(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        ssh_client = MagicMock()
        ssh_client_cls.return_value = ssh_client
        ssh_client.connect.side_effect = TimeoutError("timed out")
        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="192.0.2.74",
                user="root",
                password="secret-pass",
                strict_host_key_checking=False,
                commands=[],
            )
        )

        results = probe._run_planned_commands_sync(lambda _results: ["dynamic one", "dynamic two"])

        self.assertEqual(len(results), 2)
        self.assertEqual([item.command for item in results], ["dynamic one", "dynamic two"])
        self.assertTrue(all(not item.ok for item in results))
        self.assertTrue(all(item.exit_code == 255 for item in results))
        self.assertTrue(all("timed out" in item.stderr for item in results))
        ssh_client.connect.assert_called_once()

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_run_planned_commands_defaults_to_parallel_channels_and_preserves_order(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        self.assertEqual(ssh_probe.DEFAULT_PLANNED_PARALLEL_CHANNELS, 4)
        lock = threading.RLock()
        counters = {"open": 0, "peak": 0}

        def exec_command(command: str, timeout: int):
            with lock:
                counters["open"] += 1
                counters["peak"] = max(counters["peak"], counters["open"])
            time.sleep(0.015)
            streams = _memory_streams(f"{command} output".encode())
            channel = streams[1].channel
            real_close = channel.close

            def close_counted() -> None:
                with lock:
                    was_closed = channel.closed
                    real_close()
                    if not was_closed and channel.closed:
                        counters["open"] -= 1

            channel.close = close_counted
            return streams

        ssh_client = MagicMock()
        ssh_client.__enter__.return_value = ssh_client
        ssh_client.connect.return_value = None
        ssh_client.exec_command.side_effect = exec_command
        ssh_client_cls.return_value = ssh_client

        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="archive-core.example.test",
                user="jbodmap",
                commands=[],
                strict_host_key_checking=False,
            )
        )
        batch1 = [f"initial-{index}" for index in range(6)]
        batch2 = [f"planned-{index}" for index in range(6)]

        def planner(results: list[SSHCommandResult]) -> list[str]:
            return batch2 if len(results) == len(batch1) else []

        results = probe._run_planned_commands_sync(planner, initial_commands=batch1)

        self.assertEqual([item.command for item in results], batch1 + batch2)
        self.assertTrue(all(item.ok for item in results))
        self.assertGreater(counters["peak"], 1)
        self.assertLessEqual(counters["peak"], ssh_probe.DEFAULT_PLANNED_PARALLEL_CHANNELS)
        ssh_client.connect.assert_called_once()

        # Explicit max_parallel_channels=1 override stays strictly serial.
        counters["open"] = 0
        counters["peak"] = 0
        serial_results = probe._run_planned_commands_sync(
            planner,
            initial_commands=batch1,
            max_parallel_channels=1,
        )
        self.assertEqual([item.command for item in serial_results], batch1 + batch2)
        self.assertEqual(counters["peak"], 1)

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_run_planned_commands_backs_off_through_channel_gate_on_refusal(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        server_limit = 2
        lock = threading.RLock()
        state = {"open": 0, "peak": 0, "refused": 0, "batch2_refused": 0}

        def exec_command(command: str, timeout: int):
            with lock:
                if state["open"] >= server_limit:
                    state["refused"] += 1
                    if command.startswith("batch2-"):
                        state["batch2_refused"] += 1
                    raise paramiko.ChannelException(1, "Administratively prohibited")
                state["open"] += 1
                state["peak"] = max(state["peak"], state["open"])
            time.sleep(0.015)
            streams = _memory_streams(f"{command} output".encode())
            channel = streams[1].channel
            real_close = channel.close

            def close_counted() -> None:
                with lock:
                    was_closed = channel.closed
                    real_close()
                    if not was_closed and channel.closed:
                        state["open"] -= 1

            channel.close = close_counted
            return streams

        ssh_client = MagicMock()
        ssh_client.__enter__.return_value = ssh_client
        ssh_client.connect.return_value = None
        ssh_client.exec_command.side_effect = exec_command
        ssh_client_cls.return_value = ssh_client

        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="limited-sessions.example.test",
                user="jbodmap",
                commands=[],
                strict_host_key_checking=False,
            )
        )
        batch1 = [f"batch1-{index}" for index in range(6)]
        batch2 = [f"batch2-{index}" for index in range(4)]

        def planner(results: list[SSHCommandResult]) -> list[str]:
            return batch2 if len(results) == len(batch1) else []

        results = probe._run_planned_commands_sync(planner, initial_commands=batch1)

        self.assertEqual([item.command for item in results], batch1 + batch2)
        self.assertTrue(all(item.ok for item in results))
        self.assertGreater(state["refused"], 0)
        self.assertEqual(state["batch2_refused"], 0)
        self.assertLessEqual(state["peak"], server_limit)
        ssh_client.connect.assert_called_once()

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_run_planned_commands_parallel_preserves_completed_results_when_session_aborts(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        ssh_client = MagicMock()
        ssh_client.__enter__.return_value = ssh_client
        ssh_client.connect.return_value = None
        ssh_client.get_transport.return_value.is_active.return_value = True
        ssh_client_cls.return_value = ssh_client
        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="archive-core.example.test",
                user="jbodmap",
                strict_host_key_checking=False,
            ),
            idle_seconds=60,
        )
        self.addCleanup(probe.close_idle)
        planner_calls = 0

        def planner(_results: list[SSHCommandResult]) -> list[str]:
            nonlocal planner_calls
            planner_calls += 1
            return ["must-not-run"]

        all_four_started = threading.Barrier(4)
        aborted = threading.Event()

        def run_single(_client, command: str, **_kwargs) -> SSHCommandResult:
            if command in ("cmd-0", "cmd-1", "cmd-2", "cmd-3"):
                all_four_started.wait(timeout=5)
            if command == "cmd-1":
                aborted.set()
                raise RuntimeError("session closed")
            if command in ("cmd-0", "cmd-2", "cmd-3"):
                # Wait until cmd-1 has tripped the gate so cmd-4/cmd-5 never start.
                aborted.wait(timeout=5)
                # Yield briefly so cmd-1 calls gate.stop() before a worker picks up cmd-4.
                time.sleep(0.02)
                return SSHCommandResult(command=command, ok=True, stdout=f"{command} output", exit_code=0)
            raise AssertionError(f"queued command {command!r} should not run after abort")

        commands = [f"cmd-{index}" for index in range(6)]
        with patch.object(probe, "_run_single_command", side_effect=run_single):
            results = probe._run_planned_commands_sync(planner, initial_commands=commands)

        self.assertEqual([item.command for item in results], commands)
        self.assertTrue(results[0].ok)
        self.assertEqual(results[0].stdout, "cmd-0 output")
        self.assertFalse(results[1].ok)
        self.assertIn("session closed", results[1].stderr)
        self.assertFalse(results[4].ok)
        self.assertIn("session closed", results[4].stderr)
        self.assertFalse(results[5].ok)
        self.assertIn("session closed", results[5].stderr)
        self.assertEqual(planner_calls, 0)
        self.assertIsNone(probe._idle)
        ssh_client.close.assert_called_once()

    @staticmethod
    def _single_passthru_controller_client() -> tuple[MagicMock, dict[str, int]]:
        """A host whose mpr(4) driver takes one passthrough command at a time.

        Like FreeBSD's mpr/mps drivers, a controller read that starts while
        another is in flight gets EBUSY and the mprutil/mpsutil process exits 1.
        Every other command takes the same time and never conflicts.
        """
        # Re-entrant: a channel freed by the cycle collector runs close_counted
        # from inside this fixture's locked sections on the same thread.
        lock = threading.RLock()
        state = {"controller_busy": 0, "controller_peak": 0, "other_open": 0, "other_peak": 0, "ebusy": 0}

        def exec_command(command: str, timeout: int):
            controller_read = "mprutil" in command or "mpsutil" in command
            with lock:
                if controller_read and state["controller_busy"]:
                    state["ebusy"] += 1
                    return _memory_streams(b"", b"mprutil: Device busy\n", status=1)
                key = "controller" if controller_read else "other"
                busy_key = "controller_busy" if controller_read else "other_open"
                state[busy_key] += 1
                state[f"{key}_peak"] = max(state[f"{key}_peak"], state[busy_key])
            streams = _memory_streams(f"{command} output".encode())
            channel = streams[1].channel
            real_close = channel.close

            def close_counted() -> None:
                if not channel.closed:
                    time.sleep(0.02)
                with lock:
                    was_closed = channel.closed
                    real_close()
                    if not was_closed and channel.closed:
                        state[busy_key] -= 1

            channel.close = close_counted
            return streams

        ssh_client = MagicMock()
        ssh_client.__enter__.return_value = ssh_client
        ssh_client.connect.return_value = None
        ssh_client.exec_command.side_effect = exec_command
        return ssh_client, state

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_run_planned_commands_runs_controller_passthru_reads_one_at_a_time(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        ssh_client, state = self._single_passthru_controller_client()
        ssh_client_cls.return_value = ssh_client
        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="archive-core.example.test",
                user="jbodmap",
                commands=[],
                strict_host_key_checking=False,
            )
        )
        initial = ["camcontrol devlist -v", "sesutil map", "glabel status", "zpool status -LP"]
        seed = ["sudo -n /usr/sbin/mprutil show adapters"]
        unit_reads = [
            f"sudo -n /usr/sbin/mprutil -u {unit} show {subcommand}"
            for unit in (0, 1)
            for subcommand in ("adapter", "devices", "enclosures", "expanders", "iocfacts")
        ]
        # A saved command list may mix controller reads with other reads.
        mixed = ["sysctl dev.mpr", "sudo -n /usr/sbin/mpsutil show adapter", "mpsutil show devices", "dmesg -a"]

        def planner(results: list[SSHCommandResult]) -> list[str]:
            done = {item.command for item in results}
            for batch in (seed, unit_reads, mixed):
                if not set(batch) <= done:
                    return batch
            return []

        results = probe._run_planned_commands_sync(planner, initial_commands=initial)

        self.assertEqual([item.command for item in results], initial + seed + unit_reads + mixed)
        failed = [item.command for item in results if not item.ok]
        self.assertEqual(failed, [], f"controller reads overlapped {state['ebusy']} time(s)")
        self.assertEqual(state["controller_peak"], 1)
        # Reads that do not use the controller passthrough keep their parallel channels.
        self.assertGreater(state["other_peak"], 1)
        ssh_client.connect.assert_called_once()

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_run_planned_command_groups_never_overlap_controller_passthru_reads(
        self,
        ssh_client_cls: MagicMock,
    ) -> None:
        ssh_client, state = self._single_passthru_controller_client()
        ssh_client_cls.return_value = ssh_client
        probe = SSHProbe(
            SSHConfig(
                enabled=True,
                host="archive-core.example.test",
                user="jbodmap",
                commands=[],
                strict_host_key_checking=False,
            )
        )

        def no_more(_results: list[SSHCommandResult]) -> list[str]:
            return []

        groups: list[tuple[ssh_probe.CommandPlanner, list[str]]] = [
            (no_more, [f"sudo -n /usr/sbin/mprutil -u {unit} show {subcommand}", f"other-{unit}-{subcommand}"])
            for unit in (0, 1)
            for subcommand in ("adapter", "devices")
        ]

        outcomes = probe._run_planned_command_groups_sync(groups, max_parallel_channels=4)

        self.assertEqual([[item.command for item in outcome] for outcome in outcomes], [commands for _p, commands in groups])
        failed = [item.command for outcome in outcomes for item in outcome if not item.ok]
        self.assertEqual(failed, [], f"controller reads overlapped {state['ebusy']} time(s)")
        self.assertEqual(state["controller_peak"], 1)
        ssh_client.connect.assert_called_once()

    @patch("app.services.ssh_probe.paramiko.SSHClient")
    def test_planned_sessions_share_controller_passthru_by_host(self, ssh_client_cls: MagicMock) -> None:
        first, state = self._single_passthru_controller_client()
        second = MagicMock(exec_command=first.exec_command)
        ssh_client_cls.side_effect = [first, second]
        connected = threading.Barrier(2, timeout=HANG_TIMEOUT_SECONDS)
        first.connect.side_effect = second.connect.side_effect = lambda **kwargs: connected.wait()
        probes = [
            SSHProbe(SSHConfig(enabled=True, host=host, user="jbodmap", known_hosts_path=None))
            for host in ("archive-core.example.test", "ssh://ARCHIVE-CORE.example.test")
        ]
        with ThreadPoolExecutor(max_workers=2) as pool:
            reads = [
                pool.submit(probe._run_planned_commands_sync, lambda _: [], ["mpsutil show devices"])
                for probe in probes
            ]
            results = [read.result()[0] for read in reads]

        self.assertEqual(state["ebusy"], 0)
        self.assertTrue(all(result.ok for result in results), results)
        self.assertEqual(state["controller_busy"], 0)


class MemorySSHWire:
    """Socket-free peer for the installed SSHClient/Channel framing and buffers."""

    server_object = None

    def __init__(self, respond=None):
        self.respond = respond or self.success
        self.channels = []
        self.commands = []
        self.before_open = None
        self.acknowledge = True
        self.closed = threading.Event()
        self._lock = threading.Lock()
        self.client = RealSSHClient()
        self.client._transport = self

    def get_log_channel(self):
        return "paramiko.synthetic"

    def _sanitize_packet_size(self, size):
        return size

    def is_active(self):
        return not self.closed.is_set()

    def get_exception(self):
        return None

    def open_session(self, timeout=None):
        if self.closed.is_set():
            raise EOFError("synthetic transport closed")
        if self.before_open:
            self.before_open()
        with self._lock:
            channel = paramiko.Channel(len(self.channels))
            channel._set_transport(self)
            channel._set_window(32768, 32768)
            channel._set_remote_channel(channel.chanid, 32768, 32768)
            self.channels.append(channel)
            return channel

    def _unlink_channel(self, _chanid):
        pass

    def _send_user_message(self, message):
        from paramiko.common import MSG_CHANNEL_REQUEST
        incoming = paramiko.Message(message.asbytes())
        kind = ord(incoming.get_byte())
        with self._lock:
            channel = self.channels[incoming.get_int()]
        if kind == MSG_CHANNEL_REQUEST and incoming.get_text() == "exec":
            incoming.get_boolean()
            command = incoming.get_text()
            with self._lock:
                self.commands.append(command)
            if self.acknowledge:
                channel._request_success(paramiko.Message())
            self.respond(channel, command)

    @staticmethod
    def feed(channel, output=b"", error=b"", *, eof=False, status=None):
        if output:
            channel._feed(output)
        if error:
            message = paramiko.Message()
            message.add_int(1)
            message.add_string(error)
            channel._feed_extended(paramiko.Message(message.asbytes()))
        if eof:
            channel._handle_eof(paramiko.Message())
        if status is not None:
            message = paramiko.Message()
            message.add_string("exit-status")
            message.add_boolean(False)
            message.add_int(status)
            channel._handle_request(paramiko.Message(message.asbytes()))

    def success(self, channel, command):
        self.feed(channel, (command + " output").encode(), eof=True, status=0)

    def close(self):
        self.closed.set()
        for channel in self.channels:
            channel.close()


class SSHCommandLifetimeTests(unittest.TestCase):
    def setUp(self):
        self.probe = SSHProbe(SSHConfig(enabled=True, host="synthetic.example.test"))

    def run_bounded(self, wire, command="first", timeout=0.06):
        results = []
        worker = threading.Thread(target=lambda: results.append(
            self.probe._run_single_command(wire.client, command, timeout_seconds=timeout)
        ))
        worker.start()
        worker.join(0.8)
        completed_without_release = not worker.is_alive()
        closed_at_return = all(channel.closed for channel in wire.channels)
        # Rescue only failed baseline runs; never supply a status to make GREEN pass.
        wire.close()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertTrue(completed_without_release, "deadline required an external channel release")
        self.assertTrue(closed_at_return, "command returned with an open channel")
        return results[0]

    def test_eof_without_exit_status_times_out_without_external_release(self):
        wire = MemorySSHWire(lambda channel, _command: MemorySSHWire.feed(channel, eof=True))
        result = self.run_bounded(wire)
        self.assertFalse(result.ok)
        self.assertEqual(result.exit_code, 255)
        self.assertIn("timed out", result.stderr.lower())

    def test_timeout_and_output_cap_close_before_session_reuse(self):
        for mode in ("timeout", "stdout-cap", "stderr-cap"):
            with self.subTest(mode=mode):
                def respond(channel, command):
                    if command == "next":
                        wire.success(channel, command)
                    elif mode == "timeout":
                        MemorySSHWire.feed(channel, eof=True)
                    else:
                        MemorySSHWire.feed(
                            channel, b"x" * 65 if mode == "stdout-cap" else b"",
                            b"x" * 65 if mode == "stderr-cap" else b"", eof=True, status=0,
                        )
                wire = MemorySSHWire(respond)
                session = self.probe.open_session()
                with patch.object(self.probe, "_client", return_value=wire.client), patch.object(ssh_probe, "MAX_SSH_OUTPUT_BYTES", 64):
                    results = []
                    worker = threading.Thread(target=lambda: results.extend([
                        session.run_command("first", timeout_seconds=0.05),
                        session.run_command("next", timeout_seconds=0.05),
                    ]))
                    prior_closed = []
                    wire.before_open = lambda: prior_closed.append(all(c.closed for c in wire.channels))
                    worker.start()
                    worker.join(0.8)
                    finished = not worker.is_alive()
                    closed = all(c.closed for c in wire.channels)
                    wire.close()
                    worker.join(1)
                    session.close()
                self.assertTrue(finished, "reused command needed external release")
                self.assertTrue(closed)
                self.assertEqual(prior_closed, [True, True])
                self.assertFalse(results[0].ok)
                self.assertTrue(results[1].ok)

    def test_stderr_window_is_drained_while_stdout_waits(self):
        threads = []
        errors = []
        def respond(channel, _command):
            def peer():
                try:
                    # Each bounded stderr window must drain before stdout/EOF arrive.
                    for _ in range(4):
                        MemorySSHWire.feed(channel, error=b"e" * 32768)
                        deadline = time.monotonic() + 0.5
                        while len(channel.in_stderr_buffer) and not channel.closed:
                            if time.monotonic() >= deadline:
                                raise AssertionError("stderr window was not drained")
                            time.sleep(0.001)
                    if not channel.closed:
                        MemorySSHWire.feed(channel, b"done", eof=True, status=0)
                except BaseException as exc:
                    errors.append(exc)
            thread = threading.Thread(target=peer)
            threads.append(thread)
            thread.start()
        wire = MemorySSHWire(respond)
        try:
            result = self.run_bounded(wire, timeout=0.3)
        finally:
            wire.close()
            for thread in threads:
                thread.join(1)
        self.assertEqual(errors, [])
        self.assertTrue(result.ok, result.stderr)
        self.assertEqual(result.stdout, "done")
        self.assertEqual(result.stderr, "e" * (4 * 32768))

    def test_exec_acknowledgement_wait_obeys_deadline(self):
        wire = MemorySSHWire(lambda _channel, _command: None)
        wire.acknowledge = False
        result = self.run_bounded(wire)
        self.assertFalse(result.ok)
        self.assertIn("timed out", result.stderr.lower())
        self.assertTrue(wire.closed.is_set())

    def test_planned_batch_reports_protocol_error_after_exec_ack_timeout(self):
        wire = MemorySSHWire(lambda _channel, _command: None)
        wire.acknowledge = False

        def plan_next(results):
            wire.acknowledge = True
            wire.respond = wire.success
            return ["next"] if len(results) == 1 else []

        # Rescue a broken watchdog without letting the test wait forever.
        rescue = threading.Timer(10, wire.client.close)
        rescue.start()
        try:
            with patch.object(self.probe, "_client", return_value=wire.client), patch.object(
                self.probe.config, "timeout_seconds", 1,
            ):
                first, next_result = self.probe._run_planned_commands_sync(plan_next, ["first"])
        finally:
            rescue.cancel()
            rescue.join()

        self.assertEqual(wire.commands, ["first"])
        assert first.local_failure is not None and next_result.local_failure is not None
        self.assertEqual(first.local_failure.reason, "timeout")
        self.assertEqual(next_result.local_failure.reason, "protocol_error")
        self.assertIsNone(wire.client.get_transport())  # Batch cleanup still closes the client.

    def test_combined_output_budget_exact_boundary_and_one_over(self):
        for error in (b"e" * 32, b"e" * 33):
            with self.subTest(error_bytes=len(error)), patch.object(ssh_probe, "MAX_SSH_OUTPUT_BYTES", 64):
                wire = MemorySSHWire(lambda channel, _command: MemorySSHWire.feed(
                    channel, b"o" * 32, error, eof=True, status=0,
                ))
                result = self.run_bounded(wire)
                self.assertEqual(result.ok, len(error) == 32)
                if result.ok:
                    self.assertEqual(result.stdout, "o" * 32)
                    self.assertEqual(result.stderr, "e" * 32)
                else:
                    self.assertEqual(result.stdout, "")
                    self.assertIn("output exceeded", result.stderr)

    def test_exit_status_before_final_output_does_not_truncate_output(self):
        workers = []
        def respond(channel, _command):
            MemorySSHWire.feed(channel, status=0)
            def peer():
                time.sleep(0.02)
                MemorySSHWire.feed(channel, b"late stdout", b"late stderr", eof=True)
            worker = threading.Thread(target=peer)
            workers.append(worker)
            worker.start()
        wire = MemorySSHWire(respond)
        try:
            result = self.run_bounded(wire, timeout=0.3)
        finally:
            wire.close()
            for worker in workers:
                worker.join(1)
        self.assertTrue(result.ok)
        self.assertEqual(result.stdout, "late stdout")
        self.assertEqual(result.stderr, "late stderr")

    def test_read_error_and_nonzero_exit_close_channel(self):
        for mode in ("read-error", "nonzero"):
            with self.subTest(mode=mode):
                def respond(channel, _command):
                    MemorySSHWire.feed(channel, b"data", b"failure", eof=True, status=7)
                    if mode == "read-error":
                        def fail(_size):
                            raise OSError("synthetic read failure")
                        channel.recv = fail
                wire = MemorySSHWire(respond)
                result = self.run_bounded(wire)
                self.assertFalse(result.ok)
                if mode == "nonzero":
                    self.assertEqual(result.exit_code, 7)
                    self.assertEqual(result.stdout, "data")
                    self.assertEqual(result.stderr, "failure")
                else:
                    self.assertIn("synthetic read failure", result.stderr)

    def test_a_failed_or_cancelled_command_frees_its_streams_without_the_cycle_collector(self):
        # Paramiko's BufferedFile.__del__ flushes even a closed file. If the cycle
        # collector finalizes its write buffer first, it prints "Exception ignored
        # in BufferedFile.__del__ ... I/O operation on closed file" (paramiko#2153).
        # The error that ends a command must not keep the streams in such a cycle.
        if gc.isenabled():
            gc.disable()
            self.addCleanup(gc.enable)
        for mode in ("read-error", "cancelled"):
            with self.subTest(mode=mode):
                cancel = ssh_probe._WorkerCancellation()

                def respond(channel, _command):
                    if mode == "cancelled":
                        cancel.cancelled.set()
                        return
                    def fail(_size):
                        raise OSError("synthetic read failure")
                    MemorySSHWire.feed(channel, b"data")
                    channel.recv = fail

                wire = MemorySSHWire(respond)
                streams = []
                real_exec = wire.client.exec_command

                def recording_exec(*args, **kwargs):
                    opened = real_exec(*args, **kwargs)
                    streams.extend(weakref.ref(stream) for stream in opened)
                    return opened

                wire.client.exec_command = recording_exec
                error = None
                try:
                    result = self.probe._run_single_command(wire.client, "first", timeout_seconds=5, _cancel=cancel)
                    self.assertFalse(result.ok)
                except asyncio.CancelledError as exc:
                    error = exc  # Held, as the executor future holds it.
                self.assertEqual(mode == "cancelled", error is not None)
                self.assertEqual(len(streams), 3)
                self.assertEqual([ref() for ref in streams], [None, None, None])

    def test_planned_reads_wait_for_peer_close_but_a_slow_one_costs_no_read(self):
        from paramiko.common import MSG_CHANNEL_CLOSE

        opened = []
        released = threading.Event()

        class Peer(paramiko.ServerInterface):
            def check_auth_none(self, username):
                return paramiko.AUTH_SUCCESSFUL

            def check_channel_request(self, kind, chanid):
                opened.append((chanid, released.is_set()))
                return paramiko.OPEN_SUCCEEDED

            def check_channel_exec_request(self, channel, command):
                if command == b"one":
                    return False  # OPEN succeeded but exec_command won't return streams.
                channel.send_exit_status(0)
                channel.shutdown_write()
                return True

        timers = []

        def delayed_close(channel, message):
            # Keep servicing opens while CLOSE is outstanding. The second reply
            # comes long after the bounded wait, as from a slow server.
            def release():
                released.set()
                channel._handle_close(message)

            timer = threading.Timer(0.05 if channel.get_id() == 0 else 5, release)
            timer.daemon = True
            timer.start()
            timers.append(timer)

        left, right = socket.socketpair()
        with left, right, paramiko.Transport(left) as server, ssh_probe._ProbeTransport(right) as transport:
            server._channel_handler_table = {**server._channel_handler_table, MSG_CHANNEL_CLOSE: delayed_close}
            server.add_server_key(paramiko.ECDSAKey.generate())
            server.start_server(event=threading.Event(), server=Peer())
            transport.start_client(timeout=5)
            transport.auth_none("fixture")
            client = RealSSHClient()
            client._transport = transport
            probe = SSHProbe(self.probe.config, idle_seconds=60)
            self.addCleanup(probe.close_idle)
            try:
                with patch.object(probe, "_client", return_value=client):
                    results = probe._run_planned_commands_sync(lambda _: [], ["one", "two", "three"], max_parallel_channels=1)
            finally:
                for timer in timers:
                    timer.cancel()
                    timer.join(1)
            self.assertEqual(opened, [(0, False), (1, True), (2, True)])
            self.assertEqual([row.ok for row in results], [False, True, True])

    def test_a_refusal_whose_reason_another_open_took_is_still_a_refusal(self):
        class FullServer(paramiko.ServerInterface):
            def check_auth_none(self, username):
                return paramiko.AUTH_SUCCESSFUL

            def check_channel_request(self, kind, chanid):
                return paramiko.OPEN_FAILED_CONNECT_FAILED

        left, right = socket.socketpair()
        with left, right, paramiko.Transport(left) as server, ssh_probe._ProbeTransport(right) as transport:
            server.add_server_key(paramiko.ECDSAKey.generate())
            server.start_server(event=threading.Event(), server=FullServer())
            transport.start_client(timeout=5)
            transport.auth_none("fixture")
            # Paramiko hands out the reason once, so of two opens refused together one gets none.
            transport.get_exception = lambda: None
            with self.assertRaises(paramiko.ChannelException):  # The planned reads retry this type only.
                transport.open_session(timeout=5)

    def test_refusal_while_closing_sessions_drain_retries_without_losing_replies(self):
        # A server that still counts a closed session briefly after CLOSE can
        # refuse an open even when no other channel is active locally (#2134).
        from paramiko.common import MSG_CHANNEL_CLOSE, OPEN_FAILED_RESOURCE_SHORTAGE

        state = {"refuse_next": False, "permanent": False, "refusals": 0}

        class LingeringPeer(paramiko.ServerInterface):
            def check_auth_none(self, username):
                return paramiko.AUTH_SUCCESSFUL

            def check_channel_request(self, kind, chanid):
                if state["permanent"] or state["refuse_next"]:
                    state["refuse_next"] = False
                    state["refusals"] += 1
                    return OPEN_FAILED_RESOURCE_SHORTAGE
                return paramiko.OPEN_SUCCEEDED

            def check_channel_exec_request(self, channel, command):
                if command == b"four":
                    state["permanent"] = True
                channel.sendall(command)
                channel.send_exit_status(0)
                channel.shutdown_write()
                return True

        def close_with_linger(channel, message):
            state["refuse_next"] = True
            paramiko.Channel._handle_close(channel, message)

        left, right = socket.socketpair()
        with left, right, paramiko.Transport(left) as server, ssh_probe._ProbeTransport(right) as transport:
            server._channel_handler_table = {**server._channel_handler_table, MSG_CHANNEL_CLOSE: close_with_linger}
            server.add_server_key(paramiko.ECDSAKey.generate())
            server.start_server(event=threading.Event(), server=LingeringPeer())
            transport.start_client(timeout=5)
            transport.auth_none("fixture")
            client = RealSSHClient()
            client._transport = transport
            probe = SSHProbe(self.probe.config, idle_seconds=60)
            self.addCleanup(probe.close_idle)
            with (
                patch.object(probe, "_client", return_value=client),
                patch.object(ssh_probe, "CHANNEL_CLOSE_RETRY_DELAYS", (0.01, 0.01)),
            ):
                results = probe._run_planned_commands_sync(
                    lambda _: [], ["one", "two", "three"], max_parallel_channels=1,
                )
                self.assertEqual([row.ok for row in results], [True, True, True])
                self.assertEqual([row.stdout for row in results], ["one", "two", "three"])
                self.assertEqual(state["refusals"], 2)

                # Reused connection recovers from a lingering close on "four", then a
                # permanent refusal mid-session still fails after the bounded retries.
                state["refusals"] = 0
                mixed = probe._run_planned_commands_sync(
                    lambda _: [], ["four", "five", "six"], max_parallel_channels=1,
                )
                self.assertEqual([row.ok for row in mixed], [True, False, False])
                self.assertEqual(state["refusals"], 5)

    def test_group_gate_does_not_release_a_channel_whose_close_failed(self):
        def respond(channel, command):
            MemorySSHWire.feed(channel, b"ok", eof=True, status=0)
            if command == "first":
                def failed_close():
                    raise OSError("synthetic channel close failure")
                channel.close = failed_close
        wire = MemorySSHWire(respond)
        try:
            with patch.object(self.probe, "_client", return_value=wire.client):
                with self.assertRaisesRegex(OSError, "synthetic channel close failure"):
                    self.probe._run_planned_command_groups_sync([
                        (lambda _r: [], ["first"]), (lambda _r: [], ["must-not-open"]),
                    ], max_parallel_channels=1)
            self.assertEqual(wire.commands, ["first"])
            self.assertFalse(wire.channels[0].closed)
        finally:
            for channel in wire.channels:
                channel.close = paramiko.Channel.close.__get__(channel)
            wire.close()

    def test_trickling_output_does_not_renew_absolute_deadline(self):
        stop = threading.Event()
        threads = []
        def respond(channel, _command):
            def peer():
                while not stop.wait(0.01) and not channel.closed:
                    MemorySSHWire.feed(channel, b"x")
            thread = threading.Thread(target=peer)
            threads.append(thread)
            thread.start()
        wire = MemorySSHWire(respond)
        try:
            result = self.run_bounded(wire)
            self.assertFalse(result.ok)
            self.assertIn("timed out", result.stderr.lower())
        finally:
            stop.set()
            for thread in threads:
                thread.join(1)


class KnownHostsPathSettingsTests(unittest.TestCase):
    """A configured known-hosts path is honoured; placeholders derive.

    Owner decision on #454 (supersedes the #318 fixed-path contract): an
    ``ssh.known_hosts_path`` set at the top level, per system, or through
    ``SSH_KNOWN_HOSTS_PATH`` is used as written, e.g. a host bind mount instead
    of the data volume. Unset, blank, the shipped default and the legacy
    ``/app/data/known_hosts`` container path still derive ``<data>/known_hosts``.
    """

    def _load_settings(self, config_lines: list[str], environment: dict[str, str]) -> tuple[Path, object]:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            config_path = temp_root / "config.yaml"
            config_path.write_text("\n".join(config_lines), encoding="utf-8")

            with patch.dict(
                "os.environ",
                {"APP_CONFIG_PATH": config_path.as_posix(), **environment},
                clear=False,
            ):
                if "SSH_KNOWN_HOSTS_PATH" not in environment:
                    os.environ.pop("SSH_KNOWN_HOSTS_PATH", None)
                get_settings.cache_clear()
                settings = get_settings()
                get_settings.cache_clear()
        return temp_root, settings

    def test_known_hosts_path_is_an_environment_override(self) -> None:
        self.assertEqual(ENV_OVERRIDES.get("SSH_KNOWN_HOSTS_PATH"), ("ssh", "known_hosts_path"))

    def test_unset_known_hosts_path_derives_from_the_runtime_layout(self) -> None:
        temp_root, settings = self._load_settings(
            ["systems:", "  - id: primary", "    ssh:", "      enabled: true"],
            {},
        )

        derived = temp_root / "known_hosts"
        self.assertEqual(Path(settings.ssh.known_hosts_path), derived)
        self.assertEqual([Path(system.ssh.known_hosts_path) for system in settings.systems], [derived])

    def test_placeholder_values_derive_from_the_runtime_layout(self) -> None:
        for placeholder in ("/app/data/known_hosts", '""'):
            with self.subTest(placeholder=placeholder):
                temp_root, settings = self._load_settings(
                    [
                        "ssh:",
                        f"  known_hosts_path: {placeholder}",
                        "systems:",
                        "  - id: primary",
                        "    ssh:",
                        f"      known_hosts_path: {placeholder}",
                    ],
                    {},
                )

                derived = temp_root / "known_hosts"
                self.assertEqual(Path(settings.ssh.known_hosts_path), derived)
                self.assertEqual([Path(system.ssh.known_hosts_path) for system in settings.systems], [derived])

    def test_configured_top_level_path_is_honoured_and_inherited_by_systems(self) -> None:
        temp_root, settings = self._load_settings(
            [
                "ssh:",
                "  known_hosts_path: /srv/operator/known_hosts",
                "systems:",
                "  - id: primary",
                "    ssh:",
                "      enabled: true",
                "  - id: legacy",
                "    ssh:",
                "      known_hosts_path: /app/data/known_hosts",
            ],
            {},
        )

        self.assertEqual(settings.ssh.known_hosts_path, "/srv/operator/known_hosts")
        self.assertEqual(
            [system.ssh.known_hosts_path for system in settings.systems],
            ["/srv/operator/known_hosts", "/srv/operator/known_hosts"],
        )
        self.assertNotEqual(Path(settings.ssh.known_hosts_path), temp_root / "known_hosts")

    def test_configured_per_system_path_is_honoured(self) -> None:
        temp_root, settings = self._load_settings(
            [
                "systems:",
                "  - id: primary",
                "    ssh:",
                "      enabled: true",
                "  - id: secondary",
                "    ssh:",
                "      known_hosts_path: /srv/secondary/known_hosts",
            ],
            {},
        )

        derived = str(temp_root / "known_hosts")
        self.assertEqual(settings.ssh.known_hosts_path, derived)
        self.assertEqual(
            [system.ssh.known_hosts_path for system in settings.systems],
            [derived, "/srv/secondary/known_hosts"],
        )

    def test_environment_variable_moves_the_known_hosts_file(self) -> None:
        # Also pins the _deep_merge copy: the env write must not leak into the
        # defaults it is compared against, or it would be read as a placeholder.
        _, settings = self._load_settings(
            ["systems:", "  - id: primary", "    ssh:", "      enabled: true"],
            {"SSH_KNOWN_HOSTS_PATH": "/srv/env/known_hosts"},
        )

        self.assertEqual(settings.ssh.known_hosts_path, "/srv/env/known_hosts")
        self.assertEqual(
            [system.ssh.known_hosts_path for system in settings.systems],
            ["/srv/env/known_hosts"],
        )

    def test_admin_ssh_targets_resolve_the_saved_systems_own_file(self) -> None:
        from admin_service.routes import setup_trust_file

        temp_root, settings = self._load_settings(
            [
                "ssh:",
                "  known_hosts_path: /srv/default/known_hosts",
                "systems:",
                "  - id: primary",
                "    ssh:",
                "      host: primary.example.test",
                "      known_hosts_path: /srv/primary/known_hosts",
                "  - id: secondary",
                "    ssh:",
                "      host: secondary.example.test",
                "      extra_hosts: [peer.example.test]",
                "      known_hosts_path: /srv/secondary/known_hosts",
            ],
            {},
        )

        for host, system_id, new_system, expected in (
            ("primary.example.test", "primary", False, "/srv/primary/known_hosts"),
            ("secondary.example.test", "secondary", False, "/srv/secondary/known_hosts"),
            # No saved ID: the host decides. A new system and an unknown host get the shared file.
            ("PEER.example.test", None, False, "/srv/secondary/known_hosts"),
            ("peer.example.test", "not-saved-yet", False, "/srv/secondary/known_hosts"),
            ("peer.example.test", "not-saved-yet", True, "/srv/default/known_hosts"),
            ("peer.example.test", "secondary", True, "/srv/default/known_hosts"),
            ("new.example.test", None, False, "/srv/default/known_hosts"),
        ):
            with self.subTest(host=host, system_id=system_id, new_system=new_system):
                self.assertEqual(setup_trust_file(settings, host, system_id, new_system), expected)

    def test_documentation_advertises_the_override(self) -> None:
        root = Path(__file__).resolve().parents[1]
        for relative in (".env.example", "docs/SSH_READ_ONLY_SETUP.md"):
            with self.subTest(document=relative):
                self.assertTrue(
                    "SSH_KNOWN_HOSTS_PATH" in (root / relative).read_text(encoding="utf-8"),
                    f"{relative} must document SSH_KNOWN_HOSTS_PATH",
                )
