from __future__ import annotations

import hashlib
import http.client
import io
import os
import ssl
import stat
import threading
import urllib.error
import urllib.request
from functools import lru_cache
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding

from app.config import TrueNASConfig

_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}
CROSS_ORIGIN_REDIRECT_REASON = "redirect to a different origin was refused"
_TLS_CONTEXT_CACHE: dict[tuple[bool, str | None, tuple[int, int, int, int] | None], ssl.SSLContext] = {}
_TLS_CONTEXT_CACHE_LOCK = threading.Lock()
_TLS_CONTEXT_CACHE_MAX = 32
_MAX_LEAF_PEM_BYTES = 128 * 1024


def _url_origin(url: str) -> tuple[str, str, int | None] | None:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").lower()
    if not scheme or not hostname:
        return None
    return scheme, hostname, port if port is not None else _DEFAULT_PORTS.get(scheme)


def redirect_keeps_origin(source_url: str, target_url: str) -> bool:
    """Whether a redirect keeps the request's host and does not weaken its transport.

    The scheme, host and port must match. The one exception is an HTTP to
    HTTPS upgrade on the same host and the default HTTPS port.
    """
    source = _url_origin(source_url)
    target = _url_origin(target_url)
    if source is None or target is None or source[1] != target[1]:
        return False
    if source == target:
        return True
    return source[0] == "http" and target[0] == "https" and target[2] == _DEFAULT_PORTS["https"]


class SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only when it keeps the origin and transport (#737).

    The stock handler copies request headers, including `Authorization`, to
    whatever `Location` names, so an endpoint could forward configured
    credentials to another host or downgrade them from HTTPS to HTTP.
    """

    def _refuse_redirect(self, req, fp, code, headers):
        if fp is not None:
            fp.close()
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            CROSS_ORIGIN_REDIRECT_REASON,
            headers,
            io.BytesIO(b""),
        )

    def http_error_302(self, req, fp, code, msg, headers):  # type: ignore[override]
        location = headers["location"] if "location" in headers else headers.get("uri")
        if location is not None:
            try:
                urlsplit(location)
            except ValueError:
                self._refuse_redirect(req, fp, code, headers)
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if not redirect_keeps_origin(req.full_url, newurl):
            self._refuse_redirect(req, fp, code, headers)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def normalize_tls_target(host: str) -> str:
    if "://" not in host:
        return f"https://{host}"
    return host


def host_uses_tls(host: str) -> bool:
    if "://" not in host:
        return True
    return urlsplit(host).scheme.lower() != "http"


def resolve_tls_server_name(config: TrueNASConfig) -> str | None:
    if not host_uses_tls(config.host):
        return None

    override = str(config.tls_server_name or "").strip()
    if override:
        return override

    parsed = urlsplit(normalize_tls_target(config.host))
    return parsed.hostname


def tls_checks_hostname(config: TrueNASConfig) -> bool:
    """Whether `build_tls_client_context(config)` checks the server's host name."""
    return host_uses_tls(config.host) and bool(config.verify_ssl)


def presented_tls_server_name(
    request_url: str, server_hostname: str | None, *, check_hostname: bool,
) -> str | None:
    """The TLS server name `urlopen_with_tls_config` presents for `request_url`.

    A server-name override that differs from the request host is sent only
    while the context checks host names; otherwise the request host is sent,
    as the standard HTTPS handler does. (A proxy tunnel is ambient deployment
    configuration and is not modelled here.)
    """
    request_host = urlsplit(request_url).hostname
    override = str(server_hostname or "").strip()
    if (
        not override
        or not check_hostname
        or (request_host is not None and override.lower() == request_host.lower())
    ):
        return request_host
    return override


class TlsTrustConfigurationError(RuntimeError):
    """The configured CA bundle cannot be used, so nothing can be verified.

    #537: this used to surface as a bare `OSError` (ENOENT for a missing
    bundle), which callers that also handle storage failures reported as an
    unusable application data directory, sending the operator to the wrong
    path. It is deliberately not an `OSError`.
    """

    def __init__(self, bundle_path: str, cause: BaseException) -> None:
        self.bundle_path = bundle_path
        super().__init__(
            f"The configured TLS CA bundle {bundle_path} could not be loaded: {cause}"
        )


def certificate_verification_failure_reason(exc: BaseException) -> str | None:
    """Return the verifier's reason when `exc` was caused by a failed certificate check.

    #954: the inventory reported an expired or mismatched certificate as an
    unreachable API. The SSL error can sit directly on the exception, in its
    `__cause__`/`__context__` chain, or in a `URLError.reason`.
    """
    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, TlsLeafChanged):
            return current.verify_message
        if isinstance(current, ssl.SSLCertVerificationError):
            reason = " ".join(str(getattr(current, "verify_message", None) or "").split())
            return reason[:200] or "the certificate could not be verified"
        for linked in (getattr(current, "reason", None), current.__cause__, current.__context__):
            if isinstance(linked, BaseException):
                pending.append(linked)
    return None


class TlsLeafChanged(ssl.SSLCertVerificationError):
    def __init__(self, presented: bytes | None = None) -> None:
        self.fingerprint = hashlib.sha256(presented).digest().hex(":").upper() if presented else None
        detail = (f"presented SHA-256: {self.fingerprint}" if self.fingerprint
                  else "use Show certificate in Admin to see the new SHA-256 fingerprint")
        self.verify_message = (
            f"certificate changed; {detail}. Compare the new fingerprint on the box itself. "
            "If it matches, in Admin choose Replace saved certificate, or Add for other controller for an HA pair, "
            "or rerun the installer."
        )
        super().__init__(1, self.verify_message)


def _verify_pinned_handshake(handshake, *args) -> None:
    try:
        handshake(*args)
    except ssl.SSLCertVerificationError as exc:
        # Each accepted leaf is itself a trust anchor. An untrusted chain
        # means another certificate, but OpenSSL withholds it on failure.
        if getattr(exc, "verify_code", None) in {18, 19, 20, 21}:
            raise TlsLeafChanged() from exc
        raise


@lru_cache(maxsize=_TLS_CONTEXT_CACHE_MAX)
def _pinned_context(leaves: tuple[bytes, ...]) -> ssl.SSLContext:
    # urllib uses SSLSocket, asyncio (WebSockets) uses SSLObject. Check the
    # actual connection after OpenSSL verifies it, before either can send data.
    def check(presented: bytes | None) -> None:
        if not presented:
            raise ssl.SSLCertVerificationError(1, "No TLS leaf certificate was presented.")
        if presented not in leaves:
            raise TlsLeafChanged(presented)

    class PinnedSocket(ssl.SSLSocket):
        def do_handshake(self, block: bool = False) -> None:
            _verify_pinned_handshake(super().do_handshake, block)
            check(self.getpeercert(binary_form=True))

    class PinnedObject(ssl.SSLObject):
        def do_handshake(self) -> None:
            _verify_pinned_handshake(super().do_handshake)
            check(self.getpeercert(binary_form=True))

    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    for leaf in leaves:
        context.load_verify_locations(cadata=leaf)
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    context.sslsocket_class = PinnedSocket
    context.sslobject_class = PinnedObject
    return context


def build_tls_client_context(config: TrueNASConfig) -> ssl.SSLContext | None:
    if not host_uses_tls(config.host):
        return None

    if config.tls_pin_leaf:
        # Read once for both trust and comparison. A replacement, even with
        # identical file metadata, must not reuse the previous pin or a CA context.
        path = config.tls_ca_bundle_path or ""
        try:
            with open(path, "rb", opener=lambda name, flags: os.open(name, flags | getattr(os, "O_NONBLOCK", 0))) as f:
                if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                    raise ValueError("The TLS pin must be a regular file.")
                pem = f.read(_MAX_LEAF_PEM_BYTES + 1)
            count = pem.count(b"-----BEGIN CERTIFICATE-----")
            if len(pem) > _MAX_LEAF_PEM_BYTES or not 1 <= count <= 4:
                raise ValueError("The TLS pin must contain 1 to 4 PEM certificates (maximum 128 KiB).")
            leaves = x509.load_pem_x509_certificates(pem)
            if len(leaves) != count:
                raise ValueError("Invalid certificate in the TLS pin file.")
            return _pinned_context(tuple(cert.public_bytes(Encoding.DER) for cert in leaves))
        except (OSError, ValueError) as exc:
            raise TlsTrustConfigurationError(path, exc) from exc

    checks_hostname = tls_checks_hostname(config)
    ca_bundle = config.tls_ca_bundle_path if checks_hostname else None
    cache_key: tuple[bool, str | None, tuple[int, int, int, int] | None] | None = (checks_hostname, None, None)
    if ca_bundle:
        try:
            st = os.stat(ca_bundle)
        except OSError:
            cache_key = None
        else:
            cache_key = (checks_hostname, ca_bundle, (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size))
    if cache_key is not None:
        with _TLS_CONTEXT_CACHE_LOCK:
            cached = _TLS_CONTEXT_CACHE.get(cache_key)
            if cached is not None:
                return cached

    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if checks_hostname:
        if ca_bundle:
            try:
                context.load_verify_locations(cafile=ca_bundle)
            except OSError as exc:
                # Includes ssl.SSLError for a malformed bundle. Verification
                # was asked for, so this fails rather than falling back.
                raise TlsTrustConfigurationError(ca_bundle, exc) from exc
            if hasattr(ssl, "VERIFY_X509_PARTIAL_CHAIN"):
                context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    else:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE

    if cache_key is not None:
        with _TLS_CONTEXT_CACHE_LOCK:
            if len(_TLS_CONTEXT_CACHE) >= _TLS_CONTEXT_CACHE_MAX:
                _TLS_CONTEXT_CACHE.clear()
            _TLS_CONTEXT_CACHE[cache_key] = context
    return context


class HostnameOverrideHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, *args, server_hostname: str | None = None, **kwargs) -> None:
        super().__init__(host, *args, **kwargs)
        self._server_hostname_override = server_hostname

    def connect(self) -> None:
        http.client.HTTPConnection.connect(self)

        if self._tunnel_host:
            server_hostname = self._tunnel_host
        else:
            server_hostname = self._server_hostname_override or self.host

        self.sock = self._context.wrap_socket(self.sock, server_hostname=server_hostname)


class _HostnameOverrideHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(
        self,
        *,
        context: ssl.SSLContext | None = None,
        check_hostname: bool | None = None,
        server_hostname: str | None = None,
    ) -> None:
        super().__init__(context=context, check_hostname=check_hostname)
        self._server_hostname = server_hostname

    def https_open(self, req):  # type: ignore[override]
        return self.do_open(
            lambda host, **kwargs: HostnameOverrideHTTPSConnection(
                host,
                server_hostname=self._server_hostname,
                **kwargs,
            ),
            req,
            context=self._context,
        )


def urlopen_with_tls_config(
    request: urllib.request.Request,
    *,
    timeout: float,
    context: ssl.SSLContext | None,
    server_hostname: str | None = None,
):
    request_host = urlsplit(request.full_url).hostname
    presented = presented_tls_server_name(
        request.full_url,
        server_hostname,
        check_hostname=bool(context is not None and context.check_hostname),
    )

    if context is None or presented == request_host:
        https_handler: urllib.request.HTTPSHandler = urllib.request.HTTPSHandler(context=context)
    else:
        https_handler = _HostnameOverrideHTTPSHandler(
            context=context,
            check_hostname=context.check_hostname,
            server_hostname=presented,
        )

    # Credential-carrying requests follow same-origin redirects only (#737).
    opener = urllib.request.build_opener(https_handler, SameOriginRedirectHandler())
    return opener.open(request, timeout=timeout)
