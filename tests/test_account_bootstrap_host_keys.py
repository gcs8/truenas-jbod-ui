from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock, patch

import paramiko

from app.services.ssh_probe import SSHProbe
from tests.account_bootstrap_fixture import BootstrapRemoteExecFixture


class BootstrapHostKeyTests(BootstrapRemoteExecFixture):
    def test_host_key_review_requires_fresh_exact_endpoint_and_prior_pin(self):
        host = "[bootstrap.example.test]:2222"
        path = Path(self.temp.name) / "known_hosts"
        self.service.known_hosts_path = str(path)
        self.service.probe_factory = SSHProbe
        request = self.payload("linux", port=2222)
        key = paramiko.ECDSAKey.generate()

        def handshake(client, **options):
            client._transport = Mock()
            expected = client.get_host_keys().lookup(host)
            if expected:
                raise paramiko.BadHostKeyException(options["hostname"], key, expected[key.get_name()])
            client._policy.missing_host_key(client, host, key)

        with (patch.object(paramiko.SSHClient, "connect", handshake),
              patch.object(SSHProbe, "_connect_socket") as dial):
            report = self.service.preflight(request)
            self.assertFalse(report["ok"])
            self.assertIn(key.fingerprint, str(report))
            self.assertNotIn(key.get_base64(), str(report))
            self.assertFalse(path.exists())
            first = key
            self.service.trust_host_key(request.host, 2222, key.fingerprint, None)
            dial.assert_called_once_with(request.host, None)
            dial.return_value.close.assert_called_once_with()
            self.assertEqual(paramiko.HostKeys(str(path)).lookup(host)[key.get_name()], key)
            self.assertIsNone(paramiko.HostKeys(str(path)).lookup(request.host))
            path.write_text("# keep\npeer.example.test," + path.read_text())
            key = paramiko.ECDSAKey.generate()
            changed = self.service.preflight(request)
            self.assertFalse(changed["ok"])
            self.assertIn(first.fingerprint, str(changed))
            self.assertIn(key.fingerprint, str(changed))
            original = path.read_bytes()
            for new, old in ((key, None), (first, first), (key, key)):
                with self.assertRaises(ValueError):
                    self.service.trust_host_key(request.host, 2222, new.fingerprint, old and old.fingerprint)
                self.assertEqual(path.read_bytes(), original)
            self.service.trust_host_key(request.host, 2222, key.fingerprint, first.fingerprint)
            saved = paramiko.HostKeys(str(path))
            self.assertEqual(saved.lookup(host)[key.get_name()], key)
            self.assertEqual(saved.lookup("peer.example.test")[key.get_name()], first)
            self.assertTrue(path.read_text().startswith("# keep\n"))
            path.write_text(paramiko.HostKeys.hash_host("peer.example.test") +
                            f" {first.get_name()} {first.get_base64()}\n")
            alias = request.model_copy(update={"host": "ssh://BOOTSTRAP.example.test"})
            row, = self.service.preflight(alias)["results"]
            self.assertEqual(row["host"], request.host)
            self.service.trust_host_key(alias.host, 2222, key.fingerprint, None)
            self.assertNotIn(request.host, path.read_text())
            self.assertEqual(paramiko.HostKeys(str(path)).lookup(host)[key.get_name()], key)
