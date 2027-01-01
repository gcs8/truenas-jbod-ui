from __future__ import annotations

import asyncio
import logging
import os
import platform
import time
from collections.abc import Callable
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from prometheus_client import (
    CONTENT_TYPE_LATEST, REGISTRY, CollectorRegistry, Counter, Gauge, Histogram, Info, generate_latest,
)
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from starlette.responses import JSONResponse, Response

from app.env_values import env_switch
from app.logging_config import INCLUDE_TRACEBACK_FIELD
from app.request_context import (
    REQUEST_ID_HEADER,
    generate_request_id,
    request_context,
    validate_request_id,
)

METRICS_NAMESPACE = "truenas_jbod_ui"
DEFAULT_METRICS_PATH = "/metrics"
HTTP_DURATION_BUCKETS = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
)
INVENTORY_DURATION_BUCKETS = HTTP_DURATION_BUCKETS + (120.0,)
logger = logging.getLogger("app.observability")

HTTP_REQUESTS_TOTAL = Counter(
    "http_requests_total",
    "Completed HTTP requests.",
    labelnames=("service", "method", "route", "status_code"),
    namespace=METRICS_NAMESPACE,
)
HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration in seconds.",
    labelnames=("service", "method", "route"),
    namespace=METRICS_NAMESPACE,
    buckets=HTTP_DURATION_BUCKETS,
)
HTTP_REQUESTS_IN_PROGRESS = Gauge(
    "http_requests_in_progress",
    "HTTP requests currently in progress.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
BUILD_INFO = Info(
    "build",
    "Static build metadata for the running service.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
SERVICE_UP = Gauge(
    "service_up",
    "Whether the service process is initialized.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_COLLECTION_RUNS_TOTAL = Counter(
    "history_collection_runs_total",
    "History collector passes.",
    labelnames=("service", "result"),
    namespace=METRICS_NAMESPACE,
)
HISTORY_COLLECTION_DURATION_SECONDS = Histogram(
    "history_collection_duration_seconds",
    "History collector pass duration in seconds.",
    labelnames=("service", "result"),
    namespace=METRICS_NAMESPACE,
    buckets=HTTP_DURATION_BUCKETS,
)
HISTORY_COLLECTOR_RUNNING = Gauge(
    "history_collector_running",
    "Whether the history collector background loop is running.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_COLLECTOR_STANDBY = Gauge(
    "history_collector_standby",
    "Whether this copy leaves collecting to another copy on the same database.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_COLLECTION_SCHEDULE_OVERRUN_SECONDS = Gauge(
    "history_collection_schedule_overrun_seconds",
    "Seconds by which the latest background collection exceeded its configured interval.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_COLLECTION_INTERVAL_SECONDS = Gauge(
    "history_collection_interval_seconds",
    "Configured interval between background history collection passes.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_COLLECTION_CONSECUTIVE_FAILURES = Gauge(
    "history_collection_consecutive_failures",
    "Consecutive background history collection failures.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_COLLECTION_FAILURE_BACKOFF_SECONDS = Gauge(
    "history_collection_failure_backoff_seconds",
    "Scheduled retry delay after the latest background collection failure.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_COLLECTION_FAILURE_BACKOFF_MAX_SECONDS = Gauge(
    "history_collection_failure_backoff_max_seconds",
    "Configured maximum background collection failure retry delay.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_SMART_FAILURE_EVIDENCE_DISKS = Gauge(
    "history_smart_failure_evidence_disks",
    "Physical disks whose last SMART reading had failure or predictive-failure evidence, also when that reading is old.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_MAX_TEMPERATURE_CELSIUS = Gauge(
    "history_max_temperature_celsius",
    "Maximum disk temperature in Celsius in the latest complete SMART evidence pass.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_SMART_EVIDENCE_TIMESTAMP = Gauge(
    "history_smart_evidence_timestamp_seconds",
    "Unix timestamp of the latest complete SMART alert-evidence pass.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_LAST_SCOPE_COUNT = Gauge(
    "history_last_scope_count",
    "Number of inventory scopes seen in the latest collector pass.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_TRACKED_SLOTS = Gauge(
    "history_tracked_slots",
    "Tracked slot rows currently stored by the history service.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_EVENT_COUNT = Gauge(
    "history_event_count",
    "Slot event rows currently stored by the history service.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_METRIC_SAMPLE_COUNT = Gauge(
    "history_metric_sample_count",
    "Metric sample rows currently stored by the history service.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_LAST_ERROR = Gauge(
    "history_last_error",
    "Whether the latest collector pass ended in an error.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_LAST_INVENTORY_TIMESTAMP = Gauge(
    "history_last_inventory_timestamp_seconds",
    "Unix timestamp of the last inventory snapshot seen by the collector.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_LAST_FAST_TIMESTAMP = Gauge(
    "history_last_fast_metrics_timestamp_seconds",
    "Unix timestamp of the last fast-metrics collection pass.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_LAST_SLOW_TIMESTAMP = Gauge(
    "history_last_slow_metrics_timestamp_seconds",
    "Unix timestamp of the last slow-metrics collection pass.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_LAST_SUCCESS_TIMESTAMP = Gauge(
    "history_last_success_timestamp_seconds",
    "Unix timestamp of the last successful history collector pass.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_LAST_BACKUP_TIMESTAMP = Gauge(
    "history_last_backup_timestamp_seconds",
    "Unix timestamp of the last history backup snapshot.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_RETENTION_RUNS_TOTAL = Counter(
    "history_retention_runs_total",
    "History retention passes.",
    labelnames=("service", "result"),
    namespace=METRICS_NAMESPACE,
)
HISTORY_RETENTION_DURATION_SECONDS = Histogram(
    "history_retention_duration_seconds",
    "History retention pass duration in seconds.",
    labelnames=("service", "result"),
    namespace=METRICS_NAMESPACE,
    buckets=HTTP_DURATION_BUCKETS,
)
HISTORY_RETENTION_ROWS_REMOVED_TOTAL = Counter(
    "history_retention_rows_removed_total",
    "History rows removed by retention.",
    labelnames=("service", "table"),
    namespace=METRICS_NAMESPACE,
)
HISTORY_LAST_RETENTION_TIMESTAMP = Gauge(
    "history_last_retention_timestamp_seconds",
    "Unix timestamp of the last completed history retention pass.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)
HISTORY_RETENTION_LAST_ERROR = Gauge(
    "history_retention_last_error",
    "Whether the latest history retention pass failed.",
    labelnames=("service",),
    namespace=METRICS_NAMESPACE,
)

INVENTORY_SNAPSHOT_REQUESTS_TOTAL = Counter(
    "inventory_snapshot_requests_total",
    "Inventory snapshot requests by cache outcome.",
    labelnames=("service", "system_id", "platform", "cache_state"),
    namespace=METRICS_NAMESPACE,
)
INVENTORY_BACKGROUND_SNAPSHOT_REFRESHES_TOTAL = Counter(
    "inventory_background_snapshot_refreshes_total",
    "Background inventory snapshot refreshes by outcome and the branch that decided it.",
    labelnames=("service", "system_id", "platform", "outcome", "reason"),
    namespace=METRICS_NAMESPACE,
)
INVENTORY_SNAPSHOT_BUILD_DURATION_SECONDS = Histogram(
    "inventory_snapshot_build_duration_seconds",
    "Inventory snapshot rebuild duration in seconds.",
    labelnames=("service", "system_id", "platform", "trigger", "topology"),
    namespace=METRICS_NAMESPACE,
    buckets=INVENTORY_DURATION_BUCKETS,
)
INVENTORY_SOURCE_BUNDLE_REQUESTS_TOTAL = Counter(
    "inventory_source_bundle_requests_total",
    "Inventory source-bundle requests by cache outcome.",
    labelnames=("service", "system_id", "platform", "cache_state"),
    namespace=METRICS_NAMESPACE,
)
INVENTORY_SOURCE_BUNDLE_BUILD_DURATION_SECONDS = Histogram(
    "inventory_source_bundle_build_duration_seconds",
    "Inventory source-bundle rebuild duration in seconds.",
    labelnames=("service", "system_id", "platform", "trigger"),
    namespace=METRICS_NAMESPACE,
    buckets=INVENTORY_DURATION_BUCKETS,
)
INVENTORY_SNAPSHOT_CACHE_ENTRIES = Gauge(
    "inventory_snapshot_cache_entries",
    "Current in-memory snapshot cache entries for this system service.",
    labelnames=("service", "system_id", "platform"),
    namespace=METRICS_NAMESPACE,
)
SMART_SUMMARY_CACHE_ENTRIES = Gauge(
    "smart_summary_cache_entries",
    "Current in-memory positive SMART summary cache entries for this system service.",
    labelnames=("service", "system_id", "platform"),
    namespace=METRICS_NAMESPACE,
)
SMART_SUMMARY_REQUESTS_TOTAL = Counter(
    "smart_summary_requests_total",
    "SMART summary requests by cache/source outcome.",
    labelnames=("service", "system_id", "platform", "cache_state"),
    namespace=METRICS_NAMESPACE,
)
SNAPSHOT_EXPORT_CACHE_REQUESTS_TOTAL = Counter(
    "snapshot_export_cache_requests_total",
    "Snapshot-export cache lookups by cache and outcome.",
    labelnames=("service", "cache", "cache_state"),
    namespace=METRICS_NAMESPACE,
)
SNAPSHOT_EXPORT_CACHE_EVICTIONS_TOTAL = Counter(
    "snapshot_export_cache_evictions_total",
    "Snapshot-export cache evictions by cache and reason.",
    labelnames=("service", "cache", "reason"),
    namespace=METRICS_NAMESPACE,
)
SNAPSHOT_EXPORT_CACHE_REJECTIONS_TOTAL = Counter(
    "snapshot_export_cache_rejections_total",
    "Snapshot-export cache entries rejected before retention.",
    labelnames=("service", "cache", "reason"),
    namespace=METRICS_NAMESPACE,
)
SNAPSHOT_EXPORT_CACHE_ENTRIES = Gauge(
    "snapshot_export_cache_entries",
    "Current snapshot-export cache entries.",
    labelnames=("service", "cache"),
    namespace=METRICS_NAMESPACE,
)
SNAPSHOT_EXPORT_CACHE_BYTES = Gauge(
    "snapshot_export_cache_bytes",
    "Current logical payload bytes retained by a snapshot-export cache.",
    labelnames=("service", "cache"),
    namespace=METRICS_NAMESPACE,
)
BACKUP_OPERATIONS_TOTAL = Counter(
    "backup_operations_total",
    "Backup inspection and import operations.",
    labelnames=("service", "operation", "outcome"),
    namespace=METRICS_NAMESPACE,
)
BACKUP_OPERATION_DURATION_SECONDS = Histogram(
    "backup_operation_duration_seconds",
    "Backup inspection and import duration in seconds.",
    labelnames=("service", "operation", "outcome"),
    namespace=METRICS_NAMESPACE,
    buckets=HTTP_DURATION_BUCKETS,
)
BACKUP_7Z_DEADLINE_SECONDS = Gauge(
    "backup_7z_deadline_seconds",
    "Deadline applied to the latest portable 7z backup step, scaled from its input size.",
    labelnames=("operation",),
    namespace=METRICS_NAMESPACE,
)
BACKUP_7Z_INPUT_BYTES = Gauge(
    "backup_7z_input_bytes",
    "Staged input bytes of the latest portable 7z backup step.",
    labelnames=("operation",),
    namespace=METRICS_NAMESPACE,
)
LED_RETIRED_GENERATION_FILTER_SATURATIONS_TOTAL = Counter(
    "led_retired_generation_filter_saturations_total",
    "Boot-local retired LED generation filters rotated after reaching a bounded saturation limit.",
    namespace=METRICS_NAMESPACE,
)


def metrics_enabled() -> bool:
    return env_switch("METRICS_ENABLED", default=True)


def metrics_path() -> str:
    raw_path = str(os.getenv("METRICS_PATH", DEFAULT_METRICS_PATH)).strip() or DEFAULT_METRICS_PATH
    if not raw_path.startswith("/"):
        raw_path = f"/{raw_path}"
    return raw_path.rstrip("/") or DEFAULT_METRICS_PATH


BackupAvailability = Callable[[dict[str, object] | None], bool | None]


def install_metrics(
    app: FastAPI, *, service_name: str, version: str, backup_availability: BackupAvailability | None = None,
) -> None:
    if getattr(app, "_metrics_installed", False):
        return
    setattr(app, "_metrics_installed", True)
    _set_build_info(service_name, version)
    enabled = metrics_enabled()
    metrics_mount_path = metrics_path()

    if enabled:
        # Only the UI expects the status mount. Admin has the scheduler
        # socket for control calls even when it cannot read the files.
        # Registered per app here rather than on the global REGISTRY so each
        # service only emits backup_status_available when it passes its own hook;
        # every service scrapes through install_metrics() (#2108).
        registry = CollectorRegistry()
        registry.register(REGISTRY)
        registry.register(ScheduledBackupStatusCollector(backup_availability))

        @app.get(metrics_mount_path, include_in_schema=False)
        async def prometheus_metrics_endpoint() -> Response:
            content = await asyncio.to_thread(generate_latest, registry)
            return Response(
                content=content,
                headers={"Content-Type": CONTENT_TYPE_LATEST},
            )

    @app.middleware("http")
    async def prometheus_metrics_middleware(request: Request, call_next) -> Response:
        request_id = generate_request_id()
        parent_request_id = validate_request_id(request.headers.get(REQUEST_ID_HEADER))
        instrument_request = not (enabled and request.url.path == metrics_mount_path)
        labels = {"service": service_name}
        if enabled and instrument_request:
            HTTP_REQUESTS_IN_PROGRESS.labels(**labels).inc()
        started = time.perf_counter()
        status_code = 500
        exception_class: str | None = None
        with request_context(request_id, parent_request_id):
            try:
                response = await call_next(request)
                status_code = response.status_code
                response.headers[REQUEST_ID_HEADER] = request_id
                return response
            except Exception as exc:
                exception_class = type(exc).__name__
                status_code = 500
                # The completion record below stays free of stack traces (see
                # wiki/Operations-Logging-and-Metrics.md). Emit the diagnostic
                # traceback as its own record so the "see application logs"
                # response body actually points at something.
                logger.error(
                    "http_request_error",
                    exc_info=exc,
                    extra={
                        "event": "http_request_error",
                        "component": service_name,
                        "release": version,
                        "request_id": request_id,
                        "route": _route_label(request),
                        "exception_class": exception_class,
                        INCLUDE_TRACEBACK_FIELD: True,
                    },
                )
                response = JSONResponse(
                    {
                        "ok": False,
                        "detail": "Something went wrong on the server. The application log has details.",
                        "request_id": request_id,
                    },
                    status_code=status_code,
                )
                response.headers[REQUEST_ID_HEADER] = request_id
                return response
            finally:
                if instrument_request:
                    route_label = _route_label(request)
                    method_label = _method_label(request)
                    elapsed = max(0.0, time.perf_counter() - started)
                    if enabled:
                        HTTP_REQUESTS_TOTAL.labels(
                            service=service_name,
                            method=method_label,
                            route=route_label,
                            status_code=str(status_code),
                        ).inc()
                        HTTP_REQUEST_DURATION_SECONDS.labels(
                            service=service_name,
                            method=method_label,
                            route=route_label,
                        ).observe(elapsed)
                        HTTP_REQUESTS_IN_PROGRESS.labels(**labels).dec()
                    log_fields: dict[str, object] = {
                        "event": "http_request_complete",
                        "component": service_name,
                        "release": version,
                        "request_id": request_id,
                        "method": method_label,
                        "route": route_label,
                        "status_code": status_code,
                        "duration_ms": round(elapsed * 1000, 3),
                    }
                    if parent_request_id is not None:
                        log_fields["parent_request_id"] = parent_request_id
                    if exception_class is not None:
                        log_fields["exception_class"] = exception_class
                    logger.log(
                        logging.ERROR if exception_class is not None else logging.INFO,
                        "http_request_complete",
                        extra=log_fields,
                    )


def observe_led_retired_generation_filter_saturation() -> None:
    if metrics_enabled():
        LED_RETIRED_GENERATION_FILTER_SATURATIONS_TOTAL.inc()


def observe_backup_operation(
    *,
    service_name: str,
    operation: str,
    outcome: str,
    duration_seconds: float,
) -> None:
    if not metrics_enabled():
        return
    normalized_operation = operation if operation in {"inspect", "import"} else "unknown"
    normalized_outcome = outcome if outcome in {"success", "rejected", "error"} else "error"
    labels = {
        "service": service_name,
        "operation": normalized_operation,
        "outcome": normalized_outcome,
    }
    BACKUP_OPERATIONS_TOTAL.labels(**labels).inc()
    BACKUP_OPERATION_DURATION_SECONDS.labels(**labels).observe(max(0.0, duration_seconds))


def observe_backup_7z_deadline(*, operation: str, input_bytes: int, deadline_seconds: int) -> None:
    if not metrics_enabled():
        return
    normalized_operation = operation if operation == "create" else "unknown"
    BACKUP_7Z_DEADLINE_SECONDS.labels(operation=normalized_operation).set(max(0, deadline_seconds))
    BACKUP_7Z_INPUT_BYTES.labels(operation=normalized_operation).set(max(0, input_bytes))


def set_history_collector_running(service_name: str, running: bool) -> None:
    if not metrics_enabled():
        return
    HISTORY_COLLECTOR_RUNNING.labels(service=service_name).set(1 if running else 0)


def set_history_collection_schedule_overrun(
    service_name: str,
    overrun_seconds: float,
) -> None:
    if not metrics_enabled():
        return
    HISTORY_COLLECTION_SCHEDULE_OVERRUN_SECONDS.labels(service=service_name).set(
        max(0.0, overrun_seconds)
    )


def observe_history_collection_run(
    *,
    service_name: str,
    result: str,
    duration_seconds: float,
    status: dict[str, object],
    counts: dict[str, int] | None = None,
) -> None:
    if not metrics_enabled():
        return

    normalized_result = result if result in {"success", "error"} else "error"
    HISTORY_COLLECTION_RUNS_TOTAL.labels(service=service_name, result=normalized_result).inc()
    HISTORY_COLLECTION_DURATION_SECONDS.labels(service=service_name, result=normalized_result).observe(
        max(0.0, duration_seconds)
    )
    set_history_collection_status(service_name, status, counts)


def set_history_collection_status(
    service_name: str, status: dict[str, object], counts: dict[str, int] | None = None
) -> None:
    if not metrics_enabled():
        return
    if counts is not None:
        HISTORY_TRACKED_SLOTS.labels(service=service_name).set(int(counts.get("tracked_slots") or 0))
        HISTORY_EVENT_COUNT.labels(service=service_name).set(int(counts.get("event_count") or 0))
        HISTORY_METRIC_SAMPLE_COUNT.labels(service=service_name).set(int(counts.get("metric_sample_count") or 0))
    HISTORY_COLLECTOR_STANDBY.labels(service=service_name).set(1 if status.get("collector_standby_notice") else 0)
    HISTORY_LAST_SCOPE_COUNT.labels(service=service_name).set(int(status.get("last_scope_count") or 0))
    HISTORY_LAST_ERROR.labels(service=service_name).set(1 if status.get("last_error") else 0)
    HISTORY_COLLECTION_INTERVAL_SECONDS.labels(service=service_name).set(
        max(1, _nonnegative_int(status.get("poll_interval_seconds"), default=1))
    )
    HISTORY_COLLECTION_CONSECUTIVE_FAILURES.labels(service=service_name).set(
        _nonnegative_int(status.get("background_consecutive_failures"))
    )
    HISTORY_COLLECTION_FAILURE_BACKOFF_SECONDS.labels(service=service_name).set(
        _nonnegative_int(status.get("background_backoff_delay_seconds"))
    )
    HISTORY_COLLECTION_FAILURE_BACKOFF_MAX_SECONDS.labels(service=service_name).set(
        max(1, _nonnegative_int(status.get("failure_backoff_max_seconds"), default=1))
    )
    if status.get("last_smart_failure_evidence_disks", 0) is None:
        HISTORY_SMART_FAILURE_EVIDENCE_DISKS.remove(service_name)  # Not read is not 0 (#2063).
    else:
        HISTORY_SMART_FAILURE_EVIDENCE_DISKS.labels(service=service_name).set(
            _nonnegative_int(status.get("last_smart_failure_evidence_disks"))
        )
    max_temperature = status.get("last_max_temperature_celsius")
    if isinstance(max_temperature, int | float) and not isinstance(max_temperature, bool):
        HISTORY_MAX_TEMPERATURE_CELSIUS.labels(service=service_name).set(max_temperature)
    else:
        HISTORY_MAX_TEMPERATURE_CELSIUS.remove(service_name)
    _set_timestamp_metric(
        HISTORY_SMART_EVIDENCE_TIMESTAMP,
        service_name,
        status.get("last_smart_evidence_at"),
    )
    _set_timestamp_metric(
        HISTORY_LAST_INVENTORY_TIMESTAMP,
        service_name,
        status.get("last_inventory_at"),
    )
    _set_timestamp_metric(
        HISTORY_LAST_FAST_TIMESTAMP,
        service_name,
        status.get("last_fast_metrics_at"),
    )
    _set_timestamp_metric(
        HISTORY_LAST_SLOW_TIMESTAMP,
        service_name,
        status.get("last_slow_metrics_at"),
    )
    _set_timestamp_metric(
        HISTORY_LAST_SUCCESS_TIMESTAMP,
        service_name,
        status.get("last_success_at"),
    )
    _set_timestamp_metric(
        HISTORY_LAST_BACKUP_TIMESTAMP,
        service_name,
        status.get("last_backup_at"),
    )


def observe_history_retention_run(
    *,
    service_name: str,
    result: str,
    duration_seconds: float,
    removed_rows: dict[str, int],
    completed_at: object,
) -> None:
    if not metrics_enabled():
        return
    normalized_result = result if result in {"success", "error"} else "error"
    HISTORY_RETENTION_RUNS_TOTAL.labels(service=service_name, result=normalized_result).inc()
    HISTORY_RETENTION_DURATION_SECONDS.labels(
        service=service_name,
        result=normalized_result,
    ).observe(max(0.0, duration_seconds))
    HISTORY_RETENTION_LAST_ERROR.labels(service=service_name).set(
        1 if normalized_result == "error" else 0
    )
    _set_timestamp_metric(
        HISTORY_LAST_RETENTION_TIMESTAMP,
        service_name,
        completed_at,
    )
    for table_name, count in removed_rows.items():
        HISTORY_RETENTION_ROWS_REMOVED_TOTAL.labels(
            service=service_name,
            table=table_name,
        ).inc(max(0, int(count)))


def scheduled_backup_status() -> dict[str, object] | None:
    raw_path = os.getenv("SCHEDULED_BACKUP_STATUS_FILE", "").strip()
    if not raw_path:
        return None
    try:
        # Keep the POSIX backup runtime out of source-only tooling.
        from history_service.scheduled_backup import read_scheduled_backup_status

        return read_scheduled_backup_status(raw_path)
    except Exception:  # noqa: BLE001 - advisory data must not break health or metrics
        return None


def scheduled_backup_cleanup_problem(status: dict[str, object] | None) -> str | None:
    """Why the one-shot job could not clean up older backups, "" if it could, None if not known."""
    if status is None:
        return None
    try:
        from history_service.scheduled_backup import cleanup_problem

        return cleanup_problem(os.getenv("SCHEDULED_BACKUP_STATUS_FILE", "").strip(), status)
    except Exception:  # noqa: BLE001 - advisory data must not break health or metrics
        return None


class ScheduledBackupStatusCollector:
    def __init__(self, availability: BackupAvailability | None = None) -> None:
        self.availability = availability

    def collect(self):
        status = scheduled_backup_status()
        if self.availability is not None:
            available = self.availability(status)
            if available is not None:
                yield GaugeMetricFamily(
                    f"{METRICS_NAMESPACE}_backup_status_available",
                    "Whether the UI can read all configured backup status files.",
                    value=int(available),
                )
        if status is None:
            return
        service_name = "enclosure-backup"
        success_count = status["success_count"]
        failure_count = status["failure_count"]
        runs = CounterMetricFamily(
            f"{METRICS_NAMESPACE}_scheduled_backup_runs",
            "Scheduled state backup attempts from durable status.",
            labels=["service", "result"],
        )
        runs.add_metric(
            [service_name, "success"],
            success_count,
        )
        runs.add_metric(
            [service_name, "error"],
            failure_count,
        )
        yield runs

        last_success = _parse_timestamp(status.get("last_success_at"))
        last_failure = _parse_timestamp(status.get("last_failure_at"))
        if last_success is not None:
            metric = GaugeMetricFamily(
                f"{METRICS_NAMESPACE}_scheduled_backup_last_success_timestamp_seconds",
                "Unix timestamp of the last successful scheduled state backup.",
                labels=["service"],
            )
            metric.add_metric([service_name], last_success)
            yield metric
            age = GaugeMetricFamily(
                f"{METRICS_NAMESPACE}_scheduled_backup_last_success_age_seconds",
                "Age in seconds of the last successful scheduled state backup.",
                labels=["service"],
            )
            age.add_metric([service_name], max(0.0, datetime.now(timezone.utc).timestamp() - last_success))
            yield age
        if last_failure is not None:
            metric = GaugeMetricFamily(
                f"{METRICS_NAMESPACE}_scheduled_backup_last_failure_timestamp_seconds",
                "Unix timestamp of the last failed scheduled state backup.",
                labels=["service"],
            )
            metric.add_metric([service_name], last_failure)
            yield metric
        size_bytes = status.get("last_size_bytes")
        if isinstance(size_bytes, int):
            metric = GaugeMetricFamily(
                f"{METRICS_NAMESPACE}_scheduled_backup_last_size_bytes",
                "Size in bytes of the last successful scheduled state backup.",
                labels=["service"],
            )
            metric.add_metric([service_name], max(0, size_bytes))
            yield metric
        last_error = GaugeMetricFamily(
            f"{METRICS_NAMESPACE}_scheduled_backup_last_error",
            "Whether the latest scheduled state backup attempt failed.",
            labels=["service"],
        )
        last_error.add_metric([service_name], 1 if status.get("last_error_code") else 0)
        yield last_error
        problem = scheduled_backup_cleanup_problem(status)
        if problem is not None:
            metric = GaugeMetricFamily(
                f"{METRICS_NAMESPACE}_scheduled_backup_cleanup_error",
                "Whether the one-shot backup job's latest clean-up of older backups failed.",
                labels=["service"],
            )
            metric.add_metric([service_name], 1 if problem else 0)
            yield metric


def observe_inventory_snapshot_request(
    *,
    service_name: str,
    system_id: str | None,
    platform: str | None,
    cache_state: str,
) -> None:
    if not metrics_enabled():
        return
    INVENTORY_SNAPSHOT_REQUESTS_TOTAL.labels(
        service=service_name,
        system_id=_normalize_metric_label(system_id),
        platform=_normalize_metric_label(platform),
        cache_state=_normalize_metric_label(cache_state),
    ).inc()


def observe_inventory_background_snapshot_refresh(
    *,
    service_name: str,
    system_id: str | None,
    platform: str | None,
    outcome: str,
    reason: str,
) -> None:
    if not metrics_enabled():
        return
    INVENTORY_BACKGROUND_SNAPSHOT_REFRESHES_TOTAL.labels(
        service=service_name,
        system_id=_normalize_metric_label(system_id),
        platform=_normalize_metric_label(platform),
        outcome=_normalize_metric_label(outcome),
        reason=_normalize_metric_label(reason),
    ).inc()


def observe_inventory_snapshot_build(
    *,
    service_name: str,
    system_id: str | None,
    platform: str | None,
    trigger: str,
    topology: str,
    duration_seconds: float,
) -> None:
    if not metrics_enabled():
        return
    INVENTORY_SNAPSHOT_BUILD_DURATION_SECONDS.labels(
        service=service_name,
        system_id=_normalize_metric_label(system_id),
        platform=_normalize_metric_label(platform),
        trigger=_normalize_metric_label(trigger),
        topology=_normalize_metric_label(topology),
    ).observe(max(0.0, duration_seconds))


def observe_inventory_source_bundle_request(
    *,
    service_name: str,
    system_id: str | None,
    platform: str | None,
    cache_state: str,
) -> None:
    if not metrics_enabled():
        return
    INVENTORY_SOURCE_BUNDLE_REQUESTS_TOTAL.labels(
        service=service_name,
        system_id=_normalize_metric_label(system_id),
        platform=_normalize_metric_label(platform),
        cache_state=_normalize_metric_label(cache_state),
    ).inc()


def observe_inventory_source_bundle_build(
    *,
    service_name: str,
    system_id: str | None,
    platform: str | None,
    trigger: str,
    duration_seconds: float,
) -> None:
    if not metrics_enabled():
        return
    INVENTORY_SOURCE_BUNDLE_BUILD_DURATION_SECONDS.labels(
        service=service_name,
        system_id=_normalize_metric_label(system_id),
        platform=_normalize_metric_label(platform),
        trigger=_normalize_metric_label(trigger),
    ).observe(max(0.0, duration_seconds))


def observe_inventory_cache_sizes(
    *,
    service_name: str,
    system_id: str | None,
    platform: str | None,
    snapshot_entries: int,
    smart_entries: int,
) -> None:
    if not metrics_enabled():
        return
    labels = {
        "service": service_name,
        "system_id": _normalize_metric_label(system_id),
        "platform": _normalize_metric_label(platform),
    }
    INVENTORY_SNAPSHOT_CACHE_ENTRIES.labels(**labels).set(max(0, int(snapshot_entries)))
    SMART_SUMMARY_CACHE_ENTRIES.labels(**labels).set(max(0, int(smart_entries)))


def observe_smart_summary_request(
    *,
    service_name: str,
    system_id: str | None,
    platform: str | None,
    cache_state: str,
) -> None:
    if not metrics_enabled():
        return
    SMART_SUMMARY_REQUESTS_TOTAL.labels(
        service=service_name,
        system_id=_normalize_metric_label(system_id),
        platform=_normalize_metric_label(platform),
        cache_state=_normalize_metric_label(cache_state),
    ).inc()


def observe_snapshot_export_cache_request(
    *,
    service_name: str,
    cache_name: str,
    cache_state: str,
) -> None:
    if not metrics_enabled():
        return
    SNAPSHOT_EXPORT_CACHE_REQUESTS_TOTAL.labels(
        service=service_name,
        cache=cache_name,
        cache_state=cache_state,
    ).inc()


def observe_snapshot_export_cache_eviction(
    *,
    service_name: str,
    cache_name: str,
    reason: str,
) -> None:
    if not metrics_enabled():
        return
    SNAPSHOT_EXPORT_CACHE_EVICTIONS_TOTAL.labels(
        service=service_name,
        cache=cache_name,
        reason=reason,
    ).inc()


def observe_snapshot_export_cache_rejection(
    *,
    service_name: str,
    cache_name: str,
    reason: str,
) -> None:
    if not metrics_enabled():
        return
    SNAPSHOT_EXPORT_CACHE_REJECTIONS_TOTAL.labels(
        service=service_name,
        cache=cache_name,
        reason=reason,
    ).inc()


def observe_snapshot_export_cache_size(
    *,
    service_name: str,
    cache_name: str,
    entries: int,
    size_bytes: int,
) -> None:
    if not metrics_enabled():
        return
    labels = {"service": service_name, "cache": cache_name}
    SNAPSHOT_EXPORT_CACHE_ENTRIES.labels(**labels).set(max(0, int(entries)))
    SNAPSHOT_EXPORT_CACHE_BYTES.labels(**labels).set(max(0, int(size_bytes)))


def _set_build_info(service_name: str, version: str) -> None:
    SERVICE_UP.labels(service=service_name).set(1)
    if metrics_enabled():
        BUILD_INFO.labels(service=service_name).info(
            {
                "version": version,
                "python_version": platform.python_version(),
            }
        )


def _set_timestamp_metric(metric: Gauge, service_name: str, raw_timestamp: object) -> None:
    parsed = _parse_timestamp(raw_timestamp)
    if parsed is None:
        return
    metric.labels(service=service_name).set(parsed)


def _nonnegative_int(value: object, *, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return default
    try:
        parsed = int(value)
    except (OverflowError, ValueError):
        return default
    return max(0, parsed)


def _parse_timestamp(raw_timestamp: object) -> float | None:
    if not isinstance(raw_timestamp, str) or not raw_timestamp:
        return None
    try:
        return datetime.fromisoformat(raw_timestamp).timestamp()
    except ValueError:
        return None


def _normalize_metric_label(raw_value: str | None, *, default: str = "unknown") -> str:
    value = str(raw_value or "").strip()
    return value or default


def _route_label(request: Request) -> str:
    route = request.scope.get("route")
    route_path = getattr(route, "path", None)
    if isinstance(route_path, str) and route_path:
        return route_path
    return "unmatched"


KNOWN_HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
OTHER_HTTP_METHOD_LABEL = "other"


def _method_label(request: Request) -> str:
    """Bound the method label to a fixed set so unrouted requests cannot mint series."""
    method = request.scope.get("method")
    if isinstance(method, str) and method in KNOWN_HTTP_METHODS:
        return method
    return OTHER_HTTP_METHOD_LABEL
