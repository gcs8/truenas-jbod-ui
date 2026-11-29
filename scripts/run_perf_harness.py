from __future__ import annotations

import argparse
import base64
import concurrent.futures
import csv
import io
import json
import math
import re
import statistics
import os
import subprocess
import stat
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPSConnection, HTTPResponse
from pathlib import Path
from typing import Any, Callable, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPHandler, HTTPSHandler, Request, build_opener, urlopen as _urlopen

REPO_ROOT = Path(__file__).resolve().parent.parent
# Allow the application's 300-second background refresh plus scheduling margin.
# This remains a finite tooling budget, not an application deadline change.
DEFAULT_READINESS_TIMEOUT_SECONDS = 330.0
READINESS_TIMEOUT_ENV = "PERF_HARNESS_READINESS_TIMEOUT_SECONDS"
ERROR_BODY_LIMIT = 1024
RESPONSE_READ_CHUNK_SIZE = 64 * 1024
_DEFAULT_HTTPS_CONTEXT = getattr(HTTPSHandler(), "_context")
SAFE_GET_PATHS = frozenset({
    "/api/inventory", "/api/storage-views", "/api/mappings/export",
    "/api/history/status", "/healthz",
})
SAFE_POST_PATHS = frozenset({
    "/api/export/enclosure-snapshot/estimate", "/api/slots/smart-batch",
})


class _DeadlineSocketReader(io.RawIOBase):
    """Apply one absolute budget to every receive, including HTTP framing."""

    def __init__(self, sock: Any, deadline: float) -> None:
        super().__init__()
        self._sock = sock
        self._deadline = deadline
        self._source: Any = None
        self._source = sock.makefile("rb", buffering=0)

    def readable(self) -> bool:
        return not self.closed

    def readinto(self, buffer: Any) -> int | None:
        if self.closed:
            raise ValueError("read from closed response")
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("readiness deadline exceeded")
        self._sock.settimeout(remaining)
        count = self._source.readinto(memoryview(buffer)[:RESPONSE_READ_CHUNK_SIZE])
        if time.monotonic() >= self._deadline:
            raise TimeoutError("readiness deadline exceeded")
        return count

    def close(self) -> None:
        if not self.closed:
            try:
                if self._source is not None:
                    self._source.close()
            finally:
                super().close()


class _DeadlineSocket:
    def __init__(self, sock: Any, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline

    def makefile(self, mode: str) -> io.BufferedReader:
        if mode != "rb":
            raise ValueError("response reader requires binary read mode")
        reader = _DeadlineSocketReader(self._sock, self._deadline)
        try:
            return io.BufferedReader(reader, buffer_size=RESPONSE_READ_CHUNK_SIZE)
        except BaseException:
            reader.close()
            raise


def urlopen(request: Request, *, timeout: float) -> Any:
    # This attribute is local request metadata, never an HTTP header. Keeping
    # the budget in this opener also preserves it across urllib redirects.
    deadline = getattr(request, "_readiness_deadline", None)
    if deadline is None:
        return _urlopen(request, timeout=timeout)

    def connection_factory(connection_type: Any) -> Any:
        def connect(host: str, **kwargs: Any) -> Any:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("readiness deadline exceeded")
            kwargs["timeout"] = min(kwargs["timeout"], remaining)
            connection = connection_type(host, **kwargs)
            connection.response_class = lambda sock, *args, **options: HTTPResponse(
                cast(Any, _DeadlineSocket(sock, deadline)), *args, **options,
            )
            return connection
        return connect

    class DeadlineHTTPHandler(HTTPHandler):
        def http_open(self, req: Request) -> Any:
            return self.do_open(connection_factory(HTTPConnection), req)

    class DeadlineHTTPSHandler(HTTPSHandler):
        def https_open(self, req: Request) -> Any:
            return self.do_open(connection_factory(HTTPSConnection), req, context=_DEFAULT_HTTPS_CONTEXT)

    # Retain urllib's proxy, redirect and error handlers and the default
    # certificate-verifying HTTPS context; replace only response socket reads.
    opener = build_opener(DeadlineHTTPHandler(), DeadlineHTTPSHandler(context=_DEFAULT_HTTPS_CONTEXT))
    return opener.open(request, timeout=timeout)


class ReadinessDeadlineExceeded(RuntimeError):
    def __init__(self, diagnostic: dict[str, Any]) -> None:
        self.diagnostic = diagnostic
        super().__init__(json.dumps(diagnostic, sort_keys=True))


def _safe_retry_after(value: str) -> int | None:
    # Never retain arbitrary header text or parse unbounded integers. A numeric
    # delay of up to a day is sufficient for this bounded readiness client.
    if re.fullmatch(r"[0-9]{1,5}", value) is None:
        return None
    seconds = int(value)
    return seconds if seconds <= 86400 else None


def _body_category(body: bytes) -> str:
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return "other"
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if detail == "The inventory is still refreshing. Try again in a moment.":
        return "inventory_refreshing"
    if detail == "No inventory snapshot is available yet: the first inventory read is still running. Try again in a moment.":
        return "inventory_initializing"
    return "other"


@dataclass(slots=True)
class RunResult:
    name: str
    duration_ms: float
    stage_totals_ms: dict[str, float] = field(default_factory=dict)
    request_count: int = 0
    response_bytes: int = 0
    metadata_counts: dict[str, float] = field(default_factory=dict)


@dataclass(slots=True)
class RequestMetrics:
    stage_totals_ms: dict[str, float] = field(default_factory=dict)
    request_count: int = 0
    response_bytes: int = 0
    metadata_counts: dict[str, float] = field(default_factory=dict)


@dataclass(slots=True)
class GitContext:
    branch: str | None
    commit: str | None
    dirty: bool | None


@dataclass(slots=True)
class ApiResponse:
    data: dict[str, Any]
    headers: dict[str, str]
    response_bytes: int = 0
    attempts: int = 1
    busy_wait_ms: float = 0.0


def _read_private_credential(path: Path, label: str) -> str:
    metadata = path.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"{label} must be a regular non-symlink file")
    if stat.S_IMODE(metadata.st_mode) != 0o600:
        raise ValueError(f"{label} must have mode 0600")
    value = path.read_text(encoding="utf-8").rstrip("\r\n")
    if not value:
        raise ValueError(f"{label} must not be empty")
    return value


def load_basic_authorization(username_file: Path, password_file: Path) -> str:
    username = _read_private_credential(username_file, "username file")
    password = _read_private_credential(password_file, "password file")
    encoded = base64.b64encode(f"{username}:{password}".encode("utf-8"))
    return f"Basic {encoded.decode('ascii')}"


class ApiClient:
    def __init__(
        self,
        base_url: str,
        *,
        system_id: str | None = None,
        enclosure_id: str | None = None,
        authorization: str | None = None,
        readiness_timeout_seconds: float = DEFAULT_READINESS_TIMEOUT_SECONDS,
    ) -> None:
        if not math.isfinite(readiness_timeout_seconds) or readiness_timeout_seconds <= 0:
            raise ValueError("readiness timeout must be positive and finite")
        self.readiness_timeout_seconds = readiness_timeout_seconds
        self.base_url = base_url.rstrip("/")
        self.system_id = system_id
        self.enclosure_id = enclosure_id
        self.authorization = authorization

    def _headers(self, *, content_type: str | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.authorization:
            headers["Authorization"] = self.authorization
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def _build_url(self, path: str, params: dict[str, Any] | None = None) -> str:
        merged = dict(params or {})
        if self.system_id:
            merged["system_id"] = self.system_id
        if self.enclosure_id:
            merged["enclosure_id"] = self.enclosure_id
        query = urlencode({key: value for key, value in merged.items() if value is not None})
        return f"{self.base_url}{path}" + (f"?{query}" if query else "")

    def _open_json(self, request: Request, *, readiness_endpoint: str | None = None) -> ApiResponse:
        started = time.monotonic()
        deadline = started + self.readiness_timeout_seconds
        attempts = 0
        status = None
        retry_after = None
        category = "other"
        busy_wait_ms = 0.0
        setattr(request, "_readiness_deadline", deadline if readiness_endpoint is not None else None)

        def exhausted() -> ReadinessDeadlineExceeded:
            return ReadinessDeadlineExceeded({
                "reason": "readiness_deadline_exceeded",
                "endpoint": readiness_endpoint,
                "status": status,
                "attempts": attempts,
                "retry_after_seconds": retry_after,
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "body_category": category,
            })

        def translate_deadline_timeout(exc: TimeoutError | URLError) -> None:
            nonlocal category
            # Connection setup and response-body reads can expose either form.
            # Preserve earlier timeouts and transport failures unrelated to time.
            timed_out = isinstance(exc, TimeoutError) or isinstance(exc.reason, TimeoutError)
            if timed_out and readiness_endpoint is not None and time.monotonic() >= deadline:
                category = "transport_timeout"
                raise exhausted() from None

        while True:
            remaining = deadline - time.monotonic()
            if readiness_endpoint is not None and remaining <= 0:
                raise exhausted()
            attempts += 1
            try:
                with urlopen(request, timeout=min(120, remaining) if readiness_endpoint else 120) as response:
                    status = response.status if isinstance(response, HTTPResponse) else None
                    body = response.read()
                    if readiness_endpoint is not None and time.monotonic() >= deadline:
                        status, category = 200, "other"
                        raise exhausted()
                    return ApiResponse(
                        data=json.loads(body.decode("utf-8")),
                        headers={key.lower(): value for key, value in response.headers.items()},
                        response_bytes=len(body),
                        attempts=attempts,
                        busy_wait_ms=busy_wait_ms,
                    )
            except HTTPError as exc:
                # All responses, including non-retryable writes, own a stream.
                # Read only a bounded body and retain only an allowlisted category.
                try:
                    status = exc.code
                    retry_after = _safe_retry_after((exc.headers or {}).get("Retry-After", ""))
                    if readiness_endpoint is not None:
                        try:
                            category = _body_category(exc.read(ERROR_BODY_LIMIT))
                        except (TimeoutError, URLError) as body_error:
                            translate_deadline_timeout(body_error)
                            raise
                finally:
                    exc.close()
                if readiness_endpoint is None or status != 503 or retry_after is None:
                    raise
                busy_wait_ms = (time.monotonic() - started) * 1000
            except (TimeoutError, URLError) as exc:
                translate_deadline_timeout(exc)
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise exhausted() from None
            # A zero Retry-After must not create a tight polling loop. Never
            # start another attempt or sleep beyond the remaining budget.
            time.sleep(min(max(0.1, retry_after), remaining))
            busy_wait_ms = (time.monotonic() - started) * 1000

    @staticmethod
    def _safe_read(path: str, values: dict[str, Any] | None, allowed: frozenset[str]) -> str | None:
        # Force parameters on other reads and read-only POSTs still forbid
        # replay. Only literal endpoints qualify for bounded diagnostics.
        values = values or {}
        if path not in allowed or any(values.get(key) not in (None, False, "false", "0") for key in ("force", "force_refresh")):
            return None
        return path

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.get_json_with_headers(path, params=params).data

    def get_json_with_headers(self, path: str, params: dict[str, Any] | None = None) -> ApiResponse:
        request = Request(
            self._build_url(path, params=params),
            method="GET",
            headers=self._headers(),
        )
        # A busy forced inventory GET is safe to re-issue, unlike a mutation.
        # Keep the original forced request and its single readiness deadline.
        endpoint = path if path == "/api/inventory" else self._safe_read(path, params, SAFE_GET_PATHS)
        return self._open_json(request, readiness_endpoint=endpoint)

    def post_json(self, path: str, payload: dict[str, Any], params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.post_json_with_headers(path, payload, params=params).data

    def post_json_with_headers(
        self,
        path: str,
        payload: dict[str, Any],
        params: dict[str, Any] | None = None,
    ) -> ApiResponse:
        data = json.dumps(payload).encode("utf-8")
        request = Request(
            self._build_url(path, params=params),
            data=data,
            method="POST",
            headers=self._headers(content_type="application/json"),
        )
        safe_payload = self._safe_read(path, payload, SAFE_POST_PATHS)
        safe_params = self._safe_read(path, params, SAFE_POST_PATHS)
        return self._open_json(request, readiness_endpoint=safe_payload if safe_params else None)


def percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(len(ordered) * ratio) - 1))
    return ordered[index]


def summarize(results: list[RunResult]) -> list[dict[str, Any]]:
    grouped: dict[str, list[float]] = {}
    grouped_stage_totals: dict[str, dict[str, list[float]]] = {}
    grouped_request_counts: dict[str, list[int]] = {}
    grouped_response_bytes: dict[str, list[int]] = {}
    grouped_metadata_counts: dict[str, dict[str, list[float]]] = {}
    for result in results:
        grouped.setdefault(result.name, []).append(result.duration_ms)
        grouped_request_counts.setdefault(result.name, []).append(result.request_count)
        grouped_response_bytes.setdefault(result.name, []).append(result.response_bytes)
        if result.stage_totals_ms:
            workflow_stage_totals = grouped_stage_totals.setdefault(result.name, {})
            for label, value in result.stage_totals_ms.items():
                workflow_stage_totals.setdefault(label, []).append(value)
        if result.metadata_counts:
            workflow_metadata = grouped_metadata_counts.setdefault(result.name, {})
            for label, value in result.metadata_counts.items():
                workflow_metadata.setdefault(label, []).append(value)
    summary: list[dict[str, Any]] = []
    for name, durations in grouped.items():
        stage_summary = [
            {
                "label": label,
                "avg_ms": round(statistics.fmean(values), 1),
                "max_ms": round(max(values), 1),
                "iterations": len(values),
            }
            for label, values in sorted(
                grouped_stage_totals.get(name, {}).items(),
                key=lambda item: statistics.fmean(item[1]),
                reverse=True,
            )
        ]
        metadata_summary = [
            {
                "label": label,
                "avg": round(statistics.fmean(values), 1),
                "max": round(max(values), 1),
            }
            for label, values in sorted(
                grouped_metadata_counts.get(name, {}).items(),
                key=lambda item: statistics.fmean(item[1]),
                reverse=True,
            )
        ]
        response_bytes = grouped_response_bytes.get(name, [0])
        summary.append(
            {
                "name": name,
                "iterations": len(durations),
                "avg_requests": round(statistics.fmean(grouped_request_counts.get(name, [0])), 1),
                "avg_response_bytes": round(statistics.fmean(response_bytes), 1),
                "max_response_bytes": max(response_bytes),
                "min_ms": round(min(durations), 1),
                "avg_ms": round(statistics.fmean(durations), 1),
                "p50_ms": round(percentile(durations, 0.50), 1),
                "p95_ms": round(percentile(durations, 0.95), 1),
                "max_ms": round(max(durations), 1),
                "stage_summary": stage_summary,
                "metadata_summary": metadata_summary,
            }
        )
    summary.sort(key=lambda item: (item["avg_ms"], item["name"]))
    return summary


def parse_server_timing(header_value: str | None) -> dict[str, float]:
    if not header_value:
        return {}
    metrics: dict[str, float] = {}
    for segment in header_value.split(","):
        parts = [part.strip() for part in segment.split(";") if part.strip()]
        if not parts:
            continue
        metric_name = parts[0]
        label = metric_name
        duration_ms: float | None = None
        for part in parts[1:]:
            if "=" not in part:
                continue
            key, value = part.split("=", 1)
            if key == "desc":
                label = value.strip().strip('"')
            elif key == "dur":
                try:
                    duration_ms = float(value)
                except ValueError:
                    duration_ms = None
        if duration_ms is not None:
            metrics[label] = duration_ms
    return metrics


def build_request_metrics(response: ApiResponse) -> RequestMetrics:
    stage_totals = parse_server_timing(response.headers.get("server-timing"))
    stage_totals.pop("total", None)
    metadata = extract_payload_metadata(response.data)
    metadata.update(busy_replies=response.attempts - 1, busy_wait_ms=response.busy_wait_ms)
    return RequestMetrics(
        stage_totals_ms=stage_totals,
        request_count=response.attempts,
        response_bytes=response.response_bytes,
        metadata_counts=metadata,
    )


def extract_payload_metadata(payload: Any) -> dict[str, float]:
    if not isinstance(payload, dict):
        return {}
    metadata: dict[str, float] = {}
    slots = payload.get("slots")
    if isinstance(slots, list):
        metadata["slot_count"] = float(len(slots))
    for container_name in ("summary", "counts"):
        container = payload.get(container_name)
        if not isinstance(container, dict):
            continue
        for key, value in container.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                metadata[f"{container_name}.{key}"] = float(value)
    for key, value in payload.items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if key.endswith(("_count", "_bytes", "_size_bytes", "_entries")):
                metadata[key] = float(value)
        elif "cache" in key and isinstance(value, str) and value:
            metadata[f"{key}.{value}"] = 1.0
    return metadata


def merge_request_metrics(*metrics: RequestMetrics | RunResult) -> RequestMetrics:
    stage_totals: dict[str, float] = {}
    request_count = 0
    response_bytes = 0
    metadata_counts: dict[str, float] = {}
    for metric in metrics:
        request_count += metric.request_count
        response_bytes += metric.response_bytes
        for label, value in metric.stage_totals_ms.items():
            stage_totals[label] = round(stage_totals.get(label, 0.0) + value, 1)
        for label, value in metric.metadata_counts.items():
            metadata_counts[label] = metadata_counts.get(label, 0.0) + value
    return RequestMetrics(
        stage_totals_ms=stage_totals,
        request_count=request_count,
        response_bytes=response_bytes,
        metadata_counts=metadata_counts,
    )


def build_mapping_import_confirmation(
    bundle: dict[str, Any],
    preview: dict[str, Any],
) -> dict[str, Any]:
    revision = preview.get("revision")
    import_digest = preview.get("import_digest")
    if (
        not isinstance(revision, str)
        or re.fullmatch(r"[0-9a-f]{64}", revision) is None
        or not isinstance(import_digest, str)
        or re.fullmatch(r"[0-9a-f]{64}", import_digest) is None
    ):
        raise ValueError("Mapping import preview did not return valid confirmation digests.")
    return {
        "bundle": bundle,
        "expected_revision": revision,
        "import_digest": import_digest,
        "confirmed": True,
    }


def run_timed(name: str, fn: Callable[[], RequestMetrics | None]) -> RunResult:
    started = time.perf_counter()
    metrics = fn() or RequestMetrics()
    return RunResult(
        name=name,
        duration_ms=(time.perf_counter() - started) * 1000,
        stage_totals_ms=metrics.stage_totals_ms,
        request_count=metrics.request_count,
        response_bytes=metrics.response_bytes,
        metadata_counts=metrics.metadata_counts,
    )


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def slugify(value: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return normalized or "run"


def format_bytes(value: Any) -> str:
    try:
        size = float(value)
    except (TypeError, ValueError):
        size = 0.0
    size = max(0.0, size)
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


def detect_git_context(repo_root: Path) -> GitContext:
    def run_git(*args: str) -> str | None:
        try:
            completed = subprocess.run(
                ["git", *args],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=True,
            )
        except (FileNotFoundError, subprocess.CalledProcessError):
            return None
        return completed.stdout.strip()

    branch = run_git("rev-parse", "--abbrev-ref", "HEAD")
    commit = run_git("rev-parse", "--short", "HEAD")
    dirty_output = run_git("status", "--porcelain")
    dirty = None if dirty_output is None else bool(dirty_output)
    return GitContext(branch=branch, commit=commit, dirty=dirty)


def compare_summary(
    current_summary: list[dict[str, Any]],
    baseline_summary: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if not baseline_summary:
        return []

    baseline_by_name = {item["name"]: item for item in baseline_summary}
    comparisons: list[dict[str, Any]] = []
    for item in current_summary:
        baseline = baseline_by_name.get(item["name"])
        if baseline is None:
            continue
        avg_delta_ms = round(item["avg_ms"] - baseline["avg_ms"], 1)
        p95_delta_ms = round(item["p95_ms"] - baseline["p95_ms"], 1)
        avg_delta_pct = None if baseline["avg_ms"] == 0 else round((avg_delta_ms / baseline["avg_ms"]) * 100, 1)
        p95_delta_pct = None if baseline["p95_ms"] == 0 else round((p95_delta_ms / baseline["p95_ms"]) * 100, 1)
        comparisons.append(
            {
                "name": item["name"],
                "baseline_avg_ms": baseline["avg_ms"],
                "current_avg_ms": item["avg_ms"],
                "avg_delta_ms": avg_delta_ms,
                "avg_delta_pct": avg_delta_pct,
                "baseline_p95_ms": baseline["p95_ms"],
                "current_p95_ms": item["p95_ms"],
                "p95_delta_ms": p95_delta_ms,
                "p95_delta_pct": p95_delta_pct,
            }
        )
    return comparisons


def load_baseline_payload(record_dir: Path | None, baseline: str | None) -> dict[str, Any] | None:
    baseline_path: Path | None = None
    if baseline:
        if baseline == "latest":
            if record_dir is None:
                return None
            baseline_path = record_dir / "latest.json"
        else:
            baseline_path = Path(baseline)
    elif record_dir is not None:
        baseline_path = record_dir / "latest.json"

    if baseline_path is None or not baseline_path.exists():
        return None
    return json.loads(baseline_path.read_text(encoding="utf-8"))


def append_history_csv(record_dir: Path, payload: dict[str, Any]) -> None:
    history_path = record_dir / "history.csv"
    comparison_by_name = {item["name"]: item for item in payload.get("comparison") or []}
    fieldnames = [
        "recorded_at",
        "run_id",
        "label",
        "branch",
        "commit",
        "dirty",
        "base_url",
        "system_id",
        "enclosure_id",
        "workflow",
        "iterations",
        "avg_requests",
        "min_ms",
        "avg_ms",
        "p50_ms",
        "p95_ms",
        "max_ms",
        "baseline_run_id",
        "baseline_label",
        "avg_delta_ms",
        "avg_delta_pct",
        "p95_delta_ms",
        "p95_delta_pct",
    ]
    write_mode = "a"
    existing_rows: list[dict[str, Any]] = []
    if history_path.exists():
        with history_path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            existing_fieldnames = reader.fieldnames or []
            if existing_fieldnames != fieldnames:
                existing_rows = list(reader)
                write_mode = "w"
    else:
        write_mode = "w"

    with history_path.open(write_mode, encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        if write_mode == "w":
            writer.writeheader()
            for row in existing_rows:
                writer.writerow({fieldname: row.get(fieldname) for fieldname in fieldnames})
        for item in payload["summary"]:
            comparison = comparison_by_name.get(item["name"], {})
            writer.writerow(
                {
                    "recorded_at": payload["recorded_at"],
                    "run_id": payload["run_id"],
                    "label": payload["label"],
                    "branch": payload["git"].get("branch"),
                    "commit": payload["git"].get("commit"),
                    "dirty": payload["git"].get("dirty"),
                    "base_url": payload["base_url"],
                    "system_id": payload["system_id"],
                    "enclosure_id": payload["enclosure_id"],
                    "workflow": item["name"],
                    "iterations": item["iterations"],
                    "avg_requests": item.get("avg_requests"),
                    "min_ms": item["min_ms"],
                    "avg_ms": item["avg_ms"],
                    "p50_ms": item["p50_ms"],
                    "p95_ms": item["p95_ms"],
                    "max_ms": item["max_ms"],
                    "baseline_run_id": (payload.get("baseline") or {}).get("run_id"),
                    "baseline_label": (payload.get("baseline") or {}).get("label"),
                    "avg_delta_ms": comparison.get("avg_delta_ms"),
                    "avg_delta_pct": comparison.get("avg_delta_pct"),
                    "p95_delta_ms": comparison.get("p95_delta_ms"),
                    "p95_delta_pct": comparison.get("p95_delta_pct"),
                }
            )


def build_artifact_paths(record_dir: Path, payload: dict[str, Any]) -> dict[str, str]:
    runs_dir = record_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    label_slug = slugify(payload["label"])
    run_stem = f"{payload['recorded_at'].replace(':', '').replace('-', '').replace('Z', 'z').replace('T', '_')}_{label_slug}"

    run_json_path = runs_dir / f"{run_stem}.json"
    run_md_path = runs_dir / f"{run_stem}.md"
    latest_json_path = record_dir / "latest.json"
    latest_md_path = record_dir / "latest.md"
    history_jsonl_path = record_dir / "history.jsonl"

    return {
        "run_json": str(run_json_path),
        "run_md": str(run_md_path),
        "latest_json": str(latest_json_path),
        "latest_md": str(latest_md_path),
        "history_jsonl": str(history_jsonl_path),
        "history_csv": str(record_dir / "history.csv"),
    }


def write_history_files(record_dir: Path, payload: dict[str, Any]) -> dict[str, str]:
    artifacts = build_artifact_paths(record_dir, payload)
    persisted_payload = dict(payload)
    persisted_payload["artifacts"] = artifacts
    markdown = render_markdown(persisted_payload)
    rendered_json = json.dumps(persisted_payload, indent=2)

    run_json_path = Path(artifacts["run_json"])
    run_md_path = Path(artifacts["run_md"])
    latest_json_path = Path(artifacts["latest_json"])
    latest_md_path = Path(artifacts["latest_md"])
    history_jsonl_path = Path(artifacts["history_jsonl"])

    run_json_path.write_text(rendered_json, encoding="utf-8")
    run_md_path.write_text(markdown, encoding="utf-8")
    latest_json_path.write_text(rendered_json, encoding="utf-8")
    latest_md_path.write_text(markdown, encoding="utf-8")
    with history_jsonl_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(persisted_payload))
        handle.write("\n")
    append_history_csv(record_dir, persisted_payload)

    return artifacts


def render_markdown(
    payload: dict[str, Any],
) -> str:
    if payload.get("status") == "failed":
        return "# Perf harness failed\n\n```json\n" + json.dumps(payload["failure"], indent=2) + "\n```\n"
    summary = payload["summary"]
    lines = [
        "# Perf Harness Summary",
        "",
        f"- Recorded At: `{payload['recorded_at']}`",
        f"- Run Label: `{payload['label']}`",
        f"- Base URL: `{payload['base_url']}`",
        f"- System ID: `{payload['system_id'] or 'default'}`",
        f"- Enclosure ID: `{payload['enclosure_id'] or 'default'}`",
        f"- Branch: `{payload['git'].get('branch') or 'unknown'}`",
        f"- Commit: `{payload['git'].get('commit') or 'unknown'}`",
        f"- Worktree Dirty: `{payload['git'].get('dirty')}`",
        f"- SMART Batch Max Concurrency: `{payload.get('smart_batch_max_concurrency') or 'default'}`",
        f"- SMART Prefetch Chunk Size: `{payload.get('smart_prefetch_chunk_size') or 'default'}`",
        f"- SMART Prefetch Batch Concurrency: `{payload.get('smart_prefetch_batch_concurrency') or 'default'}`",
        "",
        "| Workflow | Iterations | Avg requests | Avg bytes | Max bytes | Min ms | Avg ms | P50 ms | P95 ms | Max ms |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    stage_sections: list[str] = []
    metadata_sections: list[str] = []
    for item in summary:
        lines.append(
            f"| {item['name']} | {item['iterations']} | {item['avg_requests']} | "
            f"{format_bytes(item.get('avg_response_bytes'))} | {format_bytes(item.get('max_response_bytes'))} | "
            f"{item['min_ms']} | {item['avg_ms']} | {item['p50_ms']} | {item['p95_ms']} | {item['max_ms']} |"
        )
        if item.get("stage_summary"):
            stage_sections.append(f"### {item['name']} stages")
            for stage in item["stage_summary"][:5]:
                stage_sections.append(
                    f"  - `{stage['label']}` avg `{stage['avg_ms']} ms` max `{stage['max_ms']} ms`"
                )
            stage_sections.append("")
        if item.get("metadata_summary"):
            metadata_sections.append(f"### {item['name']} payload metadata")
            for metric in item["metadata_summary"][:8]:
                metadata_sections.append(
                    f"- `{metric['label']}` avg `{metric['avg']}` max `{metric['max']}`"
                )
            metadata_sections.append("")

    if payload.get("readiness"):
        lines.extend(["", "## Readiness waits", "",
                      "Inventory setup is excluded from measurements; estimate readiness is excluded from warm timings and included in workflow timings.", ""])
        for item in payload["readiness"]:
            lines.append(f"- {item['name']}: {item['duration_ms']:.1f} ms, {item['request_count']} attempts, "
                         f"{item['metadata_counts'].get('busy_wait_ms', 0):.1f} ms busy recovery")

    if stage_sections:
        lines.extend(["", "## Stage Rollups", ""])
        lines.extend(stage_sections[:-1] if stage_sections[-1] == "" else stage_sections)

    if metadata_sections:
        lines.extend(["", "## Payload metadata", ""])
        lines.extend(metadata_sections[:-1] if metadata_sections[-1] == "" else metadata_sections)

    if payload.get("comparison"):
        baseline = payload.get("baseline") or {}
        lines.extend(
            [
                "",
                "## Comparison",
                "",
                f"- Baseline Label: `{baseline.get('label') or 'previous latest'}`",
                f"- Baseline Run ID: `{baseline.get('run_id') or 'unknown'}`",
                "",
                "| Workflow | Avg delta ms | Avg delta % | P95 delta ms | P95 delta % |",
                "| --- | ---: | ---: | ---: | ---: |",
            ]
        )
        for item in payload["comparison"]:
            avg_delta_pct = "n/a" if item["avg_delta_pct"] is None else item["avg_delta_pct"]
            p95_delta_pct = "n/a" if item["p95_delta_pct"] is None else item["p95_delta_pct"]
            lines.append(
                f"| {item['name']} | {item['avg_delta_ms']} | {avg_delta_pct} | {item['p95_delta_ms']} | {p95_delta_pct} |"
            )

    if payload.get("artifacts"):
        lines.extend(
            [
                "",
                "## Artifacts",
                "",
                f"- Latest JSON: `{payload['artifacts']['latest_json']}`",
                f"- Latest Markdown: `{payload['artifacts']['latest_md']}`",
                f"- History CSV: `{payload['artifacts']['history_csv']}`",
                f"- History JSONL: `{payload['artifacts']['history_jsonl']}`",
            ]
        )

    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a lightweight read-only performance harness against the app API.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8080", help="Base URL for the running app.")
    parser.add_argument(
        "--username-file",
        type=Path,
        default=None,
        help="Optional mode-0600 file containing a Basic-auth username.",
    )
    parser.add_argument(
        "--password-file",
        type=Path,
        default=None,
        help="Optional mode-0600 file containing a Basic-auth password.",
    )
    parser.add_argument("--system-id", default=None, help="Optional system id query parameter.")
    parser.add_argument("--enclosure-id", default=None, help="Optional enclosure id query parameter.")
    parser.add_argument("--iterations", type=int, default=3, help="Iterations per workflow.")
    parser.add_argument(
        "--readiness-timeout-seconds", type=float,
        default=os.environ.get(READINESS_TIMEOUT_ENV, DEFAULT_READINESS_TIMEOUT_SECONDS),
        help=("Safe-read readiness deadline in seconds, including requests and waits. "
              f"Default {DEFAULT_READINESS_TIMEOUT_SECONDS:g}; env {READINESS_TIMEOUT_ENV}."),
    )
    parser.add_argument("--smart-slot-count", type=int, default=8, help="How many slots to include in the smart batch probe.")
    parser.add_argument(
        "--smart-batch-max-concurrency",
        type=int,
        default=None,
        help="Optional max_concurrency override to send with smart batch requests.",
    )
    parser.add_argument(
        "--smart-prefetch-chunk-size",
        type=int,
        default=24,
        help="Chunk size to use when simulating browser SMART prefetch.",
    )
    parser.add_argument(
        "--smart-prefetch-batch-concurrency",
        type=int,
        default=2,
        help="Parallel chunk request count to use when simulating browser SMART prefetch.",
    )
    parser.add_argument("--format", choices=("json", "markdown"), default="json", help="Output format.")
    parser.add_argument("--output", default=None, help="Optional file to write instead of stdout.")
    parser.add_argument("--label", default=None, help="Optional label for the saved run.")
    parser.add_argument(
        "--skip-snapshot-export-estimate",
        action="store_true",
        help="Skip the snapshot export estimate workflow when focusing on live read-path timings.",
    )
    parser.add_argument(
        "--skip-mappings-import-roundtrip",
        action="store_true",
        help="Skip the mappings import roundtrip; use this for long-running real stacks where the harness must stay read-only.",
    )
    parser.add_argument(
        "--record-dir",
        default=str(REPO_ROOT / "data" / "perf"),
        help="Directory for latest/history perf artifacts.",
    )
    parser.add_argument(
        "--baseline",
        default=None,
        help="Optional JSON file to compare against, or 'latest' for the record dir latest.json.",
    )
    parser.add_argument("--no-record", action="store_true", help="Do not write latest/history artifacts.")
    args = parser.parse_args()

    if (args.username_file is None) != (args.password_file is None):
        parser.error("--username-file and --password-file must be provided together")
    if not math.isfinite(args.readiness_timeout_seconds) or args.readiness_timeout_seconds <= 0:
        parser.error("--readiness-timeout-seconds must be positive and finite")
    try:
        return _run(args)
    except ReadinessDeadlineExceeded as exc:
        # A failed prerequisite is not a passing performance measurement. Keep
        # its report separate from latest/history successful benchmark records.
        payload = {"status": "failed", "failure": exc.diagnostic}
        if not args.no_record:
            directory = Path(args.record_dir)
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "failure.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
        rendered = json.dumps(payload, indent=2) if args.format == "json" else render_markdown(payload)
        _write_output(args.output, rendered)
        return 1


def _write_output(output: str | None, rendered: str) -> None:
    if output:
        path = Path(output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered, encoding="utf-8")
    else:
        print(rendered)


def _run(args: argparse.Namespace) -> int:
    authorization = (
        load_basic_authorization(args.username_file, args.password_file)
        if args.username_file is not None and args.password_file is not None
        else None
    )
    client = ApiClient(
        args.base_url,
        system_id=args.system_id,
        enclosure_id=args.enclosure_id,
        authorization=authorization,
        readiness_timeout_seconds=args.readiness_timeout_seconds,
    )
    results: list[RunResult] = []
    readiness: list[RunResult] = []

    inventory: dict[str, Any] = {}

    def initial_inventory() -> RequestMetrics:
        nonlocal inventory
        response = client.get_json_with_headers("/api/inventory", params={"force": "true"})
        inventory = response.data
        return build_request_metrics(response)

    # Setup recovery is a prerequisite, not an inventory_force measurement.
    readiness.append(run_timed("inventory_force_readiness", initial_inventory))
    client.get_json("/api/storage-views")
    mapping_bundle = client.get_json("/api/mappings/export")
    history_status_available = False
    try:
        client.get_json("/api/history/status")
    except ReadinessDeadlineExceeded:
        raise
    except Exception:
        history_status_available = False
    else:
        history_status_available = True
    slots = inventory.get("slots") or []
    mappings = mapping_bundle.get("mappings") or []
    probe_slots = [slot.get("slot") for slot in slots[: max(1, args.smart_slot_count)] if isinstance(slot, dict) and slot.get("slot") is not None]
    selected_slot = probe_slots[0] if probe_slots else None

    def inventory_force() -> RequestMetrics:
        return build_request_metrics(client.get_json_with_headers("/api/inventory", params={"force": "true"}))

    def inventory_cached() -> RequestMetrics:
        return build_request_metrics(client.get_json_with_headers("/api/inventory"))

    def storage_views_cached() -> RequestMetrics:
        return build_request_metrics(client.get_json_with_headers("/api/storage-views"))

    def history_status() -> RequestMetrics:
        return build_request_metrics(client.get_json_with_headers("/api/history/status"))

    def health_cached() -> RequestMetrics:
        return build_request_metrics(client.get_json_with_headers("/healthz"))

    def request_smart_batch(slots_to_fetch: list[int]) -> RequestMetrics:
        response = client.post_json_with_headers(
            "/api/slots/smart-batch",
            {
                "slots": slots_to_fetch,
                "max_concurrency": (
                    min(args.smart_batch_max_concurrency, len(slots_to_fetch))
                    if args.smart_batch_max_concurrency
                    else None
                ),
            },
        )
        return build_request_metrics(response)

    def smart_batch() -> RequestMetrics:
        if not probe_slots:
            return RequestMetrics()
        return request_smart_batch(probe_slots)

    def smart_prefetch_chunked() -> RequestMetrics:
        if not probe_slots:
            return RequestMetrics()
        chunk_size = max(1, args.smart_prefetch_chunk_size)
        chunks = [probe_slots[index : index + chunk_size] for index in range(0, len(probe_slots), chunk_size)]
        worker_count = max(1, min(args.smart_prefetch_batch_concurrency, len(chunks)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = [executor.submit(request_smart_batch, chunk) for chunk in chunks]
            return merge_request_metrics(*(future.result() for future in futures))

    def snapshot_estimate() -> RequestMetrics:
        response = client.post_json_with_headers(
            "/api/export/enclosure-snapshot/estimate",
            {
                "selected_slot": selected_slot,
                "history_window_hours": 24,
                "history_panel_open": bool(selected_slot is not None),
                "io_chart_mode": "total",
                "redact_sensitive": False,
                "packaging": "auto",
                "allow_oversize": False,
            },
        )
        return build_request_metrics(response)

    def mappings_import_roundtrip() -> RequestMetrics:
        if mappings:
            return RequestMetrics()
        preview = client.post_json_with_headers("/api/mappings/import/preview", mapping_bundle)
        confirmation = build_mapping_import_confirmation(mapping_bundle, preview.data)
        imported = client.post_json_with_headers("/api/mappings/import", confirmation)
        return merge_request_metrics(
            build_request_metrics(preview),
            build_request_metrics(imported),
        )

    workflows: list[tuple[str, Any]] = [
        ("inventory_force", inventory_force),
        ("inventory_cached", inventory_cached),
        ("storage_views_cached", storage_views_cached),
        ("health_cached", health_cached),
    ]
    if history_status_available:
        workflows.append(("history_status", history_status))
    if probe_slots:
        workflows.append(("smart_batch", smart_batch))
        if len(probe_slots) > 1:
            workflows.append(("smart_prefetch_chunked", smart_prefetch_chunked))
    if not mappings and not args.skip_mappings_import_roundtrip:
        workflows.append(("mappings_import_roundtrip", mappings_import_roundtrip))
    if not args.skip_snapshot_export_estimate:
        workflows.append(("snapshot_export_estimate", snapshot_estimate))

    for _ in range(max(1, args.iterations)):
        for name, fn in workflows:
            if name == "snapshot_export_estimate":
                # The preceding mapping mutation may invalidate the view. Do not
                # call that recovery a warm estimate, or omit it from workflow time.
                prepare = (lambda: merge_request_metrics(inventory_cached(), fn())) if (
                    not mappings and not args.skip_mappings_import_roundtrip
                ) else fn
                ready = run_timed("snapshot_export_estimate_readiness", prepare)
                readiness.append(ready)
                warm = run_timed(name, fn)
                results.append(warm)
                combined = merge_request_metrics(ready, warm)
                results.append(RunResult(
                    name="snapshot_export_estimate_workflow",
                    duration_ms=ready.duration_ms + warm.duration_ms,
                    stage_totals_ms=combined.stage_totals_ms,
                    request_count=combined.request_count,
                    response_bytes=combined.response_bytes,
                    metadata_counts=combined.metadata_counts,
                ))
            else:
                results.append(run_timed(name, fn))

    summary = summarize(results)
    git_context = detect_git_context(REPO_ROOT)
    record_dir = None if args.no_record else Path(args.record_dir)
    if record_dir is not None:
        record_dir.mkdir(parents=True, exist_ok=True)
    baseline_payload = load_baseline_payload(record_dir, args.baseline)
    comparison = compare_summary(summary, baseline_payload.get("summary") if baseline_payload else None)
    payload = {
        "status": "passed",
        "readiness_timeout_seconds": args.readiness_timeout_seconds,
        "readiness": [asdict(item) for item in readiness],
        "run_id": f"{int(time.time() * 1000)}",
        "recorded_at": utc_timestamp(),
        "label": args.label or git_context.branch or "manual-run",
        "base_url": args.base_url,
        "system_id": args.system_id,
        "enclosure_id": args.enclosure_id,
        "probe_slots": probe_slots,
        "mapping_count": len(mappings),
        "iterations": max(1, args.iterations),
        "smart_batch_max_concurrency": args.smart_batch_max_concurrency,
        "smart_prefetch_chunk_size": args.smart_prefetch_chunk_size,
        "smart_prefetch_batch_concurrency": args.smart_prefetch_batch_concurrency,
        "git": {
            "branch": git_context.branch,
            "commit": git_context.commit,
            "dirty": git_context.dirty,
        },
        "results": [
            {
                "name": item.name,
                "duration_ms": round(item.duration_ms, 1),
                "request_count": item.request_count,
                "response_bytes": item.response_bytes,
                "metadata_counts": item.metadata_counts,
                "stage_totals_ms": item.stage_totals_ms,
            }
            for item in results
        ],
        "summary": summary,
        "comparison": comparison,
        "baseline": (
            {
                "run_id": baseline_payload.get("run_id"),
                "label": baseline_payload.get("label"),
                "recorded_at": baseline_payload.get("recorded_at"),
            }
            if baseline_payload
            else None
        ),
        "artifacts": None,
    }

    markdown = render_markdown(payload)
    if record_dir is not None:
        payload["artifacts"] = write_history_files(record_dir, payload)
        markdown = render_markdown(payload)

    rendered = json.dumps(payload, indent=2) if args.format == "json" else markdown

    _write_output(args.output, rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
