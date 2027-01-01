import asyncio
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import yaml
from fastapi import APIRouter

from admin_service import transport_routes
from app.config import Settings, SSHConfig, SystemConfig
from app.services.ssh_key_manager import SSHKeyManager
from tests.test_ui_health_and_admin_probe import _registry, _route, app_main, app_route_support, app_routes


class SSHKeyPermissionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.key = self.root / "configured-key"
        self.key.write_text("synthetic contents, not a key")
        self.key.chmod(0o600)
        self.ssh = SSHConfig(key_path=str(self.key))
        self.settings = Settings(config_file=str(self.root / "config.yaml"), ssh=self.ssh,
                                 systems=[SystemConfig(ssh=self.ssh)])
        self.enterContext(patch.dict(os.environ, APP_UID=str(os.getuid()), APP_GID=str(os.getgid())))

    def admin_list(self):
        router = APIRouter()
        transport_routes.add_transport_routes(router, SimpleNamespace(
            reload_app_settings=lambda: self.settings, SSHKeyManager=SSHKeyManager))
        route = next(route for route in router.routes if route.path == "/api/admin/ssh-keys")
        return json.loads(asyncio.run(route.endpoint()).body)

    def test_second_creation_of_a_key_never_replaces_the_first(self):
        manager = SSHKeyManager(self.settings.config_file)
        write, both_checked, results = manager._write_bytes_atomic, threading.Barrier(2), []

        def slow_write(path, content, *, mode):
            # Without a lock both creations get past the "already exists" check.
            with suppress(threading.BrokenBarrierError):
                both_checked.wait(0.5)
            write(path, content, mode=mode)

        def create():
            try:
                results.append(manager.generate_keypair("shared")["public_key"])
            except ValueError as exc:
                results.append(str(exc))

        with patch.object(SSHKeyManager, "_write_bytes_atomic", side_effect=slow_write):
            threads = [threading.Thread(target=create) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
        self.assertEqual(sum("already exists" in result for result in results), 1, results)
        self.assertIn(manager.list_keys()[0]["public_key"], results)

    def test_public_directory_filters_unsafe_entries_and_matches_runtime_paths(self):
        from admin_service.route_support import serialize_systems

        manager = SSHKeyManager(self.settings.config_file)
        managed = manager.generate_keypair("local")
        public = self.root / "public"
        public.mkdir()
        line = managed["public_key"]
        (public / "reader").write_text(line + " old")
        (public / "reader.pub").write_text(line + " main reader\n")
        (public / "bare").write_text(line + " " + "x" * 257)
        (public / "alias").symlink_to(public / "bare")
        (public / "large.pub").write_text(line + " " + "a" * 65536)
        (public / "broken").write_text("ssh-ed25519 ABCD")
        (public / "multiple").write_text(line + "\n" + line)
        (public / "mixed.pub").write_text(line + " BEGIN OPENSSH PRIVATE KEY")
        self.settings.systems = [SystemConfig(id="one", ssh=SSHConfig(key_path="/runtime/reader")),
                                 SystemConfig(id="two", ssh=SSHConfig(enabled=True))]
        with patch.dict(os.environ, KEY_LIBRARY_EXTERNAL_DIR=str(public), KEY_LIBRARY_EXTERNAL_RUNTIME_DIR="/runtime"):
            listed = self.admin_list()
            self.assertEqual([k["name"] for k in listed["keys"]], ["local", "bare", "reader"])
            row = listed["keys"][-1]
            self.assertEqual(row["comment"], "main reader")
            self.assertEqual(listed["keys"][1]["comment"], "")
            self.assertEqual(row["algorithm"], "ssh-ed25519")
            self.assertEqual(row["fingerprint"], managed["fingerprint"])
            self.assertEqual(row["used_by"], ["one"])
            self.assertEqual(len(listed["ssh_key_warnings"]), 5)
            self.assertFalse(serialize_systems(self.settings)[1]["ssh_key_path_explicit"])
            with self.assertRaisesRegex(ValueError, "read-only"):
                SSHKeyManager(self.settings.config_file).generate_keypair("reader")

    def test_platform_binding_is_local_to_each_system_and_never_uses_another_key(self):
        from admin_service.route_support import serialize_systems
        from app.config import load_settings
        from app.services.ssh_key_manager import configured_key_paths, configured_platform_keys, private_key_warnings
        from app.services.ssh_probe import SSHProbe

        config = Path(self.settings.config_file)
        public, runtime = self.root / "public", self.root / "runtime"
        public.mkdir()
        runtime.mkdir()
        other = SSHKeyManager(str(config)).generate_keypair("other")
        (public / "reader.pub").write_text(other["public_key"])
        rows = [{"key_id": "reader", "key_path": str(self.key)}, {"key_path": str(runtime / "reader")},
                {"key_path": str(public / "reader.pub")}, {"key_path": "/run/ssh/reader"},
                {"enabled": True, "key_id": "absent", "key_path": other["private_path"]}, {"key_path": str(self.key)}, {}]
        config.write_text(yaml.safe_dump({"systems": [{"id": f"s{i}", "ssh": row} for i, row in enumerate(rows)]}))
        before = config.read_bytes()
        with patch.dict(os.environ, APP_CONFIG_PATH=str(config), KEY_LIBRARY_EXTERNAL_DIR=str(public),
                        KEY_LIBRARY_EXTERNAL_RUNTIME_DIR=str(runtime)):
            self.settings = load_settings(create_directories=False)
            systems = serialize_systems(self.settings)
            for system in systems[:4]:
                self.assertEqual(system.get("ssh_key_id"), "reader")
                self.assertEqual(system["ssh_key_path"], str(runtime / "reader"))
            self.assertEqual(self.admin_list()["keys"][-1]["used_by"], ["s0", "s1", "s2", "s3"])
            self.assertEqual(systems[4]["ssh_key_id"], "absent")
            self.assertEqual(systems[5]["ssh_key_path"], str(self.key))
            self.assertFalse(systems[6].get("ssh_key_id"))
            with patch("paramiko.SSHClient.connect") as connect:
                (runtime / "reader").touch(mode=0o600)
                warnings = private_key_warnings(configured_key_paths(self.settings), configured_platform_keys(self.settings))
                self.assertTrue(any("s4" in message and "absent" in message for message in warnings))
                ssh = self.settings.systems[0].ssh.model_copy(update={"enabled": True})
                connect.side_effect = lambda **options: self.assertTrue(
                    (runtime / "reader").samefile(options["key_filename"])
                )
                SSHProbe(ssh).open_client().close()
                connect.assert_called_once()
                connect.reset_mock()
                with self.assertRaisesRegex(FileNotFoundError, "absent"):
                    SSHProbe(self.settings.systems[4].ssh).open_client()
                connect.assert_not_called()
            self.assertEqual(config.read_bytes(), before)
            with patch.dict(os.environ, KEY_LIBRARY_EXTERNAL_RUNTIME_DIR=""):
                missing = load_settings(create_directories=False).systems[4].ssh
                self.assertEqual(missing.key_path, "")
                with self.assertRaisesRegex(FileNotFoundError, "absent"):
                    SSHProbe(missing).open_client()

    def test_selecting_platform_key_named_like_implicit_default_saves_key_id(self):
        from app.config import load_settings
        from app.models.domain import SystemSetupRequest
        from app.services.system_setup import SystemSetupService

        config = Path(self.settings.config_file)
        config.write_text("systems: [{id: box, ssh: {enabled: true}}]")
        public, runtime = self.root / "public", self.root / "runtime"
        public.mkdir()
        key = SSHKeyManager(str(config)).generate_keypair("source")
        (public / "id_truenas.pub").write_text(key["public_key"])
        with patch.dict(os.environ, APP_CONFIG_PATH=str(config), KEY_LIBRARY_EXTERNAL_DIR=str(public),
                        KEY_LIBRARY_EXTERNAL_RUNTIME_DIR=str(runtime)):
            SystemSetupService(str(config)).save_system(SystemSetupRequest(
                system_id="box", label="Box", platform="linux", truenas_host="example.test",
                ssh_enabled=True, ssh_host="example.test", ssh_user="reader", replace_existing=True,
                ssh_key_path=str(runtime / "id_truenas"),
            ))
            saved = yaml.safe_load(config.read_bytes())["systems"][0]["ssh"]
            self.assertEqual(saved.get("key_id"), "id_truenas")
            self.assertNotIn("key_path", saved)
            self.assertEqual(load_settings(create_directories=False).systems[0].ssh.key_path, str(runtime / "id_truenas"))

    def test_legacy_platform_lookup_preserves_managed_and_unmatched_paths(self):
        from app.config import load_settings

        config = Path(self.settings.config_file)
        managed = SSHKeyManager(str(config)).generate_keypair("shared")
        public, runtime = self.root / "public", self.root / "runtime"
        public.mkdir()
        runtime.mkdir()
        for name in ("shared", "reader"):
            (public / f"{name}.pub").write_text(managed["public_key"])
            (runtime / name).touch(mode=0o600)
        names = ("reader", "shared", "missing", "nas@site")
        config.write_text(yaml.safe_dump({"systems": [
            {"id": f"s{i}", "ssh": {"key_path": f"/run/ssh/{name}"}} for i, name in enumerate(names)
        ]}))
        for mount in (str(public), ""):
            with patch.dict(os.environ, APP_CONFIG_PATH=str(config), KEY_LIBRARY_EXTERNAL_DIR=mount,
                            KEY_LIBRARY_EXTERNAL_RUNTIME_DIR=str(runtime)):
                systems = load_settings(create_directories=False).systems
                self.assertEqual(systems[0].ssh.key_id, "reader")
                for name, system in zip(names[1:], systems[1:]):
                    with self.subTest(public=bool(mount), name=name):
                        self.assertEqual((system.ssh.key_id, system.ssh.key_path), (None, f"/run/ssh/{name}"))

    def test_platform_private_key_is_pinned_and_never_follows_links(self):
        from app.services.ssh_probe import SSHProbe

        runtime = self.root / "runtime"
        runtime.mkdir()
        path = runtime / "reader"
        probe = SSHProbe(SSHConfig(enabled=True, key_id="reader"))
        with (patch.dict(os.environ, KEY_LIBRARY_EXTERNAL_RUNTIME_DIR=str(runtime)),
              patch("paramiko.SSHClient.connect") as connect):
            path.symlink_to(self.key)
            with self.assertRaisesRegex(FileNotFoundError, "reader"):
                probe.open_client()
            connect.assert_not_called()
            path.unlink()
            os.mkfifo(path)
            with self.assertRaisesRegex(FileNotFoundError, "reader"):
                probe.open_client()
            connect.assert_not_called()
            path.unlink()
            path.write_text("selected")

            def swap(**options):
                path.unlink()
                path.symlink_to(self.key)
                self.assertEqual(Path(options["key_filename"]).read_text(), "selected")

            connect.side_effect = swap
            probe.open_client().close()
            connect.assert_called_once()
            self.assertFalse(Path(connect.call_args.kwargs["key_filename"]).exists())

    def test_platform_fingerprints_match_ssh_keygen(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec, rsa

        # Public-only test vectors: a 4096-bit modulus and the P-256 generator.
        public = self.root / "public"
        public.mkdir()
        keys = {"rsa": rsa.RSAPublicNumbers(65537, (1 << 4096) - 159).public_key(),
                "ecdsa": ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), bytes.fromhex(
                    "036b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296"))}
        for name, key in keys.items():
            (public / name).write_bytes(key.public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH))
        with patch.dict(os.environ, KEY_LIBRARY_EXTERNAL_DIR=str(public), KEY_LIBRARY_EXTERNAL_RUNTIME_DIR="/runtime"):
            self.assertEqual({k["name"]: k["fingerprint"] for k in self.admin_list()["keys"]}, {
                "rsa": "SHA256:xL3205wlA8WudDbrp/I5Df4Y3ujtWnnE5uS+prxW9uw",
                "ecdsa": "SHA256:SFMVDOrhOSBssOVH9hIcK/Z2XVf1oSVMjNCL8u2aICY",
            })
            alias = self.root / "alias"
            alias.symlink_to(self.root)
            (self.root / "ssh").mkdir()  # alias/ssh now resolves to the managed directory.
            (self.root / "rsa").write_bytes((public / "rsa").read_bytes())
            for directory, runtime in ((alias / "public", "/runtime"), (self.root, "/runtime"),
                                       (public, "/run/ssh"), (public, alias / "ssh")):
                with self.subTest(directory=directory, runtime=runtime), patch.dict(
                    os.environ, KEY_LIBRARY_EXTERNAL_DIR=str(directory), KEY_LIBRARY_EXTERNAL_RUNTIME_DIR=str(runtime)
                ):
                    listed = self.admin_list()
                    self.assertEqual(listed["keys"], [])
                    self.assertTrue(listed["ssh_key_warnings"])
                    with self.assertRaises(ValueError):
                        SSHKeyManager(self.settings.config_file).external.resolve("rsa", None)

    def test_platform_pairs_reject_unsafe_or_different_bare_siblings(self):
        manager = SSHKeyManager(self.settings.config_file)
        one = manager.generate_keypair("one")
        two = manager.generate_keypair("two")
        public = self.root / "public"
        public.mkdir()
        for name in ("private", "different", "fifo", "denied", "link"):
            (public / f"{name}.pub").write_text(one["public_key"])
        (public / "private").write_bytes(Path(one["private_path"]).read_bytes())
        (public / "different").write_text(two["public_key"])
        os.mkfifo(public / "fifo")
        (public / "denied").write_text(one["public_key"])
        (public / "denied").chmod(0)
        (public / "link").symlink_to(public / "link.pub")
        with patch.dict(os.environ, KEY_LIBRARY_EXTERNAL_DIR=str(public), KEY_LIBRARY_EXTERNAL_RUNTIME_DIR="/runtime"):
            listed = self.admin_list()
            self.assertEqual([k["name"] for k in listed["keys"]], ["one", "two"])
            self.assertEqual(len(listed["ssh_key_warnings"]), 5)

    def test_manual_key_reader_limits_regular_files(self):
        for public in ("", str(self.root / "public")):
            with self.subTest(public=public), patch.dict(os.environ, KEY_LIBRARY_EXTERNAL_DIR=public,
                                                         KEY_LIBRARY_EXTERNAL_RUNTIME_DIR=""):
                if public and sys.platform != "linux":
                    continue  # Descriptor paths require /proc/self/fd.
                external = SSHKeyManager(self.settings.config_file).external
                self.key.write_bytes(b"x" * 65536)
                self.assertEqual(len(external.read_manual(self.key)), 65536)
                self.key.write_bytes(b"x" * 65537)
                with self.subTest(case="oversize"), self.assertRaisesRegex(ValueError, "64 KiB"):
                    external.read_manual(self.key)
                self.key.unlink()
                with self.subTest(case="missing"), self.assertRaisesRegex(ValueError, "Cannot verify"):
                    external.read_manual(self.key)
                os.mkfifo(self.key)
                # Fail rather than hang if the reader tries to open a known FIFO.
                with patch("os.open", side_effect=AssertionError), self.assertRaisesRegex(ValueError, "Cannot verify"):
                    external.read_manual(self.key)
                self.key.unlink()

    @unittest.skipUnless(sys.platform == "linux", "Requires /proc/self/fd")
    def test_manual_key_rechecks_open_descriptor(self):
        public = self.root / "public"
        public.mkdir()
        (public / "bare").write_bytes(b"fixture")
        with patch.dict(os.environ, KEY_LIBRARY_EXTERNAL_DIR=str(public)):
            # Even after the pathname check, the opened file must be outside both mounts.
            external = SSHKeyManager(self.settings.config_file).external
            external.check_path(str(self.key))
            self.key.unlink()
            self.key.symlink_to(public / "bare")
            with self.assertRaisesRegex(ValueError, "Platform keys"):
                external.read_manual(self.key)

    def test_admin_http_installs_only_validated_external_public_keys(self):
        from tests.test_admin_auth import ADMIN_TEST_PUBLIC_ORIGIN, create_app, invoke_asgi
        from tests.account_bootstrap_fixture import FakeProbe
        from admin_service.services.account_bootstrap import ServiceAccountBootstrapService
        from functools import partial

        source = SSHKeyManager(str(self.root / "fixture" / "config.yaml")).generate_keypair("fixture")
        public = self.root / "public"
        public.mkdir()
        (public / "reader.pub").write_text(source["public_key"] + " fixture")
        (public / "bare").write_text(source["public_key"])
        private = Path(source["private_path"]).read_bytes()
        (public / "wrong").write_bytes(private)
        app = create_app()

        def request(path, payload=None, expected=200):
            status, _, body = asyncio.run(invoke_asgi(
                app, "/api/admin/" + path, method="POST" if payload else "GET", origin=ADMIN_TEST_PUBLIC_ORIGIN,
                request_body=json.dumps(payload).encode() if payload else b"",
            ))
            self.assertFalse(any(part in body for part in private.splitlines()))
            self.assertEqual(status, expected)
            return json.loads(body)

        with (patch.dict(os.environ, KEY_LIBRARY_EXTERNAL_DIR=str(public), KEY_LIBRARY_EXTERNAL_RUNTIME_DIR="/runtime"),
              patch("admin_service.routes.reload_app_settings", return_value=self.settings),
              patch("admin_service.routes.ServiceAccountBootstrapService",
                    partial(ServiceAccountBootstrapService, probe_factory=FakeProbe)),
              self.assertLogs(level="DEBUG") as logs):
            result = request("ssh-keys")
            self.assertEqual([k["name"] for k in result["keys"]], ["bare", "reader"])
            self.assertTrue(result["ssh_key_warnings"])
            refusal = request("ssh-keys/generate", {"name": "reader"}, 400)
            self.assertIn("read-only", refusal["detail"])
            for route, data in (
                ("esxi-host-prep/install", dict(host="example.test", user="reader", key_path="/runtime/reader",
                                                upload_token="a" * 32)),
                ("system-setup/quantastor-nodes", dict(truenas_host="example.test", api_user="user",
                                                       api_password="fixture", ssh_enabled=True,
                                                       ssh_key_path="/runtime/reader")),
            ):
                self.assertIn("password", request(route, data, 400)["detail"])
            save = dict(label="Fixture", truenas_host="example.test", ssh_key_path=str(public / "reader"))
            self.assertIn("public key path", request("system-setup", save, 400)["detail"])
            alias = self.root / "alias"
            alias.symlink_to(public, target_is_directory=True)
            login = dict(platform="linux", host="example.test", bootstrap_user="root", bootstrap_password="fixture",
                         install_sudo_rules=False)
            sidecar = self.root / "manual"
            sidecar.mkdir()
            sidecar.with_suffix(".pub").symlink_to(public / "bare")
            for path in (alias / "wrong", f"{public}/./reader", f"{public}/../outside", "/runtime/reader",
                         f"{sidecar}/", f"{sidecar}/."):
                for action in ("preflight", "bootstrap"):
                    with self.subTest(path=path, action=action):
                        request("system-setup/" + action, dict(login, service_key_path=str(path)), 400)
            request("system-setup/preflight", dict(login, service_key_name="managed", service_key_path="/runtime/key"), 400)
            for key in result["keys"]:
                self.assertTrue(key["read_only"])
                self.assertEqual(key["source"], "external")
                self.assertEqual(key["runtime_private_path"], "/runtime/" + key["name"])
                payload = dict(login, service_key_source="external", service_key_name=key["name"],
                               service_key_path=key["admin_key_path"], service_public_key=key["public_key"])
                check = request("system-setup/preflight", payload)
                self.assertTrue(check["ok"])
                self.assertIn(key["name"], check["results"][0]["guidance"])
                self.assertIn(source["fingerprint"], check["results"][0]["guidance"])
                FakeProbe.last_stdin = None
                installed = request("system-setup/bootstrap", payload)
                self.assertTrue(installed["ok"])
                self.assertEqual(installed["key_source"], f"platform key {key['name']}")
                self.assertIn(source["public_key"], FakeProbe.last_stdin or "")
            for action in ("preflight", "bootstrap"):
                route = "system-setup/" + action
                missing = request(route, dict(payload, service_key_name="absent"), 400)
                self.assertIn("absent", missing["detail"])
                missing = request(route, dict(login, service_key_path=str(self.root / "missing")), 400)
                self.assertIn("not found", missing["detail"])
            # Selection is by server-side name, not a client-supplied file.
            self.assertTrue(request("system-setup/bootstrap", dict(payload, service_key_path="/absent"))["ok"])
            request("system-setup/bootstrap", dict(payload, service_key_name="../reader"), 400)
            request("system-setup/bootstrap", dict(payload, service_public_key="stale"), 400)
            (public / "reader.pub").write_bytes(private)  # Replaced after selection.
            request("system-setup/preflight", payload, 400)
            request("system-setup/bootstrap", payload, 400)
        self.assertFalse(any(part.decode() in "\n".join(logs.output) for part in private.splitlines()))

    def test_admin_list_uses_application_owner_and_group_not_reader_identity(self):
        with patch.dict(os.environ, APP_UID="21001", APP_GID="21002"):
            for uid, gid, mode, warns in (
                (21001, 77, 0o600, False), (21001, 21002, 0o640, False),
                (21001, 77, 0o640, True), (0, 21002, 0o640, False), (0, 77, 0o600, False),
                (21003, 21002, 0o600, True), (21001, 21002, 0o620, True),
                (21001, 21002, 0o644, True), (0, 21002, 0o602, True), (0, 21002, 0o601, True),
            ):
                with self.subTest(uid=uid, gid=gid, mode=oct(mode)), patch.object(
                    Path, "lstat", autospec=True,
                    return_value=SimpleNamespace(st_mode=stat.S_IFREG | mode, st_uid=uid, st_gid=gid),
                ):
                    warnings = self.admin_list().get("ssh_key_warnings", [])
                    self.assertEqual(len(warnings), int(warns))
                    if warns:
                        self.assertIn(str(self.key), warnings[0])
                        self.assertIn("chmod 600", warnings[0])
                        self.assertIn("chmod 640", warnings[0])
                        self.assertNotIn("synthetic contents", warnings[0])

    def test_regular_keys_can_be_generated_and_listed_without_posix_open_flags(self):
        portable_os = SimpleNamespace(O_RDONLY=os.O_RDONLY, open=os.open, fdopen=os.fdopen,
                                      fstat=os.fstat, path=os.path)
        manager = SSHKeyManager(self.settings.config_file)
        with patch("app.services.ssh_key_manager.os", portable_os):
            generated = manager.generate_keypair("portable")
            self.assertEqual(manager.list_keys(), [generated])

    def test_configured_symlink_warns_without_offering_its_target_as_a_key(self):
        manager = SSHKeyManager(self.settings.config_file)
        generated = manager.generate_keypair("source")
        target = Path(generated["private_path"])
        link = manager.key_dir / "selected-link"
        link.symlink_to(target)
        self.ssh.key_path = str(link)
        result = self.admin_list()
        self.assertNotIn(link.name, [row["name"] for row in result["keys"]])
        self.assertIn(str(link), " ".join(result.get("ssh_key_warnings", [])))
        target.unlink()
        self.assertIn("symlink", " ".join(self.admin_list()["ssh_key_warnings"]).lower())

    def test_startup_health_reprobe_and_reload_follow_configured_paths_only(self):
        self.key.chmod(0o644)
        unrelated = self.root / "unconfigured-key"
        unrelated.touch(mode=0o644)
        service = Mock()
        service.peek_cached_snapshot.return_value = None
        with (patch.object(app_main, "get_settings", return_value=self.settings),
              patch.object(app_main, "probe_writable_directories", return_value=[]),
              patch.object(app_route_support, "probe_writable_directories", return_value=[]),
              patch.object(app_routes, "get_inventory_registry", return_value=_registry(service)),
              patch.object(app_routes, "history_service_problem", return_value=None),
              patch.object(app_routes, "backup_archive_problems", return_value=[]),
              patch.object(app_main.logger, "warning") as log):
            application = app_main.create_app()
            request = SimpleNamespace(app=application)

            def health():
                response = asyncio.run(_route("/healthz").endpoint(request))
                self.assertEqual(response.status_code, 200)
                return json.loads(response.body)

            body = health()
            self.assertEqual(body["status"], "degraded")
            self.assertEqual(len(body["problems"]), 1)
            self.assertIn(str(self.key), body["problems"][0])
            self.assertIn("chmod 600", body["problems"][0])
            self.assertIn(body["problems"][0], str(log.call_args_list))
            self.assertNotIn("synthetic contents", str(log.call_args_list))
            self.assertEqual(stat.S_IMODE(self.key.stat().st_mode), 0o644)
            self.key.chmod(0o600)
            application.state.storage_checked_at_monotonic = 0
            self.assertEqual(health()["status"], "ok")
            updated = self.settings.model_copy(update={"systems": [SystemConfig(ssh=SSHConfig(key_path=str(unrelated)))]})
            app_route_support.after_config_reload(application, self.settings, updated)
            self.assertIn(str(unrelated), " ".join(health()["problems"]))

    def test_both_services_receive_the_same_deployment_identity(self):
        for filename in ("docker-compose.yml", "docker-compose.dev.yml"):
            services = yaml.safe_load(Path(filename).read_text())["services"]
            for name in ("enclosure-admin", "enclosure-ui"):
                for variable in ("APP_UID", "APP_GID"):
                    with self.subTest(filename=filename, service=name, variable=variable):
                        self.assertEqual(services[name]["environment"].get(variable), "${" + variable + ":-10001}")
