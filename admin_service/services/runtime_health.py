"""Read-only service observations. Health never grants container control."""

from __future__ import annotations

import http.client
import io
import json
import os
import re
import socket
import threading
import time
from contextlib import closing, suppress
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from admin_service.config import AdminSettings
from admin_service.services.backup_scheduler_client import BackupSchedulerClient, SchedulerUnavailableError


_MAX_BODY = 16 * 1024
# History's /healthz lists its skipped shelves, unlike the short /livez.
_MAX_HISTORY_BODY = 256 * 1024
_TIMEOUT = "Health check timed out."
_HISTORY_HEALTH_TIMEOUT = "History responded, but its health check timed out."
_HISTORY_HEALTH_UNCONFIRMED = "History responded, but did not confirm it is healthy."
# A slow DNS lookup can outlive the socket timeout. Limit each service
# separately and never queue work behind a previous refresh.
_slots = {key: threading.BoundedSemaphore(2) for key in ("ui", "history", "admin", "backup-scheduler")}


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


class _DeadlineReader(io.RawIOBase):
    """Rearm before each receive, including headers and chunk framing."""

    def __init__(self, stream, sock, deadline: float):
        self.stream, self.sock, self.deadline = stream, sock, deadline

    def readable(self):
        return True

    def readinto(self, buf):
        self.sock.settimeout(_remaining(self.deadline))
        return self.stream.readinto1(buf)

    def close(self):
        try:
            self.stream.close()
        finally:
            super().close()


class _DeadlineResponse(http.client.HTTPResponse):
    def __init__(self, sock, *args, deadline, **kwargs):
        super().__init__(sock, *args, **kwargs)
        self.fp = io.BufferedReader(_DeadlineReader(self.fp, sock, deadline))


def _reported_problem(response: http.client.HTTPResponse, max_body: int) -> str | None:
    """Why the service itself says that it is down. The 503 stands if that can't be read."""
    with suppress(http.client.HTTPException, OSError, ValueError, RecursionError):
        if (response.length or 0) <= max_body:
            payload = json.loads(response.read(max_body + 1))
            if not response.length and isinstance(payload, dict) and payload.get("status") == "down":
                return str(payload.get("detail") or "").strip() or None
    return None


def _probe(url: str, timeout: float, max_body: int = _MAX_BODY, explain: bool = False) -> dict[str, Any]:
    """One health request. With ``explain`` it also waits for the reason in a 503, so only where one is shown."""
    started = time.monotonic()
    deadline = started + timeout
    try:
        endpoint = urlsplit(url)
        port = endpoint.port
        if (
            endpoint.scheme not in {"http", "https"}
            or not endpoint.hostname
            or endpoint.username is not None
            or endpoint.fragment
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in url)
        ):
            return {"status_text": "Check the configured health URL."}
        client = http.client.HTTPSConnection if endpoint.scheme == "https" else http.client.HTTPConnection
        path = endpoint.path or "/"
        if endpoint.query:
            path += "?" + endpoint.query
        # Direct connection: no environment proxies, credentials or redirect handler.
        connection = client(endpoint.hostname, port, timeout=_remaining(deadline))
    except TimeoutError:
        return {"status_text": _TIMEOUT}
    except (ValueError, OverflowError):
        return {"status_text": "Check the configured health URL."}

    try:
        with closing(connection):
            connection.response_class = partial(_DeadlineResponse, deadline=deadline)
            connection.connect()
            connection.sock.settimeout(_remaining(deadline))
            connection.request("GET", path, headers={"Accept": "application/json"})
            with connection.getresponse() as response:
                status = response.status
                if status == 200 and (response.length or 0) > max_body:
                    return {"status_text": "Health response was too large."}
                body = response.read(max_body + 1) if status == 200 else b""
                problem = _reported_problem(response, max_body) if explain and status == 503 else None
                if status != 503:
                    _remaining(deadline)
                if status == 200 and response.length:
                    return {"status_text": "Health response was incomplete."}
    except TimeoutError:
        return {"status_text": _TIMEOUT}
    except (http.client.HTTPException, OSError, ValueError):
        return {"status_text": "Could not reach the health endpoint or read its response."}

    result: dict[str, Any] = {"response_ms": round((time.monotonic() - started) * 1000)}
    if 500 <= status < 600:
        result.update(status="down", status_text=f"Health check failed (HTTP {status}).", http_status=status)
        if problem:
            result["problem"] = problem
    elif 300 <= status < 400:
        result["status_text"] = "Health check redirected. Configure a direct URL."
    elif status != 200:
        result["status_text"] = f"Unexpected health response (HTTP {status})."
    elif len(body) > max_body:
        result["status_text"] = "Health response was too large."
    else:
        result["status_text"] = "Health response did not confirm the service is up."
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            return result
        if isinstance(payload, dict) and payload.get("status") == "ok":
            result.update(status="up", status_text="Health check passed.")
            version = payload.get("version")
            if isinstance(version, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.+_-]{0,79}", version):
                result["running_version"] = version
        elif isinstance(payload, dict) and payload.get("status") == "degraded":
            result["problem"] = str(payload.get("detail") or "").strip()
    return result


def port_answers(url: str, timeout: float) -> bool:
    """Whether anything accepts a connection there. A hung service still does."""
    try:
        endpoint = urlsplit(url.strip())
        if not endpoint.hostname:
            return False
        port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
        with socket.create_connection((endpoint.hostname, port), timeout=timeout):
            return True
    except (OSError, ValueError, OverflowError):
        return False


def _history_health_url(livez_url: str) -> str | None:
    stripped = livez_url.strip()
    base = stripped.removesuffix("/livez")
    return None if base == stripped else f"{base}/healthz"


def history_problem(livez_url: str, timeout: float) -> str | None:
    """Why History calls itself degraded or down, or None. /livez only says that it runs (#1914)."""
    health_url = _history_health_url(livez_url)
    if health_url is None:
        return None
    health = _probe(health_url, timeout, _MAX_HISTORY_BODY, explain=True)
    return health.get("problem") or (health.get("status_text") if health.get("http_status") == 503 else None)


def with_history_problem(status_text: str, livez_url: str, timeout: float) -> str:
    """The state of the service itself, and what History says about its own work."""
    problem = history_problem(livez_url, timeout)
    return f"{status_text.rstrip('.')}. History reports a problem: {problem}" if problem else status_text


def _probe_scheduler(deadline: float) -> dict[str, Any]:
    started = time.monotonic()
    try:
        response = BackupSchedulerClient().request("GET", "/internal/healthz", deadline=deadline)
    except (SchedulerUnavailableError, RecursionError):
        return {
            "label": "Not running or not reachable",
            "status_text": "Could not verify the backup scheduler over its socket.",
        }
    result: dict[str, Any] = {"response_ms": round((time.monotonic() - started) * 1000)}
    if response.status == 200 and isinstance(response.payload, dict) and response.payload.get("status") == "ok":
        result.update(status="up", status_text="Health check passed.")
    elif response.status == 200 and isinstance(response.payload, dict) and response.payload.get("status") == "degraded":
        detail = str(response.payload.get("detail") or "").strip()
        result.update(status="degraded", label="Degraded", status_text=detail or "Backup scheduler reports a problem.")
    elif 500 <= response.status < 600:
        result.update(status="down", status_text=f"Health check failed (HTTP {response.status}).")
    else:
        result["status_text"] = "Health response did not confirm the scheduler is up."
    return result


def _run_probe(key: str, url: str, deadline: float, result: dict) -> None:
    try:
        live = _probe_scheduler(deadline) if key == "backup-scheduler" else _probe(url, _remaining(deadline))
        health_url = _history_health_url(url) if key == "history" and live.get("status") == "up" else None
        if health_url is None:
            result.update(live)
            return
        # Never show "Health check passed." before /healthz answers (#1914).
        result.update({**live, "status_text": _HISTORY_HEALTH_TIMEOUT})
        health = _probe(health_url, _remaining(deadline), _MAX_HISTORY_BODY, explain=True)
        problem = health.get("problem") or None
        if health.get("status") == "up":
            result["status_text"] = live.get("status_text", "Health check passed.")
        elif health.get("http_status") == 503:  # Only this one is History's own word. A gateway sends the others.
            detail = f"History reports a problem: {problem}" if problem else health.get("status_text") or "Health check failed."
            result.update(status="down", status_text=detail)
        elif problem:
            result["status_text"] = f"{live.get('status_text', '').rstrip('.')}. History reports a problem: {problem}"
        elif health.get("status_text") != _TIMEOUT:
            result["status_text"] = _HISTORY_HEALTH_UNCONFIRMED
    except TimeoutError:
        result.setdefault("status_text", _TIMEOUT)
    finally:
        _slots[key].release()


def health_payload(settings: AdminSettings, services: dict, mode: str) -> dict[str, Any]:
    timeout = min(5.0, max(0.1, settings.container_version_probe_timeout_seconds))
    deadline = time.monotonic() + timeout
    # ADMIN_PORT publishes a host port, not the listener inside the pod.
    ports = {"ui": 8000, "history": 8001, "admin": 8002}
    probes = {}
    observations: dict[str, dict] = {}
    # The scheduler has a private socket, not a Docker control target or a /livez URL.
    services = {**services, "backup-scheduler": {
        "label": "Backup scheduler", "description": "Runs scheduled backups.",
    }}
    for key, meta in services.items():
        url = meta.get("livez_url", "").strip()
        if mode == "kubernetes" and key in ports:
            default = AdminSettings.model_fields[f"container_{key}_livez_url"].default
            if not url or url == default:
                url = f"http://127.0.0.1:{ports[key]}/livez"
        observations[key] = result = {}
        if not url and key != "backup-scheduler":
            result["status_text"] = "No health URL is configured."
        elif not _slots[key].acquire(blocking=False):
            result["status_text"] = "Health checks are already in progress."
        else:
            worker = threading.Thread(target=_run_probe, args=(key, url, deadline, result), daemon=True)
            try:
                worker.start()
                probes[key] = worker
            except RuntimeError:
                _slots[key].release()
                result["status_text"] = "Could not start the health check."
    cards = []
    for key, meta in services.items():
        if worker := probes.get(key):
            worker.join(max(0, deadline - time.monotonic()))
        late = bool(worker and worker.is_alive())  # Before the copy: a worker that is done has written everything.
        observation = dict(observations[key])
        if late and "status" not in observation:
            observation = {"status_text": _TIMEOUT}
        status = observation.get("status", "unknown")
        cards.append({
            "key": key, "label": meta["label"], "description": meta["description"],
            "status": status, "lifecycle_state": status, "lifecycle_label": observation.get("label") or status.title(),
            "status_text": observation.get("status_text", "Could not verify service health."),
            "running": None, "running_version": observation.get("running_version"),
            "response_ms": observation.get("response_ms"),
            "can_start": False, "can_stop": False, "can_restart": False,
        })
    payload: dict[str, Any] = {"available": False, "mode": mode, "containers": cards}
    if mode == "kubernetes":
        payload["pod"] = {
            key: value for key, env in (("name", "POD_NAME"), ("namespace", "POD_NAMESPACE"), ("node", "NODE_NAME"))
            if (value := os.getenv(env, "").strip())
        }
    return payload