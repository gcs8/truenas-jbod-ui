from __future__ import annotations

import http.client
import json
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from typing import Any

from history_service.diagnostics import HistorySourceError

DEFAULT_MAX_CONNECTIONS_PER_ORIGIN = 8
DEFAULT_IDLE_TIMEOUT_SECONDS = 15.0
_STALE_REUSED_CONNECTION_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    ConnectionResetError,
    BrokenPipeError,
    ConnectionAbortedError,
)
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_STDLIB_URLOPEN = urllib.request.urlopen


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


def _proxy_applies(scheme: str, host: str) -> bool:
    proxies = urllib.request.getproxies()
    if not proxies.get(scheme):
        return False
    try:
        return not urllib.request.proxy_bypass(host)
    except Exception:  # noqa: BLE001 - fall back conservatively when proxy bypass lookup fails.
        return True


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


class KeepAliveHttpJsonClient:
    """Thread-safe stdlib HTTP/1.1 keep-alive connection pool for JSON requests."""

    def __init__(
        self,
        *,
        max_connections_per_origin: int = DEFAULT_MAX_CONNECTIONS_PER_ORIGIN,
        idle_timeout_seconds: float = DEFAULT_IDLE_TIMEOUT_SECONDS,
    ) -> None:
        self._max_connections_per_origin = max(1, int(max_connections_per_origin))
        self._idle_timeout_seconds = max(0.0, float(idle_timeout_seconds))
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
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        if (
            self._urlopen_patched()
            or scheme not in {"http", "https"}
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or _proxy_applies(scheme, host)
        ):
            return self._fetch_via_urlopen(
                url=url,
                path=path,
                params=params,
                method=method,
                body=body,
                headers=headers,
                timeout_seconds=timeout_seconds,
            )

        port = parsed.port or (443 if scheme == "https" else 80)
        key = (scheme, host, port)
        request_target = parsed.path or "/"
        if parsed.query:
            request_target = f"{request_target}?{parsed.query}"
        send_headers = dict(headers)
        lower_keys = {header_name.lower() for header_name in send_headers}
        if "connection" not in lower_keys:
            send_headers["Connection"] = "keep-alive"
        if "accept" not in lower_keys:
            send_headers["Accept"] = "application/json"
        if body is not None and "content-length" not in lower_keys:
            send_headers["Content-Length"] = str(len(body))

        for attempt in range(2):
            conn, reused = self._acquire(key, timeout_seconds)
            reusable = False
            try:
                if not reused and conn.sock is None:
                    conn.connect()
                    _enable_tcp_nodelay(conn)
                conn.request(method, request_target, body=body, headers=send_headers)
                response = conn.getresponse()
                raw_body = response.read()
                status_code = response.status
                response_headers = response.headers
                reusable = (
                    not response.will_close
                    and response.version >= 11
                    and conn.sock is not None
                )
            except _STALE_REUSED_CONNECTION_ERRORS as exc:
                _close_quietly(conn)
                if reused and attempt == 0:
                    continue
                raise HistorySourceError.unreachable(f"{method} {url} failed: {exc}") from exc
            except TimeoutError as exc:
                _close_quietly(conn)
                raise HistorySourceError.timeout(
                    f"{method} {url} timed out after {timeout_seconds}s",
                    timeout_seconds=timeout_seconds,
                ) from exc
            except (OSError, http.client.HTTPException) as exc:
                _close_quietly(conn)
                raise HistorySourceError.unreachable(f"{method} {url} failed: {exc}") from exc

            if reusable:
                self._release(key, conn)
            else:
                _close_quietly(conn)

            if status_code in _REDIRECT_STATUS_CODES and response_headers.get("Location"):
                return self._fetch_via_urlopen(
                    url=url,
                    path=path,
                    params=params,
                    method=method,
                    body=body,
                    headers=headers,
                    timeout_seconds=timeout_seconds,
                )
            if status_code < 200 or status_code >= 300:
                detail = raw_body.decode("utf-8", errors="replace")
                raise _build_rejected_error(
                    method=method,
                    url=url,
                    path=path,
                    params=params,
                    status_code=status_code,
                    detail=detail,
                    retry_after=response_headers.get("Retry-After"),
                )
            return _decode_and_validate_json_payload(raw_body, method=method, url=url)

        raise HistorySourceError.unreachable(f"{method} {url} failed: exhausted connection retry")

    @staticmethod
    def _fetch_via_urlopen(
        *,
        url: str,
        path: str,
        params: dict[str, Any],
        method: str,
        body: bytes | None,
        headers: dict[str, str],
        timeout_seconds: int | float,
    ) -> dict[str, Any]:
        request = urllib.request.Request(
            url,
            data=body,
            method=method,
            headers=headers,
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise _build_rejected_error(
                method=method,
                url=url,
                path=path,
                params=params,
                status_code=exc.code,
                detail=detail,
                retry_after=exc.headers.get("Retry-After") if exc.headers else None,
            ) from exc
        except urllib.error.URLError as exc:
            raise HistorySourceError.unreachable(f"{method} {url} failed: {exc.reason}") from exc
        except TimeoutError as exc:
            raise HistorySourceError.timeout(
                f"{method} {url} timed out after {timeout_seconds}s",
                timeout_seconds=timeout_seconds,
            ) from exc
        except json.JSONDecodeError as exc:
            raise HistorySourceError.bad_payload(
                f"{method} {url} returned invalid JSON: {exc}"
            ) from exc

        if isinstance(payload, dict) and payload.get("ok") is False:
            raise HistorySourceError.error_reply(
                str(payload.get("detail") or f"{method} {url} returned an application error.")
            )
        if not isinstance(payload, dict):
            raise HistorySourceError.bad_payload(f"{method} {url} returned a non-object JSON payload.")
        return payload
