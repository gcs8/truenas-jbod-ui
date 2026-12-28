from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import threading
import time
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request

from app.config import TrueNASConfig
from app.services.tls_context import (
    TlsLeafChanged,
    build_tls_client_context,
    presented_tls_server_name,
    resolve_tls_server_name,
    tls_checks_hostname,
    urlopen_with_tls_config,
)
from app.services.truenas_ws import (
    LocalServiceError,
    TrueNASAPIError,
    TrueNASRawData,
    bounded_remote_reason,
    classify_remote_failure,
    error_body_read_category,
)

logger = logging.getLogger(__name__)

# Required endpoints must answer without an error payload, but an empty list is a
# valid answer for these: an appliance with no storage pools yet is not an
# unreachable API, and the inventory can render its disks and enclosures without pools.
REQUIRED_ENDPOINTS_ALLOWING_EMPTY_ROWS = frozenset({"storagePoolEnum"})
OPTIONAL_ENDPOINTS = ("storagePoolDeviceEnum", "haGroupEnum", "hwDiskEnum", "hwEnclosureEnum")
SUPPORTED_COLLECTION_KEYS = ("result", "list", "items", "objects", "data")


def build_quantastor_api_base(host: str) -> str:
    if "://" not in host:
        host = f"https://{host}"

    parsed = urlsplit(host)
    path = parsed.path.rstrip("/")
    if not path.endswith("/qstorapi"):
        path = f"{path}/qstorapi" if path else "/qstorapi"
    return urlunsplit((parsed.scheme or "https", parsed.netloc, path, "", ""))


def quantastor_request_destination(config: TrueNASConfig) -> tuple[str, str | None]:
    """The request base `QuantastorRESTClient` sends to and the TLS server name it presents.

    The client builds its requests from this, and so does anything that has
    to know where they go (the persisted-detail binding). The server name is
    `None` for plain HTTP.
    """
    base_url = build_quantastor_api_base(config.host).rstrip("/")
    if not base_url.startswith("https://"):
        return base_url, None
    return base_url, presented_tls_server_name(
        base_url, resolve_tls_server_name(config), check_hostname=tls_checks_hostname(config),
    )


def _log_and_check_retry(endpoint: str, payload: dict[str, Any]) -> bool:
    # Preserve diagnostic phrases, never arbitrary remote words (even a single
    # word could be a hostname, serial, user or credential).
    error = payload.get("RestError", payload.get("error"))
    fields = error if isinstance(error, dict) else payload
    reason = bounded_remote_reason(error if isinstance(error, str) else
                                   fields.get("message") or fields.get("detail") or payload.get("message"))
    phrase = re.match(
        r"(?ai)(?:(?:server|resource|database|system|service|device|grid|request|connection) (?:is )?)?"
        r"(?:busy|overloaded|unavailable|temporarily unavailable|locked|timed out|timeout|refused|failed|"
        r"internal server error|too many requests|authentication failed|access denied|no method with name)(?=$|[ :,;]|\.$)",
        reason or "",
    )
    logger.warning("Quantastor endpoint %s reported: %s", endpoint, phrase[0] if phrase else "API error (redacted)")
    return not re.search(
        r"auth|log[ _-]?(?:in|on)|sign[ _-]?in|password|credential|token|session|permission|denied|forbidden|privilege|"
        r"tls|ssl|certificat|trust|fingerprint|pin mismatch|\b(?:401|403|32601)\b|"
        r"(?:no(?: such)?|unknown|unsupported|invalid|missing)[ _-]*method|method.{0,80}(?:not|unknown|unsupported|invalid)",
        f"{reason} {payload}", re.I,
    )


class QuantastorRESTClient:
    """
    Minimal REST client for Quantastor appliance inventory.

    The first-pass adapter is intentionally small: it only calls the endpoints
    needed to build the shared inventory model used by the UI.
    """

    def __init__(self, config: TrueNASConfig) -> None:
        self.config = config

    async def fetch_all(self) -> TrueNASRawData:
        finished = threading.Event()
        required = (self._fetch_required_list(endpoint, finished)
                    for endpoint in ("storageSystemEnum", "physicalDiskEnum", "storagePoolEnum"))
        try:
            systems, disks, pools, *optional = await asyncio.gather(
                *required, *(asyncio.to_thread(self._fetch_optional_list, endpoint) for endpoint in OPTIONAL_ENDPOINTS),
            )
        finally:
            # A sibling failure stops retries, not first reads still queued in the executor.
            finished.set()
        pool_devices, ha_groups, hw_disks, hw_enclosures = (rows or [] for rows in optional)
        return TrueNASRawData(
            enclosures=systems,
            disks=disks,
            pools=pools,
            disk_temperatures={},
            smart_test_results=[],
            systems=systems,
            pool_devices=pool_devices,
            ha_groups=ha_groups,
            hw_disks=hw_disks,
            hw_enclosures=hw_enclosures,
            failed_requests=tuple(name for name, rows in zip(OPTIONAL_ENDPOINTS, optional) if rows is None),
        )

    async def fetch_network_ports(self) -> list[dict[str, Any]]:
        # Every grid node's ports, with owner UUID and gateway, through any one endpoint.
        return await asyncio.to_thread(self._fetch_optional_list, "targetPortEnum") or []

    async def _fetch_required_list(
        self, endpoint: str, finished: threading.Event | None = None,
    ) -> list[dict[str, Any]]:
        deadline = time.monotonic() + self.config.timeout_seconds
        payload = await asyncio.to_thread(self._request_json, endpoint, {"flags": 0})
        if (self._is_error_payload(payload) and _log_and_check_retry(endpoint, payload)
                and deadline - time.monotonic() > 1 and not (finished and finished.is_set())):
            def retry():
                # Check in the worker: the read may have ended during the pause or in the queue.
                if finished and finished.is_set():
                    return payload
                answer = self._request_json(endpoint, {"flags": 0}, deadline=deadline)
                if self._is_error_payload(answer):
                    _log_and_check_retry(endpoint, answer)
                return answer

            try:
                async with asyncio.timeout(deadline - time.monotonic()):
                    await asyncio.sleep(1)
                    payload = await asyncio.to_thread(retry)
            except TimeoutError:
                pass  # Keep the original refusal when the retry ran out of time.
        if self._is_error_payload(payload):
            raise TrueNASAPIError(
                f"Quantastor endpoint {endpoint} reported an API error.",
                category="remote_error",
                method=endpoint,
            )
        if not self._is_valid_collection_payload(payload):
            raise TrueNASAPIError(
                f"Quantastor endpoint {endpoint} returned no usable rows.",
                category="response_invalid",
                method=endpoint,
            )
        rows = self._ensure_list(payload)
        if not rows:
            allows_empty = endpoint in REQUIRED_ENDPOINTS_ALLOWING_EMPTY_ROWS
            if not allows_empty or not self._is_explicit_empty_collection(payload):
                raise TrueNASAPIError(
                    f"Quantastor endpoint {endpoint} returned no usable rows.",
                    category="response_invalid",
                    method=endpoint,
                )
        return rows

    @staticmethod
    def _is_valid_collection_payload(payload: Any) -> bool:
        if isinstance(payload, list):
            return all(isinstance(item, dict) for item in payload)
        if not isinstance(payload, dict):
            return False

        wrapper_keys = [key for key in SUPPORTED_COLLECTION_KEYS if key in payload]
        if len(wrapper_keys) != 1:
            return False
        rows = payload[wrapper_keys[0]]
        return isinstance(rows, list) and all(isinstance(item, dict) for item in rows)

    @staticmethod
    def _is_explicit_empty_collection(payload: Any) -> bool:
        if isinstance(payload, list):
            return not payload
        if isinstance(payload, dict):
            for key in SUPPORTED_COLLECTION_KEYS:
                if key in payload:
                    value = payload[key]
                    return isinstance(value, list) and not value
        return False

    def _fetch_optional_list(self, endpoint: str) -> list[dict[str, Any]] | None:
        """The rows, or None when the request failed. An empty list is an answer; None is not (#1962)."""
        try:
            payload = self._request_json(endpoint, {"flags": 0})
        except TrueNASAPIError as exc:
            # Retain the endpoint and failure kind without logging response bodies.
            logger.warning(
                "Quantastor endpoint %s failed (%s); continuing without it.",
                endpoint,
                type(exc.__cause__ or exc).__name__,
            )
            return None
        if self._is_error_payload(payload):
            logger.warning("Quantastor endpoint %s returned an API error payload; continuing without it.", endpoint)
            return None
        rows = self.read_rows(payload)
        if rows is None:
            logger.warning("Quantastor endpoint %s returned no usable rows; continuing without it.", endpoint)
            return None
        return rows

    @classmethod
    def read_rows(cls, payload: Any) -> list[dict[str, Any]] | None:
        """The rows of a valid answer, or None when any part of it is not a row (#1962).

        Besides the lists that required requests accept, this reads what the
        app has accepted from optional requests since 0.5: one row without a
        list, or rows keyed by ID. Such rows must name their ID and their node,
        pool or cluster, so that a gateway's error object is never one of them.
        """
        if cls._is_error_payload(payload):
            return None
        if cls._is_valid_collection_payload(payload):
            return cls._ensure_list(payload)
        if not isinstance(payload, dict):
            return None
        wrapped = [key for key in SUPPORTED_COLLECTION_KEYS if key in payload]
        content = payload[wrapped[0]] if len(wrapped) == 1 else payload
        if not isinstance(content, dict) or not content:
            return None
        rows = list(content.values()) if all(isinstance(value, dict) for value in content.values()) else [content]
        return rows if all(cls._is_owned_row(row) for row in rows) else None

    @staticmethod
    def _is_owned_row(row: dict[str, Any]) -> bool:
        owners = ("systemid", "clusterid", "poolid", "controllerid")
        return bool(row.get("id")) and any(
            value and key.lower().replace("_", "").endswith(owners) for key, value in row.items()
        )

    def _request_json(self, endpoint: str, params: dict[str, Any] | None = None, *, deadline: float | None = None) -> Any:
        if not self.config.api_user or not self.config.api_password:
            raise LocalServiceError(
                "Quantastor API access requires TRUENAS_API_USER and TRUENAS_API_PASSWORD."
            )

        base_url, server_name = quantastor_request_destination(self.config)
        query = urlencode({key: value for key, value in (params or {}).items() if value is not None})
        target = f"{base_url}/{endpoint}"
        if query:
            target = f"{target}?{query}"

        token = base64.b64encode(f"{self.config.api_user}:{self.config.api_password}".encode("utf-8")).decode("ascii")
        request = Request(
            target,
            headers={
                "Accept": "application/json",
                "Authorization": f"Basic {token}",
            },
        )

        ssl_context = None
        if target.startswith("https://"):
            ssl_context = build_tls_client_context(self.config)

        timeout = self.config.timeout_seconds if deadline is None else deadline - time.monotonic()
        if deadline is not None and timeout <= 0:
            raise TimeoutError
        try:
            with urlopen_with_tls_config(
                request,
                timeout=timeout,
                context=ssl_context,
                server_hostname=server_name,
            ) as response:
                charset = response.headers.get_content_charset() or "utf-8"
                body = response.read()
        except HTTPError as exc:
            try:
                with exc:
                    exc.read()
            except (OSError, HTTPException) as read_exc:
                raise TrueNASAPIError(
                    f"Quantastor endpoint {endpoint} failed ({exc.code}); error response could not be read.",
                    code=exc.code,
                    category=error_body_read_category(read_exc),
                    method=endpoint,
                ) from read_exc
            category = "authentication_failed" if exc.code in {401, 403} else "remote_error"
            raise TrueNASAPIError(
                f"Quantastor endpoint {endpoint} failed ({exc.code}).",
                code=exc.code,
                category=category,
                method=endpoint,
            ) from exc
        except URLError as exc:
            category, _code = classify_remote_failure(exc)
            raise TrueNASAPIError(
                exc.reason.verify_message if isinstance(exc.reason, TlsLeafChanged)
                else f"Quantastor API request to {endpoint} failed.",
                category=category,
                method=endpoint,
            ) from exc
        except (OSError, HTTPException) as exc:
            category, _code = classify_remote_failure(exc)
            raise TrueNASAPIError(
                f"Quantastor API request to {endpoint} failed ({type(exc).__name__}).",
                category=category,
                method=endpoint,
            ) from exc

        try:
            payload = body.decode(charset)
        except (UnicodeError, LookupError) as exc:
            # Limit codec lookup handling to decode, not unrelated client code.
            raise TrueNASAPIError(
                f"Quantastor endpoint {endpoint} returned an undecodable response.",
                category="response_invalid",
                method=endpoint,
            ) from exc

        # Do not retain the raw response alongside decoded text during parsing.
        del body

        try:
            return json.loads(payload)
        except json.JSONDecodeError as exc:
            raise TrueNASAPIError(
                f"Quantastor endpoint {endpoint} returned invalid JSON.",
                category="response_invalid",
                method=endpoint,
            ) from exc

    @staticmethod
    def _ensure_list(payload: Any) -> list[dict[str, Any]]:
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        if isinstance(payload, dict):
            for key in ("result", "list", "items", "objects", "data"):
                value = payload.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
            if all(isinstance(value, dict) for value in payload.values()):
                return [value for value in payload.values() if isinstance(value, dict)]
            if payload:
                return [payload]
        return []

    @staticmethod
    def _is_error_payload(payload: Any) -> bool:
        if not isinstance(payload, dict):
            return False
        if "RestError" in payload:
            return True
        error = payload.get("error")
        if isinstance(error, dict) or isinstance(error, str):
            return True
        status = payload.get("status")
        if isinstance(status, str) and status.lower() == "error":
            return True
        return False
