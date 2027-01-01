from __future__ import annotations

import asyncio
import errno as errno_module
import http.client
import itertools
import json
import logging
import os
import random
import re
import socket
import ssl
import time
import traceback
import uuid
import weakref
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Awaitable, Callable, Iterator, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree

from websockets.asyncio.client import ClientConnection
from websockets.asyncio.client import connect as websocket_connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

from prometheus_client import REGISTRY
from prometheus_client.core import GaugeMetricFamily

from app.config import (
    TRUENAS_API_VERSION_PATTERN,
    TrueNASConfig,
    current_service_role,
    effective_max_concurrent_calls,
    split_max_concurrent_calls,
)
from app.metrics import METRICS_NAMESPACE
from app.services.placement_index import AliasClaims
from app.services.tls_context import (
    TlsTrustConfigurationError,
    build_tls_client_context,
    redirect_keeps_origin,
    resolve_tls_server_name,
)

logger = logging.getLogger(__name__)

# Inventory layouts and operator-configured enclosure profiles support at most
# 4096 slots. Accepting more API disk rows cannot represent a supported layout
# and would let appliance-controlled cardinality drive model allocation.
MAX_DISK_INVENTORY_ROWS = 4096
_DISK_IDENTITY_KEYS = (
    "name",
    "devname",
    "device",
    "disk",
    "identifier",
    "serial",
    "serial_lunid",
    "lunid",
    "multipath_name",
    "multipath_member",
    "zfs_guid",
)


MAX_REMOTE_REASON_LENGTH = 300
_ERROR_NAME_TOKEN = re.compile(r"[A-Z][A-Z0-9_]{0,31}")
_METHOD_TOKEN = re.compile(r"[A-Za-z0-9_./-]{1,96}")


def bounded_remote_reason(value: Any) -> str | None:
    """Remote reason text, bounded in length and free of control characters."""

    if value is None:
        return None
    text = "".join(character if character.isprintable() else " " for character in str(value))
    text = " ".join(text.split())
    if not text:
        return None
    if len(text) > MAX_REMOTE_REASON_LENGTH:
        text = text[: MAX_REMOTE_REASON_LENGTH - 3].rstrip() + "..."
    return text


def error_name_token(value: Any) -> str | None:
    """An error name such as ``EINVAL`` when it has that exact shape, else None."""

    text = str(value or "").strip()
    return text if _ERROR_NAME_TOKEN.fullmatch(text) else None


class TrueNASAPIError(RuntimeError):
    """A failed call to a platform API, BMC or appliance service.

    The message (``str(exc)``) is written by this service from fixed words,
    the method or endpoint constant and bounded tokens; it never carries text
    the remote side produced. ``category``, ``code``, ``errname`` and ``method``
    are the structured facts read responses and logs use. ``reason`` keeps the
    remote reason apart from the message, bounded and without control
    characters: only routes behind the mutation-authorization dependency read
    it (``app.routes._authorized_action_failure_detail``).
    """

    retryable = False
    not_dispatched = False

    def __init__(
        self,
        *args: Any,
        errname: str | None = None,
        reason: str | None = None,
        code: int | None = None,
        category: str | None = None,
        method: str | None = None,
    ) -> None:
        super().__init__(*args)
        self.errname = errname
        # A local fault the adapter wrapped has no remote reason to carry.
        self.reason = None if category == INTERNAL_FAILURE_CATEGORY else bounded_remote_reason(reason)
        self.code = code
        self.category = category
        self.method = method


class LocalServiceError(TrueNASAPIError):
    """A fixed sentence written by this service: a refusal, a missing slot or view.

    The code that raises it vouches that the message holds no remote text, so
    read responses show it unchanged (with the status code they always used).
    """


class TrueNASAPIBusyError(TrueNASAPIError):
    """The middleware refused the call for capacity reasons; the same call may succeed later."""

    retryable = True


class _LimiterBusyError(TrueNASAPIBusyError):
    """Raised by the app's own backoff, before anything is sent."""


# Standard JSON-RPC missing-method code and TrueNAS middleware custom codes.
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_TOO_MANY_CONCURRENT_CALLS = -32000
JSONRPC_METHOD_CALL_ERROR = -32001
REMOTE_FAILURE_CATEGORIES = frozenset(
    {
        "authentication_failed",
        "busy",
        "certificate_verification",
        "method_unavailable",
        "remote_error",
        "response_invalid",
        "timeout",
        "tls_failed",
        "unreachable",
    }
)
# The service's own fixed sentence (`LocalServiceError`, a CA bundle refusal).
LOCAL_FAILURE_CATEGORY = "local"
# An exception no remote adapter produces: a bug or a local fault in this service.
INTERNAL_FAILURE_CATEGORY = "internal_error"
MAX_PUBLIC_REMOTE_ERROR_CODE = 99999
# Socket-level errno values. Any other errno on an OSError is a local fault
# (a file, a permission, the disk), not the remote side.
NETWORK_ERRNOS = frozenset(
    number
    for number in (
        getattr(errno_module, name, None)
        for name in (
            "EADDRNOTAVAIL", "ECONNABORTED", "ECONNREFUSED", "ECONNRESET",
            "EHOSTDOWN", "EHOSTUNREACH", "ENETDOWN", "ENETRESET", "ENETUNREACH",
            "ENOTCONN", "EPIPE", "EPROTO", "ESHUTDOWN", "ETIMEDOUT",
        )
    )
    if number is not None
)
_RESPONSE_INVALID_TYPES: tuple[type[BaseException], ...] = (
    http.client.HTTPException,
    json.JSONDecodeError,
    UnicodeError,
    ElementTree.ParseError,
)


def bounded_remote_error_code(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) <= MAX_PUBLIC_REMOTE_ERROR_CODE:
        return value
    return None


def _websocket_status_code(exc: BaseException) -> int | None:
    response = getattr(exc, "response", None)
    return bounded_remote_error_code(getattr(response, "status_code", None))


def classify_remote_failure(exc: BaseException) -> tuple[str, int | None]:
    """Return a fixed category and a bounded numeric code for a failure.

    The decision uses the exception type, its errno and the structured fields
    the adapters set, never the message text. (Where the older API dialect has
    no structured field, its adapter sets the category from a known reply
    marker: ``DDP_REPLY_MARKERS``.) Only adapter wrappers
    (`TrueNASAPIError`, `URLError`) are looked through to their cause; any other
    exception type an adapter does not raise is ``internal_error``.
    """

    if isinstance(exc, LocalServiceError):
        if exc.category == INTERNAL_FAILURE_CATEGORY:
            return INTERNAL_FAILURE_CATEGORY, None
        if exc.category in REMOTE_FAILURE_CATEGORIES:
            return exc.category, bounded_remote_error_code(exc.code)
        return LOCAL_FAILURE_CATEGORY, None
    if isinstance(exc, TlsTrustConfigurationError):
        return LOCAL_FAILURE_CATEGORY, None
    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    fallback_code: int | None = None
    adapter_error = False
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return "certificate_verification", bounded_remote_error_code(getattr(current, "verify_code", None))
        if isinstance(current, ssl.SSLError):
            return "tls_failed", None
        if isinstance(current, TrueNASAPIBusyError):
            return "busy", bounded_remote_error_code(current.code)
        if isinstance(current, TrueNASAPIError):
            # A category the local code set survives wrapping.
            if current.category == INTERNAL_FAILURE_CATEGORY:
                return INTERNAL_FAILURE_CATEGORY, None
            adapter_error = True
            code = bounded_remote_error_code(current.code)
            fallback_code = code if code is not None else fallback_code
            if current.category in REMOTE_FAILURE_CATEGORIES:
                return current.category, code
            if code == JSONRPC_METHOD_NOT_FOUND:
                return "method_unavailable", code
            if code == JSONRPC_TOO_MANY_CONCURRENT_CALLS:
                return "busy", code
            for linked in (current.__cause__, current.__context__):
                if isinstance(linked, BaseException):
                    pending.append(linked)
            continue
        if isinstance(current, HTTPError):
            code = bounded_remote_error_code(current.code)
            return ("authentication_failed" if code in {401, 403} else "remote_error"), code
        if isinstance(current, URLError):
            if isinstance(current.reason, BaseException):
                pending.append(current.reason)
                continue
            return "unreachable", None
        if isinstance(current, InvalidStatus):
            code = _websocket_status_code(current)
            return ("authentication_failed" if code in {401, 403} else "remote_error"), code
        if isinstance(current, ConnectionClosed):
            return "unreachable", None
        if isinstance(current, WebSocketException):
            return "response_invalid", None
        if isinstance(current, TimeoutError):
            return "timeout", None
        if isinstance(current, (ConnectionError, socket.gaierror, socket.herror)):
            return "unreachable", None
        if isinstance(current, OSError):
            if current.errno is None or current.errno in NETWORK_ERRNOS:
                return "unreachable", None
            if adapter_error:
                continue
            return INTERNAL_FAILURE_CATEGORY, None
        if isinstance(current, _RESPONSE_INVALID_TYPES):
            return "response_invalid", None
        if not adapter_error:
            return INTERNAL_FAILURE_CATEGORY, None
    return "remote_error", fallback_code


def error_body_read_category(exc: BaseException) -> str:
    """The category for a fault while reading an HTTP error response body.

    The error status already arrived, so the call stays the error the remote
    side reported; a local fault (decided by structure) stays internal.
    """

    if classify_remote_failure(exc)[0] == INTERNAL_FAILURE_CATEGORY:
        return INTERNAL_FAILURE_CATEGORY
    return "remote_error"


def is_local_failure_message(exc: BaseException) -> bool:
    """True when ``str(exc)`` is this service's own fixed sentence.

    Decided by type: the raising code marks it (`LocalServiceError`), or it is
    the CA bundle refusal this service writes. Everything else is remote or
    unknown and is shown only as a fixed category.
    """

    return isinstance(exc, (LocalServiceError, TlsTrustConfigurationError))


def failure_log_fields(exc: BaseException) -> str:
    """Value-safe facts about a failure for a log line: never message text."""

    category, code = classify_remote_failure(exc)
    fields = [f"category={category}"]
    if code is not None:
        fields.append(f"code={code}")
    method = errname = None
    os_errno: int | None = None
    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    while pending and len(seen) < 16:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, TrueNASAPIError):
            if method is None and isinstance(current.method, str) and _METHOD_TOKEN.fullmatch(current.method):
                method = current.method
            if errname is None:
                errname = error_name_token(current.errname)
        if os_errno is None and isinstance(current, OSError):
            os_errno = bounded_remote_error_code(current.errno)
        if isinstance(current, URLError) and isinstance(current.reason, BaseException):
            pending.append(current.reason)
        for linked in (current.__cause__, current.__context__):
            if isinstance(linked, BaseException):
                pending.append(linked)
    if method is not None:
        fields.append(f"method={method}")
    if errname is not None:
        fields.append(f"errname={errname}")
    if os_errno is not None:
        fields.append(f"errno={os_errno}")
    fields.append(f"exception={type(exc).__name__}")
    return ", ".join(fields)


MAX_LOGGED_FRAMES = 20
_LOG_IDENTIFIER = re.compile(r"[A-Za-z0-9_/][A-Za-z0-9_.:/-]{0,95}")
UNLISTED_LOG_IDENTIFIER = "(unlisted)"


def log_identifier(value: Any) -> str:
    """The one way an identifier (enclosure id, device, key) enters a log line.

    Appliance identifiers are remote data: a value is written only when all of
    it is printable ASCII from a short set, at most 96 characters; anything
    else is written as a fixed placeholder.
    """

    if isinstance(value, str) and _LOG_IDENTIFIER.fullmatch(value):
        return value
    return UNLISTED_LOG_IDENTIFIER


def _failure_origin(exc: BaseException) -> BaseException:
    """The exception that started the chain: explicit cause first, else context."""

    origin = exc
    seen = {id(origin)}
    while True:
        linked = origin.__cause__ or (None if origin.__suppress_context__ else origin.__context__)
        if linked is None or id(linked) in seen or len(seen) >= 16:
            return origin
        seen.add(id(linked))
        origin = linked


def failure_frames(exc: BaseException) -> str:
    """Where a local fault happened, without paths, source text or message.

    Lists the innermost ``MAX_LOGGED_FRAMES`` frames of the exception that
    started the chain as ``  <file base name>:<line> in <function>``.
    """

    origin = _failure_origin(exc)
    frames = traceback.extract_tb(origin.__traceback__ or exc.__traceback__)[-MAX_LOGGED_FRAMES:]
    return "\n".join(
        f"  {os.path.basename(frame.filename)}:{frame.lineno} in {frame.name}" for frame in frames
    )


def log_failure(
    target_logger: logging.Logger,
    operation: str,
    exc: BaseException,
    *,
    level: int = logging.WARNING,
    identifiers: Mapping[str, Any] | None = None,
) -> None:
    """Log a failure by its structured facts only.

    ``operation`` is a fixed name. ``identifiers`` maps a fixed field name to
    a value that is written only through ``log_identifier``.
    An ``internal_error`` (a bug or local fault) is always ERROR and carries the
    stack frames so it can be found, but not the exception message.
    """

    fields = failure_log_fields(exc)
    internal = classify_remote_failure(exc)[0] == INTERNAL_FAILURE_CATEGORY
    if internal:
        origin = _failure_origin(exc)
        if origin is not exc:
            fields = f"{fields}, cause={type(origin).__name__}"
    for name, value in (identifiers or {}).items():
        if value is not None:
            fields = f"{fields}, {name}={log_identifier(value)}"
    if internal:
        # ``exception`` with ``exc_info=False``: the ERROR call the catch-all
        # sites always made, with the frames written as text instead of the
        # traceback, which would carry the exception message.
        target_logger.exception(
            "%s failed (%s); stack frames, exception message omitted:\n%s",
            operation,
            fields,
            failure_frames(exc) or "  (no frames recorded)",
            exc_info=False,
        )
        return
    target_logger.log(level, "%s failed (%s)", operation, fields)


MethodCaller = Callable[[str, list[Any]], Awaitable[Any]]

# Origin is decided by structure. On the platform API and BMC read paths,
# outside the two authorized action details (the bounded ``.reason``), remote
# text is never shown or logged. SSH command failures are handled apart from
# this, in the SSH probe and the inventory's failure records.
# Sorting a remote failure into one of the fixed categories is different: the
# older (DDP) dialect gives no structured field for these two conditions, so
# each is recognised by a known marker in the appliance's own reply (``busy``:
# a substring of the reason, compared in lower case; ``method_unavailable``:
# the whole reason, or the error name). This gives the appliance no new power,
# since it can already select any category by sending the matching code, and
# the busy marker drives the back-off that keeps this service from
# overloading the appliance. The reply words select a category only.
DDP_REPLY_MARKERS: Mapping[str, str] = MappingProxyType(
    {
        "busy": "maximum number of concurrent calls",
        "method_unavailable": "ENOMETHOD",
    }
)
# A full call queue without a reason is ETOOMANYREFS (59 on CORE's FreeBSD,
# 109 on SCALE's Linux).
_DDP_BUSY_ERRNOS = frozenset({59, 109})


def _api_failure_message(method: str, category: str, errname: str | None, code: int | None) -> str:
    """``<method> failed (<category words>[, <ERRNAME>][, code N]).`` from local words only."""

    words = {
        "busy": "busy",
        "method_unavailable": "method unavailable",
    }.get(category, "remote error")
    parts = [words]
    if errname:
        parts.append(errname)
    if code is not None:
        parts.append(f"code {code}")
    return f"{method} failed ({', '.join(parts)})."


def build_ddp_error(method: str, error: Any) -> TrueNASAPIError:
    # A DDP error member is an object; any other value is an unusable reply,
    # not a remote failure the appliance reported (#1313).
    if not isinstance(error, dict):
        return unusable_reply_error(method)
    busy = False
    code: int | None = None
    errname: str | None = None
    raw_reason: Any = None
    if isinstance(error, dict):
        raw_reason = error.get("reason")
        reason = str(raw_reason or "").lower()
        code = bounded_remote_error_code(error.get("error"))
        errname = error_name_token(error.get("errname"))
        busy = DDP_REPLY_MARKERS["busy"] in reason or (not reason and code in _DDP_BUSY_ERRNOS)
    error_class = TrueNASAPIBusyError if busy else TrueNASAPIError
    missing_method = DDP_REPLY_MARKERS["method_unavailable"]
    method_unavailable = isinstance(error, dict) and (
        errname == missing_method or str(raw_reason or "").strip().upper() == missing_method
    )
    if busy:
        category = "busy"
    elif method_unavailable:
        category = "method_unavailable"
        errname = missing_method
    else:
        category = "remote_error"
    return error_class(
        _api_failure_message(method, category, errname, code),
        errname=errname,
        reason=raw_reason,
        code=code,
        category=category,
        method=method,
    )


class MiddlewareCallLimiter:
    """One appliance's budget of concurrent middleware calls, plus busy backoff (#1072).

    Every call the app makes to one appliance - inventory reads, SMART grid
    batches, slot drawers, LED actions and logins - takes a slot here, so the
    total stays at ``limit`` however many requests overlap. A busy reply, or a
    whole inventory read that times out, starts a cooldown during which calls
    fail at once with `TrueNASAPIBusyError` instead of reaching the appliance.
    The cooldown doubles on each further busy reply, up to
    ``max_delay_seconds``, and is jittered down by at most half so separate
    workers do not retry in step.
    """

    base_delay_seconds = 2.0
    max_delay_seconds = 60.0
    # Enough to reach any delay limit; a longer streak must not overflow (#2041).
    max_doublings = 30

    def __init__(self, limit: int, *, budget: int | None = None, role: str | None = None) -> None:
        self.limit = limit
        # The appliance's configured total, of which ``limit`` is this
        # process's share (#1072), and the service role that chose the share.
        self.budget = limit if budget is None else budget
        self.role = role
        self.active = 0
        # Most calls this process has had in flight at once (#1072).
        self.peak_active = 0
        self.overview: asyncio.Task | None = None
        self.overview_due: dict[str, float] = {}
        # Configured systems whose clients use this limiter, for metrics.
        self.system_ids: set[str] = set()
        self._waiters: deque[asyncio.Future[None]] = deque()
        self._failures = 0
        self._cooldown_until = 0.0
        self.clock: Callable[[], float] = time.monotonic
        self.random: Callable[[], float] = random.random

    def cooldown_remaining(self) -> float:
        return max(0.0, self._cooldown_until - self.clock())

    def check_open(self) -> None:
        remaining = self.cooldown_remaining()
        if remaining > 0:
            raise _LimiterBusyError(
                f"TrueNAS middleware is busy; backing off for {max(1, round(remaining))}s "
                "before calling it again."
            )

    def note_busy(self) -> None:
        self._failures += 1
        doublings = min(self._failures - 1, self.max_doublings)
        delay = min(self.max_delay_seconds, self.base_delay_seconds * 2**doublings)
        delay *= 0.5 + 0.5 * self.random()
        self._cooldown_until = max(self._cooldown_until, self.clock() + delay)

    def note_success(self) -> None:
        # A call admitted before a busy reply can still succeed; it must not
        # cut the cooldown short.
        if self.cooldown_remaining() == 0:
            self._failures = 0

    async def _acquire(self) -> None:
        if self.active < self.limit and not self._waiters:
            self._take()
            return
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        try:
            await waiter
        except asyncio.CancelledError:
            if waiter.done() and not waiter.cancelled():
                # The slot was handed over just as the caller was cancelled.
                self._release()
            else:
                try:
                    self._waiters.remove(waiter)
                except ValueError:
                    pass
            raise

    def _take(self) -> None:
        self.active += 1
        self.peak_active = max(self.peak_active, self.active)

    def set_limit(self, limit: int, *, budget: int | None = None) -> None:
        """The newest configuration wins; queued calls are admitted if it grew."""
        self.limit = limit
        self.budget = limit if budget is None else budget
        self._admit()

    def _release(self) -> None:
        self.active -= 1
        self._admit()

    def _admit(self) -> None:
        while self._waiters and self.active < self.limit:
            waiter = self._waiters.popleft()
            if not waiter.done():
                self._take()
                waiter.set_result(None)

    def note_outcome(self, exc: BaseException | None) -> None:
        """Record a finished call: busy replies back off, answers reset."""
        if exc is None:
            self.note_success()
        elif isinstance(exc, TrueNASAPIBusyError) and not isinstance(exc, _LimiterBusyError):
            self.note_busy()

    async def admit(self) -> None:
        """Take one slot, failing fast while backing off. Pair with `_release`."""
        self.check_open()
        await self._acquire()
        try:
            # A busy reply may have arrived while this call was queued.
            self.check_open()
        except BaseException:
            self._release()
            raise

    @asynccontextmanager
    async def slot(self):
        await self.admit()
        try:
            yield
        except BaseException as exc:
            # Record it before releasing, so the next queued call sees it.
            self.note_outcome(exc)
            raise
        else:
            self.note_outcome(None)
        finally:
            self._release()


# One limiter per appliance and event loop. Keyed by the normalized endpoint so
# every client for the same appliance (including the one a config reload
# builds) shares it; asyncio primitives cannot cross event loops.
#
# Each service process (read UI, history, admin) has its own limiters, so a
# limiter admits only this process's share of the appliance's configured
# total, chosen by APP_SERVICE_ROLE (see `split_max_concurrent_calls`). With
# the shares adding up to the total, the processes together stay within it
# without sharing any state. A process with no role keeps the whole total.
_LIMITERS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, MiddlewareCallLimiter]] = (
    weakref.WeakKeyDictionary()
)


def middleware_call_limiter(config: TrueNASConfig, *, system_id: str | None = None) -> MiddlewareCallLimiter:
    loop = asyncio.get_running_loop()
    per_loop = _LIMITERS.setdefault(loop, {})
    key = build_websocket_url(config.host)
    role = current_service_role()
    budget = effective_max_concurrent_calls(config)
    limit = split_max_concurrent_calls(budget, role)
    limiter = per_loop.get(key)
    if limiter is None:
        limiter = per_loop[key] = MiddlewareCallLimiter(limit, budget=budget, role=role)
        logger.debug(
            "TrueNAS middleware call limit %s of %s for service role %s",
            limit, budget, role or "unset",
        )
    elif limiter.limit != limit or limiter.budget != budget or limiter.role != role:
        limiter.role = role
        limiter.set_limit(limit, budget=budget)
        logger.debug(
            "TrueNAS middleware call limit changed to %s of %s for service role %s",
            limit, budget, role or "unset",
        )
    if system_id:
        limiter.system_ids.add(system_id)
    return limiter


class MiddlewareCallLimitCollector:
    """Each configured system's middleware call limit and calls in flight (#1072).

    Read from the live limiters at scrape time; a limiter whose event loop has
    ended reports nothing. A system id stays on its appliance's limiter until
    the process restarts, so a system renamed or removed by a config reload
    keeps reporting under its old id until then. Systems that share one
    appliance endpoint share one limiter and report the same values.
    """

    _GAUGES = (
        ("call_limit", "Middleware calls this service process may have in flight against the system's appliance."),
        ("call_budget", "The appliance's configured max_concurrent_calls, shared by every service process."),
        ("calls_in_flight", "Middleware calls this service process has in flight against the appliance now."),
        ("calls_in_flight_peak", "Most middleware calls this service process has had in flight at once."),
    )

    def collect(self):
        rows: dict[tuple[str, str], list[int]] = {}
        for per_loop in list(_LIMITERS.values()):
            for limiter in list(per_loop.values()):
                for system_id in sorted(limiter.system_ids):
                    key = (limiter.role or "none", system_id)
                    values = [limiter.limit, limiter.budget, limiter.active, limiter.peak_active]
                    previous = rows.get(key)
                    if previous is None:
                        rows[key] = values
                    else:
                        # Two event loops in one process: in-flight calls add up.
                        rows[key] = [
                            max(previous[0], values[0]), max(previous[1], values[1]),
                            previous[2] + values[2], max(previous[3], values[3]),
                        ]
        for index, (name, documentation) in enumerate(self._GAUGES):
            family = GaugeMetricFamily(
                f"{METRICS_NAMESPACE}_truenas_middleware_{name}", documentation, labels=["role", "system_id"],
            )
            for (role, system_id), values in sorted(rows.items()):
                family.add_metric([role, system_id], values[index])
            yield family


REGISTRY.register(MiddlewareCallLimitCollector())


def is_method_unavailable(exc: BaseException) -> bool:
    """True when the platform reported that the called method does not exist.

    Read from the typed error name both dialects set, never from the message.
    """

    return isinstance(exc, TrueNASAPIError) and exc.errname == "ENOMETHOD"


def unusable_reply_error(method: str | None = None) -> TrueNASAPIError:
    """The fixed ``response_invalid`` failure for a reply this client cannot read."""

    return TrueNASAPIError(
        f"{method} returned an unusable reply." if method else "The websocket returned an unusable reply.",
        category="response_invalid",
        method=method,
    )


def ddp_reply_object(message: Any, method: str | None = None) -> dict[str, Any]:
    """A decoded DDP message, which must be an object; anything else is unusable."""

    if isinstance(message, dict):
        return message
    raise unusable_reply_error(method)


def build_jsonrpc_error(method: str, error: Any) -> TrueNASAPIError:
    """Map a JSON-RPC error object onto the app's typed API error."""

    # JSON-RPC 2.0 requires the error member to be an object; any other value
    # is an unusable reply, not a remote failure (#1313).
    if not isinstance(error, dict):
        return unusable_reply_error(method)
    code: int | None = None
    errname = reason = message_text = ""
    if isinstance(error, dict):
        code = bounded_remote_error_code(error.get("code"))
        message_text = str(error.get("message") or "").strip()
        data = error.get("data")
        if isinstance(data, dict):
            errname = str(data.get("errname") or "").strip()
            reason = str(data.get("reason") or "").strip()
    if code == JSONRPC_METHOD_NOT_FOUND and not errname:
        errname = "ENOMETHOD"
    errname_token = error_name_token(errname)
    if code == JSONRPC_METHOD_NOT_FOUND or errname_token == "ENOMETHOD":
        category = "method_unavailable"
    elif code == JSONRPC_TOO_MANY_CONCURRENT_CALLS or errname_token == "EBUSY":
        category = "busy"
    else:
        category = "remote_error"
    error_class = TrueNASAPIBusyError if category == "busy" else TrueNASAPIError
    return error_class(
        _api_failure_message(method, category, errname_token, code),
        errname=errname_token,
        reason=reason or message_text or None,
        code=code,
        category=category,
        method=method,
    )


def normalize_disk_inventory_rows(value: Any, *, source: str = "disk inventory") -> list[dict[str, Any]]:
    if isinstance(value, list):
        if len(value) > MAX_DISK_INVENTORY_ROWS:
            raise LocalServiceError(
                f"{source} returned {len(value)} rows; the supported maximum is {MAX_DISK_INVENTORY_ROWS}."
            )
        rows = value
    elif isinstance(value, dict):
        rows = [value]
    else:
        return []

    return [
        row
        for row in rows
        if isinstance(row, dict)
        and any(
            not isinstance(value := row.get(key), bool)
            and isinstance(value, (str, int))
            and bool(str(value).strip())
            for key in _DISK_IDENTITY_KEYS
        )
    ]


class _MiddlewareCallDispatcher:
    def __init__(self, ws: ClientConnection, *, limiter: MiddlewareCallLimiter | None = None) -> None:
        self.ws = ws
        self._limiter = limiter
        self._pending: dict[Any, tuple[str, asyncio.Future[Any], list[Any] | None]] = {}
        # Calls the client stopped waiting for after sending them. The
        # middleware keeps running them, so each keeps its limiter slot until
        # its reply arrives or this connection closes (#1072).
        self._orphaned: set[Any] = set()
        self._reader_task = asyncio.create_task(self._reader())

    def _next_request_id(self) -> Any:
        return str(uuid.uuid4())

    def _build_payload(self, request_id: Any, method: str, params: list[Any]) -> dict[str, Any]:
        return {
            "id": request_id,
            "msg": "method",
            "method": method,
            "params": params,
        }

    async def call(
        self, method: str, params: list[Any], *, timeout: Callable[[], float] | None = None,
    ) -> Any:
        """Send one call once the appliance's limiter admits it.

        ``timeout`` is read after admission, so time spent queued behind other
        calls to the same appliance does not count against this call's reply.
        """
        limiter = self._limiter
        if limiter is not None:
            await limiter.admit()
        unanswered: list[Any] = []
        keeps_slot = False
        try:
            if timeout is None:
                result = await self._call(method, params, unanswered)
            else:
                async with asyncio.timeout(timeout()):
                    result = await self._call(method, params, unanswered)
        except BaseException as exc:
            # Sent but unanswered: still running on the appliance.
            keeps_slot = bool(unanswered) and isinstance(exc, (TimeoutError, asyncio.CancelledError))
            if limiter is not None:
                limiter.note_outcome(exc)
            raise
        else:
            if limiter is not None:
                limiter.note_outcome(None)
            return result
        finally:
            # Whatever failed above, the slot is given back here or, for a
            # call still running, once by `_release_orphan` (#2041).
            if limiter is not None:
                if keeps_slot:
                    self._orphaned.add(unanswered[0])
                else:
                    limiter._release()

    def _release_orphan(self, request_id: Any) -> None:
        if request_id in self._orphaned:
            self._orphaned.discard(request_id)
            assert self._limiter is not None
            self._limiter._release()

    async def _call(self, method: str, params: list[Any], unanswered: list[Any] | None = None) -> Any:
        request_id = self._next_request_id()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._pending[request_id] = (method, future, unanswered)
        payload = self._build_payload(request_id, method, params)
        logger.debug("Calling TrueNAS websocket method %s", method)
        try:
            if unanswered is not None:
                # Counted as sent from the first byte: a cancelled send may
                # still have delivered the request.
                unanswered.append(request_id)
            await self.ws.send(json.dumps(payload))
            return await future
        finally:
            self._pending.pop(request_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                # A reader failure can settle this future while send() is still
                # blocked. Observe it even if cancellation prevents awaiting it.
                future.exception()
                if unanswered:
                    # Settled just as the caller gave up: no further reply
                    # will come to give the slot back (#2006).
                    unanswered.clear()

    async def close(self) -> None:
        # Once the connection closes no orphaned reply can arrive here.
        for request_id in list(self._orphaned):
            self._release_orphan(request_id)
        if not self._reader_task.done():
            self._reader_task.cancel()
        try:
            await self._reader_task
        except asyncio.CancelledError:
            pass
        except Exception:
            # Reader failures are delivered to every pending call. Re-raising the
            # same failure during cleanup can mask the call failure or caller
            # cancellation that initiated shutdown.
            pass

    async def _handle_message(self, message: Any) -> None:
        message = ddp_reply_object(message)
        if message.get("msg") == "ping":
            # DDP heartbeats are JSON messages, not WebSocket control frames.
            pong = {"msg": "pong"}
            if "id" in message:
                pong["id"] = message["id"]
            await self.ws.send(json.dumps(pong))
            return
        request_id = message.get("id")
        if not isinstance(request_id, str):
            return
        self._release_orphan(request_id)
        pending = self._pending.get(request_id)
        if pending is None:
            return
        method, future, unanswered = pending
        if unanswered:
            unanswered.clear()
        if message.get("msg") != "result":
            # A reply that answers a pending call with any other message kind
            # is unusable; settle the call now, as the single-call reader
            # does, instead of leaving it pending (#1313).
            if not future.done():
                future.set_exception(unusable_reply_error(method))
            return
        if future.done():
            return
        if "error" in message:
            future.set_exception(build_ddp_error(method, message["error"]))
        else:
            future.set_result(message.get("result"))

    async def _reader(self) -> None:
        try:
            while True:
                raw_message = await self.ws.recv()
                message = json.loads(raw_message)
                await self._handle_message(message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            for _method, future, _unanswered in self._pending.values():
                if not future.done():
                    future.set_exception(exc)
            raise


class _JsonRpcCallDispatcher(_MiddlewareCallDispatcher):
    """JSON-RPC 2.0 calls over one connection.

    Reuses the pending-call and reader lifecycle above; only the request shape,
    the id space (integers, unique per connection) and the response mapping
    differ. Keepalive is the WebSocket ping/pong the client library answers, not
    a DDP heartbeat message.
    """

    def __init__(
        self, ws: ClientConnection, *, request_ids: Iterator[int] | None = None,
        limiter: MiddlewareCallLimiter | None = None,
    ) -> None:
        self._request_ids = request_ids if request_ids is not None else itertools.count(1)
        super().__init__(ws, limiter=limiter)

    def _next_request_id(self) -> int:
        return next(self._request_ids)

    def _build_payload(self, request_id: Any, method: str, params: list[Any]) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        }

    async def _handle_message(self, message: dict[str, Any]) -> None:
        if not isinstance(message, dict) or "id" not in message:
            # Notifications carry no id and answer no call.
            return
        request_id = message.get("id")
        if not isinstance(request_id, int) or isinstance(request_id, bool):
            return
        self._release_orphan(request_id)
        pending = self._pending.get(request_id)
        if pending is None:
            return
        method, future, unanswered = pending
        if unanswered:
            unanswered.clear()
        if future.done():
            return
        error = message.get("error")
        if error is not None:
            future.set_exception(build_jsonrpc_error(method, error))
        else:
            future.set_result(message.get("result"))


def build_websocket_url(host: str) -> str:
    if "://" not in host:
        host = f"https://{host}"

    parsed = urlsplit(host)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    path = parsed.path.rstrip("/")
    path = f"{path}/websocket" if path else "/websocket"
    return urlunsplit((scheme, parsed.netloc, path, "", ""))


def build_jsonrpc_url(host: str, api_version: str = "current") -> str:
    if not TRUENAS_API_VERSION_PATTERN.fullmatch(api_version or ""):
        raise LocalServiceError(
            f"Unsupported TrueNAS api_version {api_version!r}; expected 'current' or a pinned 'vX.Y.Z'."
        )

    if "://" not in host:
        host = f"https://{host}"

    parsed = urlsplit(host)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    path = parsed.path.rstrip("/")
    return urlunsplit((scheme, parsed.netloc, f"{path}/api/{api_version}", "", ""))


def truenas_session_destination(config: TrueNASConfig) -> tuple[str, str | None]:
    """The WebSocket URL a `TrueNASWebsocketClient` session opens and the TLS server name it presents.

    The session is opened from this, and so is anything that has to know
    where it goes (the persisted-detail binding). The URL depends on the
    dialect (and, for JSON-RPC, the version); the server name is `None`
    without TLS.
    """
    if config.api_dialect == "jsonrpc":
        url = build_jsonrpc_url(config.host, config.api_version)
    else:
        url = build_websocket_url(config.host)
    return url, resolve_tls_server_name(config) if url.startswith("wss://") else None


@dataclass(slots=True)
class TrueNASRawData:
    enclosures: list[dict[str, Any]]
    disks: list[dict[str, Any]]
    pools: list[dict[str, Any]]
    disk_temperatures: dict[str, int]
    smart_test_results: list[dict[str, Any]]
    enclosure_query_failed: bool = False
    systems: list[dict[str, Any]] = field(default_factory=list)
    pool_devices: list[dict[str, Any]] = field(default_factory=list)
    ha_groups: list[dict[str, Any]] = field(default_factory=list)
    hw_disks: list[dict[str, Any]] = field(default_factory=list)
    hw_enclosures: list[dict[str, Any]] = field(default_factory=list)
    cli_disks: list[dict[str, Any]] = field(default_factory=list)
    cli_hw_disks: list[dict[str, Any]] = field(default_factory=list)
    cli_hw_enclosures: list[dict[str, Any]] = field(default_factory=list)
    cli_network_ports: list[dict[str, Any]] = field(default_factory=list)
    # QuantaStor requests that failed. Their lists above are unread, not empty (#1962).
    failed_requests: tuple[str, ...] = ()
    disk_temperatures_at: datetime | None = None


# #1072: a connection that closes while its login is still running leaves an
# API session behind on the appliance, so close waits for the login's reply
# for up to one call timeout, capped here.
LOGIN_SETTLE_MAX_SECONDS = 15.0


@dataclass(slots=True)
class _PendingLogin:
    request_id: Any = None
    # A send interrupted mid-frame leaves the connection unusable.
    sending: bool = False
    holds_slot: bool = False
    limiter: MiddlewareCallLimiter | None = None

    def release(self) -> None:
        if self.holds_slot and self.limiter is not None:
            self.holds_slot = False
            self.limiter._release()


# #537: how much longer than one call the whole phase may take before the
# remaining positions are reported instead of started.
SMART_BATCH_PHASE_DEADLINE_MULTIPLIER = 2
# Keep a whole-inventory deadline separate from the optional overview. CORE's
# `smart.test.results` alone can take several times one call's timeout on a
# large shelf. LED and single-disk SMART calls keep the plain timeout.
INVENTORY_DEADLINE_MULTIPLIER = 4
CORE_NVD = re.compile(r"nvd[0-9]{1,10}")


class connect(websocket_connect):
    """Follow a redirect only on the same scheme, host and port (#737).

    The library also follows one to another server, and the login would then
    send the API key there.
    """

    def process_redirect(self, exc: Exception) -> Exception | str:
        if isinstance(exc, InvalidStatus) and 300 <= exc.response.status_code < 400:
            location = exc.response.headers.get("Location")
            if location is not None and not redirect_keeps_origin(self.uri, urljoin(self.uri, location)):
                return LocalServiceError(
                    "The Host address redirects to another address, so the API key was not sent. "
                    "Set Host to the final address, with https:// and the port if it needs one."
                )
        return super().process_redirect(exc)


class TrueNASWebsocketClient:
    """
    Minimal websocket client for TrueNAS middleware calls.

    Two wire dialects sit behind one call surface, chosen per host by
    `config.api_dialect`:

    * `ddp` (default) speaks the legacy `/websocket` endpoint that TrueNAS CORE
      and every SCALE release expose.
    * `jsonrpc` speaks the JSON-RPC 2.0 API at `/api/<api_version>` that SCALE
      25.04 and newer document as supported; CORE has no such endpoint.

    Both expose `auth.login_with_api_key` and method calls. We keep the call
    surface intentionally small: only the methods needed by this app live here.
    """

    def __init__(self, config: TrueNASConfig, *, system_id: str | None = None) -> None:
        self.config = config
        # Labels this client's limiter in metrics; never sent to the appliance.
        self.system_id = system_id
        # JSON-RPC ids must be unique per connection. One counter per client
        # keeps the handshake call and the dispatcher from colliding.
        self._jsonrpc_request_ids = itertools.count(1)

    @property
    def call_limiter(self) -> MiddlewareCallLimiter:
        """The limiter every client for this appliance shares (#1072)."""
        return middleware_call_limiter(self.config, system_id=self.system_id)

    @property
    def _uses_jsonrpc(self) -> bool:
        return self.config.api_dialect == "jsonrpc"

    def _endpoint_url(self) -> str:
        return truenas_session_destination(self.config)[0]

    def _make_dispatcher(self, ws: ClientConnection) -> _MiddlewareCallDispatcher:
        if self._uses_jsonrpc:
            return _JsonRpcCallDispatcher(ws, request_ids=self._jsonrpc_request_ids, limiter=self.call_limiter)
        return _MiddlewareCallDispatcher(ws, limiter=self.call_limiter)

    async def _run_operation(self, operation: Awaitable[Any], *, multiplier: int = 1) -> Any:
        """One monotonic budget for connect, authentication and all replies.

        Transport ping_timeout only measures WebSocket keepalive. Neither those
        frames nor application pings extend this operation's lifetime. Keep a
        separate owner so repeated caller cancellation cannot interrupt drainage,
        and a late send/close error cannot replace the timeout or cancellation.
        """
        owner = asyncio.ensure_future(operation)
        budget = self.config.timeout_seconds * multiplier
        try:
            done, _ = await asyncio.wait({owner}, timeout=budget)
            if not done:
                raise TimeoutError(f"TrueNAS operation did not complete within {budget:g}s.")
            return owner.result()
        except BaseException:
            owner.cancel()
            await self._drain_owned(owner)
            raise

    @staticmethod
    async def _drain_owned(owner: asyncio.Future[Any]) -> asyncio.CancelledError | None:
        cancelled = None
        while not owner.done():
            try:
                # wait() neither forwards cancellation nor abandons shield
                # futures which can report unobserved late failures.
                await asyncio.wait({owner})
            except asyncio.CancelledError as exc:
                cancelled = exc
        if not owner.cancelled():
            owner.exception()
        return cancelled

    async def fetch_all(self) -> TrueNASRawData:
        try:
            return await self._run_operation(self._fetch_all(), multiplier=INVENTORY_DEADLINE_MULTIPLIER)
        except TimeoutError:
            # A whole inventory read outlasting its budget means the middleware
            # is not keeping up; back off instead of starting the next one at
            # once. A single slow disk (#523) does not trigger this.
            self.call_limiter.note_busy()
            raise

    async def _fetch_all(self) -> TrueNASRawData:
        async with self._session() as ws:
            dispatcher = self._make_dispatcher(ws)

            async def fetch_enclosures() -> tuple[list[dict[str, Any]], bool]:
                try:
                    return await self._fetch_enclosures(dispatcher.call), False
                except TrueNASAPIError:
                    logger.warning(
                        "TrueNAS enclosure methods failed; retaining the other API payloads with degraded topology."
                    )
                    return [], True

            started = datetime.now(timezone.utc)
            fetch_tasks = [
                asyncio.create_task(fetch_enclosures()),
                asyncio.create_task(self._fetch_disks(dispatcher.call)),
                asyncio.create_task(self._fetch_pools(dispatcher.call)),
                asyncio.create_task(self._fetch_disk_temperatures(dispatcher.call)),
            ]
            gathered = asyncio.gather(*fetch_tasks)
            primary: BaseException | None = None
            try:
                # A reader failure must also interrupt calls blocked in send().
                await asyncio.wait({gathered, dispatcher._reader_task}, return_when=asyncio.FIRST_COMPLETED)
                if dispatcher._reader_task.done():
                    try:
                        dispatcher._reader_task.result()
                    except ConnectionClosed:
                        # A peer may close after delivering every reply. Only
                        # completed consumers can decide the operation outcome;
                        # incomplete calls (including blocked sends) still fail.
                        if not all(task.done() for task in fetch_tasks):
                            raise
                enclosure_result, disks, pools, disk_temperatures = await gathered
            except BaseException as exc:
                primary = exc
                raise
            finally:
                async def cleanup() -> None:
                    # gather() leaves siblings running after its first failure.
                    for task in fetch_tasks:
                        task.cancel()
                    await asyncio.gather(*fetch_tasks, gathered, return_exceptions=True)
                    await dispatcher.close()

                # Retain teardown even if cancellation arrives after an ordinary
                # failure has already started closing the reader.
                closing = asyncio.create_task(cleanup())
                cancelled = await self._drain_owned(closing)
                if cancelled is not None:
                    raise cancelled
                if primary is None:
                    closing.result()
            enclosures, enclosure_query_failed = enclosure_result
            return TrueNASRawData(
                enclosures=self._ensure_list(enclosures),
                disks=self._ensure_list(disks),
                pools=self._ensure_list(pools),
                disk_temperatures=disk_temperatures,
                disk_temperatures_at=started if self.config.platform == "core" and disk_temperatures else None,
                smart_test_results=[],
                enclosure_query_failed=enclosure_query_failed,
            )

    async def fetch_disk_sync_jobs(self) -> list[dict[str, Any]]:
        """Read bounded queue context without broadening the SSH sudo grants."""
        return await self._run_operation(self._fetch_disk_sync_jobs())

    async def _fetch_disk_sync_jobs(self) -> list[dict[str, Any]]:
        async with self._session() as ws:
            result = await self._call(ws, "core.get_jobs", [
                [["method", "=", "disk.sync_all"], ["state", "in", ["RUNNING", "WAITING"]]],
                {"limit": 32, "order_by": ["id"]},
            ])
        if not isinstance(result, list):
            raise TrueNASAPIError("TrueNAS returned unreadable disk sync queue context.")
        return [row for row in result[:32] if isinstance(row, dict)]

    def _smartctl_params(self, disk: str, args: list[str]) -> list[Any]:
        if self.config.platform == "core" and CORE_NVD.fullmatch(disk):
            # CORE 13: resolve the namespace now, not with cached controller arguments.
            return [disk, args, {"cache": False}]
        return [disk, args]

    async def fetch_disk_smartctl(self, disk_name: str, args: list[str] | None = None) -> str:
        return await self._run_operation(self._fetch_disk_smartctl(disk_name, args))

    async def _fetch_disk_smartctl(self, disk_name: str, args: list[str] | None = None) -> str:
        command_args = args or ["-a", "-j"]
        async with self._session() as ws:
            try:
                result = await self._call(ws, "disk.smartctl", self._smartctl_params(disk_name, command_args))
            except TrueNASAPIError as exc:
                if self.config.platform == "scale" and is_method_unavailable(exc):
                    raise LocalServiceError(
                        "Detailed SMART JSON is not available through the SCALE websocket API on this system.",
                        category="method_unavailable",
                        method="disk.smartctl",
                    ) from exc
                raise
            if not isinstance(result, str):
                raise TrueNASAPIError(
                    "disk.smartctl returned an unexpected payload type.",
                    category="response_invalid",
                    method="disk.smartctl",
                )
            return result

    async def smartctl_batch(
        self, disks: list[str], args: list[str] | None = None, *, max_concurrency: int,
        return_exceptions: bool = False,
    ) -> list[str] | list[str | BaseException]:
        """Fetch a bounded, positional SMART batch over one authenticated session.

        Fail fast without partial results or retries. The budget is request-local;
        duplicate disk names remain separate calls. Cancellation drains owned work
        before returning, including when the caller cancels more than once.

        With ``return_exceptions``, a failure that belongs to ONE disk - a
        middleware rejection for a device it cannot open or a name not in its
        disk table (#522), or a reply slower than the per-call deadline (#523) -
        is returned at that disk's position instead of discarding the whole
        batch. A failure of the session itself still raises: no result in it is
        trustworthy, and there is nothing to keep.
        """
        if type(max_concurrency) is not int or max_concurrency <= 0:
            raise ValueError("max_concurrency must be a positive integer.")
        if not isinstance(disks, (list, tuple)):
            raise ValueError("disks must be a finite list or tuple of disk names.")
        if len(disks) > MAX_DISK_INVENTORY_ROWS:
            raise LocalServiceError(f"SMART batch exceeds the supported maximum of {MAX_DISK_INVENTORY_ROWS} disks.")
        if any(not isinstance(disk, str) or not disk for disk in disks):
            raise ValueError("disks must contain nonempty string disk names.")
        if not disks:
            return []
        # Snapshot caller-owned containers before any await, without deduplication.
        # The appliance's call limit caps the batch width too (#1072), so a
        # grid cannot queue more workers than the limiter will ever admit.
        width = min(max_concurrency, len(disks), self.call_limiter.limit)
        owner = asyncio.create_task(self._run_smartctl_batch(
            list(disks), list(args or ["-a", "-j"]), width,
            return_exceptions=bool(return_exceptions),
        ))
        try:
            await asyncio.wait({owner})
        except asyncio.CancelledError:
            owner.cancel()
            # wait() doesn't propagate repeated cancellation into the cleanup
            # owner (nor leave abandoned shield futures with late exceptions).
            while not owner.done():
                try:
                    await asyncio.wait({owner})
                except asyncio.CancelledError:
                    pass
            if not owner.cancelled():
                owner.exception()
            raise
        return owner.result()

    async def _run_smartctl_batch(
        self, disks: list[str], args: list[str], width: int, *, return_exceptions: bool = False,
    ) -> list[str] | list[str | BaseException]:
        session = self._session()
        async with asyncio.timeout(self.config.timeout_seconds):
            ws = await session.__aenter__()
        primary: BaseException | None = None
        dispatcher = self._make_dispatcher(ws)
        positions = iter(enumerate(disks))
        results: list[Any] = [""] * len(disks)
        # #537: the per-call deadline is per disk, so a shelf where every disk
        # stalls costs one timeout per round: 84 disks at width 12 held the
        # batch open for about seven of them. The phase carries its own
        # deadline, measured from the last disk that actually answered, so a
        # healthy long batch keeps going while a stalled one stops after a
        # bounded wait and reports the positions it never reached; the caller
        # falls back for those instead of waiting.
        phase_seconds = self.config.timeout_seconds * SMART_BATCH_PHASE_DEADLINE_MULTIPLIER
        loop = asyncio.get_running_loop()
        phase_deadline = loop.time() + phase_seconds

        def note_progress() -> None:
            nonlocal phase_deadline
            phase_deadline = max(phase_deadline, loop.time() + phase_seconds)

        async def worker() -> None:
            for position, disk in positions:
                remaining = phase_deadline - loop.time()
                if remaining <= 0:
                    expired = TimeoutError(
                        f"disk.smartctl for {disk!r} was not started within the "
                        f"{phase_seconds:g}s batch deadline."
                    )
                    if not return_exceptions:
                        raise expired
                    results[position] = expired
                    continue
                try:
                    # Waiting for a limiter slot is bounded by the phase too:
                    # timed-out calls keep their slots until they answer.
                    async with asyncio.timeout(remaining):
                        result = await dispatcher.call(
                            "disk.smartctl", self._smartctl_params(disk, args),
                            timeout=lambda: min(self.config.timeout_seconds, max(phase_deadline - loop.time(), 0.001)),
                        )
                except TrueNASAPIError as exc:
                    if self.config.platform == "scale" and is_method_unavailable(exc):
                        # Not about this disk: the method is absent, so nothing
                        # in this batch can succeed. Fail the whole batch.
                        raise LocalServiceError(
                            "Detailed SMART JSON is not available through the SCALE websocket API on this system.",
                            category="method_unavailable",
                            method="disk.smartctl",
                        ) from exc
                    if not return_exceptions:
                        raise
                    results[position] = exc
                    continue
                except TimeoutError as exc:
                    if not return_exceptions:
                        raise
                    # A reply slower than the per-call deadline belongs to this
                    # disk, not to the session: the dispatcher has already
                    # dropped the request id, so a late reply is discarded
                    # rather than settling another position, and the remaining
                    # workers keep draining the queue (#523). Reported as a
                    # named TimeoutError so the caller's log says which disk.
                    timeout_error = TimeoutError(
                        f"disk.smartctl for {disk!r} did not answer within "
                        f"{self.config.timeout_seconds:g}s."
                    )
                    timeout_error.__cause__ = exc
                    results[position] = timeout_error
                    continue
                if not isinstance(result, str):
                    payload_error = TrueNASAPIError(
                        "disk.smartctl returned an unexpected payload type.",
                        category="response_invalid",
                        method="disk.smartctl",
                    )
                    if not return_exceptions:
                        raise payload_error
                    results[position] = payload_error
                    continue
                results[position] = result
                note_progress()

        tasks = [asyncio.create_task(worker()) for _ in range(width)]
        gathered = asyncio.gather(*tasks)
        try:
            # A reader can fail while a worker is still inside send(). Wake the
            # batch immediately rather than waiting for that worker's deadline.
            await asyncio.wait({gathered, dispatcher._reader_task}, return_when=asyncio.FIRST_COMPLETED)
            if dispatcher._reader_task.done():
                try:
                    dispatcher._reader_task.result()
                except ConnectionClosed:
                    # Completed positions retain their results or application
                    # error; transport loss cannot complete unfinished workers.
                    if not all(task.done() for task in tasks):
                        raise
            await gathered
        except BaseException as exc:
            primary = exc
            raise
        finally:
            async def cleanup() -> None:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, gathered, return_exceptions=True)
                try:
                    await dispatcher.close()
                finally:
                    await session.__aexit__(
                        type(primary) if primary else None, primary,
                        primary.__traceback__ if primary else None,
                    )

            # Cancellation may arrive after a method already failed and cleanup
            # started. Keep reader/session teardown owned in that race too.
            closing = asyncio.create_task(cleanup())
            cancelled: asyncio.CancelledError | None = None
            while not closing.done():
                try:
                    await asyncio.wait({closing})
                except asyncio.CancelledError as exc:
                    cancelled = exc
            try:
                closing.result()
            except BaseException:
                if primary is None and cancelled is None:
                    raise
            if cancelled is not None:
                raise cancelled
        return results

    async def set_slot_status(self, enclosure_id: str, slot_number: int, status: str) -> None:
        await self._run_operation(self._set_slot_status(enclosure_id, slot_number, status))

    async def _set_slot_status(self, enclosure_id: str, slot_number: int, status: str) -> None:
        async with self._session() as ws:
            await self._call(ws, "enclosure.set_slot_status", [enclosure_id, slot_number, status])

    def _ssl_context(self) -> ssl.SSLContext | None:
        websocket_url = self._endpoint_url()
        if not websocket_url.startswith("wss://"):
            return None
        return build_tls_client_context(self.config)

    async def _perform_handshake(self, ws: ClientConnection, login: _PendingLogin) -> None:
        if not self._uses_jsonrpc:
            await ws.send(json.dumps({"msg": "connect", "version": "1", "support": ["1"]}))
            response = ddp_reply_object(json.loads(await ws.recv()))
            if response.get("msg") != "connected":
                raise TrueNASAPIError(
                    "Unexpected websocket handshake response.",
                    category="response_invalid",
                )
        # JSON-RPC 2.0 has no session handshake; authentication is the first call.
        if await self._login(ws, login) is not True:
            raise TrueNASAPIError(
                "TrueNAS API authentication failed.",
                category="authentication_failed",
            )

    async def _login(self, ws: ClientConnection, login: _PendingLogin) -> Any:
        """Authenticate, remembering a login that is still in flight.

        The middleware runs every call, the login included, as a detached task
        and registers the session's close-time logout only when the login
        completes. If the socket closes first, the login still finishes and
        its session is never removed (#1072). `_session` therefore waits for
        a pending login's reply, within a bounded grace, before it closes.
        """
        limiter = self.call_limiter
        await limiter.admit()
        login.holds_slot = True
        login.limiter = limiter
        method = "auth.login_with_api_key"
        request_id, payload = self._request_payload(method, [self.config.api_key])
        logger.debug("Calling TrueNAS middleware method %s", method)
        login.sending = True
        await ws.send(json.dumps(payload))
        login.sending = False
        # Only a login the appliance has received can complete after close.
        login.request_id = request_id
        try:
            result = await self._await_reply(ws, method, request_id, login=login)
        except TrueNASAPIBusyError as exc:
            # Back off before the slot is released, like any other call.
            limiter.note_outcome(exc)
            login.request_id = None
            raise
        login.request_id = None
        # A login answer alone does not end a backoff: only a method answer
        # shows the appliance has capacity again.
        login.release()
        return result

    async def _settle_login(
        self, ws: ClientConnection, login: _PendingLogin, primary: BaseException | None,
    ) -> None:
        """Read until an interrupted login answers, for at most one call timeout.

        Only a timeout or cancellation leaves a healthy connection with a login
        still running. Any other failure, or a frame interrupted mid-send,
        means the connection cannot be read safely, so it closes at once.
        """
        try:
            if (
                login.request_id is not None
                and not login.sending
                and isinstance(primary, (TimeoutError, asyncio.CancelledError))
            ):
                async with asyncio.timeout(min(float(self.config.timeout_seconds), LOGIN_SETTLE_MAX_SECONDS)):
                    await self._await_reply(ws, "auth.login_with_api_key", login.request_id)
        except BaseException as exc:
            if not isinstance(exc, Exception):
                raise
            # The login's outcome no longer matters; only that it finished.
            if isinstance(exc, TimeoutError):
                logger.warning(
                    "TrueNAS login did not answer within the close grace; the appliance "
                    "may keep a stale API session until its middleware restarts."
                )
        finally:
            login.request_id = None
            login.release()

    async def _fetch_enclosures(self, call_method: MethodCaller) -> list[dict[str, Any]]:
        methods = ["enclosure.query", "enclosure2.query"]
        if self.config.platform == "scale":
            methods = ["enclosure2.query", "enclosure.query"]

        first_error: TrueNASAPIError | None = None
        for method in methods:
            try:
                result = await call_method(method, [])
            except TrueNASAPIError as exc:
                if first_error is None:
                    first_error = exc
                continue
            return self._ensure_list(result)

        assert first_error is not None
        raise first_error

    async def _fetch_disks(self, call_method: MethodCaller) -> list[dict[str, Any]]:
        try:
            query_payload = await call_method("disk.query", [[], {"extra": {"pools": True}}])
        except TrueNASAPIError:
            logger.warning("disk.query with extra.pools failed; retrying without extra options.")
            query_payload = await call_method("disk.query", [[]])
        query_disks = normalize_disk_inventory_rows(query_payload, source="disk.query")

        if self.config.platform != "scale":
            return query_disks

        try:
            details_payload = await call_method("disk.details", [])
        except TrueNASAPIError:
            logger.warning("disk.details failed on SCALE; continuing with disk.query only.")
            return query_disks

        detail_disks = self._flatten_disk_details(details_payload)
        if not detail_disks:
            return query_disks

        claims: AliasClaims[dict[str, Any]] = AliasClaims()
        for index, item in enumerate(detail_disks):
            for key in self._disk_lookup_keys(item):
                claims.add(key, item.get("name") or index, item)
        # Two disks can share a serial number. Then only their names tell whose details these are.
        detail_index = claims.unique()

        merged: list[dict[str, Any]] = []
        for disk in query_disks:
            detail = next((detail_index[key] for key in self._disk_lookup_keys(disk) if key in detail_index), None)
            if detail:
                merged.append({**detail, **disk})
            else:
                merged.append(disk)
        return merged

    async def _fetch_pools(self, call_method: MethodCaller) -> list[dict[str, Any]]:
        return self._ensure_list(await call_method("pool.query", []))

    async def _fetch_disk_temperatures(self, call_method: MethodCaller) -> dict[str, int]:
        try:
            temperatures = await call_method("disk.temperatures", [[]])
        except TrueNASAPIError:
            logger.warning("disk.temperatures failed; continuing without temperature overview.")
            return {}

        if isinstance(temperatures, dict):
            return {
                str(key): value
                for key, value in temperatures.items()
                if isinstance(value, int) and not (self.config.platform == "core" and isinstance(value, bool))
            }
        return {}

    async def _fetch_smart_test_results(self, call_method: MethodCaller) -> list[dict[str, Any]]:
        try:
            results = await call_method("smart.test.results", [])
        except TrueNASAPIError as exc:
            if self.config.platform == "scale" and is_method_unavailable(exc):
                logger.info("smart.test.results is unavailable on this SCALE system; continuing without SMART history.")
            else:
                logger.warning("smart.test.results failed; continuing without SMART test overview.")
            return []

        if isinstance(results, list):
            return [item for item in results if isinstance(item, dict)]
        return []

    @staticmethod
    def _flatten_disk_details(payload: Any) -> list[dict[str, Any]]:
        if isinstance(payload, dict):
            combined: list[dict[str, Any]] = []
            for bucket in ("used", "unused"):
                rows = payload.get(bucket)
                if isinstance(rows, list):
                    if len(combined) + len(rows) > MAX_DISK_INVENTORY_ROWS:
                        raise LocalServiceError(
                            "disk.details returned more than "
                            f"{MAX_DISK_INVENTORY_ROWS} rows; the supported maximum is "
                            f"{MAX_DISK_INVENTORY_ROWS}."
                        )
                    combined.extend(rows)
            payload = combined
        return normalize_disk_inventory_rows(payload, source="disk.details")

    @staticmethod
    def _disk_lookup_keys(disk: dict[str, Any]) -> list[str]:
        values = (
            disk.get("name"),
            disk.get("devname"),
            disk.get("identifier"),
            disk.get("serial"),
            disk.get("serial_lunid"),
            disk.get("lunid"),
        )
        return [
            str(value).strip().lower()
            for value in values
            if value is not None and str(value).strip()
        ]

    @asynccontextmanager
    async def _session(self):
        websocket_url, server_name = truenas_session_destination(self.config)
        ssl_context = self._ssl_context()

        if not self.config.api_key:
            raise LocalServiceError("TRUENAS_API_KEY is required for API access.")
        # Fail fast while backing off: no connection, no login.
        self.call_limiter.check_open()

        connection = connect(
            websocket_url,
            ssl=ssl_context,
            server_hostname=server_name if ssl_context else None,
            open_timeout=self.config.timeout_seconds,
            close_timeout=self.config.timeout_seconds,
            ping_interval=20,
            ping_timeout=self.config.timeout_seconds,
        )
        ws = await connection.__aenter__()
        primary: BaseException | None = None
        login = _PendingLogin()
        try:
            await self._perform_handshake(ws, login)
            yield ws
        except BaseException as exc:
            primary = exc
            raise
        finally:
            # Own context exit separately BEFORE awaiting it. The first cancel
            # can arrive after a result/error has already started close; letting
            # it reach close() would cancel the library's timeout/abort path.
            async def finish() -> None:
                try:
                    await self._settle_login(ws, login, primary)
                finally:
                    await connection.__aexit__(
                        type(primary) if primary is not None else None, primary,
                        primary.__traceback__ if primary is not None else None,
                    )

            closing = asyncio.create_task(finish())
            cancelled = await self._drain_owned(closing)
            if cancelled is not None:
                raise cancelled
            # Drain observes late close failures without replacing the original
            # authentication, method or cancellation error. Successful calls
            # still report an otherwise unmasked close failure.
            if primary is None:
                closing.result()

    async def _call(self, ws: ClientConnection, method: str, params: list[Any]) -> Any:
        async with self.call_limiter.slot():
            if self._uses_jsonrpc:
                return await self._call_jsonrpc(ws, method, params)
            return await self._call_ddp(ws, method, params)

    def _request_payload(self, method: str, params: list[Any]) -> tuple[Any, dict[str, Any]]:
        if self._uses_jsonrpc:
            request_id: Any = next(self._jsonrpc_request_ids)
            return request_id, {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        request_id = str(uuid.uuid4())
        return request_id, {"id": request_id, "msg": "method", "method": method, "params": params}

    async def _await_reply(
        self, ws: ClientConnection, method: str, request_id: Any, *, login: _PendingLogin | None = None,
    ) -> Any:
        if self._uses_jsonrpc:
            return await self._await_jsonrpc_reply(ws, method, request_id)
        return await self._await_ddp_reply(ws, method, request_id, login=login)

    async def _call_jsonrpc(self, ws: ClientConnection, method: str, params: list[Any]) -> Any:
        request_id, payload = self._request_payload(method, params)
        logger.debug("Calling TrueNAS JSON-RPC method %s", method)
        await ws.send(json.dumps(payload))
        return await self._await_jsonrpc_reply(ws, method, request_id)

    async def _await_jsonrpc_reply(self, ws: ClientConnection, method: str, request_id: Any) -> Any:
        while True:
            message = json.loads(await ws.recv())
            if not isinstance(message, dict):
                continue
            response_id = message.get("id")
            # Notifications carry no id; a reply for another id answers another call.
            if not isinstance(response_id, int) or isinstance(response_id, bool):
                continue
            if response_id != request_id:
                continue
            error = message.get("error")
            if error is not None:
                raise build_jsonrpc_error(method, error)
            return message.get("result")

    async def _call_ddp(self, ws: ClientConnection, method: str, params: list[Any]) -> Any:
        request_id, payload = self._request_payload(method, params)
        logger.debug("Calling TrueNAS websocket method %s", method)
        await ws.send(json.dumps(payload))
        return await self._await_ddp_reply(ws, method, request_id)

    async def _await_ddp_reply(
        self, ws: ClientConnection, method: str, request_id: Any, *, login: _PendingLogin | None = None,
    ) -> Any:
        while True:
            raw_message = await ws.recv()
            message = ddp_reply_object(json.loads(raw_message), method)
            msg_type = message.get("msg")

            if msg_type == "ping":
                pong = {"msg": "pong"}
                if "id" in message:
                    pong["id"] = message["id"]
                if login is not None:
                    login.sending = True
                await ws.send(json.dumps(pong))
                if login is not None:
                    login.sending = False
                continue

            if message.get("id") != request_id:
                continue

            if msg_type == "result":
                if "error" in message:
                    raise build_ddp_error(method, message["error"])
                return message.get("result")

            raise TrueNASAPIError(
                f"Unexpected response for {method}.",
                category="response_invalid",
                method=method,
            )

    @staticmethod
    def _ensure_list(value: Any) -> list[dict[str, Any]]:
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            return [value]
        return []
