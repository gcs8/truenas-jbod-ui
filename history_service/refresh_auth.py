from __future__ import annotations

import asyncio
import hmac
import json
import math
import time
from dataclasses import dataclass
from io import BytesIO
from typing import Callable

from fastapi import HTTPException, Request

from app.http_auth import browser_write_origin_decision
from history_service.config import HistorySettings

MAX_REFRESH_REQUEST_BYTES = 256


@dataclass(frozen=True)
class RefreshAdmissionResult:
    accepted: bool
    status_code: int | None = None
    retry_after: int | None = None


class ManualRefreshAdmission:
    def __init__(
        self,
        *,
        cooldown_seconds: int,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cooldown_seconds = cooldown_seconds
        self.monotonic = monotonic
        self._state_lock = asyncio.Lock()
        self._running = False
        self._last_full_started_at: float | None = None
        self._earlier_full_started_at: float | None = None

    async def try_acquire(self, mode: str) -> RefreshAdmissionResult:
        async with self._state_lock:
            if self._running:
                return RefreshAdmissionResult(False, status_code=409)
            now = self.monotonic()
            if mode == "full" and self._last_full_started_at is not None:
                remaining = self.cooldown_seconds - (now - self._last_full_started_at)
                if remaining > 0:
                    return RefreshAdmissionResult(
                        False,
                        status_code=429,
                        retry_after=max(1, math.ceil(remaining)),
                    )
            self._running = True
            self._earlier_full_started_at = self._last_full_started_at
            if mode == "full":
                self._last_full_started_at = now
            return RefreshAdmissionResult(True)

    async def release(self, *, refused: bool = False) -> None:
        """End the refresh. One the collector refused read nothing, so it starts no wait."""
        async with self._state_lock:
            self._running = False
            if refused:
                self._last_full_started_at = self._earlier_full_started_at

    def cooldown_state(self) -> dict[str, object]:
        """Report the full-refresh cooldown without consuming or moving it.

        The dashboard polls this so it can show the deadline instead of
        discovering the cooldown by being refused with a 429.
        """

        remaining = 0
        if self.cooldown_seconds > 0 and self._last_full_started_at is not None:
            elapsed = self.monotonic() - self._last_full_started_at
            remaining = max(0, math.ceil(self.cooldown_seconds - elapsed))
        return {
            "cooldown_seconds": int(self.cooldown_seconds),
            "seconds_remaining": int(remaining),
            "active": remaining > 0,
        }


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


async def read_refresh_document(request: Request) -> str:
    content_type = request.headers.get("content-type", "")
    if content_type.split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(status_code=422, detail="Refresh request must use application/json.")
    body = await read_limited_request_body(
        request,
        limit=MAX_REFRESH_REQUEST_BYTES,
        detail=f"Refresh request exceeds {MAX_REFRESH_REQUEST_BYTES} bytes.",
    )
    try:
        payload = json.loads(body, object_pairs_hook=_reject_duplicate_keys)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Refresh request must be valid JSON.") from exc
    if (
        not isinstance(payload, dict)
        or set(payload) != {"mode"}
        or not isinstance(payload["mode"], str)
        or payload["mode"] not in {"fast", "full"}
    ):
        raise HTTPException(status_code=422, detail="Refresh request must contain exactly mode 'fast' or 'full'.")
    return str(payload["mode"])


async def read_limited_request_body(request: Request, *, limit: int, detail: str) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > limit:
                raise HTTPException(status_code=413, detail=detail)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Invalid Content-Length header.") from exc
    # Keep one buffer even if the transport delivers many small chunks.
    body = BytesIO()
    async for chunk in request.stream():
        if body.tell() + len(chunk) > limit:
            raise HTTPException(status_code=413, detail=detail)
        body.write(chunk)
    return body.getvalue()


# History has no list of extra host names: without a public origin, only an IP
# address or localhost in the request's own Host can give the accepted origin.
_NO_EXTRA_ALLOWED_HOSTS: frozenset[str] = frozenset()


def authorize_refresh_request(request: Request, settings: HistorySettings) -> None:
    # A request with neither Origin nor Referer is not a browser write (the main
    # UI's server-side refresh call is one); the refresh authentication mode
    # below decides it. Every other request gets the same write-origin decision
    # as main and admin (#737), before and independently of the token check.
    if request.headers.getlist("origin") or request.headers.getlist("referer"):
        decision = browser_write_origin_decision(
            request,
            settings.public_origin,
            _NO_EXTRA_ALLOWED_HOSTS,
            allow_host_fallback=True,
        )
        if decision != "allow":
            raise HTTPException(status_code=403, detail="Cross-origin history refresh rejected.")

    if settings.refresh_auth_mode == "network":
        return
    authorization = request.headers.get("authorization", "")
    scheme, separator, supplied = authorization.partition(" ")
    expected = settings.refresh_token.get_secret_value() if settings.refresh_token is not None else ""
    if separator != " " or scheme.lower() != "bearer" or not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(
            status_code=401,
            detail="History refresh authentication required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
