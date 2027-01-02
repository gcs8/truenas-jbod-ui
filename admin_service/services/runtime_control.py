from __future__ import annotations

import http.client
import json
import logging
import socket
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from admin_service.config import AdminSettings
from admin_service.services.runtime_health import health_payload, port_answers, with_history_problem
from app.compose_profiles import kubernetes_runtime
from app.request_context import request_id_headers


logger = logging.getLogger(__name__)

DOCKER_UNAVAILABLE = "Docker did not respond. Check the socket and its permissions."
DOCKER_ERROR = "Docker returned an error."
DOCKER_DENIED = "Docker denied access to the socket. Check its permissions."
DOCKER_NOT_FOUND = "Docker did not find any of the configured containers. Check their names."
# Docker reports these states only for a container that isn't running.
_STOPPED_STATES = ("created", "exited", "dead", "removing")
# These write settings and history, so a restore needs them stopped.
_WRITERS = {"ui": "ADMIN_CONTAINER_UI_NAME", "history": "ADMIN_CONTAINER_HISTORY_NAME"}
DOCKER_FAILURES = (DOCKER_UNAVAILABLE, DOCKER_DENIED, DOCKER_NOT_FOUND, DOCKER_ERROR)


class DockerRuntimeError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class RuntimeBusyError(DockerRuntimeError):
    """Another admin operation owns an affected runtime target."""


_runtime_reservation_lock = threading.Lock()
_reserved_runtime_targets: set[str] = set()


@contextmanager
def reserve_runtime_targets(keys: Iterable[str]) -> Iterator[None]:
    """Reserve process-local admin targets without waiting for blocking work.

    Keep the reservation in the worker that performs control/maintenance, not
    in its cancellable caller. Disjoint targets may proceed independently.
    This coordinates this sidecar, not external Docker clients or processes.
    """
    targets = frozenset(keys)
    with _runtime_reservation_lock:
        if targets & _reserved_runtime_targets:
            raise RuntimeBusyError("Runtime is busy with another admin operation. Try again after it finishes.")
        _reserved_runtime_targets.update(targets)
    try:
        yield
    finally:
        with _runtime_reservation_lock:
            _reserved_runtime_targets.difference_update(targets)


# Docker only answers a stop/restart request after the container has actually stopped,
# which can take the full `t=` grace period. The HTTP read timeout for those calls must
# therefore exceed the grace period, or a slow-but-successful stop is reported as a
# failure and the maintenance flow aborts against a container that is still shutting down.
CONTAINER_CONTROL_RESPONSE_GRACE_SECONDS = 15


class UnixSocketHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: int = 5) -> None:
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


class DockerRuntimeService:
    def __init__(self, settings: AdminSettings) -> None:
        self.settings = settings
        self.socket_path = settings.docker_socket_path.strip()
        self._restart_lock = threading.Lock()
        self._restart_generations: dict[str, int] = {}
        self.pending_restart_keys: set[str] = set()
        self.managed_containers = {
            "ui": {
                "name": settings.container_ui_name,
                "label": "Main UI",
                "description": "The main page you normally use.",
                "livez_url": settings.container_ui_livez_url,
            },
            "history": {
                "name": settings.container_history_name,
                "label": "History",
                "description": "Records disk history and charts.",
                "livez_url": settings.container_history_livez_url,
            },
            "admin": {
                "name": settings.container_admin_name,
                "label": "Admin",
                "description": "This admin page.",
                "livez_url": settings.container_admin_livez_url,
            },
        }

    @property
    def mode(self) -> str:
        if kubernetes_runtime():
            return "kubernetes"
        try:
            if self.socket_path and Path(self.socket_path).exists():
                return "docker"
        except OSError:
            pass
        return "unknown"

    @property
    def available(self) -> bool:
        return self.mode == "docker"

    def _docker_inventory(self) -> dict[str, dict[str, Any]]:
        self._require_control()
        try:
            containers = self._request_json("GET", "/containers/json?all=1")
        except DockerRuntimeError as exc:
            # Record the cause without copying socket paths or daemon response bodies.
            cause = f"HTTP {exc.status}" if exc.status is not None else type(exc.__cause__ or exc).__name__
            logger.warning("Docker inventory failed: %s", cause)
            if exc.status in (401, 403) or isinstance(exc.__cause__, PermissionError):
                reason = DOCKER_DENIED
            elif exc.status is not None:
                reason = DOCKER_ERROR
            else:
                reason = DOCKER_UNAVAILABLE
            raise DockerRuntimeError(reason, status=exc.status) from exc
        if not isinstance(containers, list) or any(not isinstance(item, dict) for item in containers):
            logger.warning("Docker inventory failed: invalid container list")
            raise DockerRuntimeError(DOCKER_ERROR)
        by_name = {}
        for container in containers:
            names = container.get("Names") or []
            if not isinstance(names, list):
                logger.warning("Docker inventory failed: invalid container names")
                raise DockerRuntimeError(DOCKER_ERROR)
            for name in names:
                by_name[str(name).lstrip("/")] = container
        if not any(meta["name"] in by_name for meta in self.managed_containers.values()):
            logger.warning("Docker inventory failed: %s", DOCKER_NOT_FOUND)
            raise DockerRuntimeError(DOCKER_NOT_FOUND)
        return by_name

    def status_payload(self) -> dict[str, Any]:
        mode = self.mode
        if mode != "docker":
            return health_payload(self.settings, self.managed_containers, mode)
        try:
            by_name = self._docker_inventory()
        except DockerRuntimeError as exc:
            return {**health_payload(self.settings, self.managed_containers, mode), "detail": str(exc)}

        container_payloads = [
            self._build_status_payload(key, by_name.get(meta["name"]))
            for key, meta in self.managed_containers.items()
        ]
        writers_known = any(self.managed_containers[key]["name"] in by_name for key in _WRITERS)
        self._annotate_versions(container_payloads)
        version_state, version_detail = self._summarize_version_alignment(container_payloads)
        return {
            "available": True,
            "can_pause_writers": writers_known,
            "mode": "docker",
            "detail": None,
            "version_state": version_state,
            "version_detail": version_detail,
            "containers": container_payloads,
        }

    def running_container_keys(self, keys: list[str] | tuple[str, ...] | None = None) -> list[str]:
        # Maintenance must only use Docker's inventory, never infer a safe stop
        # from a liveness check or wait for version probes.
        by_name = self._docker_inventory()
        requested = set(self.managed_containers if keys is None else keys)
        return [
            key for key, meta in self.managed_containers.items()
            if key in requested and str(by_name.get(meta["name"], {}).get("State")).lower() == "running"
        ]

    def unstopped_container_keys(self, keys: list[str] | tuple[str, ...] | None = None) -> list[str]:
        by_name = self._docker_inventory()
        requested = set(self.managed_containers if keys is None else keys)
        return [
            key for key, meta in self.managed_containers.items()
            if key in requested
            and (container := by_name.get(meta["name"])) is not None
            and str(container.get("State") or "").lower() not in _STOPPED_STATES
        ]

    def require_restore_quiescence(
        self,
        stopped: list[str],
        *,
        confirm_unpaused: bool = False,
    ) -> None:
        # Admin has Docker control only when it can read the containers.
        try:
            by_name = self._docker_inventory()
        except DockerRuntimeError as exc:
            if not stopped:
                if confirm_unpaused:
                    return
                raise DockerRuntimeError(
                    "Restore refused: Admin can't pause or verify that the main UI and History "
                    "are stopped without Docker control. Confirm the unpaused restore to continue."
                ) from exc
            raise
        unknown = [
            key for key in _WRITERS
            if key not in stopped and self.managed_containers[key]["name"] not in by_name
        ]
        for key in unknown:
            # Not found can also mean that it runs under another name (#1861).
            meta = self.managed_containers[key]
            if port_answers(meta["livez_url"], self.settings.container_version_probe_timeout_seconds):
                raise DockerRuntimeError(
                    f"Restore refused: {meta['label']} is running in a container that Admin doesn't know. "
                    f"Set {_WRITERS[key]} to the container's name, or stop it yourself, then restore again."
                )
        if len(unknown) == len(_WRITERS) and not confirm_unpaused:
            raise DockerRuntimeError(
                "Restore refused: Admin found neither the main UI nor History in Docker, so it can't pause them. "
                "Confirm the unpaused restore to continue."
            )
        for key in _WRITERS:
            if key in unknown:
                continue
            meta = self.managed_containers[key]
            container = by_name.get(meta["name"])
            if not container or str(container.get("State") or "").lower() not in _STOPPED_STATES:
                raise DockerRuntimeError(
                    f"Restore refused: could not verify that {meta['label']} is stopped. "
                    "Check the configured container names and pause services before restoring."
                )

    @property
    def _stop_grace_seconds(self) -> int:
        return max(0, int(self.settings.container_control_timeout_seconds))

    @property
    def _control_response_timeout_seconds(self) -> int:
        return self._stop_grace_seconds + CONTAINER_CONTROL_RESPONSE_GRACE_SECONDS

    def stop_container(self, key: str) -> None:
        self._request(
            "POST",
            f"/containers/{self._quoted_name(key)}/stop?t={self._stop_grace_seconds}",
            timeout=self._control_response_timeout_seconds,
        )

    def start_container(self, key: str) -> None:
        with self._restart_lock:
            generation = self._restart_generations.get(key, 0)
        self._request("POST", f"/containers/{self._quoted_name(key)}/start")
        self._clear_restart_required_at_generation(key, generation)

    def restart_container(self, key: str) -> None:
        with self._restart_lock:
            generation = self._restart_generations.get(key, 0)
        self._request(
            "POST",
            f"/containers/{self._quoted_name(key)}/restart?t={self._stop_grace_seconds}",
            timeout=self._control_response_timeout_seconds,
        )
        self._clear_restart_required_at_generation(key, generation)

    def mark_restart_required(self, keys: list[str] | tuple[str, ...]) -> None:
        with self._restart_lock:
            for key in keys:
                if key in self.managed_containers:
                    self._restart_generations[key] = self._restart_generations.get(key, 0) + 1
                    self.pending_restart_keys.add(key)

    def clear_restart_required(self, keys: list[str] | tuple[str, ...]) -> None:
        with self._restart_lock:
            for key in keys:
                self.pending_restart_keys.discard(key)

    def _clear_restart_required_at_generation(self, key: str, generation: int) -> None:
        with self._restart_lock:
            if self._restart_generations.get(key, 0) == generation:
                self.pending_restart_keys.discard(key)

    def _is_restart_required(self, key: str) -> bool:
        with self._restart_lock:
            return key in self.pending_restart_keys

    def _quoted_name(self, key: str) -> str:
        meta = self.managed_containers.get(key)
        if meta is None:
            raise DockerRuntimeError(f"Unknown managed container key '{key}'.")
        return urllib.parse.quote(str(meta["name"]), safe="")

    def _require_control(self) -> None:
        mode = self.mode
        if mode == "kubernetes":
            raise DockerRuntimeError("Kubernetes manages these services. Use your deployment to control them.")
        if mode != "docker":
            raise DockerRuntimeError("Container controls are unavailable because the runtime socket is not mounted.")

    def _request_json(self, method: str, path: str, body: bytes | None = None) -> Any:
        response_body = self._request(method, path, body=body)
        try:
            return json.loads(response_body.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            raise DockerRuntimeError("Docker runtime returned invalid JSON.") from exc

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        *,
        timeout: int | None = None,
    ) -> bytes:
        self._require_control()
        effective_timeout = (
            int(timeout) if timeout is not None else int(self.settings.container_control_timeout_seconds)
        )
        connection = UnixSocketHTTPConnection(self.socket_path, timeout=effective_timeout)
        try:
            connection.request(method, path, body=body, headers={"Content-Type": "application/json"})
            try:
                response = connection.getresponse()
            except ValueError as exc:
                raise DockerRuntimeError("Docker runtime returned an invalid Content-Length.", status=502) from exc
            payload = response.read()
        except (OSError, http.client.HTTPException) as exc:
            raise DockerRuntimeError(f"Unable to talk to the Docker runtime: {exc}.") from exc
        finally:
            connection.close()

        if response.status >= 300:
            detail = payload.decode("utf-8", errors="replace")
            raise DockerRuntimeError(f"Docker runtime returned HTTP {response.status}: {detail}", status=response.status)
        return payload

    def _build_status_payload(self, key: str, container: dict[str, Any] | None) -> dict[str, Any]:
        meta = self.managed_containers[key]
        if not container:
            return self._missing_status_payload(key)

        raw_state = str(container.get("State") or "").lower()
        status_text = str(container.get("Status") or raw_state or "unknown")
        health = self._extract_health(status_text)
        running = raw_state == "running"
        restart_required = self._is_restart_required(key)
        lifecycle_state = "down"
        lifecycle_label = "Down"
        if running and restart_required:
            lifecycle_state = "needs_restart"
            lifecycle_label = "Needs Restart"
        elif running:
            lifecycle_state = "normal"
            lifecycle_label = "Normal"
        return {
            "key": key,
            "name": meta["name"],
            "label": meta["label"],
            "description": meta["description"],
            "status": raw_state or "unknown",
            "status_text": status_text,
            "running": running,
            "health": health,
            "restart_required": restart_required,
            "lifecycle_state": lifecycle_state,
            "lifecycle_label": lifecycle_label,
            "can_stop": running and key != "admin",
            "can_start": not running,
            "can_restart": running and key != "admin",
        }

    def _missing_status_payload(self, key: str) -> dict[str, Any]:
        meta = self.managed_containers[key]
        return {
            "key": key,
            "name": meta["name"],
            "label": meta["label"],
            "description": meta["description"],
            "status": "unavailable",
            "status_text": "Docker did not find this container.",
            "running": None,
            "health": None,
            "restart_required": self._is_restart_required(key),
            "lifecycle_state": "unknown",
            "lifecycle_label": "Unknown",
            "can_stop": False,
            "can_start": False,
            "can_restart": False,
            "running_version": None,
            "version_probe_error": None,
        }

    @staticmethod
    def _extract_health(status_text: str) -> str | None:
        lowered = status_text.lower()
        if "(healthy)" in lowered:
            return "healthy"
        if "(unhealthy)" in lowered:
            return "unhealthy"
        if "(health: starting)" in lowered:
            return "starting"
        return None

    def _annotate_versions(self, container_payloads: list[dict[str, Any]]) -> None:
        for payload in container_payloads:
            payload["running_version"] = None
            payload["version_probe_error"] = None
            livez_url = str(self.managed_containers.get(payload["key"], {}).get("livez_url") or "").strip()
            if not payload.get("running"):
                if payload["key"] == "history" and payload.get("status") == "unavailable" and livez_url:
                    payload["status_text"] = with_history_problem(
                        payload["status_text"], livez_url, self.settings.container_version_probe_timeout_seconds,
                    )
                continue
            if not livez_url:
                payload["version_probe_error"] = "No live version endpoint configured."
                continue
            try:
                payload["running_version"] = self._probe_running_version(livez_url)
            except DockerRuntimeError as exc:
                payload["version_probe_error"] = str(exc)
                continue
            if payload["key"] == "history":
                payload["status_text"] = with_history_problem(
                    payload["status_text"], livez_url, self.settings.container_version_probe_timeout_seconds,
                )

    def _probe_running_version(self, livez_url: str) -> str:
        headers = request_id_headers(
            {
                "Accept": "application/json",
                "User-Agent": "truenas-jbod-admin/runtime-version-probe",
            }
        )
        timeout = self.settings.container_version_probe_timeout_seconds
        try:
            request = urllib.request.Request(livez_url, headers=headers)
        except ValueError as exc:
            raise DockerRuntimeError("Live version check failed (invalid endpoint URL).") from exc
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw_body = response.read()
        except urllib.error.HTTPError as exc:
            status = exc.code if isinstance(exc.code, int) else None
            detail = f"HTTP {status}" if status is not None else "invalid HTTP response"
            raise DockerRuntimeError(f"Live version check failed ({detail}).") from exc
        except http.client.HTTPException as exc:
            raise DockerRuntimeError("Live version check failed (invalid HTTP response).") from exc
        except ValueError as exc:
            raise DockerRuntimeError("Live version check failed (invalid endpoint URL).") from exc
        except OSError as exc:
            raise DockerRuntimeError("Live version check failed (unreachable).") from exc
        try:
            payload = json.loads(raw_body)
        except (UnicodeDecodeError, ValueError) as exc:
            raise DockerRuntimeError("Live version check failed (invalid JSON response).") from exc
        if not isinstance(payload, dict):
            raise DockerRuntimeError("Live version check failed (invalid JSON response).")
        version = str(payload.get("version") or "").strip()
        if not version:
            raise DockerRuntimeError("Live version check returned no version.")
        return version

    @staticmethod
    def _summarize_version_alignment(container_payloads: list[dict[str, Any]]) -> tuple[str, str]:
        running_payloads = [payload for payload in container_payloads if payload.get("running")]
        running_versions = sorted(
            {
                str(payload.get("running_version") or "").strip()
                for payload in running_payloads
                if str(payload.get("running_version") or "").strip()
            }
        )
        if any(payload.get("version_probe_error") for payload in running_payloads):
            return "partial", "One or more running containers could not report a live version."
        if len(running_versions) > 1:
            return "out_of_sync", f"Running containers disagree on version: {', '.join(running_versions)}."
        if running_versions:
            return "aligned", f"Running containers agree on {running_versions[0]}."
        return "unknown", "No running container version data is available yet."
