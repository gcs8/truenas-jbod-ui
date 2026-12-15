"""Read-only service observations. Health never grants container control."""

from __future__ import annotations

import http.client
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing
from typing import Any
from urllib.parse import urlsplit

from admin_service.config import AdminSettings


_MAX_BODY = 16 * 1024
_POD_PORTS = {"ui": 8000, "history": 8001, "admin": 8002}
# A socket timeout alone cannot bound name resolution or a trickling response.
# Cap both the caller's wait and outstanding work across concurrent refreshes.
_WORKERS = 6
_pool = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="livez")
_slots = threading.BoundedSemaphore(_WORKERS)


def _probe(url: str, timeout: float) -> dict[str, Any]:
    started = time.monotonic()
    try:
        endpoint = urlsplit(url)
        if (
            endpoint.scheme not in {"http", "https"}
            or not endpoint.hostname
            or endpoint.username is not None
            or endpoint.fragment
        ):
            return {}
        client = http.client.HTTPSConnection if endpoint.scheme == "https" else http.client.HTTPConnection
        path = endpoint.path or "/"
        if endpoint.query:
            path += "?" + endpoint.query
        # Direct connection: no environment proxies, credentials or redirect handler.
        with closing(client(endpoint.hostname, endpoint.port, timeout=timeout)) as connection:
            connection.request("GET", path, headers={"Accept": "application/json"})
            with connection.getresponse() as response:
                status = response.status
                body = response.read(_MAX_BODY + 1) if status == 200 else b""
                if status == 200 and response.length:
                    return {}  # Incomplete or larger than our read budget.
    except (http.client.HTTPException, OSError, ValueError, OverflowError):
        return {}

    result: dict[str, Any] = {"response_ms": round((time.monotonic() - started) * 1000)}
    if 500 <= status < 600:
        result.update(status="down", status_text=f"Health check failed (HTTP {status}).")
    elif status == 200 and len(body) <= _MAX_BODY:
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            return result
        if isinstance(payload, dict) and payload.get("status") == "ok":
            result.update(status="up", status_text="Health check passed.")
            version = payload.get("version")
            if isinstance(version, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.+_-]{0,79}", version):
                result["running_version"] = version
    return result


def health_payload(settings: AdminSettings, services: dict, mode: str) -> dict[str, Any]:
    timeout = min(5.0, max(0.1, settings.container_version_probe_timeout_seconds))
    probes = {}
    for key, meta in services.items():
        url = meta["livez_url"]
        if mode == "kubernetes" and f"container_{key}_livez_url" not in settings.model_fields_set:
            url = f"http://127.0.0.1:{_POD_PORTS[key]}/livez"
        if url and _slots.acquire(blocking=False):
            try:
                probes[key] = _pool.submit(_probe, url, timeout)
            except RuntimeError:
                _slots.release()
                raise
            probes[key].add_done_callback(lambda _: _slots.release())
    completed, _ = wait(probes.values(), timeout=timeout)
    cards = []
    for key, meta in services.items():
        probe = probes.get(key)
        observation = probe.result() if probe in completed else {}
        status = observation.get("status", "unknown")
        cards.append({
            "key": key, "label": meta["label"], "description": meta["description"],
            "status": status, "lifecycle_state": status, "lifecycle_label": status.title(),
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
