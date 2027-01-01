from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import ssl
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request
from unittest.mock import MagicMock, patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from websockets.asyncio.server import serve

from admin_service.services.tls_trust import TLSTrustStoreService
from app.config import BMCConfig, HistoryConfig, TrueNASConfig
from app.services.history_backend import HistoryBackendClient, HistoryBackendResponseError
from app.services.quantastor_api import QuantastorRESTClient
from app.services.supermicro_bmc import SupermicroBMCService
from app.services.tls_context import (
    build_tls_client_context,
    certificate_verification_failure_reason,
    redirect_keeps_origin,
    resolve_tls_server_name,
    urlopen_with_tls_config,
)
from app.services.truenas_ws import LocalServiceError, TrueNASAPIError, TrueNASWebsocketClient


def build_self_signed_pem(
    common_name: str,
    *,
    not_valid_before: datetime | None = None,
    not_valid_after: datetime | None = None,
) -> str:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_valid_before or now - timedelta(days=1))
        .not_valid_after(not_valid_after or now + timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(common_name)]),
            critical=False,
        )
        .sign(private_key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")


class TLSTrustStoreServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.config_path = self.temp_dir / "config.yaml"
        self.config_path.write_text("systems: []\n", encoding="utf-8")
        self.service = TLSTrustStoreService(str(self.config_path))

    def test_import_pem_bundle_writes_bundle_under_tls_directory(self) -> None:
        pem_text = build_self_signed_pem("archive-core.local")

        result = self.service.import_pem_bundle(
            pem_text,
            bundle_name="Archive CORE",
            system_id="archive-core",
            host="https://archive-core.local",
        )

        bundle_path = Path(result["bundle_path"])
        self.assertTrue(bundle_path.exists())
        self.assertEqual(bundle_path.parent, self.temp_dir / "tls")
        self.assertRegex(bundle_path.name, r"^archive-core-ca-[0-9a-f]{64}\.pem$")
        self.assertEqual(result["certificate_count"], 1)
        self.assertIn("BEGIN CERTIFICATE", bundle_path.read_text(encoding="utf-8"))

    @patch("admin_service.services.tls_trust.socket.create_connection")
    @patch.object(ssl.SSLContext, "wrap_socket")
    def test_inspect_remote_certificate_returns_presented_fingerprints(
        self,
        wrap_socket: MagicMock,
        create_connection: MagicMock,
    ) -> None:
        pem_text = build_self_signed_pem("archive-core.local")
        certificate = x509.load_pem_x509_certificate(pem_text.encode("utf-8"))
        der_bytes = certificate.public_bytes(serialization.Encoding.DER)

        raw_socket = MagicMock()
        raw_socket.__enter__.return_value = raw_socket
        raw_socket.__exit__.return_value = False
        create_connection.return_value = raw_socket

        tls_socket = MagicMock()
        tls_socket.__enter__.return_value = tls_socket
        tls_socket.__exit__.return_value = False
        tls_socket.get_unverified_chain.return_value = [der_bytes]
        wrap_socket.return_value = tls_socket

        result = self.service.inspect_remote_certificate("https://archive-core.local", timeout_seconds=5)

        self.assertEqual(result["server_hostname"], "archive-core.local")
        self.assertEqual(result["port"], 443)
        self.assertEqual(result["certificate_count"], 1)
        self.assertIn("archive-core.local", result["leaf"]["subject"])
        self.assertTrue(result["leaf"]["sha256_fingerprint"])
        self.assertEqual(result["leaf"]["san_dns"], ["archive-core.local"])

    @patch("admin_service.services.tls_trust.socket.create_connection")
    @patch("admin_service.services.tls_trust.ssl.SSLContext")
    def test_inspect_remote_certificate_enforces_modern_tls_floor(
        self,
        ssl_context_cls: MagicMock,
        create_connection: MagicMock,
    ) -> None:
        pem_text = build_self_signed_pem("archive-core.local")
        certificate = x509.load_pem_x509_certificate(pem_text.encode("utf-8"))
        der_bytes = certificate.public_bytes(serialization.Encoding.DER)

        raw_socket = MagicMock()
        raw_socket.__enter__.return_value = raw_socket
        raw_socket.__exit__.return_value = False
        create_connection.return_value = raw_socket

        tls_socket = MagicMock()
        tls_socket.__enter__.return_value = tls_socket
        tls_socket.__exit__.return_value = False
        tls_socket.get_unverified_chain.return_value = [der_bytes]
        context = MagicMock()
        context.wrap_socket.return_value = tls_socket
        ssl_context_cls.return_value = context

        self.service.inspect_remote_certificate("https://archive-core.local", timeout_seconds=5)

        ssl_context_cls.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
        self.assertEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)

    @patch("admin_service.services.tls_trust.socket.create_connection")
    @patch("admin_service.services.tls_trust.build_tls_client_context")
    def test_validate_bundle_for_host_reports_success(
        self,
        build_tls_client_context_mock: MagicMock,
        create_connection: MagicMock,
    ) -> None:
        bundle_path = self.temp_dir / "tls" / "archive-core.pem"
        bundle_path.parent.mkdir(parents=True, exist_ok=True)
        bundle_path.write_text(build_self_signed_pem("archive-core.local"), encoding="utf-8")

        raw_socket = MagicMock()
        raw_socket.__enter__.return_value = raw_socket
        raw_socket.__exit__.return_value = False
        create_connection.return_value = raw_socket

        tls_socket = MagicMock()
        tls_socket.__enter__.return_value = tls_socket
        tls_socket.__exit__.return_value = False

        context = MagicMock()
        context.wrap_socket.return_value = tls_socket
        build_tls_client_context_mock.return_value = context

        result = self.service.validate_bundle_for_host(
            "https://archive-core.local",
            str(bundle_path),
            timeout_seconds=5,
        )

        self.assertTrue(result["validated"])
        self.assertEqual(result["bundle_path"], str(bundle_path))
        self.assertEqual(result["host"], "https://archive-core.local")
        config = build_tls_client_context_mock.call_args.args[0]
        self.assertEqual(config.host, "https://archive-core.local")
        self.assertEqual(config.tls_ca_bundle_path, str(bundle_path))
        context.wrap_socket.assert_called_once()

    @patch("admin_service.services.tls_trust.socket.create_connection")
    @patch("admin_service.services.tls_trust.build_tls_client_context")
    def test_validate_bundle_for_host_uses_tls_server_name_override(
        self,
        build_tls_client_context_mock: MagicMock,
        create_connection: MagicMock,
    ) -> None:
        bundle_path = self.temp_dir / "tls" / "archive-core.pem"
        bundle_path.parent.mkdir(parents=True, exist_ok=True)
        bundle_path.write_text(build_self_signed_pem("archive-core.local"), encoding="utf-8")

        raw_socket = MagicMock()
        raw_socket.__enter__.return_value = raw_socket
        raw_socket.__exit__.return_value = False
        create_connection.return_value = raw_socket

        tls_socket = MagicMock()
        tls_socket.__enter__.return_value = tls_socket
        tls_socket.__exit__.return_value = False

        context = MagicMock()
        context.wrap_socket.return_value = tls_socket
        build_tls_client_context_mock.return_value = context

        result = self.service.validate_bundle_for_host(
            "https://192.0.2.10",
            str(bundle_path),
            timeout_seconds=5,
            tls_server_name="TrueNAS.example.test",
        )

        self.assertTrue(result["validated"])
        self.assertEqual(result["connect_host"], "192.0.2.10")
        self.assertEqual(result["server_hostname"], "TrueNAS.example.test")
        config = build_tls_client_context_mock.call_args.args[0]
        self.assertEqual(config.host, "https://192.0.2.10")
        self.assertEqual(config.tls_server_name, "TrueNAS.example.test")
        context.wrap_socket.assert_called_once_with(raw_socket, server_hostname="TrueNAS.example.test")

    @patch("admin_service.services.tls_trust.socket.create_connection")
    @patch("admin_service.services.tls_trust.build_tls_client_context")
    def test_validate_bundle_for_host_reports_verification_failure(
        self,
        build_tls_client_context_mock: MagicMock,
        create_connection: MagicMock,
    ) -> None:
        bundle_path = self.temp_dir / "tls" / "archive-core.pem"
        bundle_path.parent.mkdir(parents=True, exist_ok=True)
        bundle_path.write_text(build_self_signed_pem("archive-core.local"), encoding="utf-8")

        raw_socket = MagicMock()
        raw_socket.__enter__.return_value = raw_socket
        raw_socket.__exit__.return_value = False
        create_connection.return_value = raw_socket

        context = MagicMock()
        context.wrap_socket.side_effect = ssl.SSLCertVerificationError("verify failed")
        build_tls_client_context_mock.return_value = context

        result = self.service.validate_bundle_for_host(
            "https://archive-core.local",
            str(bundle_path),
            timeout_seconds=5,
        )

        self.assertFalse(result["validated"])
        self.assertIn("TLS verification failed", result["detail"])

    @patch.object(TLSTrustStoreService, "validate_bundle_for_host")
    @patch.object(TLSTrustStoreService, "import_pem_bundle")
    @patch.object(TLSTrustStoreService, "inspect_remote_certificate")
    def test_trust_remote_certificate_returns_validation_result(
        self,
        inspect_remote_certificate: MagicMock,
        import_pem_bundle: MagicMock,
        validate_bundle_for_host: MagicMock,
    ) -> None:
        leaf = build_self_signed_pem("archive-core.local")
        inspect_remote_certificate.return_value = {
            "host": "https://archive-core.local",
            "pem_chain": leaf + build_self_signed_pem("issuer.example.test"),
            "leaf": {"subject": "CN=archive-core.local"},
        }
        import_pem_bundle.return_value = {
            "bundle_name": "archive-core",
            "bundle_path": "/tmp/archive-core.pem",
            "certificate_count": 1,
            "subjects": ["CN=archive-core.local"],
        }
        validate_bundle_for_host.return_value = {
            "validated": True,
            "host": "https://archive-core.local",
            "bundle_path": "/tmp/archive-core.pem",
            "detail": "Validated.",
        }

        result = self.service.trust_remote_certificate("https://archive-core.local", timeout_seconds=7)

        self.assertEqual(import_pem_bundle.call_args.args[0], leaf)
        self.assertTrue(result["validation"]["validated"])
        validate_bundle_for_host.assert_called_once_with(
            "https://archive-core.local",
            "/tmp/archive-core.pem",
            timeout_seconds=7,
            tls_server_name=None,
            tls_pin_leaf=True,
        )


def _der_from_pem(pem_text: str) -> bytes:
    return x509.load_pem_x509_certificate(pem_text.encode("utf-8")).public_bytes(serialization.Encoding.DER)


class TLSCertificateValidityWindowTests(unittest.TestCase):
    """#954: an expired or not-yet-valid leaf is flagged, and trust refuses it."""

    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.config_path = self.temp_dir / "config.yaml"
        self.config_path.write_text("systems: []\n", encoding="utf-8")
        self.service = TLSTrustStoreService(str(self.config_path))
        now = datetime.now(timezone.utc)
        self.expired_pem = build_self_signed_pem(
            "truenas.example.test",
            not_valid_before=now - timedelta(days=400),
            not_valid_after=now - timedelta(days=35),
        )
        self.future_pem = build_self_signed_pem(
            "truenas.example.test",
            not_valid_before=now + timedelta(days=20),
            not_valid_after=now + timedelta(days=400),
        )
        self.current_pem = build_self_signed_pem("truenas.example.test")

    def _inspect(self, pem_text: str) -> dict:
        with patch("admin_service.services.tls_trust.socket.create_connection") as create_connection, patch.object(
            ssl.SSLContext, "wrap_socket"
        ) as wrap_socket:
            raw_socket = MagicMock()
            raw_socket.__enter__.return_value = raw_socket
            raw_socket.__exit__.return_value = False
            create_connection.return_value = raw_socket
            tls_socket = MagicMock()
            tls_socket.__enter__.return_value = tls_socket
            tls_socket.__exit__.return_value = False
            tls_socket.get_unverified_chain.return_value = [_der_from_pem(pem_text)]
            wrap_socket.return_value = tls_socket
            return self.service.inspect_remote_certificate("https://truenas.example.test", timeout_seconds=5)

    def test_inspection_flags_an_expired_leaf(self) -> None:
        leaf = self._inspect(self.expired_pem)["leaf"]

        self.assertIs(leaf["expired"], True)
        self.assertIs(leaf["not_yet_valid"], False)
        self.assertTrue(leaf["not_valid_before"])
        self.assertTrue(leaf["not_valid_after"])

    def test_inspection_flags_a_not_yet_valid_leaf(self) -> None:
        leaf = self._inspect(self.future_pem)["leaf"]

        self.assertIs(leaf["expired"], False)
        self.assertIs(leaf["not_yet_valid"], True)

    def test_inspection_reports_a_current_leaf_as_valid(self) -> None:
        leaf = self._inspect(self.current_pem)["leaf"]

        self.assertIs(leaf["expired"], False)
        self.assertIs(leaf["not_yet_valid"], False)

    def test_trust_refuses_an_expired_leaf_without_saving_it(self) -> None:
        with patch.object(TLSTrustStoreService, "validate_bundle_for_host") as validate_bundle_for_host:
            with patch("admin_service.services.tls_trust.socket.create_connection") as create_connection, patch.object(
                ssl.SSLContext, "wrap_socket"
            ) as wrap_socket:
                raw_socket = MagicMock()
                raw_socket.__enter__.return_value = raw_socket
                raw_socket.__exit__.return_value = False
                create_connection.return_value = raw_socket
                tls_socket = MagicMock()
                tls_socket.__enter__.return_value = tls_socket
                tls_socket.__exit__.return_value = False
                tls_socket.get_unverified_chain.return_value = [_der_from_pem(self.expired_pem)]
                wrap_socket.return_value = tls_socket
                with self.assertRaises(ValueError) as raised:
                    self.service.trust_remote_certificate(
                        "https://truenas.example.test",
                        timeout_seconds=5,
                        system_id="synthetic-core",
                    )

        message = str(raised.exception)
        self.assertIn("expired on", message)
        self.assertIn("Renew it on the server", message)
        validate_bundle_for_host.assert_not_called()
        self.assertFalse((self.temp_dir / "tls").exists(), "an expired leaf must not be written to the trust store")

    def test_trust_refuses_a_not_yet_valid_leaf_without_saving_it(self) -> None:
        with patch.object(TLSTrustStoreService, "inspect_remote_certificate") as inspect_remote_certificate, patch.object(
            TLSTrustStoreService, "import_pem_bundle"
        ) as import_pem_bundle:
            certificate = x509.load_pem_x509_certificate(self.future_pem.encode("utf-8"))
            inspect_remote_certificate.return_value = {
                "host": "https://truenas.example.test",
                "pem_chain": self.future_pem,
                "leaf": TLSTrustStoreService._serialize_certificate(certificate),
            }
            with self.assertRaises(ValueError) as raised:
                self.service.trust_remote_certificate("https://truenas.example.test")

        self.assertIn("not valid until", str(raised.exception))
        import_pem_bundle.assert_not_called()

    @patch("admin_service.services.tls_trust.socket.create_connection")
    @patch("admin_service.services.tls_trust.build_tls_client_context")
    def test_validate_bundle_reports_an_unloadable_bundle_as_a_failed_check(
        self,
        build_tls_client_context_mock: MagicMock,
        create_connection: MagicMock,
    ) -> None:
        from app.services.tls_context import TlsTrustConfigurationError

        bundle_path = self.temp_dir / "tls" / "synthetic-core.pem"
        bundle_path.parent.mkdir(parents=True, exist_ok=True)
        bundle_path.write_text("not a certificate\n", encoding="utf-8")
        build_tls_client_context_mock.side_effect = TlsTrustConfigurationError(
            str(bundle_path), ssl.SSLError("synthetic malformed bundle")
        )

        result = self.service.validate_bundle_for_host("https://truenas.example.test", str(bundle_path))

        self.assertFalse(result["validated"])
        self.assertIn("could not be loaded", result["detail"])
        create_connection.assert_not_called()


@unittest.skipUnless(
    importlib.util.find_spec("fcntl") is not None,
    "Admin startup requires POSIX flock for segmented history migration",
)
class SavedTLSBundleStatusRouteTests(unittest.TestCase):
    """#954: admin re-checks a saved bundle on load and returns the real failure reason."""

    def setUp(self) -> None:
        import tests.admin_test_env  # noqa: F401  (must precede admin_service.main)
        from admin_service.main import app as admin_app

        self.route = next(
            route for route in admin_app.routes if getattr(route, "path", None) == "/api/admin/tls/saved-status"
        )
        self.temp_dir = Path(tempfile.mkdtemp())
        self.bundle_path = self.temp_dir / "tls" / "synthetic-core.pem"
        self.bundle_path.parent.mkdir(parents=True, exist_ok=True)
        self.bundle_path.write_text(build_self_signed_pem("truenas.example.test"), encoding="utf-8")

    def _settings(self, **truenas: object):
        from app.config import Settings, SystemConfig

        values = {
            "host": "https://truenas.example.test",
            "verify_ssl": True,
            "tls_ca_bundle_path": str(self.bundle_path),
            "tls_server_name": None,
            **truenas,
        }
        return Settings(
            config_file=str(self.temp_dir / "config.yaml"),
            systems=[SystemConfig(id="synthetic-core", truenas=TrueNASConfig(**values))],
        )

    def _call(self, settings, system_id: str = "synthetic-core") -> dict:
        import asyncio
        import json

        with patch("admin_service.routes.reload_app_settings", return_value=settings):
            response = asyncio.run(self.route.endpoint(system_id=system_id))
        return json.loads(response.body)

    def test_saved_bundle_is_revalidated_and_the_failure_reason_is_returned(self) -> None:
        failure = {
            "validated": False,
            "host": "https://truenas.example.test",
            "bundle_path": str(self.bundle_path),
            "detail": "TLS verification failed with the saved bundle: certificate has expired",
        }
        with patch.object(TLSTrustStoreService, "validate_bundle_for_host", return_value=failure) as validate:
            payload = self._call(self._settings(tls_server_name="truenas.example.test", tls_pin_leaf=True))

        self.assertTrue(payload["ok"])
        self.assertEqual(payload["system_id"], "synthetic-core")
        self.assertEqual(payload["validation"], failure)
        validate.assert_called_once()
        args, kwargs = validate.call_args
        self.assertEqual(args, ("https://truenas.example.test", str(self.bundle_path)))
        self.assertEqual(kwargs["tls_server_name"], "truenas.example.test")
        self.assertTrue(kwargs["tls_pin_leaf"])
        self.assertLessEqual(kwargs["timeout_seconds"], 10)

    def test_no_probe_when_verification_is_off_or_no_bundle_is_saved(self) -> None:
        for overrides in ({"verify_ssl": False}, {"tls_ca_bundle_path": None}, {"host": "http://truenas.example.test"}):
            with self.subTest(overrides=overrides):
                with patch.object(TLSTrustStoreService, "validate_bundle_for_host") as validate:
                    payload = self._call(self._settings(**overrides))
                self.assertTrue(payload["ok"])
                self.assertIsNone(payload["validation"])
                validate.assert_not_called()

    def test_missing_saved_bundle_is_reported_as_a_failed_check(self) -> None:
        missing = self.temp_dir / "tls" / "absent.pem"

        payload = self._call(self._settings(tls_ca_bundle_path=str(missing)))

        self.assertFalse(payload["validation"]["validated"])
        self.assertIn("could not be found", payload["validation"]["detail"])

    def test_a_validation_error_is_reported_without_echoing_exception_text(self) -> None:
        with patch.object(
            TLSTrustStoreService,
            "validate_bundle_for_host",
            side_effect=ValueError("synthetic internal detail /synthetic/private/path"),
        ):
            payload = self._call(self._settings())

        self.assertFalse(payload["validation"]["validated"])
        self.assertNotIn("synthetic internal detail", payload["validation"]["detail"])
        self.assertIn("could not be checked", payload["validation"]["detail"])

    def test_unknown_system_is_a_404(self) -> None:
        from fastapi import HTTPException

        with self.assertRaises(HTTPException) as raised:
            self._call(self._settings(), system_id="not-saved")
        self.assertEqual(raised.exception.status_code, 404)


class TLSContextTests(unittest.TestCase):
    def test_resolve_tls_server_name_prefers_override(self) -> None:
        server_name = resolve_tls_server_name(
            TrueNASConfig(
                host="https://192.0.2.10",
                tls_server_name="TrueNAS.example.test",
            )
        )

        self.assertEqual(server_name, "TrueNAS.example.test")

    def test_build_tls_client_context_loads_custom_bundle_when_present(self) -> None:
        pem = build_self_signed_pem("archive-core.local")
        with tempfile.TemporaryDirectory() as raw:
            bundle = Path(raw) / "archive-core.pem"
            bundle.write_text(pem, encoding="ascii")
            context = build_tls_client_context(TrueNASConfig(
                host="https://archive-core.local", verify_ssl=True, tls_ca_bundle_path=str(bundle),
            ))

        assert context is not None
        self.assertIn(ssl.PEM_cert_to_DER_cert(pem), context.get_ca_certs(binary_form=True))
        self.assertEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_build_tls_client_context_names_an_unreadable_ca_bundle(self) -> None:
        # #537: an unreadable bundle raised a bare ENOENT OSError, which the
        # SMART batch reported as an unusable application data directory.
        from app.services.tls_context import TlsTrustConfigurationError

        with tempfile.TemporaryDirectory() as raw:
            missing = Path(raw) / "absent-ca.pem"
            with self.assertRaises(TlsTrustConfigurationError) as raised:
                build_tls_client_context(
                    TrueNASConfig(
                        host="https://tls.invalid",
                        api_key="synthetic-ephemeral-token",
                        verify_ssl=True,
                        tls_ca_bundle_path=str(missing),
                    )
                )

        self.assertIn(str(missing), str(raised.exception))
        self.assertNotIsInstance(raised.exception, OSError)

    def test_build_tls_client_context_disables_verification_when_requested(self) -> None:
        context = build_tls_client_context(
            TrueNASConfig(
                host="https://archive-core.local",
                verify_ssl=False,
            )
        )

        assert context is not None
        self.assertFalse(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_NONE)
        self.assertEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)

    @patch("app.services.tls_context.urllib.request.build_opener")
    @patch("app.services.tls_context.urllib.request.urlopen")
    def test_urlopen_with_tls_config_skips_hostname_override_when_verification_is_disabled(
        self,
        urlopen_mock: MagicMock,
        build_opener_mock: MagicMock,
    ) -> None:
        request = Request("https://192.0.2.40/qstorapi/storageSystemEnum?flags=0")
        context = build_tls_client_context(
            TrueNASConfig(
                host="https://192.0.2.40",
                verify_ssl=False,
            )
        )

        returned = urlopen_with_tls_config(
            request,
            timeout=5,
            context=context,
            server_hostname="TrueNAS.example.test",
        )

        # #737: the opener still carries the same-origin redirect handler,
        # but no server-name override when hostname checks are off.
        self.assertIs(returned, build_opener_mock.return_value.open.return_value)
        urlopen_mock.assert_not_called()
        build_opener_mock.return_value.open.assert_called_once_with(request, timeout=5)
        handlers = build_opener_mock.call_args.args
        self.assertEqual(
            [type(handler).__name__ for handler in handlers],
            ["HTTPSHandler", "SameOriginRedirectHandler"],
        )


class _RedirectProbeServer:
    """Loopback HTTP server that records each request and may redirect it."""

    def __init__(self, location: str | None = None, *, tls: ssl.SSLContext | None = None) -> None:
        self.location = location
        self.requests: list[tuple[str, str | None]] = []
        probe = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - stdlib handler name
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                probe.requests.append((self.path, self.headers.get("Authorization")))
                if probe.location and self.path != "/final":
                    self.send_response(302)
                    self.send_header("Location", probe.location)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = b"[]"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_POST = do_GET

            def log_message(self, *_args) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if tls:
            self.server.socket = tls.wrap_socket(self.server.socket, server_side=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class ApplianceLeafPinTests(unittest.TestCase):
    def test_same_issuer_renewal_needs_explicit_acceptance_before_any_request(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic CA")])
        now = datetime.now(timezone.utc)
        base = (x509.CertificateBuilder().issuer_name(issuer).not_valid_before(now - timedelta(days=1))
                .not_valid_after(now + timedelta(days=1)))
        ca = (base.subject_name(issuer).public_key(ca_key.public_key()).serial_number(1)
              .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
              .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
              .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
              .sign(ca_key, hashes.SHA256()))
        pem = serialization.Encoding.PEM
        authority, pin, chain = root / "issuer.pem", root / "pin.pem", root / "server.pem"
        authority.write_bytes(ca.public_bytes(pem))
        self.enterContext(patch.dict(os.environ, {"SSL_CERT_FILE": str(authority), "NO_PROXY": "*"}))
        name = "storage.example.test"
        # Renew with the same name, issuer and key. Only the leaf differs.
        leaf = (base.subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
                .public_key(key.public_key()).add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False))
        first, second = (leaf.serial_number(n).sign(ca_key, hashes.SHA256()) for n in (2, 3))
        pin.write_bytes(first.public_bytes(pem))
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.minimum_version = ssl.TLSVersion.TLSv1_2

        def present(cert):
            chain.write_bytes(cert.public_bytes(pem) + key.private_bytes(
                pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            server.load_cert_chain(chain)

        present(first)
        probe = _RedirectProbeServer(tls=server)
        self.addCleanup(probe.close)
        host = probe.base_url.replace("http:", "https:")
        options = dict(host=host, verify_ssl=True, tls_server_name=name, tls_ca_bundle_path=str(pin))
        rest = dict(options, platform="quantastor", api_user="reader", api_password="fixture")
        pinned = TrueNASConfig.model_validate(dict(rest, tls_pin_leaf=True))
        client = QuantastorRESTClient(pinned)
        self.assertEqual(client._request_json("storageSystemEnum"), [])
        present(second)
        normal = QuantastorRESTClient(TrueNASConfig.model_validate(rest))
        self.assertEqual(normal._request_json("storageSystemEnum"), [])
        fingerprint = second.fingerprint(hashes.SHA256()).hex(":").upper()
        with self.subTest(transport="HTTPS"):
            with self.assertRaises(TrueNASAPIError) as refused:
                client._request_json("storageSystemEnum")
            self.assertEqual(refused.exception.category, "certificate_verification")
            self.assertIn("rerun the installer", str(refused.exception))
            self.assertIn(fingerprint, str(refused.exception))
            self.assertIn(fingerprint, certificate_verification_failure_reason(refused.exception) or "")

        async def connect():
            context = TrueNASWebsocketClient(TrueNASConfig.model_validate(dict(options, tls_pin_leaf=True)))._ssl_context()
            _, writer = await asyncio.open_connection(
                str(probe.server.server_address[0]), probe.server.server_port, ssl=context, server_hostname=name,
            )
            writer.close()
            await writer.wait_closed()

        with self.subTest(transport="WebSocket TLS"), self.assertRaisesRegex(
            ssl.SSLCertVerificationError, "certificate changed.*" + fingerprint,
        ):
            asyncio.run(connect())
        self.assertEqual(len(probe.requests), 2)  # no HTTP request on a pin failure
        self.assertEqual(pin.read_bytes(), first.public_bytes(pem))
        pin.write_bytes(second.public_bytes(pem))  # explicit re-accept
        self.assertEqual(client._request_json("storageSystemEnum"), [])
        asyncio.run(connect())

        # Both HA controllers work. A third certificate from the same CA does not.
        pin.write_bytes(first.public_bytes(pem) + second.public_bytes(pem))
        for accepted in (first, second):
            present(accepted)
            self.assertEqual(client._request_json("storageSystemEnum"), [])
            asyncio.run(connect())

        async def open_session():
            config = TrueNASConfig.model_validate(dict(options, tls_pin_leaf=True, api_key="synthetic-key"))
            async with TrueNASWebsocketClient(config)._session():
                self.fail("unexpected WebSocket login")

        other = leaf.serial_number(4).sign(ca_key, hashes.SHA256())
        self_signed = (x509.CertificateBuilder().issuer_name(first.subject).subject_name(first.subject)
                       .public_key(key.public_key()).not_valid_before(now - timedelta(days=2))
                       .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), False))
        current = self_signed.not_valid_after(now + timedelta(days=1))
        original, regenerated = (current.serial_number(n).sign(key, hashes.SHA256()) for n in (5, 6))
        for replacement in (other, regenerated):
            if replacement == regenerated:
                pin.write_bytes(original.public_bytes(pem))
                present(original)
                self.assertEqual(client._request_json("storageSystemEnum"), [])
            present(replacement)
            before = len(probe.requests)
            with self.assertRaises(TrueNASAPIError) as error:
                client._request_json("storageSystemEnum")
            self.assertRegex(str(error.exception), "certificate changed.*fingerprint.*Admin.*installer")
            with self.assertRaisesRegex(ssl.SSLCertVerificationError, "certificate changed.*fingerprint.*Admin.*installer"):
                asyncio.run(open_session())
            self.assertEqual(len(probe.requests), before)  # no Authorization or WebSocket upgrade

        store = TLSTrustStoreService(str(root / "settings.yaml"))
        with self.assertRaisesRegex(ValueError, "certificate changed.*Replace saved certificate.*Add for other controller"):
            store.trust_remote_certificate(host, tls_server_name=name, expected_fingerprint=fingerprint)
        accepted = store.trust_remote_certificate(host, tls_server_name=name)
        self.assertTrue(accepted["validation"]["validated"])
        saved = Path(accepted["bundle_path"])
        store.import_pem_bundle(ca.public_bytes(pem).decode(), host=host)
        self.assertEqual(saved.read_bytes(), regenerated.public_bytes(pem))

        # HA pair via Admin: Add keeps the first controller and appends the second.
        present(first)
        first_saved = store.trust_remote_certificate(host, tls_server_name=name)
        first_path = Path(first_saved["bundle_path"])
        present(second)
        second_fp = second.fingerprint(hashes.SHA256()).hex(":").upper()
        ha_saved = store.trust_remote_certificate(
            host, tls_server_name=name, mode="add", existing_bundle_path=str(first_path), expected_fingerprint=second_fp,
        )
        ha_path = Path(ha_saved["bundle_path"])
        self.assertTrue(ha_saved["added"])
        self.assertEqual(ha_saved["certificate_count"], 2)
        self.assertEqual(first_path.read_bytes(), first.public_bytes(pem))
        dup = store.trust_remote_certificate(
            host, tls_server_name=name, mode="add", existing_bundle_path=str(ha_path), expected_fingerprint=second_fp,
        )
        self.assertFalse(dup["added"])
        self.assertEqual(dup["certificate_count"], 2)
        ha_client = QuantastorRESTClient(TrueNASConfig.model_validate(dict(rest, tls_ca_bundle_path=str(ha_path), tls_pin_leaf=True)))
        for node in (first, second):
            present(node)
            self.assertEqual(ha_client._request_json("storageSystemEnum"), [])
        present(other)
        before_other = len(probe.requests)
        with self.assertRaisesRegex(TrueNASAPIError, "certificate changed.*Replace saved certificate.*Add for other controller"):
            ha_client._request_json("storageSystemEnum")
        self.assertEqual(len(probe.requests), before_other)
        four_pem = "".join(leaf.serial_number(n).sign(ca_key, hashes.SHA256()).public_bytes(pem).decode() for n in (10, 11, 12, 13))
        four_path = root / "tls" / "four.pem"
        four_path.write_text(four_pem, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "maximum of 4 certificates.*Replace saved certificate"):
            store.trust_remote_certificate(host, tls_server_name=name, mode="add", existing_bundle_path=str(four_path))

        # Route rejects paths outside the saved pin and local trust store.
        with self.subTest(route="trust-remote"):
            if importlib.util.find_spec("fcntl") is None:
                self.skipTest("the Admin routes require POSIX flock")
            import tests.admin_test_env  # noqa: F401
            from admin_service import routes as admin_routes
            from admin_service.main import app as admin_app
            from app.models.domain import TLSRemoteCertificateTrustRequest
            from fastapi import HTTPException
            route = next(r for r in admin_app.routes if getattr(r, "path", None) == "/api/admin/tls/trust-remote")
            outside = root / "outside.pem"
            outside.write_bytes(first.public_bytes(pem))
            fake_settings = MagicMock(config_file=str(root / "settings.yaml"), systems=[])
            with patch.object(admin_routes, "reload_app_settings", return_value=fake_settings):
                with self.assertRaises(HTTPException) as refused_route:
                    asyncio.run(route.endpoint(TLSRemoteCertificateTrustRequest(
                        host=host, tls_server_name=name, mode="add", existing_bundle_path=str(outside),
                    )))
                self.assertEqual(refused_route.exception.status_code, 400)
                ok_route = asyncio.run(route.endpoint(TLSRemoteCertificateTrustRequest(
                    host=host, tls_server_name=name, mode="add", existing_bundle_path=str(first_path),
                )))
                self.assertEqual(ok_route.status_code, 200)

        present(regenerated)
        wrong_name = store.validate_bundle_for_host(host, str(saved), tls_pin_leaf=True, tls_server_name="other.example.test")
        self.assertIn("mismatch", wrong_name["detail"].lower())
        expired = self_signed.not_valid_after(now - timedelta(days=1)).serial_number(7).sign(key, hashes.SHA256())
        pin.write_bytes(expired.public_bytes(pem))
        present(expired)
        before_expired = len(probe.requests)
        with self.assertRaisesRegex(ssl.SSLCertVerificationError, "expired"):
            asyncio.run(open_session())
        self.assertEqual(len(probe.requests), before_expired)

    def test_pin_requires_verified_https_and_one_certificate(self) -> None:
        options = dict(host="https://storage.example.test", verify_ssl=True, tls_ca_bundle_path="leaf.pem", tls_pin_leaf=True)
        for override in ({"host": "http://storage.example.test"}, {"verify_ssl": False}, {"tls_ca_bundle_path": None}):
            with self.subTest(override=override), self.assertRaisesRegex(ValueError, "tls_pin_leaf"):
                TrueNASConfig.model_validate(options | override)
        from app.services.tls_context import TlsTrustConfigurationError
        bundle = Path(self.enterContext(tempfile.TemporaryDirectory())) / "bundle.pem"
        bundle.write_text(build_self_signed_pem("storage.example.test") * 5)
        with self.assertRaisesRegex(TlsTrustConfigurationError, "PEM certificate"):
            build_tls_client_context(TrueNASConfig.model_validate(dict(options, tls_ca_bundle_path=str(bundle))))


class CredentialRedirectTests(unittest.TestCase):
    """#737: credentials must not follow a redirect to another origin."""

    def start_server(self, location: str | None = None) -> _RedirectProbeServer:
        server = _RedirectProbeServer(location)
        self.addCleanup(server.close)
        return server

    def test_redirect_origin_rules(self) -> None:
        cases = {
            ("https://nas.example.test/qstorapi/x", "https://nas.example.test/other"): True,
            ("https://nas.example.test/x", "https://NAS.example.test:443/y"): True,
            ("http://nas.example.test/x", "https://nas.example.test/y"): True,
            ("https://nas.example.test/x", "http://nas.example.test/y"): False,
            ("https://nas.example.test/x", "https://other.example.test/y"): False,
            ("https://nas.example.test/x", "https://nas.example.test:8443/y"): False,
            ("http://nas.example.test:8080/x", "https://nas.example.test:8443/y"): False,
            ("https://nas.example.test/x", "ftp://nas.example.test/y"): False,
            ("https://nas.example.test/x", "https://nas.example.test:bad/y"): False,
        }
        for (source, target), expected in cases.items():
            with self.subTest(source=source, target=target):
                self.assertEqual(redirect_keeps_origin(source, target), expected)

    def test_cross_origin_redirect_does_not_forward_authorization(self) -> None:
        other = self.start_server()
        origin = self.start_server(location=f"{other.base_url}/final")
        request = Request(f"{origin.base_url}/qstorapi/storageSystemEnum", headers={"Authorization": "Basic c3ludGhldGlj"})

        with self.assertRaises(HTTPError) as raised:
            urlopen_with_tls_config(request, timeout=5, context=None)

        raised.exception.close()
        self.assertEqual(raised.exception.code, 302)
        self.assertEqual(other.requests, [])
        self.assertEqual(len(origin.requests), 1)

    def test_same_origin_redirect_is_still_followed(self) -> None:
        origin = self.start_server()
        origin.location = f"{origin.base_url}/final"
        request = Request(f"{origin.base_url}/qstorapi/storageSystemEnum", headers={"Authorization": "Basic c3ludGhldGlj"})

        with urlopen_with_tls_config(request, timeout=5, context=None) as response:
            self.assertEqual(response.read(), b"[]")

        self.assertEqual([path for path, _auth in origin.requests], ["/qstorapi/storageSystemEnum", "/final"])

    def test_quantastor_client_refuses_cross_origin_redirect(self) -> None:
        other = self.start_server()
        origin = self.start_server(location=f"{other.base_url}/final")
        client = QuantastorRESTClient(
            TrueNASConfig(
                host=origin.base_url,
                api_user="synthetic-user",
                api_password="synthetic-password",
                platform="quantastor",
                timeout_seconds=5,
            )
        )

        with self.assertRaises(TrueNASAPIError) as raised:
            client._request_json("storageSystemEnum", {"flags": 0})

        self.assertIn("302", str(raised.exception))
        self.assertNotIn("synthetic-password", str(raised.exception))
        self.assertEqual(other.requests, [])

    def test_truenas_websocket_sends_the_api_key_only_to_the_configured_server(self) -> None:
        async def check() -> None:
            seen: list[tuple[str, str]] = []
            location = ""

            def appliance(name: str):
                def redirect(connection, request):
                    seen.append((name, request.path))
                    if request.path == "/final":
                        return None
                    response = connection.respond(302, "")
                    response.headers["Location"] = location
                    return response

                async def answer(ws) -> None:
                    async for message in ws:
                        call = json.loads(message)
                        seen.append((name, call["method"]))
                        await ws.send(json.dumps({"id": call["id"], "result": call["method"].startswith("auth.") or []}))

                return serve(answer, "127.0.0.1", 0, process_request=redirect)

            async with appliance("configured") as configured, appliance("other") as other:
                port, other_port = (server.sockets[0].getsockname()[1] for server in (configured, other))
                client = TrueNASWebsocketClient(TrueNASConfig(
                    host=f"http://127.0.0.1:{port}", api_key="synthetic-key", api_dialect="jsonrpc", timeout_seconds=5,
                ))
                location = f"ws://127.0.0.1:{other_port}/final"
                with self.assertRaises(LocalServiceError):
                    await client.fetch_disk_sync_jobs()
                self.assertEqual(seen, [("configured", "/api/current")])

                location = "/final"
                self.assertEqual(await client.fetch_disk_sync_jobs(), [])
                self.assertIn(("configured", "auth.login_with_api_key"), seen)

        asyncio.run(check())

    def test_bmc_requests_refuse_cross_origin_redirect(self) -> None:
        other = self.start_server()
        origin = self.start_server(location=f"{other.base_url}/final")
        service = SupermicroBMCService(
            BMCConfig(
                enabled=True,
                host=origin.base_url,
                username="synthetic-user",
                password="synthetic-password",
                timeout_seconds=5,
            )
        )

        with self.assertRaises(TrueNASAPIError):
            service._redfish_get_json("/redfish/v1/Systems/1")

        self.assertEqual(other.requests, [])
        self.assertEqual(len(origin.requests), 1)

    def test_history_refresh_sends_its_token_only_to_the_configured_service(self) -> None:
        other = self.start_server()
        origin = self.start_server(location=f"{other.base_url}/final")
        client = HistoryBackendClient(
            HistoryConfig(service_url=origin.base_url, refresh_token="synthetic-token", timeout_seconds=5)
        )

        with self.assertRaises(HistoryBackendResponseError):
            asyncio.run(client.refresh("fast"))

        self.assertEqual(other.requests, [])
        self.assertEqual(origin.requests, [("/api/history/refresh", "Bearer synthetic-token")])


class TLSBundleStagingTests(unittest.TestCase):
    """#737: each bundle write stages and publishes only its own bytes."""

    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.temp_dir = Path(temp_dir.name)
        config_path = self.temp_dir / "config.yaml"
        config_path.write_text("systems: []\n", encoding="utf-8")
        self.service = TLSTrustStoreService(str(config_path))

    def test_write_does_not_reuse_another_operations_staging_file(self) -> None:
        trust_dir = self.temp_dir / "tls"
        trust_dir.mkdir()
        foreign_staging = trust_dir / "archive-core.pem.tmp"
        foreign_staging.write_text("another operation's staged bytes\n", encoding="utf-8")
        pem_text = build_self_signed_pem("archive-core.example.test")

        result = self.service.import_pem_bundle(pem_text, bundle_name="archive-core")

        bundle_path = Path(result["bundle_path"])
        self.assertEqual(
            x509.load_pem_x509_certificate(bundle_path.read_bytes()).fingerprint(hashes.SHA256()),
            x509.load_pem_x509_certificate(pem_text.encode("ascii")).fingerprint(hashes.SHA256()),
        )
        self.assertEqual(foreign_staging.read_text(encoding="utf-8"), "another operation's staged bytes\n")
        self.assertEqual(set(trust_dir.iterdir()), {bundle_path, foreign_staging})

    def test_failed_write_removes_its_staging_file_and_keeps_the_published_bundle(self) -> None:
        first = self.service.import_pem_bundle(build_self_signed_pem("archive-core.example.test"), bundle_name="archive-core")
        bundle_path = Path(first["bundle_path"])
        published = bundle_path.read_bytes()

        with patch("os.replace", side_effect=OSError("synthetic publish failure")):
            with self.assertRaises(OSError):
                self.service.import_pem_bundle(build_self_signed_pem("archive-core.example.test"), bundle_name="archive-core")

        self.assertEqual(bundle_path.read_bytes(), published)
        self.assertEqual(list(bundle_path.parent.iterdir()), [bundle_path])
