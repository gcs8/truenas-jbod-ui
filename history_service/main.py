from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import sqlite3
import time
from collections.abc import Mapping
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from typing import Callable, NamedTuple, cast
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app import __version__
from app.env_values import env_log_level
from app.error_replies import error_reply, install_error_replies
from app.http_compression import SmartGZipMiddleware
from app.logging_config import configure_service_logging
from app.metrics import install_metrics
from app.script_json import register_script_json_filters
from app.services.history_status import project_public_collector_status
from app.services.release_status import ReleaseStatusService
from history_service import lost_history
from history_service.collector import (
    COLLECTION_PAUSED_REASON,
    HISTORY_COLLECTOR_STANDBY_NOTICE,
    SCOPE_SKIP_REASONS,
    HistoryCollectionAlreadyRunning,
    HistoryCollectionPaused,
    HistoryCollector,
)
from history_service.config import HistorySettings, get_history_settings
from history_service.domain import isoformat_utc, utcnow
from history_service.failed_disks import old_failures_notice
from history_service.operation_bounds import (
    HISTORY_READ_BUSY_DETAIL,
    HISTORY_READ_BUSY_HEADER,
    HISTORY_READ_RETRY_AFTER_SECONDS,
    MAX_CONCURRENT_BULK_HISTORY_READS,
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    BulkHistoryReadAdmission,
    HistoryBudgetExceeded,
    HistoryReadBusy,
    HistoryReadPlan,
    HistoryRequestShapeError,
    build_history_read_plan,
    count_history_rows,
    normalize_since_utc,
)
from history_service import restore_marker
from history_service.refresh_auth import (
    ManualRefreshAdmission,
    authorize_refresh_request,
    read_limited_request_body,
    read_refresh_document,
)
from history_service.startup import (
    DEFAULT_ATTEMPTS,
    DEFAULT_INITIAL_BACKOFF_SECONDS,
    HistoryStartupBusy,
    HistoryStartupError,
    open_history_store_with_retries,
)
from history_service.startup_migration import open_history_store_after_recovery
from history_service.segment_census import SegmentCensus
from history_service.segment_reader import HistoryStorageUnavailableError, SegmentCatalogMissingError
from history_service.sqlite_temp import configure_sqlite_temporary_directory
from history_service.store import HistoryStore

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
register_script_json_filters(templates.env)

configure_service_logging(
    log_level=env_log_level(),
    log_format=os.getenv("LOG_FORMAT", "text"),
    service_name="enclosure-history",
)


def build_history_store(settings: HistorySettings) -> HistoryStore:
    return HistoryStore(
        settings.sqlite_path,
        segment_catalog_path=settings.segment_catalog_path,
        permission_repair_enabled=settings.permission_repair_enabled,
        shared_dir_mode=settings.shared_dir_mode,
        shared_file_mode=settings.shared_file_mode,
    )


HISTORY_UNAVAILABLE_DETAIL = "History storage is unavailable; see the service logs."
SEGMENT_CATALOG_MISSING_REASON = (
    "Segmented history is configured but its catalog does not exist yet. Run the "
    "segmented-history migration or restore a segmented backup."
)
SEGMENT_CATALOG_UNREADABLE_REASON = (
    "Segmented history could not be read; see the service logs."
)


def _configured_history_directory() -> Path:
    """Where history lives, resolved for the operator line without creating it."""
    configured = (os.getenv("HISTORY_SQLITE_PATH") or "").strip()
    if configured:
        return Path(configured).parent
    return Path(HistorySettings().sqlite_path).parent


def open_history_runtime(
    *,
    attempts: int = DEFAULT_ATTEMPTS,
    initial_backoff_seconds: float = DEFAULT_INITIAL_BACKOFF_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[HistorySettings, HistoryStore]:
    """Load settings and open the store as one guarded operation.

    Settings loading creates the history directories, so a root-owned bind
    mount fails there first; it has to sit inside the retry boundary or the
    retries and the operator-facing explanation never run.
    """

    def factory() -> tuple[HistorySettings, HistoryStore]:
        loaded = get_history_settings()
        # SQLite's sort and VACUUM spill goes to the history volume whatever
        # TMPDIR the Compose file sets (#1094). This runs before the store
        # opens the database and before the collector starts any thread.
        configure_sqlite_temporary_directory(Path(loaded.sqlite_path).parent)
        # Required durable-state migrations complete inside an ordinary
        # `docker compose up -d`, including one interrupted by a restart. The
        # store's own admission runs first, so a database this build must not
        # write to is refused before recovery mutates it; if recovery cannot
        # complete, startup fails closed with one concise line instead of
        # looping a traceback and demanding a manual repair.
        return loaded, open_history_store_after_recovery(
            sqlite_path=loaded.sqlite_path,
            segment_catalog_path=loaded.segment_catalog_path,
            build_store=lambda: lost_history.open_and_note_start(loaded, build_history_store),
        )

    return open_history_store_with_retries(
        factory,
        directory=_configured_history_directory,
        attempts=attempts,
        initial_backoff_seconds=initial_backoff_seconds,
        sleep=sleep,
    )


def load_history_runtime(
    **kwargs: object,
) -> tuple[HistorySettings, HistoryStore | None, str | None]:
    """Open the runtime, or report why it is unavailable without re-raising.

    Docker restarts this container forever, and a restart does not change a
    directory's owner, so a terminal failure stays up and reports itself
    instead of looping the retries and the traceback.
    """
    try:
        loaded, opened = open_history_runtime(**kwargs)  # type: ignore[arg-type]
    except HistoryStartupError as exc:
        return HistorySettings(), None, exc.reason
    except HistoryStartupBusy:
        raise SystemExit(1) from None  # Logged. A restart helps here, a traceback does not.
    return loaded, opened, None


settings, store, startup_failure_reason = load_history_runtime()
collector = HistoryCollector(settings, store) if store is not None else None
logger = logging.getLogger(__name__)
# Informational census of older-format segments (#864). It only reads: no
# HistoryStore, no staging or state files. Unsegmented history has no segments.
segment_census = (
    SegmentCensus(catalog_path=Path(settings.segment_catalog_path), hot_path=Path(settings.sqlite_path))
    if store is not None and settings.segment_catalog_path is not None
    else None
)
refresh_admission = ManualRefreshAdmission(
    cooldown_seconds=settings.full_refresh_cooldown_seconds,
)
bulk_history_read_admission = BulkHistoryReadAdmission(
    max_concurrency=MAX_CONCURRENT_BULK_HISTORY_READS,
)
bulk_history_read_operations: set[asyncio.Task[Response]] = set()
HISTORY_COLLECTOR_ERROR_DETAIL = "History collector error; see service logs."
# Fixed-vocabulary diagnostics from history_service.diagnostics. They are safe to
# publish (no URLs, paths or appliance text), so the dashboard shows them next to
# the redacted last_error, which stays generic for the main UI projection.
HISTORY_DIAGNOSTIC_STATUS_FIELDS = (
    # Durable quarantine-recovery state (#417). It rides beside the exact public
    # allowlist rather than inside it: the allowlist lives in the demo source
    # graph, and this service's own dashboard and /healthz are where the
    # recovery indication has to be visible.
    "history_recovery_required",
    "history_quarantined_at",
    "history_lost_notice",
    "history_collection_paused",
    "history_collection_paused_at",
    "last_error_kind",
    "last_error_summary",
    "last_retention_error_kind",
    "last_retention_skip_reason",
    "last_retention_skip_until",
    "invalid_power_on_hours_count",
    "last_retention_ran_without_backup",
    "last_backup_error",
    "last_backup_error_kind",
    "collector_starting",
    "retention_consecutive_failures",
    "collector_standby_notice",
    # Failed disks and the age of that result (#2063). Without them a disk
    # that cannot be read any more looks like no failed disk.
    "last_smart_failure_evidence_disks",
    "last_smart_failure_evidence_at",
    "last_smart_failure_unread_disks",
    "last_smart_failure_unread_at",
)
SLOT_HISTORY_METRIC_LIMITS: dict[str, int] = {
    "temperature_c": 96,
    "bytes_read": 60,
    "bytes_written": 60,
    "annualized_bytes_read": 60,
    "annualized_bytes_written": 60,
    "power_on_hours": 60,
}


def _duplicate_key_rejector(pairs: list[tuple[str, object]]) -> dict[str, object]:
    payload: dict[str, object] = {}
    for key, value in pairs:
        if key in payload:
            raise ValueError("duplicate JSON key")
        payload[key] = value
    return payload


def _history_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, HistoryBudgetExceeded):
        return error_reply(f"History request exceeds {exc.limit_name} limit.", 413, limit=exc.limit)
    return error_reply("History request shape is invalid.", 422)


def _normalized_optional_since(since: str | None) -> str | None:
    if not since:
        return since
    try:
        return normalize_since_utc(since)
    except HistoryRequestShapeError as exc:
        raise HTTPException(status_code=422, detail="History request shape is invalid.") from exc


def _encode_compact_json(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        indent=None,
        separators=(",", ":"),
    ).encode("utf-8")


def _json_key_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "null"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Out of range float values are not JSON compliant")
        return repr(value)
    raise TypeError("History response JSON object keys must be strings or scalar values.")


def _encode_bounded_history_payload(payload: dict[str, object]) -> tuple[bytes, int]:
    """Encode each data field once and include the exact final size in the budget."""
    budget = payload.get("budget")
    if not isinstance(budget, dict):
        encoded = _encode_compact_json(payload)
        return encoded, len(encoded)

    # Encode every non-budget top-level field once in C, then encode the tiny
    # budget dict with its exact fixed-point byte length so the multi-MiB
    # histories/scopes body is never serialized twice.
    parts: list[bytes] = []
    budget_key_encoded = _encode_compact_json("budget") + b":"
    budget_slot_index: int | None = None
    for key, item in payload.items():
        if key == "budget":
            budget_slot_index = len(parts)
            parts.append(b"")
        else:
            parts.append(_encode_compact_json(_json_key_text(key)) + b":" + _encode_compact_json(item))

    budget["response_bytes"] = 0
    budget_zero_encoded = budget_key_encoded + _encode_compact_json(budget)
    other_bytes = sum(len(part) for part in parts) + 2 + max(0, len(parts) - 1)
    size_without_digits = other_bytes + len(budget_zero_encoded) - 1
    digit_count = len(str(size_without_digits + 1))
    response_bytes = size_without_digits + digit_count
    if len(str(response_bytes)) != digit_count:
        response_bytes = size_without_digits + len(str(response_bytes))
    budget["response_bytes"] = response_bytes
    final_budget_encoded = budget_key_encoded + _encode_compact_json(budget)
    assert budget_slot_index is not None
    parts[budget_slot_index] = final_budget_encoded
    encoded = b"{" + b",".join(parts) + b"}"
    return encoded, response_bytes


def bounded_history_json_response(
    payload: dict[str, object],
    *,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> Response:
    encoded, response_bytes = _encode_bounded_history_payload(payload)
    if len(encoded) > max_bytes:
        return error_reply("History response exceeds serialized byte limit.", 413, limit=max_bytes)
    if len(encoded) != response_bytes:
        raise RuntimeError("History response byte accounting mismatch.")
    return Response(content=encoded, media_type="application/json")


async def _execute_history_plan(plan: HistoryReadPlan) -> tuple[list[dict[str, object]], int]:
    scope_payloads: list[dict[str, object]] = []
    returned_rows = 0
    for scope in plan.scopes:
        histories = await asyncio.to_thread(
            store.list_scope_history,
            scope.system_id,
            scope.enclosure_id,
            slots=list(scope.slots),
            event_limit=plan.event_limit,
            since=plan.since,
            now=plan.accepted_at,
            metric_limits=dict(plan.metric_limits),
        )
        returned_rows += count_history_rows(histories.values())
        if returned_rows > plan.projected_rows:
            raise HistoryBudgetExceeded("returned_rows", returned_rows, plan.projected_rows)
        scope_payloads.append(
            {
                "system_id": scope.system_id,
                "enclosure_id": scope.enclosure_id,
                "histories": histories,
            }
        )
    return scope_payloads, returned_rows


async def _execute_admitted_history_plan(
    plan: HistoryReadPlan,
    render: Callable[[list[dict[str, object]], int], Response],
) -> Response:
    admission = bulk_history_read_admission
    if not admission.try_acquire():
        raise HistoryReadBusy(HISTORY_READ_BUSY_DETAIL)

    async def execute_and_release() -> Response:
        try:
            scope_payloads, returned_rows = await _execute_history_plan(plan)
            return await asyncio.to_thread(render, scope_payloads, returned_rows)
        finally:
            admission.release()

    operation = asyncio.create_task(execute_and_release())
    bulk_history_read_operations.add(operation)
    operation.add_done_callback(_finish_bulk_history_operation)
    await asyncio.wait((operation,))
    return operation.result()


def _finish_bulk_history_operation(operation: asyncio.Task[Response]) -> None:
    bulk_history_read_operations.discard(operation)
    if not operation.cancelled():
        operation.exception()


def _history_read_busy_response() -> JSONResponse:
    return error_reply(
        HISTORY_READ_BUSY_DETAIL,
        503,
        headers={
            "Retry-After": str(HISTORY_READ_RETRY_AFTER_SECONDS),
            HISTORY_READ_BUSY_HEADER: "1",
        },
    )


def read_collector_status(**options: bool) -> dict[str, object]:
    """The collector's status, and what to do if this database replaced a lost one (#2059)."""
    status = collector.status(**options)
    if (
        isinstance(status, dict)
        and status.get("history_recovery_required") is not None
        and isinstance(getattr(store, "file_path", None), (str, os.PathLike))
    ):
        loss = lost_history.known_loss(store, settings, own=True, probe=bool(options.get("probe")))
        if loss is not None:
            return status | {"history_recovery_required": True, "history_lost_notice": lost_history.describe(loss)}
        if status.get("history_recovery_required"):
            return status | {"history_lost_notice": None}
    return status


def public_collector_status(
    status: object,
    *,
    last_error_detail: str = HISTORY_COLLECTOR_ERROR_DETAIL,
) -> dict[str, object]:
    projected = project_public_collector_status(
        status,
        last_error_detail=last_error_detail,
    )
    if not projected:
        return projected
    if isinstance(status, Mapping):
        for field in HISTORY_DIAGNOSTIC_STATUS_FIELDS:
            if field in status:
                projected[field] = status[field]
        if "last_skipped_scopes" in status:
            projected["last_skipped_scopes"] = public_skipped_scopes(status["last_skipped_scopes"])
    return projected


SKIPPED_SCOPE_TEXT_FIELDS = ("system_id", "system_label", "enclosure_id", "enclosure_label")


def public_skipped_scopes(value: object) -> list[dict[str, object]] | None:
    """Scopes the last scan skipped, rebuilt from an allowlist (#927).

    Labels and ids pass through as text; the reason is a known code, and the
    detail is that code's fixed sentence, never collector-supplied text. A
    malformed list is unknown (None), not a shorter list that reads as fewer
    skips.
    """

    if not isinstance(value, list):
        return None
    projected: list[dict[str, object]] = []
    for entry in value:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("system_id"), str):
            return None
        reason = entry.get("reason")
        code = reason if isinstance(reason, str) and reason in SCOPE_SKIP_REASONS else "untrusted"
        projected.append(
            {
                **{
                    field: entry.get(field) if isinstance(entry.get(field), str) else None
                    for field in SKIPPED_SCOPE_TEXT_FIELDS
                },
                "reason": code,
                "detail": SCOPE_SKIP_REASONS[code],
            }
        )
    return projected


def skipped_scopes_label(value: object) -> str:
    """One line for the dashboard: 'System / Enclosure: reason.' per skipped scope."""

    if not isinstance(value, list):
        return "not recorded"
    if not value:
        return "none"
    parts = []
    for entry in value:
        if not isinstance(entry, Mapping):
            return "not recorded"
        name = entry.get("system_label") or entry.get("system_id") or "unknown system"
        enclosure = entry.get("enclosure_label") or entry.get("enclosure_id")
        parts.append(f"{name} / {enclosure}: {entry.get('detail')}" if enclosure else f"{name}: {entry.get('detail')}")
    return " ".join(parts)


def failed_disks_label(status: Mapping[str, object]) -> str:
    """How many disks SMART last reported as failed, and whether that result is old (#2063)."""

    count = status.get("last_smart_failure_evidence_disks", "")
    if count is None:
        return "not read"
    if not isinstance(count, int) or isinstance(count, bool):
        return "not recorded"
    if count == 0:
        return "none" if status.get("last_smart_failure_evidence_at") else "not read"
    old = status.get("last_smart_failure_unread_disks")
    notice = old_failures_notice(old, status.get("last_smart_failure_unread_at"))
    if notice is None:
        return str(count)
    return notice if old == count else f"{count} in total. {notice}"


def refresh_cooldown_status() -> dict[str, object]:
    """Publish the full-refresh cooldown deadline the dashboard renders.

    It sits beside the collector status rather than inside it: the collector
    status is an exact allowlist (app/services/history_status.py), and the
    cooldown belongs to this service's manual refresh admission, not to a
    collection pass.
    """

    cooldown = refresh_admission.cooldown_state()
    remaining = int(cooldown["seconds_remaining"])
    return {
        "full_refresh_cooldown_seconds": int(cooldown["cooldown_seconds"]),
        "full_refresh_cooldown_seconds_remaining": remaining,
        "full_refresh_available_at": (
            isoformat_utc(utcnow() + timedelta(seconds=remaining)) if remaining > 0 else None
        ),
    }


def safe_http_url(value: object) -> str:
    url = str(value or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return url


@lru_cache
def get_release_status_service() -> ReleaseStatusService:
    return ReleaseStatusService(
        current_version=__version__,
        enabled=settings.release_check_enabled,
        repo_full_name=settings.release_check_repo,
        interval_seconds=settings.release_check_interval_seconds,
        timeout_seconds=settings.release_check_timeout_seconds,
    )


@asynccontextmanager
async def lifespan(_: FastAPI):
    if collector is None:
        # Storage is unavailable; /healthz reports the reason and every other
        # route answers 503 rather than the service crash-looping.
        yield
        return
    release_task = asyncio.create_task(get_release_status_service().run_periodic_refresh())
    await collector.start()
    try:
        yield
    finally:
        if release_task is not None and not release_task.done():
            release_task.cancel()
            try:
                await release_task
            except asyncio.CancelledError:
                pass
        await collector.stop()


app = FastAPI(title=settings.app_name, version=__version__, lifespan=lifespan)
install_error_replies(app)


def interrupted_restore_reason() -> str | None:
    """What to do about an interrupted restore, also one since this process started (#1967)."""
    same = str(startup_failure_reason).startswith(restore_marker.SUMMARY)
    if interrupted := restore_marker.notice("history", _configured_history_directory()):
        return interrupted if same or not startup_failure_reason else f"{interrupted} {startup_failure_reason}"
    if same:
        return restore_marker.REPAIRED
    return None


@app.exception_handler(HistoryStartupError)
async def history_storage_stopped(request: Request, exc: HistoryStartupError) -> Response:
    if request.url.path == "/":
        return HTMLResponse(restore_marker.page(exc.reason), status_code=503)
    return error_reply(exc.reason, 503)


@app.exception_handler(HistoryStorageUnavailableError)
@app.exception_handler(sqlite3.Error)
async def history_storage_unavailable(request: Request, exc: Exception) -> JSONResponse:
    logger.warning("History storage read failed: %s", type(exc).__name__)
    return error_reply(HISTORY_UNAVAILABLE_DETAIL, 503)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
app.add_middleware(SmartGZipMiddleware, minimum_size=512, compresslevel=5)
install_metrics(app, service_name="enclosure-history", version=__version__)


@app.middleware("http")
async def _refuse_while_storage_is_unavailable(request: Request, call_next):
    """Answer 503 everywhere but the probes while the store could not open."""
    if store is None and request.url.path not in {"/healthz", "/livez", "/metrics"}:
        if reason := await asyncio.to_thread(interrupted_restore_reason):
            return await history_storage_stopped(request, HistoryStartupError(reason))
        return error_reply(HISTORY_UNAVAILABLE_DETAIL, 503)
    return await call_next(request)


class HistorySummary(NamedTuple):
    counts: dict[str, object]
    counts_exact: bool
    scopes: list[dict[str, object]]
    size_bytes: int | None
    degraded_reason: str | None
    counts_deferred_reason: str | None = None


EXACT_COUNTS_DEFERRED_REASON = (
    "Exact counts are deferred while history indexes build; totals come from tracked counts."
)


def _read_exact_counts_unless_deferred() -> tuple[dict[str, object], list[dict[str, object]]] | None:
    """Exact counts and per-scope activity counts, or None while an index builds.

    The exact path scans the history tables. A deferred index build reads
    those same tables, so the two do not run together (#1092); the caller
    answers from tracked counts and says why.
    """
    gate = getattr(store, "exact_count_scan", None)
    admission = gate() if callable(gate) else None
    if not isinstance(admission, AbstractContextManager):
        admission = nullcontext(True)
    with admission as admitted:
        if admitted is False:
            return None
        counts = cast(dict[str, object], store.counts())
        scopes = store.list_scopes(include_activity_counts=True)
        return counts, scopes


async def read_history_summary(exact_counts: bool, *, degrade_missing_catalog: bool) -> HistorySummary:
    """Counts, scopes and size for the page, its overview poll and refresh replies.

    With ``degrade_missing_catalog`` (the page and GET /api/history/overview
    only), a segmented deployment whose catalog does not exist yet answers
    degraded content (#833): no counts, no scopes, an unknown size, and the
    reason /healthz gives for it (#663). Otherwise, and for every other
    storage failure, the error still reaches the storage-unavailable handler.
    """
    counts_deferred_reason: str | None = None
    try:
        exact = await asyncio.to_thread(_read_exact_counts_unless_deferred) if exact_counts else None
        if exact is not None:
            counts, scopes = exact
        else:
            if exact_counts:
                counts_deferred_reason = EXACT_COUNTS_DEFERRED_REASON
            counts = cast(dict[str, object], await asyncio.to_thread(store.estimated_counts))
            scopes = await asyncio.to_thread(store.list_scopes, include_activity_counts=False)
        size_bytes = await asyncio.to_thread(store.database_size_bytes)
    except SegmentCatalogMissingError:
        if not degrade_missing_catalog:
            raise
        return HistorySummary({}, False, [], None, SEGMENT_CATALOG_MISSING_REASON)
    counts_exact = exact is not None or counts.get("estimated") is False
    return HistorySummary(counts, counts_exact, scopes, size_bytes, None, counts_deferred_reason)


@app.get("/", response_class=HTMLResponse)
async def index(request: Request, exact_counts: bool = Query(default=False)) -> HTMLResponse:
    status = public_collector_status(await asyncio.to_thread(read_collector_status))
    summary = await read_history_summary(exact_counts, degrade_missing_catalog=True)
    disk = await asyncio.to_thread(database_disk_metrics, degrade_missing_catalog=True)
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        build_dashboard_context(
            request=request,
            status=status,
            counts=summary.counts,
            scopes=summary.scopes,
            app_version=__version__,
            release_status=get_release_status_service().snapshot(),
            database_size_bytes=summary.size_bytes,
            reclaimable_bytes=disk["reclaimable_bytes"],
            main_file_size_bytes=disk["main_file_size_bytes"],
            backup_footprint=disk["backup_footprint"],
            refresh=refresh_cooldown_status(),
            degraded_reason=summary.degraded_reason,
            segment_conversion=await asyncio.to_thread(segment_conversion_status),
        ),
    )


def segment_conversion_status() -> dict[str, object] | None:
    """The cached segment census, or None for unsegmented history (#864).

    It reports which older segments lack the released chronological indexes.
    Nothing converts them yet, so this is a census, not migration progress,
    and no census result makes history degraded.
    """

    if segment_census is None:
        return None
    try:
        return segment_census.summary()
    except Exception:  # noqa: BLE001 - an informational census never breaks health.
        logger.warning("History segment census summary failed.", exc_info=True)
        return None


@app.get("/healthz")
async def healthz() -> JSONResponse:
    """Three-level history health (#429), matching the main UI.

    ``ok`` and ``degraded`` answer HTTP 200: a failed collection pass usually
    means a monitored system is unreachable, which is outside this container.
    ``down`` answers HTTP 503 for startup failure or persistent storage
    contention beyond the configured readiness grace period.
    """
    stopped_reason = await asyncio.to_thread(interrupted_restore_reason) or startup_failure_reason
    if stopped_reason is not None or collector is None or store is None:
        return JSONResponse(
            {
                "status": "down",
                "detail": HISTORY_UNAVAILABLE_DETAIL,
                "reason": stopped_reason,
            },
            status_code=503,
        )
    collector_status = public_collector_status(await asyncio.to_thread(read_collector_status, probe=True))
    busy = collector_status.get("history_recovery_required", False) is None
    if collector.readiness_busy_expired(busy=busy, now=time.monotonic()):
        return JSONResponse(
            {
                "status": "down",
                "reason": "history_storage_busy_timeout",
                "detail": "History storage has remained busy past the readiness grace period.",
                "collector": collector_status,
            },
            status_code=503,
        )
    # A quarantine replaces an unreadable database with a fresh empty one. That
    # database works, so nothing sets last_error, but the service is running on
    # history it lost: grade it degraded until the recovery is acknowledged so
    # ordinary health cannot accept it as a healthy first installation (#417).
    # Degraded is defined (#456): the last background pass failed, the database
    # is read-only, cleanup failed twice in a row, or history needs recovery. A
    # failed manual refresh alone is shown in "Last error" but is not degraded.
    recovery_required = bool(collector_status.get("history_recovery_required"))
    # Damage found at run time pauses collection (#417); that outranks an
    # earlier quarantine because it is about the database in use right now.
    degraded_reason = (
        COLLECTION_PAUSED_REASON
        if collector_status.get("history_collection_paused")
        else str(collector_status.get("history_lost_notice") or "Earlier history was quarantined; recovery is required.")
        if recovery_required
        else await asyncio.to_thread(collector.degraded_reason)
    )
    old_failures = old_failures_notice(
        collector_status.get("last_smart_failure_unread_disks"), collector_status.get("last_smart_failure_unread_at")
    )
    if old_failures and old_failures not in (degraded_reason or ""):
        # Another reason must not hide that the failed-disk result is old (#2063).
        degraded_reason = f"{degraded_reason} {old_failures}" if degraded_reason else old_failures
    if not degraded_reason and busy:
        degraded_reason = "History storage is busy; recovery status is temporarily unknown."
    # Segmented history reads its catalog to size the database. A fresh
    # segmented deployment has no catalog until a migration or restore
    # publishes one, and a pending recovery marker also refuses the read.
    # Report those as degraded instead of failing the health route.
    database_size_bytes: int | None
    try:
        database_size_bytes = await asyncio.to_thread(store.database_size_bytes)
    except SegmentCatalogMissingError:
        # The store wraps read failures (#860); name this one as the dashboard does (#833).
        database_size_bytes = None
        degraded_reason = degraded_reason or SEGMENT_CATALOG_MISSING_REASON
    except FileNotFoundError as exc:
        database_size_bytes = None
        catalog_path = store.segment_catalog_path
        if catalog_path is not None and not os.path.lexists(catalog_path):
            degraded_reason = degraded_reason or SEGMENT_CATALOG_MISSING_REASON
        else:
            # A catalog that names a missing segment is damage, not a fresh install.
            logger.warning("History health could not size the database: %s", exc)
            degraded_reason = degraded_reason or SEGMENT_CATALOG_UNREADABLE_REASON
    except (OSError, ValueError) as exc:
        logger.warning("History health could not size the database: %s", exc)
        database_size_bytes = None
        degraded_reason = degraded_reason or SEGMENT_CATALOG_UNREADABLE_REASON
    payload = {
        "status": "degraded" if degraded_reason else "ok",
        "detail": degraded_reason or collector_status.get("collector_standby_notice"),
        "collector": collector_status,
        "database_size_bytes": database_size_bytes,
        # Informational only; it never changes status above (#864).
        "segment_conversion": await asyncio.to_thread(segment_conversion_status),
    }
    return JSONResponse(payload, status_code=200)


@app.get("/livez")
async def livez() -> JSONResponse:
    return JSONResponse(
        {
            "status": "ok",
            "version": __version__,
        },
        status_code=200,
    )


async def overview(exact_counts: bool = False, *, degrade_missing_catalog: bool = False) -> dict[str, object]:
    """The overview payload. Refresh replies reuse it with their shape unchanged."""
    summary = await read_history_summary(exact_counts, degrade_missing_catalog=degrade_missing_catalog)
    payload: dict[str, object] = {
        "collector": public_collector_status(await asyncio.to_thread(read_collector_status)),
        "refresh": refresh_cooldown_status(),
        "counts": summary.counts,
        "counts_exact": summary.counts_exact,
        "database": {
            "size_bytes": summary.size_bytes,
            **public_disk_metrics(
                await asyncio.to_thread(database_disk_metrics, degrade_missing_catalog=degrade_missing_catalog)
            ),
        },
        "scopes": summary.scopes,
    }
    if degrade_missing_catalog:
        # Null when stored history was read; otherwise why it shows nothing (#833).
        payload["degraded_reason"] = summary.degraded_reason
    if exact_counts:
        # Null when the exact counts were read; otherwise why they were not:
        # an index build was running, so the totals are the tracked ones (#1092).
        payload["counts_deferred_reason"] = summary.counts_deferred_reason
    return payload


@app.get("/api/history/overview")
async def overview_route(exact_counts: bool = Query(default=False)) -> dict[str, object]:
    return await overview(exact_counts, degrade_missing_catalog=True)


def _end_manual_turn() -> None:
    """Let another copy collect if this one still pauses after a failure."""
    lock = collector._collector_lock
    if collector.background_backoff_seconds_remaining > 0 and not (collector.collection_running or lock.held_elsewhere):
        lock.release()


@app.post("/api/history/refresh", response_model=None)
async def refresh_history(request: Request) -> dict[str, object] | JSONResponse:
    authorize_refresh_request(request, settings)
    normalized_mode = await read_refresh_document(request)
    if collector.collection_running:
        return JSONResponse(
            {
                "ok": False,
                "mode": normalized_mode,
                "detail": "History collection already running.",
            },
            status_code=409,
        )
    # Refuse a paused refresh before admission, so it does not start the
    # full-refresh cooldown for work it never did (#604).
    if (await asyncio.to_thread(collector.collection_pause))[0]:
        return JSONResponse(
            {"ok": False, "mode": normalized_mode, "detail": COLLECTION_PAUSED_REASON},
            status_code=409,
        )
    admission = await refresh_admission.try_acquire(normalized_mode)
    if not admission.accepted:
        detail = (
            "History full refresh is cooling down."
            if admission.status_code == 429
            else "History refresh already running."
        )
        headers = (
            {"Retry-After": str(admission.retry_after)}
            if admission.retry_after is not None
            else None
        )
        refusal_payload: dict[str, object] = {"ok": False, "mode": normalized_mode, "detail": detail}
        if admission.status_code == 429 and admission.retry_after is not None:
            refusal_payload["detail"] = f"{detail} Try again in {admission.retry_after} s."
            refusal_payload["retry_after_seconds"] = admission.retry_after
        return JSONResponse(
            refusal_payload,
            status_code=admission.status_code or 409,
            headers=headers,
        )
    refused = True  # Until this copy may collect: a refresh that ends before that starts no cooldown.
    try:
        # Only an admitted refresh takes the lock, so a refused one can't release it.
        if not await asyncio.to_thread(collector._collector_lock.acquire):
            return JSONResponse(
                {"ok": False, "mode": normalized_mode, "detail": HISTORY_COLLECTOR_STANDBY_NOTICE},
                status_code=409,
            )
        refused = False
        await collector.run_once(
            force_fast=True,
            force_slow=normalized_mode == "full",
            include_due_intervals=False,
            cached_root_only=normalized_mode == "fast",
        )
    except HistoryCollectionAlreadyRunning:
        refused = True
        return JSONResponse(
            {
                "ok": False,
                "mode": normalized_mode,
                "detail": "History collection already running.",
            },
            status_code=409,
        )
    except HistoryCollectionPaused:
        refused = True
        return JSONResponse(
            {
                "ok": False,
                "mode": normalized_mode,
                "detail": COLLECTION_PAUSED_REASON,
            },
            status_code=409,
        )
    except Exception as exc:  # noqa: BLE001 - report manual collection failures as structured API errors.
        logger.exception("Manual history %s refresh failed", normalized_mode)
        failure_detail = f"History {normalized_mode} refresh failed; see service logs."
        collector.last_error = failure_detail
        collector.record_failure_diagnostics(exc)
        try:
            payload = await overview(exact_counts=False)
            collector_payload = payload.get("collector")
            payload["collector"] = public_collector_status(
                collector_payload if isinstance(collector_payload, dict) else {},
                last_error_detail=failure_detail,
            )
        except Exception:  # noqa: BLE001 - keep the original refresh failure visible even if summary loading also fails.
            logger.exception("Manual history %s refresh failed while loading summary payload", normalized_mode)
            payload = {
                "collector": public_collector_status(await asyncio.to_thread(read_collector_status), last_error_detail=failure_detail),
                "counts": {},
                "counts_exact": False,
                "scopes": [],
                "refresh": refresh_cooldown_status(),
            }
        return JSONResponse(
            {
                "ok": False,
                "mode": normalized_mode,
                "detail": failure_detail,
                **payload,
            },
            status_code=500,
        )
    finally:
        _end_manual_turn()
        await refresh_admission.release(refused=refused)
    payload = await overview(exact_counts=False)
    return {
        "ok": True,
        "mode": normalized_mode,
        "detail": "History full refresh completed." if normalized_mode == "full" else "History fast refresh completed.",
        **payload,
    }


@app.get("/api/history/slots/{slot}/events")
async def slot_events(
    slot: int,
    system_id: str = Query(...),
    enclosure_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=1000),
) -> dict[str, object]:
    return {
        "events": await asyncio.to_thread(
            store.list_slot_events,
            system_id,
            enclosure_id,
            slot,
            limit=limit,
        ),
    }


@app.get("/api/history/slots/{slot}/metrics")
async def slot_metrics(
    slot: int,
    system_id: str = Query(...),
    enclosure_id: str | None = Query(default=None),
    metric_name: str | None = Query(default=None),
    since: str | None = Query(default=None),
    limit: int = Query(default=500, ge=1, le=5000),
) -> dict[str, object]:
    return {
        "samples": await asyncio.to_thread(
            store.list_metric_samples,
            system_id,
            enclosure_id,
            slot,
            metric_name=metric_name,
            limit=limit,
            since=_normalized_optional_since(since),
        ),
    }


@app.get("/api/history/slots/{slot}/bundle")
async def slot_history_bundle(
    slot: int,
    system_id: str = Query(...),
    enclosure_id: str | None = Query(default=None),
    since: str | None = Query(default=None),
    event_limit: int = Query(default=12, ge=1, le=1000),
) -> dict[str, object]:
    return await asyncio.to_thread(
        store.get_slot_history_bundle,
        system_id,
        enclosure_id,
        slot,
        event_limit=event_limit,
        metric_limits=SLOT_HISTORY_METRIC_LIMITS,
        since=_normalized_optional_since(since),
    )


@app.get("/api/history/scopes/slots")
async def scope_slot_history(
    system_id: str = Query(...),
    enclosure_id: str | None = Query(default=None),
    slots: list[int] | None = Query(default=None),
    metrics: list[str] | None = Query(default=None),
    since: str | None = Query(default=None),
    event_limit: int = Query(default=12),
    metric_limit: int = 60,
) -> Response:
    def render(scope_payloads: list[dict[str, object]], returned_rows: int) -> Response:
        histories = cast(dict[int, dict[str, object]], scope_payloads[0]["histories"])
        budget = plan.with_result(returned_row_count=returned_rows, response_bytes=0).budget_metadata()
        return bounded_history_json_response(
            {
                "histories": {
                    str(slot): {
                        "slot": slot,
                        "system_id": system_id,
                        "enclosure_id": enclosure_id,
                        "events": payload.get("events", []),
                        "metrics": payload.get("metrics", {}),
                        "sample_counts": payload.get("sample_counts", {}),
                        "latest_values": payload.get("latest_values", {}),
                        **({"metric_observations": payload["metric_observations"]} if payload.get("metric_observations") else {}),
                    }
                    for slot, payload in histories.items()
                },
                "budget": budget,
            },
        )

    try:
        plan = build_history_read_plan(
            scopes=[{"system_id": system_id, "enclosure_id": enclosure_id, "slots": slots or []}],
            metrics=metrics or SLOT_HISTORY_METRIC_LIMITS.keys(),
            since=since,
            event_limit=event_limit,
            metric_limit=metric_limit,
        )
        return await _execute_admitted_history_plan(plan, render)
    except HistoryReadBusy:
        return _history_read_busy_response()
    except (HistoryRequestShapeError, HistoryBudgetExceeded) as exc:
        raise HTTPException(
            status_code=413 if isinstance(exc, HistoryBudgetExceeded) else 422,
            detail=(
                f"History request exceeds {exc.limit_name} limit ({exc.limit})."
                if isinstance(exc, HistoryBudgetExceeded)
                else "History request shape is invalid."
            ),
        ) from exc


@app.post("/api/history/scopes/bundle")
async def scopes_history_bundle(request: Request) -> Response:
    try:
        body = await read_limited_request_body(
            request,
            limit=MAX_REQUEST_BYTES,
            detail=f"History request exceeds request_bytes limit ({MAX_REQUEST_BYTES}).",
        )
    except HTTPException as exc:
        return JSONResponse({"detail": exc.detail, "limit": MAX_REQUEST_BYTES}, status_code=exc.status_code)
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return _history_error_response(HistoryRequestShapeError("invalid content type"))
    try:
        document = json.loads(body, object_pairs_hook=_duplicate_key_rejector)
        if not isinstance(document, dict) or set(document) != {
            "scopes", "metrics", "since", "event_limit", "metric_limit"
        }:
            raise HistoryRequestShapeError("invalid document fields")
        plan = build_history_read_plan(
            scopes=document["scopes"],
            metrics=document["metrics"],
            since=document["since"],
            event_limit=document["event_limit"],
            metric_limit=document["metric_limit"],
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        if isinstance(exc, HistoryBudgetExceeded):
            return _history_error_response(exc)
        return _history_error_response(
            exc if isinstance(exc, HistoryRequestShapeError) else HistoryRequestShapeError("invalid document")
        )

    def render(scope_payloads: list[dict[str, object]], returned_rows: int) -> Response:
        budget = plan.with_result(returned_row_count=returned_rows, response_bytes=0).budget_metadata()
        return bounded_history_json_response({"scopes": scope_payloads, "budget": budget})

    # Other execution failures are storage/server failures, never document admission.
    try:
        return await _execute_admitted_history_plan(plan, render)
    except HistoryReadBusy:
        return _history_read_busy_response()
    except (HistoryRequestShapeError, HistoryBudgetExceeded) as exc:
        return _history_error_response(exc)


def collector_state_label(status: dict[str, object]) -> str:
    if not status.get("collector_running"):
        return "Stopped"
    return "Starting" if status.get("collector_starting") else "Running"


def format_count(value: object) -> str:
    if value is None:
        return "-"
    return f"{value}"


def database_disk_metrics(*, degrade_missing_catalog: bool = False) -> dict[str, object]:
    """Free pages, main-file size and backup footprint, read-only (#455).

    Shared by the page render and /api/history/overview so the dashboard's
    polling keeps these labels current (#597).
    """

    try:
        reclaimable_bytes = store.reclaimable_bytes()
    except SegmentCatalogMissingError:
        if not degrade_missing_catalog:
            raise
        # Degraded content (#833): free space is unknown, not a page failure.
        reclaimable_bytes = None
    return {
        "reclaimable_bytes": reclaimable_bytes,
        "main_file_size_bytes": store.main_file_size_bytes(),
        "backup_footprint": store.backup_footprint(
            settings.backup_dir,
            settings.long_term_backup_dir,
        ),
    }


def public_disk_metrics(disk: dict[str, object]) -> dict[str, object]:
    footprint = disk.get("backup_footprint")
    reclaimable = disk.get("reclaimable_bytes")
    main_file = int(disk.get("main_file_size_bytes") or 0)
    return {
        "reclaimable_bytes": reclaimable,
        "main_file_size_bytes": main_file,
        "reclaimable_label": reclaimable_label(reclaimable, main_file),  # type: ignore[arg-type]
        "backup_footprint": footprint,
        "backup_footprint_label": backup_footprint_label(footprint),  # type: ignore[arg-type]
    }


def reclaimable_label(reclaimable_bytes: int | None, main_file_size_bytes: int) -> str:
    """Free space inside the database file, as bytes and a share of that file.

    Free pages live in the main SQLite file, so the share divides by its size
    alone, never by a total that includes the -wal and -shm files (#597).
    """

    if reclaimable_bytes is None:
        return "unknown"
    if reclaimable_bytes <= 0 or main_file_size_bytes <= 0:
        return "0 B"
    share = min(100, round(100 * reclaimable_bytes / main_file_size_bytes))
    return f"{format_bytes(reclaimable_bytes)} ({share}%)"


def backup_footprint_label(footprint: dict[str, int] | None) -> str:
    """Disk used by the sidecar's own snapshot copies."""

    if not footprint or not footprint.get("copies"):
        return "no copies"
    copies = int(footprint["copies"])
    noun = "copy" if copies == 1 else "copies"
    return f"{format_bytes(int(footprint.get('bytes') or 0))} in {copies} {noun}"


def format_bytes(value: int) -> str:
    size = float(max(0, value))
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    unit = units[0]
    for candidate in units:
        unit = candidate
        if size < 1024 or candidate == units[-1]:
            break
        size /= 1024
    if unit == "B":
        return f"{int(size)} B"
    return f"{size:.1f} {unit}"


def _duration_seconds(value: object) -> float:
    if not isinstance(value, (int, float, str)):
        return 0.0
    try:
        return max(0.0, float(value or 0))
    except (TypeError, ValueError):
        return 0.0


def format_duration(value: object) -> str:
    seconds = _duration_seconds(value)
    minutes = int(seconds // 60)
    remainder = int(seconds % 60)
    if minutes <= 0:
        return f"{remainder}s"
    return f"{minutes}m {remainder}s"


def dashboard_activity_labels(status: dict[str, object]) -> tuple[str, str]:
    current_collection = "not running"
    if status.get("collection_running"):
        collection_kind = str(status.get("collection_kind") or "background")
        collection_duration = format_duration(status.get("collection_elapsed_seconds"))
        collection_activity = str(status.get("collection_activity") or "working")
        current_collection = (
            f"{collection_kind} for {collection_duration}: {collection_activity}"
        )
        return (
            current_collection,
            f"History {collection_kind} collection running for "
            f"{collection_duration}: {collection_activity}.",
        )

    backoff_seconds = status.get("background_backoff_seconds_remaining")
    if _duration_seconds(backoff_seconds) > 0:
        return (
            current_collection,
            "History background collection is backed off for "
            f"{format_duration(backoff_seconds)} after repeated failures.",
        )
    standby_notice = status.get("collector_standby_notice")
    if isinstance(standby_notice, str) and standby_notice:
        return current_collection, standby_notice
    return current_collection, ""


def collection_duration_label(value: object) -> str:
    if isinstance(value, (int, float)):
        return f"{float(value):.1f}s"
    return "not recorded"


def collection_inventory_label(value: object) -> str:
    if value is True:
        return "forced"
    if value is False:
        return "cached"
    return "not recorded"


def segment_census_errors_label(census: Mapping[str, object] | None) -> str:
    """One line naming segments the census could not authenticate (#864)."""

    if not census:
        return "none"
    errors = census.get("errors")
    if not isinstance(errors, list) or not errors:
        return "none"
    parts = []
    for error in errors:
        if not isinstance(error, Mapping):
            continue
        segment_id = error.get("segment_id")
        parts.append(f"{segment_id}: {error.get('reason')}" if segment_id else str(error.get("reason")))
    omitted = census.get("errors_omitted")
    if isinstance(omitted, int) and omitted > 0:
        parts.append(f"and {omitted} more")
    return "; ".join(parts) or "none"


def build_dashboard_context(
    *,
    request: Request,
    status: dict[str, object],
    counts: dict[str, object],
    scopes: list[dict[str, object]],
    app_version: str,
    release_status: dict[str, object] | None = None,
    database_size_bytes: int | None = 0,
    reclaimable_bytes: int | None = None,
    main_file_size_bytes: int | None = None,
    backup_footprint: dict[str, int] | None = None,
    refresh: dict[str, object] | None = None,
    degraded_reason: str | None = None,
    segment_conversion: dict[str, object] | None = None,
) -> dict[str, object]:
    release_payload = release_status or {}
    backoff_seconds = int(status.get("background_backoff_seconds_remaining") or 0)
    current_collection_label, collector_banner_text = dashboard_activity_labels(status)
    return {
        "request": request,
        "app_name": settings.app_name,
        "app_version": app_version,
        "status": status,
        "counts": counts,
        "scopes": scopes,
        # None means the size could not be read (#833), never an empty database.
        "database_size_label": "unknown" if database_size_bytes is None else format_bytes(database_size_bytes),
        "reclaimable_label": reclaimable_label(
            reclaimable_bytes,
            (database_size_bytes or 0) if main_file_size_bytes is None else main_file_size_bytes,
        ),
        "degraded_reason": degraded_reason,
        "backup_footprint_label": backup_footprint_label(backup_footprint),
        "release_summary": str(release_payload.get("summary") or "Checking for updates..."),
        "latest_url": safe_http_url(release_payload.get("latest_url")),
        "backoff_label": f"{backoff_seconds}s remaining" if backoff_seconds > 0 else "inactive",
        "collector_state_label": collector_state_label(status),
        "failed_disks_label": failed_disks_label(status),
        "skipped_scopes_label": skipped_scopes_label(status.get("last_skipped_scopes")),
        "current_collection_label": current_collection_label,
        "collector_banner_text": collector_banner_text,
        "direct_refresh_enabled": settings.refresh_auth_mode == "network",
        "last_collection_duration_label": collection_duration_label(
            status.get("last_collection_duration_seconds")
        ),
        "last_background_overrun_label": collection_duration_label(
            status.get("last_background_overrun_seconds")
        ),
        "segmented_history": settings.segment_catalog_path is not None,
        "last_retention_duration_label": collection_duration_label(
            status.get("last_retention_duration_seconds")
        ),
        "last_inventory_mode": collection_inventory_label(
            status.get("last_collection_inventory_forced")
        ),
        "format_count": format_count,
        "refresh": refresh or {},
        "status_json": json.dumps(status),
        "segment_conversion": segment_conversion,
        "segment_census_errors_label": segment_census_errors_label(segment_conversion),
        "segment_candidate_bytes_label": (
            format_bytes(segment_conversion["candidate_bytes"])
            if segment_conversion and isinstance(segment_conversion.get("candidate_bytes"), int)
            else "not counted yet"
        ),
    }
