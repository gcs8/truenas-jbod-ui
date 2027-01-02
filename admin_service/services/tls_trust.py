from __future__ import annotations

import hashlib
import os
import re
import secrets
import socket
import ssl
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization

from app.config import TrueNASConfig
from app.services.tls_context import (
    _MAX_LEAF_PEM_BYTES,
    TlsLeafChanged,
    TlsTrustConfigurationError,
    build_tls_client_context,
    resolve_tls_server_name,
)


PEM_CERT_PATTERN = re.compile(
    r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
    re.DOTALL,
)


class TLSRemoteLookupError(RuntimeError):
    """Remote host could not be reached or failed TLS handshake."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


class TLSTrustStoreService:
    def __init__(self, config_path: str) -> None:
        self.config_path = Path(config_path)
        self.trust_dir = self.config_path.parent / "tls"

    def inspect_remote_certificate(
        self,
        host: str,
        timeout_seconds: int = 10,
        *,
        tls_server_name: str | None = None,
    ) -> dict[str, Any]:
        normalized_url, connect_host, port = self._normalize_target(host)
        negotiated_server_name = str(tls_server_name or "").strip() or connect_host
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE

        try:
            with socket.create_connection((connect_host, port), timeout=timeout_seconds) as raw_socket:
                with context.wrap_socket(raw_socket, server_hostname=negotiated_server_name) as tls_socket:
                    chain_getter = getattr(tls_socket, "get_unverified_chain", None)
                    chain_der = list(chain_getter() or []) if callable(chain_getter) else []
                    if not chain_der:
                        leaf_der = tls_socket.getpeercert(binary_form=True)
                        if leaf_der:
                            chain_der = [leaf_der]
        except socket.gaierror as exc:
            raise TLSRemoteLookupError(f"Could not resolve {connect_host}. Check the hostname or IP address.") from exc
        except (TimeoutError, socket.timeout) as exc:
            raise TLSRemoteLookupError(f"Timed out connecting to {connect_host}:{port} for TLS inspection. Check the address, port, and firewall.", status_code=504) from exc
        except ConnectionRefusedError as exc:
            raise TLSRemoteLookupError(f"Connection refused by {connect_host}:{port}. Check that HTTPS is listening on that port.") from exc
        except ssl.SSLError as exc:
            raise TLSRemoteLookupError(f"TLS handshake failed with {connect_host}:{port}. Check that the port serves HTTPS (TLS 1.2 or newer).") from exc
        except OSError as exc:
            raise TLSRemoteLookupError(f"Could not reach {connect_host}:{port} for TLS inspection. Check the address, port, and network.") from exc

        if not chain_der:
            raise ValueError("The remote host did not present a TLS certificate chain.")

        certificates = [x509.load_der_x509_certificate(der_bytes) for der_bytes in chain_der]
        pem_chain = "".join(ssl.DER_cert_to_PEM_cert(der_bytes) for der_bytes in chain_der)
        return {
            "host": normalized_url,
            "connect_host": connect_host,
            "server_hostname": negotiated_server_name,
            "port": port,
            "certificate_count": len(certificates),
            "leaf": self._serialize_certificate(certificates[0]),
            "chain": [self._serialize_certificate(cert) for cert in certificates],
            "pem_chain": pem_chain,
            "suggested_bundle_name": self._suggest_bundle_name(host=host),
        }

    def import_pem_bundle(
        self,
        pem_text: str,
        *,
        bundle_name: str | None = None,
        system_id: str | None = None,
        host: str | None = None,
        pin_leaf: bool = False,
    ) -> dict[str, Any]:
        certificates = self._parse_pem_certificates(pem_text)
        normalized_name = self._suggest_bundle_name(
            bundle_name=bundle_name,
            system_id=system_id,
            host=host,
        )
        bundle_payload = "".join(
            cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
            for cert in certificates
        )
        # Admin edits are drafts. Never overwrite the active pin (or a
        # copy sharing it) before the operator saves the new trust settings.
        kind = "leaf" if pin_leaf else "ca"
        digest = hashlib.sha256(bundle_payload.encode("ascii")).hexdigest()
        normalized_name = f"{normalized_name}-{kind}-{digest}"
        bundle_path = self.trust_dir / f"{normalized_name}.pem"
        self._write_text_atomic(bundle_path, bundle_payload)
        return {
            "bundle_name": normalized_name,
            "bundle_path": str(bundle_path),
            "certificate_count": len(certificates),
            "subjects": [cert.subject.rfc4514_string() for cert in certificates],
        }

    def _load_existing_pin_certificates(self, bundle_path: str | None) -> list[x509.Certificate]:
        path = str(bundle_path or "").strip()
        if not path:
            raise ValueError("Add requires an existing pinned certificate file.")
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(fd, "rb") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raise ValueError("The existing TLS pin must be a regular file.")
                pem = handle.read(_MAX_LEAF_PEM_BYTES + 1)
        except OSError as exc:
            raise ValueError("The existing TLS pin file could not be read.") from exc
        count = pem.count(b"-----BEGIN CERTIFICATE-----")
        if len(pem) > _MAX_LEAF_PEM_BYTES or not 1 <= count <= 4:
            raise ValueError("The existing TLS pin must contain 1 to 4 PEM certificates (maximum 128 KiB).")
        try:
            loaded = x509.load_pem_x509_certificates(pem)
        except ValueError as exc:
            raise ValueError("Invalid certificate in the existing TLS pin file.") from exc
        if len(loaded) != count:
            raise ValueError("Invalid certificate in the existing TLS pin file.")
        unique: list[x509.Certificate] = []
        seen: set[bytes] = set()
        for cert in loaded:
            der = cert.public_bytes(serialization.Encoding.DER)
            if der not in seen:
                seen.add(der)
                unique.append(cert)
        return unique

    def trust_remote_certificate(
        self,
        host: str,
        *,
        timeout_seconds: int = 10,
        bundle_name: str | None = None,
        system_id: str | None = None,
        tls_server_name: str | None = None,
        expected_fingerprint: str | None = None,
        mode: str = "replace",
        existing_bundle_path: str | None = None,
    ) -> dict[str, Any]:
        if mode not in {"replace", "add"}:
            raise ValueError("TLS trust mode must be replace or add.")
        inspection = self.inspect_remote_certificate(
            host,
            timeout_seconds=timeout_seconds,
            tls_server_name=tls_server_name,
        )
        # #954: pinning a leaf outside its validity window cannot pass
        # verification, so refuse before writing it to the trust store.
        validity_problem = self.leaf_validity_problem(inspection.get("leaf"))
        if validity_problem:
            raise ValueError(validity_problem)
        if expected_fingerprint and inspection["leaf"]["sha256_fingerprint"] != expected_fingerprint:
            raise ValueError(TlsLeafChanged().verify_message)
        leaf = self._parse_pem_certificates(inspection["pem_chain"])[0]
        if mode == "add":
            existing = self._load_existing_pin_certificates(existing_bundle_path)
            leaf_der = leaf.public_bytes(serialization.Encoding.DER)
            existing_ders = {cert.public_bytes(serialization.Encoding.DER) for cert in existing}
            if leaf_der in existing_ders:
                certs = existing
                added = False
            elif len(existing) >= 4:
                raise ValueError("The pin file already holds the maximum of 4 certificates. Use Replace saved certificate instead.")
            else:
                certs = [*existing, leaf]
                added = True
            pem_payload = "".join(
                cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
                for cert in certs
            )
            if len(pem_payload.encode("ascii")) > _MAX_LEAF_PEM_BYTES:
                raise ValueError("The combined TLS pin file would exceed the 128 KiB limit. Use Replace saved certificate instead.")
        else:
            pem_payload = leaf.public_bytes(serialization.Encoding.PEM).decode("ascii")
            added = False
        imported = self.import_pem_bundle(
            pem_payload,
            pin_leaf=True,
            bundle_name=bundle_name,
            system_id=system_id,
            host=host,
        )
        validation = self.validate_bundle_for_host(
            host,
            imported["bundle_path"],
            tls_pin_leaf=True,
            timeout_seconds=timeout_seconds,
            tls_server_name=tls_server_name,
        )
        return {
            **imported,
            "tls_pin_leaf": True,
            "mode": mode,
            "added": added,
            "inspection": inspection,
            "validation": validation,
        }

    def validate_bundle_for_host(
        self,
        host: str,
        bundle_path: str,
        *,
        tls_pin_leaf: bool = False,
        timeout_seconds: int = 10,
        tls_server_name: str | None = None,
    ) -> dict[str, Any]:
        normalized_url, connect_host, port = self._normalize_target(host)
        bundle_file = Path(str(bundle_path or "").strip())
        if not bundle_file.exists():
            raise ValueError("The saved TLS bundle could not be found for validation.")

        config = TrueNASConfig(
            host=normalized_url,
            verify_ssl=True,
            tls_ca_bundle_path=str(bundle_file),
            tls_pin_leaf=tls_pin_leaf,
            tls_server_name=tls_server_name,
        )
        server_hostname = resolve_tls_server_name(config) or connect_host
        try:
            context = build_tls_client_context(
                config
            )
        except TlsTrustConfigurationError as exc:
            return {
                "validated": False,
                "host": normalized_url,
                "connect_host": connect_host,
                "server_hostname": server_hostname,
                "port": port,
                "bundle_path": str(bundle_file),
                "detail": str(exc),
            }
        if context is None:
            raise ValueError("TLS validation only supports HTTPS targets.")

        try:
            with socket.create_connection((connect_host, port), timeout=timeout_seconds) as raw_socket:
                with context.wrap_socket(raw_socket, server_hostname=server_hostname):
                    pass
        except ssl.SSLError as exc:
            mismatch_context = (
                f" while connecting to {connect_host} and verifying the certificate as {server_hostname}"
                if server_hostname != connect_host
                else ""
            )
            return {
                "validated": False,
                "host": normalized_url,
                "connect_host": connect_host,
                "server_hostname": server_hostname,
                "port": port,
                "bundle_path": str(bundle_file),
                "detail": f"TLS verification failed with the saved bundle{mismatch_context}: {exc}",
            }
        except OSError as exc:
            return {
                "validated": False,
                "host": normalized_url,
                "connect_host": connect_host,
                "server_hostname": server_hostname,
                "port": port,
                "bundle_path": str(bundle_file),
                "detail": f"Unable to reach the host for TLS validation: {exc}",
            }

        return {
            "validated": True,
            "host": normalized_url,
            "connect_host": connect_host,
            "server_hostname": server_hostname,
            "port": port,
            "bundle_path": str(bundle_file),
            "detail": (
                f"Verified TLS certificate checks for {normalized_url} while verifying the certificate as {server_hostname} using {bundle_file}."
                if server_hostname != connect_host
                else f"Verified TLS certificate checks for {normalized_url} using {bundle_file}."
            ),
        }

    @staticmethod
    def leaf_validity_problem(leaf: dict[str, Any] | None) -> str | None:
        """Return why a serialized leaf cannot be pinned, or None when it is in date."""
        if not isinstance(leaf, dict):
            return None
        if leaf.get("expired"):
            expired_on = TLSTrustStoreService._format_validity_date(leaf.get("not_valid_after"))
            return (
                f"This certificate expired on {expired_on}. Pinning it won't work. "
                "Renew it on the server, then trust the new one."
            )
        if leaf.get("not_yet_valid"):
            valid_from = TLSTrustStoreService._format_validity_date(leaf.get("not_valid_before"))
            return (
                f"This certificate is not valid until {valid_from}. Pinning it won't work yet. "
                "Check the server's clock or certificate dates, then trust it again."
            )
        return None

    @staticmethod
    def _format_validity_date(value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            return "an unknown date"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return text
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    @staticmethod
    def _normalize_target(host: str) -> tuple[str, str, int]:
        raw_value = str(host or "").strip()
        if not raw_value:
            raise ValueError("A TLS host is required.")

        if "://" not in raw_value:
            raw_value = f"https://{raw_value}"
        parsed = urlsplit(raw_value)
        if parsed.scheme.lower() != "https":
            raise ValueError(
                f"This address starts with {parsed.scheme}://. Change it to https:// to check or pin its certificate."
            )
        if not parsed.hostname:
            raise ValueError("A valid HTTPS host is required for TLS inspection.")

        normalized_url = urlunsplit(
            ("https", parsed.netloc, parsed.path or "", parsed.query, parsed.fragment)
        )
        return normalized_url, parsed.hostname, parsed.port or 443

    @staticmethod
    def _serialize_certificate(certificate: x509.Certificate) -> dict[str, Any]:
        san_dns: list[str] = []
        san_ip: list[str] = []
        try:
            san_extension = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName)
            san_dns = list(san_extension.value.get_values_for_type(x509.DNSName))
            san_ip = [str(value) for value in san_extension.value.get_values_for_type(x509.IPAddress)]
        except x509.ExtensionNotFound:
            pass

        public_key_bytes = certificate.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        now = datetime.now(timezone.utc)
        return {
            "subject": certificate.subject.rfc4514_string(),
            "issuer": certificate.issuer.rfc4514_string(),
            "serial_number": format(certificate.serial_number, "X"),
            "not_valid_before": certificate.not_valid_before_utc.isoformat(),
            "not_valid_after": certificate.not_valid_after_utc.isoformat(),
            "expired": now > certificate.not_valid_after_utc,
            "not_yet_valid": now < certificate.not_valid_before_utc,
            "is_ca": TLSTrustStoreService._certificate_is_ca(certificate),
            "sha256_fingerprint": TLSTrustStoreService._format_digest(certificate.fingerprint(hashes.SHA256())),
            "sha1_fingerprint": TLSTrustStoreService._format_digest(certificate.fingerprint(hashes.SHA1())),
            "spki_sha256": hashlib.sha256(public_key_bytes).hexdigest().upper(),
            "san_dns": san_dns,
            "san_ip": san_ip,
        }

    @staticmethod
    def _certificate_is_ca(certificate: x509.Certificate) -> bool:
        try:
            return bool(
                certificate.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
            )
        except x509.ExtensionNotFound:
            return False

    @staticmethod
    def _format_digest(digest: bytes) -> str:
        hex_text = digest.hex().upper()
        return ":".join(hex_text[index : index + 2] for index in range(0, len(hex_text), 2))

    @staticmethod
    def _parse_pem_certificates(pem_text: str) -> list[x509.Certificate]:
        matches = PEM_CERT_PATTERN.findall(str(pem_text or ""))
        if not matches:
            raise ValueError("No PEM certificates were found in the uploaded bundle.")
        certificates: list[x509.Certificate] = []
        for pem_block in matches:
            try:
                certificates.append(x509.load_pem_x509_certificate(pem_block.encode("utf-8")))
            except ValueError as exc:
                raise ValueError("The uploaded certificate bundle was not valid PEM.") from exc
        return certificates

    @staticmethod
    def _suggest_bundle_name(
        *,
        bundle_name: str | None = None,
        system_id: str | None = None,
        host: str | None = None,
    ) -> str:
        for candidate in (bundle_name, system_id, host):
            cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(candidate or "").strip()).strip(".-_")
            if cleaned:
                return cleaned[:128].lower()
        return "trusted-remote"

    def _write_text_atomic(self, path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # #737: each write stages into its own exclusively created file, so a
        # concurrent import of the same bundle can neither truncate this
        # operation's bytes nor publish them as its own. Mode 0o666 keeps the
        # previous umask-derived mode for this public CA material.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0)
        while True:
            temp_path = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
            try:
                descriptor = os.open(temp_path, flags, 0o666)
            except FileExistsError:
                continue
            break
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(content.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise
