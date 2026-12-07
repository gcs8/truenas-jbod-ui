from __future__ import annotations

import asyncio
import json
import logging
import socket
from datetime import timedelta
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import urllib3

from app.compose_profiles import HISTORY_OFF_DETAIL, history_profile_off
from app.config import HistoryConfig
from app.models.domain import utcnow
from app.request_context import request_id_headers
from app.services.history_status import project_public_collector_status
from history_service.operation_bounds import (
    ALLOWED_HISTORY_METRICS,
    MAX_REQUEST_BYTES,
    HistoryBudgetExceeded,
    HistoryRequestShapeError,
    build_history_read_plan,
)


logger = logging.getLogger(__name__)
_HISTORY_HTTP_POOL = urllib3.PoolManager(num_pools=8, maxsize=16, retries=False)
HISTORY_BACKEND_FAILURE_DETAIL = "History is temporarily unavailable."
HISTORY_BACKEND_DEGRADED_DETAIL = "History is running with errors. Check the history service log."


class HistoryBackendError(RuntimeError):
    """Base class for history backend request failures."""


class HistoryBackendUnavailableError(HistoryBackendError):
    """The backend could not be reached at all (connection refused, DNS, timeout)."""

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


class HistoryBackendResponseError(HistoryBackendError):
    """The backend answered, but with an HTTP error or an unusable body."""

    def __init__(self, status_code: int, detail: str | None = None) -> None:
        self.status_code = status_code
        super().__init__(detail or f"History backend returned HTTP {self.status_code}.")


def _log_reason(exc: BaseException) -> str:
    """Describe a failure for the application log without repeating its message.

    Exception text can carry backend URLs, credentials, or private paths, so the log
    names only the transport reason this module recorded, the HTTP status, or the
    exception class.
    """
    if isinstance(exc, HistoryBackendUnavailableError) and exc.reason:
        return exc.reason
    if isinstance(exc, HistoryBackendResponseError) and exc.status_code:
        return f"HTTP {exc.status_code}"
    return type(exc).__name__


class HistoryBackendBusyError(HistoryBackendResponseError):
    """The history service rejected bulk work at its shared read boundary."""

    def __init__(self) -> None:
        super().__init__(503)


class HistoryBackendPolicyError(HistoryBackendResponseError):
    """The backend rejected a request under its public authorization or budget policy."""


def _urllib3_error_reason(exc: BaseException) -> BaseException:
    """Unwrap nested urllib3 pool/retry exceptions to the underlying socket error."""
    seen: set[int] = set()
    current: BaseException = exc
    while id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, socket.gaierror):
            return current
        next_exc = getattr(current, "reason", None)
        if not isinstance(next_exc, BaseException):
            next_exc = getattr(current, "_reason", None)
        if not isinstance(next_exc, BaseException):
            next_exc = current.__cause__ or current.__context__
        if not isinstance(next_exc, BaseException):
            break
        current = next_exc
    return current


class HistoryBackendClient:
    def __init__(self, config: HistoryConfig) -> None:
        self.config = config

    @property
    def configured(self) -> bool:
        return bool(str(self.config.service_url or "").strip())

    async def get_status(self) -> dict[str, Any]:
        if not self.configured:
            return {
                "configured": False,
                "available": False,
                "detail": "History backend is not configured.",
                "counts": {},
                "collector": {},
                "scopes": [],
            }

        try:
            payload = await self._fetch_json("/healthz")
        except Exception as exc:  # noqa: BLE001 - surface optional-backend errors as degraded status.
            cause = exc.__cause__
            off = (isinstance(exc, HistoryBackendUnavailableError) and isinstance(cause, urllib.error.URLError)
                   and history_profile_off(self.config.service_url, cause.reason))
            if not off:
                logger.warning("History backend status request failed (%s).", _log_reason(exc))
            return {
                "configured": True,
                "available": False,
                "detail": HISTORY_OFF_DETAIL if off else HISTORY_BACKEND_FAILURE_DETAIL,
                "counts": {},
                "collector": {},
                "scopes": [],
            }
        collector = project_public_collector_status(
            payload.get("collector"),
            last_error_detail=HISTORY_BACKEND_DEGRADED_DETAIL,
        )
        if payload.get("status") == "degraded" and not collector.get("last_error"):
            collector["last_error"] = HISTORY_BACKEND_DEGRADED_DETAIL
        return {
            "configured": True,
            "available": True,
            "detail": HISTORY_BACKEND_DEGRADED_DETAIL if payload.get("status") == "degraded" else None,
            "counts": payload.get("counts", {}),
            "collector": collector,
            "scopes": payload.get("scopes", []),
        }

    async def get_slot_history(
        self,
        slot: int,
        system_id: str | None,
        enclosure_id: str | None,
        window_hours: int | None = None,
    ) -> dict[str, Any]:
        if not self.configured:
            return {
                "configured": False,
                "available": False,
                "detail": "History backend is not configured.",
                "slot": slot,
                "system_id": system_id,
                "enclosure_id": enclosure_id,
                "metrics": {},
                "events": [],
                "sample_counts": {},
                "latest_values": {},
            }

        try:
            return await self._fetch_slot_history(slot, system_id, enclosure_id, window_hours=window_hours)
        except Exception as exc:  # noqa: BLE001 - optional backend should degrade gracefully.
            logger.warning("History backend slot history request failed (%s).", _log_reason(exc))
            return self._failed_slot_payload(slot, system_id, enclosure_id)

    async def _fetch_slot_history(
        self,
        slot: int,
        system_id: str | None,
        enclosure_id: str | None,
        *,
        window_hours: int | None,
    ) -> dict[str, Any]:
        """Fetch and shape one slot's history bundle; raises on any backend failure."""

        params = {
            "system_id": system_id,
            "enclosure_id": enclosure_id,
        }
        since = self._build_since_isoformat(window_hours)
        if since:
            params["since"] = since
        payload = await self._fetch_json(
            f"/api/history/slots/{slot}/bundle",
            params={**params, "event_limit": 12},
        )
        return {
            "configured": True,
            "available": True,
            "detail": None,
            "slot": slot,
            "system_id": system_id,
            "enclosure_id": enclosure_id,
            "metrics": payload.get("metrics", {}),
            "events": payload.get("events", []),
            "sample_counts": payload.get("sample_counts", {}),
            "latest_values": payload.get("latest_values", {}),
            **({"metric_observations": payload["metric_observations"]} if payload.get("metric_observations") else {}),
            "disk_history": payload.get("disk_history", {}),
        }

    async def get_scopes_history(
        self,
        *,
        scopes: list[dict[str, Any]],
        since: str,
        metrics: list[str],
        event_limit: int,
        metric_limit: int,
    ) -> dict[str, Any]:
        plan = build_history_read_plan(
            scopes=scopes,
            metrics=metrics,
            since=since,
            event_limit=event_limit,
            metric_limit=metric_limit,
        )
        document = {
            "scopes": [
                {
                    "system_id": scope.system_id,
                    "enclosure_id": scope.enclosure_id,
                    "slots": list(scope.slots),
                }
                for scope in plan.scopes
            ],
            "metrics": list(plan.metrics),
            "since": plan.since,
            "event_limit": plan.event_limit,
            "metric_limit": plan.metric_limit,
        }
        if not self.configured:
            available = False
            detail = "History backend is not configured."
        else:
            try:
                payload = await self._send_json("/api/history/scopes/bundle", document)
                return self._normalize_scopes_history(payload, document["scopes"])
            except HistoryBackendPolicyError:
                raise
            except HistoryBackendResponseError:
                raise
            except (HistoryBackendUnavailableError, OSError) as exc:
                logger.warning("History backend multi-scope request failed (%s).", _log_reason(exc))
                available = False
                detail = HISTORY_BACKEND_FAILURE_DETAIL
        return {
            "configured": self.configured,
            "available": available,
            "detail": detail,
            "scopes": [
                {
                    "system_id": scope.system_id,
                    "enclosure_id": scope.enclosure_id,
                    "histories": {
                        str(slot): (
                            self._failed_slot_payload(slot, scope.system_id, scope.enclosure_id)
                            if self.configured
                            else self._unconfigured_slot_payload(slot, scope.system_id, scope.enclosure_id)
                        )
                        for slot in scope.slots
                    },
                }
                for scope in plan.scopes
            ],
            "budget": plan.budget_metadata(),
        }

    def _normalize_scopes_history(
        self,
        payload: dict[str, Any],
        scopes: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Attach consumer metadata only to requested, identity-matched histories.

        The store's wire format omits per-slot availability and identity. Missing
        targets are not successful empty histories; explicit outage metadata at
        any level must survive adaptation to both export and single-scope reads.
        """
        response_scopes = payload.get("scopes")
        if not isinstance(response_scopes, list):
            raise HistoryBackendResponseError(0, "History backend returned a malformed scope payload.")
        by_identity: dict[tuple[str, str | None], dict[str, Any]] = {}
        for scope in response_scopes:
            if (
                not isinstance(scope, dict)
                or not isinstance(scope.get("system_id"), str)
                or (scope.get("enclosure_id") is not None and not isinstance(scope["enclosure_id"], str))
                or not isinstance(scope.get("histories"), dict)
            ):
                raise HistoryBackendResponseError(0, "History backend returned a malformed scope payload.")
            identity = (scope["system_id"], scope.get("enclosure_id"))
            if identity in by_identity:
                raise HistoryBackendResponseError(0, "History backend returned duplicate scope identities.")
            by_identity[identity] = scope

        normalized = []
        for requested in scopes:
            system_id, enclosure_id = requested["system_id"], requested["enclosure_id"]
            scope = by_identity.get((system_id, enclosure_id), {})
            histories = scope.get("histories", {})
            normalized.append({
                **scope,
                "system_id": system_id,
                "enclosure_id": enclosure_id,
                "histories": {
                    str(slot): self._normalize_scope_slot(
                        histories.get(str(slot)), slot, system_id, enclosure_id, payload, scope,
                    )
                    for slot in requested["slots"]
                },
            })
        return {**payload, "scopes": normalized}

    def _normalize_scope_slot(
        self,
        history: Any,
        slot: int,
        system_id: str | None,
        enclosure_id: str | None,
        *parents: dict[str, Any],
    ) -> dict[str, Any]:
        present = isinstance(history, dict)
        history = history if present else {}
        metrics = history.get("metrics", {})
        events = history.get("events", [])
        sample_counts = history.get("sample_counts", {})
        latest_values = history.get("latest_values", {})
        disk_history = history.get("disk_history", {})
        if present and (
            not isinstance(metrics, dict)
            or any(
                not isinstance(metric_name, str)
                or not isinstance(samples, list)
                or any(not isinstance(sample, dict) for sample in samples)
                for metric_name, samples in metrics.items()
            )
            or not isinstance(events, list)
            or any(not isinstance(event, dict) for event in events)
            or not isinstance(sample_counts, dict)
            or not isinstance(latest_values, dict)
            or not isinstance(disk_history, dict)
        ):
            raise HistoryBackendResponseError(0, "History backend returned a malformed slot history payload.")
        coverage = history.get("coverage")
        coverage = coverage if isinstance(coverage, dict) else {}
        metric_coverage = coverage.get("metrics")
        metric_coverage = metric_coverage if isinstance(metric_coverage, dict) else {}
        statuses = ("complete", "truncated", "unknown")
        coverage = {
            "metrics": {
                name: metric_coverage.get(name) if metric_coverage.get(name) in statuses else "unknown"
                for name in metrics
            },
            "events": coverage.get("events") if coverage.get("events") in statuses else "unknown",
        }
        layers = (*parents, history)
        configured = self.configured and all(layer.get("configured", True) is True for layer in layers)
        available = configured and present and all(layer.get("available", True) is True for layer in layers)
        detail = next((layer["detail"] for layer in reversed(layers) if layer.get("detail")), None)
        if not available and detail is None:
            detail = HISTORY_BACKEND_FAILURE_DETAIL if configured else "History backend is not configured."
        return {
            **history,
            "coverage": coverage,
            "configured": configured,
            "available": available,
            "detail": detail,
            "slot": slot,
            "system_id": system_id,
            "enclosure_id": enclosure_id,
            "metrics": metrics,
            "events": events,
            "sample_counts": sample_counts,
            "latest_values": latest_values,
            "disk_history": disk_history,
        }

    async def get_scope_history(
        self,
        *,
        system_id: str | None,
        enclosure_id: str | None,
        slots: list[int],
        window_hours: int | None = None,
        metrics: list[str] | None = None,
        event_limit: int = 12,
        metric_limit: int = 60,
    ) -> dict[int, dict[str, Any]]:
        if not slots:
            return {}
        if not self.configured:
            return {
                slot: self._unconfigured_slot_payload(slot, system_id, enclosure_id)
                for slot in slots
            }
        since = self._build_since_isoformat(window_hours)
        if since is None:
            raise ValueError("Bulk history reads require window_hours from 1 to 8760.")
        selected_metrics = metrics or list(ALLOWED_HISTORY_METRICS)
        scopes = [{"system_id": system_id or "", "enclosure_id": enclosure_id, "slots": slots}]
        try:
            payload = await self.get_scopes_history(
                scopes=scopes,
                since=since,
                metrics=selected_metrics,
                event_limit=event_limit,
                metric_limit=metric_limit,
            )
            scope_payloads = payload.get("scopes")
            if not isinstance(scope_payloads, list) or len(scope_payloads) != 1:
                raise HistoryBackendResponseError(0, "History backend returned a malformed scope payload.")
            histories = scope_payloads[0].get("histories") if isinstance(scope_payloads[0], dict) else None
            if not isinstance(histories, dict):
                raise HistoryBackendResponseError(0, "History backend returned a malformed histories payload.")
        except HistoryBackendPolicyError:
            raise
        except HistoryBackendResponseError as exc:
            if exc.status_code != 404:
                raise
            payload = await self._fetch_json(
                "/api/history/scopes/slots",
                params={
                    "system_id": system_id,
                    "enclosure_id": enclosure_id,
                    "slots": slots,
                    "since": since,
                    "event_limit": event_limit,
                    "metric_limit": metric_limit,
                    "metrics": selected_metrics,
                },
            )
            histories = payload.get("histories")
            if not isinstance(histories, dict):
                raise HistoryBackendResponseError(0, "History backend returned a malformed histories payload.")
        except (HistoryBudgetExceeded, HistoryRequestShapeError):
            # Both are ValueError subclasses; keep the type so a route can
            # answer a budget refusal with 413 and its counts.
            raise
        except HistoryBackendUnavailableError as exc:
            logger.warning("History backend scope history request failed (%s).", _log_reason(exc))
            return {
                slot: self._failed_slot_payload(slot, system_id, enclosure_id)
                for slot in dict.fromkeys(slots)
            }

        return {
            slot: self._normalize_scope_slot(
                histories.get(str(slot)), slot, system_id, enclosure_id, payload,
            )
            for slot in dict.fromkeys(slots)
        }

    @staticmethod
    def _slot_payload(
        slot: int,
        system_id: str | None,
        enclosure_id: str | None,
        *,
        configured: bool,
        available: bool,
        detail: str | None,
    ) -> dict[str, Any]:
        """The one empty slot history shape every unavailable answer uses."""
        return {
            "configured": configured,
            "available": available,
            "detail": detail,
            "slot": slot,
            "system_id": system_id,
            "enclosure_id": enclosure_id,
            "metrics": {},
            "events": [],
            "sample_counts": {},
            "latest_values": {},
            "disk_history": {},
        }

    @classmethod
    def _failed_slot_payload(
        cls,
        slot: int,
        system_id: str | None,
        enclosure_id: str | None,
    ) -> dict[str, Any]:
        return cls._slot_payload(
            slot,
            system_id,
            enclosure_id,
            configured=True,
            available=False,
            detail=HISTORY_BACKEND_FAILURE_DETAIL,
        )

    @classmethod
    def _unconfigured_slot_payload(
        cls,
        slot: int,
        system_id: str | None,
        enclosure_id: str | None,
    ) -> dict[str, Any]:
        return cls._slot_payload(
            slot,
            system_id,
            enclosure_id,
            configured=False,
            available=False,
            detail="History backend is not configured.",
        )

    async def _fetch_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self._fetch_json_sync, path, params or {})

    async def _send_json(self, path: str, document: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(document, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if len(body) > MAX_REQUEST_BYTES:
            # The history service refuses this body anyway; refuse it here, with
            # its size, so the page gets a counted budget error and no request is sent.
            raise HistoryBudgetExceeded("request_bytes", len(body), MAX_REQUEST_BYTES)
        headers = {"Content-Type": "application/json"}
        if self.config.refresh_token is not None:
            headers["Authorization"] = f"Bearer {self.config.refresh_token.get_secret_value()}"
        payload_bytes, _ = await asyncio.to_thread(
            self._request_bytes_sync,
            path,
            method="POST",
            body=body,
            headers=headers,
        )
        try:
            payload = json.loads(payload_bytes)
        except json.JSONDecodeError as exc:
            raise HistoryBackendResponseError(0, "History backend returned invalid JSON.") from exc
        if not isinstance(payload, dict):
            raise HistoryBackendResponseError(0, "History backend returned a non-object JSON payload.")
        return payload

    async def refresh(self, mode: str) -> dict[str, Any]:
        if mode not in {"fast", "full"}:
            raise ValueError("History refresh mode must be fast or full.")
        if not self.configured:
            raise HistoryBackendUnavailableError("History backend is not configured.")
        return await self._send_json("/api/history/refresh", {"mode": mode})

    @staticmethod
    def _build_since_isoformat(window_hours: int | None) -> str | None:
        if not isinstance(window_hours, int) or window_hours < 1:
            return None
        return (utcnow() - timedelta(hours=window_hours)).isoformat()

    def _fetch_json_sync(
        self,
        path: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        payload_bytes, _ = self._request_bytes_sync(path, params=params)
        try:
            payload = json.loads(payload_bytes)
        except json.JSONDecodeError as exc:
            raise HistoryBackendResponseError(0, "History backend returned invalid JSON.") from exc
        if not isinstance(payload, dict):
            raise HistoryBackendResponseError(0, "History backend returned a non-object JSON payload.")
        return payload

    def _request_bytes_sync(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        method: str = "GET",
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[bytes, dict[str, str]]:
        filtered_params = {
            key: value
            for key, value in (params or {}).items()
            if value is not None and (not isinstance(value, str) or value != "")
        }
        query = urllib.parse.urlencode(filtered_params, doseq=True)
        url = f"{self.config.service_url.rstrip('/')}{path}"
        if query:
            url = f"{url}?{query}"

        req_headers = request_id_headers(headers)
        if (
            getattr(urllib.request.urlopen, "__module__", None) == "urllib.request"
            and url.startswith(("http://", "https://"))
        ):
            try:
                pooled = _HISTORY_HTTP_POOL.request(
                    method,
                    url,
                    body=body,
                    headers=req_headers,
                    timeout=self.config.timeout_seconds,
                    retries=False,
                    decode_content=True,
                )
            except (urllib3.exceptions.TimeoutError, TimeoutError, socket.timeout) as exc:
                raise HistoryBackendUnavailableError(
                    "History backend request timed out.", reason="timed out"
                ) from exc
            except urllib3.exceptions.HTTPError as exc:
                reason = _urllib3_error_reason(exc)
                url_error = urllib.error.URLError(reason)
                raise HistoryBackendUnavailableError(
                    f"History backend request failed: {reason}",
                    reason=str(reason)[:160],
                ) from url_error
            status = pooled.status
            if status >= 400:
                if status == 503:
                    raise HistoryBackendBusyError()
                if status in {401, 403, 413, 422, 429}:
                    raise HistoryBackendPolicyError(status)
                raise HistoryBackendResponseError(status)
            return pooled.data, dict(pooled.headers.items())

        request = urllib.request.Request(
            url,
            data=body,
            method=method,
            headers=req_headers,
        )
        try:
            with urllib.request.urlopen(request, timeout=self.config.timeout_seconds) as response:
                return response.read(), dict(response.headers.items())
        except urllib.error.HTTPError as exc:
            if exc.code == 503:
                raise HistoryBackendBusyError() from exc
            if exc.code in {401, 403, 413, 422, 429}:
                raise HistoryBackendPolicyError(exc.code) from exc
            raise HistoryBackendResponseError(exc.code) from exc
        except urllib.error.URLError as exc:
            raise HistoryBackendUnavailableError(
                f"History backend request failed: {exc.reason}",
                reason=str(exc.reason)[:160],
            ) from exc
        except (TimeoutError, socket.timeout) as exc:
            raise HistoryBackendUnavailableError(
                "History backend request timed out.", reason="timed out"
            ) from exc
