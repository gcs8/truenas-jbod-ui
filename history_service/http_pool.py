from __future__ import annotations

import contextlib
import http.client
import io
import json
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.response
from collections import deque
from dataclasses import dataclass
from typing import Any

from history_service.diagnostics import HistorySourceError
from history_service.operation_bounds import MAX_RESPONSE_BYTES

DEFAULT_MAX_CONNECTIONS_PER_ORIGIN = 8
DEFAULT_IDLE_TIMEOUT_SECONDS = 15.0
DEFAULT_MAX_RESPONSE_BYTES = MAX_RESPONSE_BYTES
DEFAULT_MAX_REDIRECTS = 10
_READ_CHUNK_BYTES = 65536
_STALE_REUSED_CONNECTION_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    ConnectionResetError,
    BrokenPipeError,
    ConnectionAbortedError,
)
_IDEMPOTENT_RETRY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_CROSS_ORIGIN_STRIP_HEADERS = frozenset({"authorization", "cookie"})
_BODY_STRIP_HEADERS = frozenset({"content-length", "content-type"})
_STDLIB_URLOPEN = urllib.request.urlopen


class _ResponseTooLargeError(ValueError):
    """Raised when an HTTP response exceeds the configured inbound byte cap."""


class _TruncatedResponseError(ValueError):
    """Raised when a fixed-length HTTP response ends before delivering all declared bytes."""


@dataclass(frozen=True, slots=True)
class _HttpHopResponse:
    status_code: int
    headers: Any
    body: bytes


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Return 3xx responses directly so KeepAliveHttpJsonClient enforces redirect policy."""

    def http_error_302(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
    ) -> Any:
        return fp

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _close_quietly(connection: http.client.HTTPConnection) -> None:
    try:
        connection.close()
    except Exception:  # noqa: BLE001 - best-effort socket teardown.
        pass


def _enable_tcp_nodelay(connection: http.client.HTTPConnection) -> None:
    sock = connection.sock
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass


def _authority_for_proxy(parsed: urllib.parse.SplitResult) -> str:
    """Return the exact host[:port] authority form urllib passes to proxy_bypass."""
    return parsed.netloc.rpartition("@")[2]


def _proxy_applies(scheme: str, authority: str) -> bool:
    proxies = urllib.request.getproxies()
    if not proxies.get(scheme):
        return False
    try:
        return not urllib.request.proxy_bypass(authority)
    except Exception:  # noqa: BLE001 - fall back conservatively when proxy bypass lookup fails.
        return True


def _get_header(headers: Any, name: str) -> str | None:
    if headers is None or not hasattr(headers, "get"):
        return None
    value = headers.get(name)
    if isinstance(value, str):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    lower_name = name.lower()
    if hasattr(headers, "items"):
        try:
            for key, item_value in headers.items():
                if isinstance(key, str) and key.lower() == lower_name:
                    if isinstance(item_value, str):
                        return item_value
                    if isinstance(item_value, int) and not isinstance(item_value, bool):
                        return str(item_value)
        except TypeError:
            pass
    return None


def _expected_fixed_content_length(
    headers: Any,
    *,
    method: str,
    status_code: int | None,
) -> int | None:
    if method.upper() == "HEAD":
        return None
    if status_code is not None and (status_code in {204, 304} or 100 <= status_code < 200):
        return None
    if headers is None:
        return None
    transfer_encoding = _get_header(headers, "Transfer-Encoding")
    if transfer_encoding and "chunked" in transfer_encoding.lower():
        return None
    content_encoding = _get_header(headers, "Content-Encoding")
    if content_encoding and content_encoding.strip().lower() not in {"", "identity"}:
        return None
    raw_length = _get_header(headers, "Content-Length")
    if raw_length is None:
        return None
    try:
        declared = int(raw_length.strip())
    except ValueError:
        return None
    return declared if declared >= 0 else None


def _check_content_length(headers: Any, *, max_bytes: int, method: str, url: str) -> None:
    raw_length = _get_header(headers, "Content-Length")
    if raw_length is None:
        return
    try:
        declared = int(raw_length.strip())
    except ValueError:
        return
    if declared > max_bytes:
        raise _ResponseTooLargeError(
            f"{method} {url} declared Content-Length {declared} exceeding limit of {max_bytes} bytes"
        )


def _read_bounded_body(
    reader: Any,
    *,
    max_bytes: int,
    method: str,
    url: str,
    headers: Any = None,
    status_code: int | None = None,
) -> bytes:
    limit = max(1, int(max_bytes))
    http_response = reader if isinstance(reader, http.client.HTTPResponse) else getattr(reader, "fp", None)
    if not isinstance(http_response, http.client.HTTPResponse):
        http_response = None
    expected_http_length = http_response.length if http_response is not None else None
    effective_headers = (
        headers
        if headers is not None
        else (http_response.headers if http_response is not None else getattr(reader, "headers", None))
    )
    expected_header_length = (
        None
        if http_response is not None
        else _expected_fixed_content_length(
            effective_headers,
            method=method,
            status_code=status_code,
        )
    )
    if not isinstance(reader, (io.IOBase, urllib.response.addbase)):
        chunk = reader.read(limit + 1)
        if not chunk:
            body = b""
        else:
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", errors="replace")
            if len(chunk) > limit:
                raise _ResponseTooLargeError(
                    f"{method} {url} response exceeded limit of {limit} bytes"
                )
            body = chunk
    else:
        chunks: list[bytes] = []
        total = 0
        while True:
            remaining = (limit + 1) - total
            chunk = reader.read(min(_READ_CHUNK_BYTES, remaining))
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", errors="replace")
            total += len(chunk)
            if total > limit:
                raise _ResponseTooLargeError(
                    f"{method} {url} response exceeded limit of {limit} bytes"
                )
            chunks.append(chunk)
        body = b"".join(chunks)

    if http_response is not None:
        if (http_response.length is not None and http_response.length > 0) or (
            expected_http_length is not None and len(body) != expected_http_length
        ):
            raise _TruncatedResponseError(
                f"{method} {url} response truncated: read {len(body)} of {expected_http_length} declared bytes"
            )
    elif expected_header_length is not None and len(body) != expected_header_length:
        raise _TruncatedResponseError(
            f"{method} {url} response truncated: read {len(body)} of {expected_header_length} declared bytes"
        )
    return body


def _decode_and_validate_json_payload(raw_body: bytes, *, method: str, url: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HistorySourceError.bad_payload(f"{method} {url} returned invalid JSON: {exc}") from exc
    if isinstance(payload, dict) and payload.get("ok") is False:
        raise HistorySourceError.error_reply(
            str(payload.get("detail") or f"{method} {url} returned an application error.")
        )
    if not isinstance(payload, dict):
        raise HistorySourceError.bad_payload(f"{method} {url} returned a non-object JSON payload.")
    return payload


def _build_rejected_error(
    *,
    method: str,
    url: str,
    path: str,
    params: dict[str, Any],
    status_code: int,
    detail: str,
    retry_after: str | None,
) -> HistorySourceError:
    failure = HistorySourceError.rejected(
        f"{method} {url} failed with HTTP {status_code}: {detail}",
        status_code=status_code,
        retry_after=retry_after if method == "GET" and path == "/api/inventory" else None,
    )
    if method == "GET" and path == "/api/inventory" and not (params.get("system_id") or params.get("enclosure_id")):
        failure.read_unavailable_registry(detail)
    return failure


def _prepare_redirect(
    *,
    current_url: str,
    current_key: tuple[str, str, int],
    current_method: str,
    current_body: bytes | None,
    current_headers: dict[str, str],
    status_code: int,
    location: str,
) -> tuple[str, str, bytes | None, dict[str, str]]:
    redirect_url = urllib.parse.urljoin(current_url, location)
    redirect_parsed = urllib.parse.urlsplit(redirect_url)
    redirect_scheme = redirect_parsed.scheme.lower()
    if redirect_scheme not in {"http", "https"} or not redirect_parsed.hostname:
        raise HistorySourceError.unreachable(
            f"{current_method} {current_url} redirected to unsupported URL {redirect_url}"
        )
    redirect_port = redirect_parsed.port or (443 if redirect_scheme == "https" else 80)
    redirect_key = (redirect_scheme, redirect_parsed.hostname, redirect_port)

    next_method = current_method
    next_body = current_body
    strip_headers: set[str] = set()
    if status_code in {301, 302, 303} and current_method.upper() not in {"GET", "HEAD"}:
        next_method = "GET"
        next_body = None
        strip_headers.update(_BODY_STRIP_HEADERS)
    if redirect_key != current_key:
        strip_headers.update(_CROSS_ORIGIN_STRIP_HEADERS)
    if strip_headers:
        next_headers = {
            name: value
            for name, value in current_headers.items()
            if name.lower() not in strip_headers
        }
    else:
        next_headers = dict(current_headers)
    return redirect_url, next_method, next_body, next_headers


class KeepAliveHttpJsonClient:
    """Thread-safe stdlib HTTP/1.1 keep-alive connection pool for JSON requests."""

    def __init__(
        self,
        *,
        max_connections_per_origin: int = DEFAULT_MAX_CONNECTIONS_PER_ORIGIN,
        idle_timeout_seconds: float = DEFAULT_IDLE_TIMEOUT_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
    ) -> None:
        self._max_connections_per_origin = max(1, int(max_connections_per_origin))
        self._idle_timeout_seconds = max(0.0, float(idle_timeout_seconds))
        self._max_response_bytes = max(1, int(max_response_bytes))
        self._max_redirects = max(0, int(max_redirects))
        self._lock = threading.Lock()
        self._pools: dict[tuple[str, str, int], deque[tuple[http.client.HTTPConnection, float]]] = {}
        self._ssl_context: ssl.SSLContext | None = None

    def close_all(self) -> None:
        to_close: list[http.client.HTTPConnection] = []
        with self._lock:
            for pool in self._pools.values():
                while pool:
                    conn, _last_used = pool.popleft()
                    to_close.append(conn)
            self._pools.clear()
        for conn in to_close:
            _close_quietly(conn)

    def _get_ssl_context(self) -> ssl.SSLContext:
        with self._lock:
            if self._ssl_context is None:
                self._ssl_context = ssl.create_default_context()
            return self._ssl_context

    def _acquire(
        self,
        key: tuple[str, str, int],
        timeout_seconds: float,
    ) -> tuple[http.client.HTTPConnection, bool]:
        scheme, host, port = key
        now = time.monotonic()
        expired: list[http.client.HTTPConnection] = []
        reused_conn: http.client.HTTPConnection | None = None
        with self._lock:
            pool = self._pools.get(key)
            if pool is not None:
                while pool:
                    conn, last_used = pool.pop()
                    if self._idle_timeout_seconds > 0 and (now - last_used) > self._idle_timeout_seconds:
                        expired.append(conn)
                        continue
                    if conn.sock is None:
                        expired.append(conn)
                        continue
                    reused_conn = conn
                    break
                if not pool:
                    self._pools.pop(key, None)
        for conn in expired:
            _close_quietly(conn)
        if reused_conn is not None:
            reused_conn.timeout = timeout_seconds
            try:
                if reused_conn.sock is not None:
                    reused_conn.sock.settimeout(timeout_seconds)
                return reused_conn, True
            except OSError:
                _close_quietly(reused_conn)
        if scheme == "https":
            conn = http.client.HTTPSConnection(
                host,
                port,
                timeout=timeout_seconds,
                context=self._get_ssl_context(),
            )
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout_seconds)
        return conn, False

    def _release(self, key: tuple[str, str, int], conn: http.client.HTTPConnection) -> None:
        if conn.sock is None:
            _close_quietly(conn)
            return
        evicted: http.client.HTTPConnection | None = None
        now = time.monotonic()
        with self._lock:
            pool = self._pools.setdefault(key, deque())
            if len(pool) >= self._max_connections_per_origin:
                evicted, _ = pool.popleft()
            pool.append((conn, now))
        if evicted is not None:
            _close_quietly(evicted)

    @staticmethod
    def _urlopen_patched() -> bool:
        return urllib.request.urlopen is not _STDLIB_URLOPEN

    def fetch_json(
        self,
        *,
        url: str,
        path: str,
        params: dict[str, Any],
        method: str,
        body: bytes | None,
        headers: dict[str, str],
        timeout_seconds: int | float,
    ) -> dict[str, Any]:
        current_url = url
        current_method = method
        current_body = body
        current_headers = dict(headers)

        for redirect_hop in range(self._max_redirects + 1):
            parsed = urllib.parse.urlsplit(current_url)
            scheme = parsed.scheme.lower()
            host = parsed.hostname
            authority = _authority_for_proxy(parsed)
            port = parsed.port or (443 if scheme == "https" else (80 if scheme == "http" else 0))
            key = (scheme, host or "", port)
            if (
                self._urlopen_patched()
                or scheme not in {"http", "https"}
                or not host
                or parsed.username is not None
                or parsed.password is not None
                or _proxy_applies(scheme, authority)
            ):
                hop = self._fetch_via_urlopen(
                    url=current_url,
                    path=path,
                    params=params,
                    method=current_method,
                    body=current_body,
                    headers=current_headers,
                    timeout_seconds=timeout_seconds,
                    max_response_bytes=self._max_response_bytes,
                )
                if isinstance(hop, dict):
                    return hop
                status_code = hop.status_code
                response_headers = hop.headers
                raw_body = hop.body
            else:
                request_target = parsed.path or "/"
                if parsed.query:
                    request_target = f"{request_target}?{parsed.query}"
                send_headers = dict(current_headers)
                lower_keys = {header_name.lower() for header_name in send_headers}
                if "connection" not in lower_keys:
                    send_headers["Connection"] = "keep-alive"
                if "accept" not in lower_keys:
                    send_headers["Accept"] = "application/json"
                if current_body is not None and "content-length" not in lower_keys:
                    send_headers["Content-Length"] = str(len(current_body))

                can_retry_stale = current_method.upper() in _IDEMPOTENT_RETRY_METHODS
                max_attempts = 2 if can_retry_stale else 1
                raw_body = b""
                status_code = 0
                response_headers = None
                for attempt in range(max_attempts):
                    conn, reused = self._acquire(key, timeout_seconds)
                    reusable = False
                    try:
                        if not reused and conn.sock is None:
                            conn.connect()
                            _enable_tcp_nodelay(conn)
                        conn.request(current_method, request_target, body=current_body, headers=send_headers)
                        with contextlib.closing(conn.getresponse()) as response:
                            status_code = response.status
                            response_headers = response.headers
                            _check_content_length(
                                response_headers,
                                max_bytes=self._max_response_bytes,
                                method=current_method,
                                url=current_url,
                            )
                            raw_body = _read_bounded_body(
                                response,
                                max_bytes=self._max_response_bytes,
                                method=current_method,
                                url=current_url,
                                headers=response_headers,
                                status_code=status_code,
                            )
                            reusable = (
                                not response.will_close
                                and response.version >= 11
                                and conn.sock is not None
                                and (response.length is None or response.length == 0)
                            )
                    except (_ResponseTooLargeError, _TruncatedResponseError) as exc:
                        _close_quietly(conn)
                        raise HistorySourceError.bad_payload(str(exc)) from exc
                    except _STALE_REUSED_CONNECTION_ERRORS as exc:
                        _close_quietly(conn)
                        if reused and can_retry_stale and attempt == 0:
                            continue
                        raise HistorySourceError.unreachable(
                            f"{current_method} {current_url} failed: {exc}"
                        ) from exc
                    except TimeoutError as exc:
                        _close_quietly(conn)
                        raise HistorySourceError.timeout(
                            f"{current_method} {current_url} timed out after {timeout_seconds}s",
                            timeout_seconds=timeout_seconds,
                        ) from exc
                    except (OSError, http.client.HTTPException) as exc:
                        _close_quietly(conn)
                        raise HistorySourceError.unreachable(
                            f"{current_method} {current_url} failed: {exc}"
                        ) from exc

                    if reusable:
                        self._release(key, conn)
                    else:
                        _close_quietly(conn)
                    break
                else:
                    raise HistorySourceError.unreachable(
                        f"{current_method} {current_url} failed: exhausted connection retry"
                    )

            location = _get_header(response_headers, "Location")
            if status_code in _REDIRECT_STATUS_CODES and location:
                if redirect_hop >= self._max_redirects:
                    raise HistorySourceError.unreachable(
                        f"{current_method} {current_url} exceeded maximum redirects ({self._max_redirects})"
                    )
                current_url, current_method, current_body, current_headers = _prepare_redirect(
                    current_url=current_url,
                    current_key=key,
                    current_method=current_method,
                    current_body=current_body,
                    current_headers=current_headers,
                    status_code=status_code,
                    location=location,
                )
                continue

            if status_code < 200 or status_code >= 300:
                detail = raw_body.decode("utf-8", errors="replace")
                raise _build_rejected_error(
                    method=current_method,
                    url=current_url,
                    path=path,
                    params=params,
                    status_code=status_code,
                    detail=detail,
                    retry_after=_get_header(response_headers, "Retry-After"),
                )
            return _decode_and_validate_json_payload(raw_body, method=current_method, url=current_url)

        raise HistorySourceError.unreachable(
            f"{current_method} {current_url} exceeded maximum redirects ({self._max_redirects})"
        )

    @classmethod
    def _fetch_via_urlopen(
        cls,
        *,
        url: str,
        path: str,
        params: dict[str, Any],
        method: str,
        body: bytes | None,
        headers: dict[str, str],
        timeout_seconds: int | float,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> _HttpHopResponse:
        request = urllib.request.Request(
            url,
            data=body,
            method=method,
            headers=headers,
        )
        try:
            if cls._urlopen_patched():
                response_ctx = urllib.request.urlopen(request, timeout=timeout_seconds)
            else:
                opener = urllib.request.build_opener(_NoRedirectHandler())
                response_ctx = opener.open(request, timeout=timeout_seconds)
            with response_ctx as response:
                raw_status = getattr(response, "status", None)
                if not isinstance(raw_status, int) or isinstance(raw_status, bool):
                    raw_status = getattr(response, "code", None)
                status_code = raw_status if isinstance(raw_status, int) and not isinstance(raw_status, bool) else 200
                response_headers = getattr(response, "headers", None)
                _check_content_length(
                    response_headers,
                    max_bytes=max_response_bytes,
                    method=method,
                    url=url,
                )
                raw_body = _read_bounded_body(
                    response,
                    max_bytes=max_response_bytes,
                    method=method,
                    url=url,
                    headers=response_headers,
                    status_code=status_code,
                )
                return _HttpHopResponse(
                    status_code=status_code,
                    headers=response_headers,
                    body=raw_body,
                )
        except (_ResponseTooLargeError, _TruncatedResponseError) as exc:
            raise HistorySourceError.bad_payload(str(exc)) from exc
        except urllib.error.HTTPError as exc:
            try:
                _check_content_length(
                    exc.headers,
                    max_bytes=max_response_bytes,
                    method=method,
                    url=url,
                )
                raw_error = _read_bounded_body(
                    exc,
                    max_bytes=max_response_bytes,
                    method=method,
                    url=url,
                    headers=exc.headers,
                    status_code=exc.code,
                )
            except (_ResponseTooLargeError, _TruncatedResponseError) as payload_exc:
                raise HistorySourceError.bad_payload(str(payload_exc)) from payload_exc
            finally:
                try:
                    exc.close()
                except Exception:  # noqa: BLE001 - best-effort error stream cleanup.
                    pass
            return _HttpHopResponse(
                status_code=int(exc.code),
                headers=exc.headers,
                body=raw_error,
            )
        except urllib.error.URLError as exc:
            raise HistorySourceError.unreachable(f"{method} {url} failed: {exc.reason}") from exc
        except TimeoutError as exc:
            raise HistorySourceError.timeout(
                f"{method} {url} timed out after {timeout_seconds}s",
                timeout_seconds=timeout_seconds,
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise HistorySourceError.unreachable(f"{method} {url} failed: {exc}") from exc
