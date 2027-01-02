"""Admin-side client for the backup scheduler's Unix-socket API.

The admin sidecar authenticates and origin-checks the public
``/api/admin/backups/*`` routes, then forwards them here. The socket lives in a
directory only the scheduler and admin sidecars mount
(``BACKUP_SCHEDULER_SOCKET``, default ``/app/backup-api/scheduler.sock``).
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import socket
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

DEFAULT_SOCKET = "/app/backup-api/scheduler.sock"
DEFAULT_TIMEOUT_SECONDS = 30.0
DOWNLOAD_TIMEOUT_SECONDS = 600.0
# A clean-up apply reads kept copies back before it deletes (#1188); a remote
# FULL can take minutes. This is an elapsed-time deadline for the whole
# exchange (connect, send, answer headers and body), not a socket timeout, so
# the admin service answers at least four minutes before the page's own
# 15-minute timer for this action (LONG_TIMEOUT_MS in admin_backups.js) gives up.
LIFECYCLE_APPLY_DEADLINE_SECONDS = 600.0
MAX_JSON_BYTES = 16 * 1024 * 1024
CHUNK_SIZE = 1024 * 1024


class SchedulerUnavailableError(RuntimeError):
    """The scheduler socket is missing or not answering."""


class SchedulerNoAnswerError(SchedulerUnavailableError):
    """The connection was open, but no usable answer came back.

    This says nothing about what the scheduler did with the request: it may
    have finished, failed or still be working on it. Callers that do not
    handle this separately still see it as ``SchedulerUnavailableError``.
    """


class SchedulerTimeoutError(SchedulerNoAnswerError):
    """The connection was open, but no answer arrived in time."""


@dataclass
class SchedulerResponse:
    status: int
    payload: Any


class _InvalidContentLengthError(http.client.HTTPException):
    """The answer's Content-Length is a decimal too long for ``int()``."""


def _getresponse(connection: http.client.HTTPConnection) -> http.client.HTTPResponse:
    try:
        return connection.getresponse()
    except ValueError as exc:
        # Since python/cpython#150751 (3.14.11, 3.15.3) int()'s digit-limit error
        # leaves getresponse(); releases without it leave the length unset.
        raise _InvalidContentLengthError(str(exc)) from exc


def _invalid_content_length_response() -> SchedulerResponse:
    return SchedulerResponse(
        status=502,
        payload={"detail": "The backup scheduler returned an invalid Content-Length."},
    )


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("backup-scheduler", timeout=timeout)
        self._socket_path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self._socket_path)
        except OSError:
            sock.close()
            raise
        self.sock = sock


class BackupSchedulerClient:
    def __init__(self, socket_path: str | None = None, *, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> None:
        self.socket_path = socket_path or (os.getenv("BACKUP_SCHEDULER_SOCKET") or "").strip() or DEFAULT_SOCKET
        self.timeout = timeout

    def available(self) -> bool:
        try:
            return Path(self.socket_path).is_socket()
        except OSError:  # an unreadable parent means "not deployed", not a server error
            return False

    def _connection(self, timeout: float | None = None) -> _UnixConnection:
        if not self.available():
            raise SchedulerUnavailableError("The backup scheduler service is not running.")
        return _UnixConnection(self.socket_path, timeout or self.timeout)

    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        actor: str | None = None,
        timeout: float | None = None,
        deadline: float | None = None,
    ) -> SchedulerResponse:
        """Send one request and read its JSON answer.

        ``timeout`` bounds each blocking step on its own. ``deadline`` is a
        ``time.monotonic()`` instant by which the whole exchange ends: when it
        passes, the socket is shut down, so a slow or stalled answer cannot
        stretch the wait step by step.
        """

        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SchedulerUnavailableError("The backup scheduler service was not asked in time.")
            timeout = remaining if timeout is None else min(timeout, remaining)
        connection = self._connection(timeout)
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if actor:
            headers["X-Backup-Actor"] = actor
        expired = threading.Event()
        opened: list[socket.socket] = []
        watchdog = None
        if deadline is not None:

            def expire() -> None:
                expired.set()
                # The socket kept from connect: http.client lets go of
                # connection.sock once a closing answer's headers are in.
                for sock in opened:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

            watchdog = threading.Timer(max(0.0, deadline - time.monotonic()), expire)
            watchdog.daemon = True
            watchdog.start()
        try:
            try:
                connection.connect()
            except OSError as exc:
                # No connection, so no byte of the request left.
                raise SchedulerUnavailableError("The backup scheduler service did not answer.") from exc
            opened.append(connection.sock)
            # From here on bytes may have left: a failure, even while sending,
            # means only that no usable answer came back, not that the
            # scheduler did nothing.
            try:
                if expired.is_set():  # the watchdog fired before it had the socket; nothing was sent
                    raise SchedulerUnavailableError("The deadline passed before the request was sent.")
                connection.request(method, path, body=data, headers=headers)
                response = _getresponse(connection)
                raw = response.read(MAX_JSON_BYTES + 1)
                # Bounded HTTPResponse reads leave the missing byte count at EOF.
                if len(raw) <= MAX_JSON_BYTES and response.length:
                    raise http.client.IncompleteRead(raw, response.length)
            except TimeoutError as exc:
                raise SchedulerTimeoutError("The backup scheduler did not answer in time.") from exc
            except (OSError, http.client.HTTPException) as exc:
                if expired.is_set():
                    raise SchedulerTimeoutError("The backup scheduler did not answer in time.") from exc
                raise SchedulerNoAnswerError("The backup scheduler service did not answer.") from exc
        finally:
            if watchdog is not None:
                watchdog.cancel()
            connection.close()
        if len(raw) > MAX_JSON_BYTES:
            raise SchedulerNoAnswerError("The backup scheduler answer was too large.")
        try:
            payload = json.loads(raw or b"{}")
        except ValueError as exc:
            raise SchedulerNoAnswerError("The backup scheduler returned an unreadable answer.") from exc
        return SchedulerResponse(status=response.status, payload=payload)

    def download_to(
        self,
        artifact_id: str,
        destination: BinaryIO,
        *,
        preflight: Callable[[int | None], None] | None = None,
        before_write: Callable[[int, int], None] | None = None,
        max_bytes: int | None = None,
    ) -> SchedulerResponse:
        """Copy an archive into ``destination``; on HTTP errors return the JSON detail instead."""

        connection = self._connection(DOWNLOAD_TIMEOUT_SECONDS)
        try:
            try:
                connection.request("GET", f"/internal/backups/{artifact_id}/download")
                response = _getresponse(connection)
            except _InvalidContentLengthError:
                return _invalid_content_length_response()
            except (OSError, http.client.HTTPException) as exc:
                raise SchedulerUnavailableError("The backup scheduler service did not answer.") from exc
            if response.status != 200:
                try:
                    raw = response.read(MAX_JSON_BYTES)
                except (OSError, http.client.HTTPException) as exc:
                    raise SchedulerUnavailableError("The backup scheduler service did not answer.") from exc
                try:
                    payload = json.loads(raw or b"{}")
                except ValueError:
                    payload = {"detail": "The backup could not be read."}
                return SchedulerResponse(status=response.status, payload=payload)
            raw_length = response.getheader("Content-Length")
            expected_length: int | None = None
            if raw_length is not None:
                stripped_length = raw_length.strip()
                if stripped_length.isascii() and stripped_length.isdecimal():
                    try:
                        expected_length = int(stripped_length)
                    except ValueError:
                        expected_length = None
                if expected_length is None:
                    return _invalid_content_length_response()
            if preflight is not None:
                preflight(expected_length)
            if max_bytes is not None and expected_length is not None and expected_length > max_bytes:
                return SchedulerResponse(
                    status=413,
                    payload={"detail": f"Backup exceeds the configured BACKUP_MAX_BYTES of {max_bytes}."},
                )
            digest = hashlib.sha256()
            received = 0
            while True:
                try:
                    chunk = response.read(CHUNK_SIZE)
                except (OSError, http.client.HTTPException) as exc:
                    raise SchedulerUnavailableError("The backup scheduler service did not answer.") from exc
                if not chunk:
                    break
                next_received = received + len(chunk)
                if max_bytes is not None and next_received > max_bytes:
                    return SchedulerResponse(
                        status=413,
                        payload={"detail": f"Backup exceeds the configured BACKUP_MAX_BYTES of {max_bytes}."},
                    )
                if expected_length is not None and next_received > expected_length:
                    return SchedulerResponse(
                        status=502,
                        payload={"detail": "The downloaded backup did not match its recorded checksum."},
                    )
                if before_write is not None:
                    before_write(next_received, len(chunk))
                # Keep local destination writes outside the scheduler transport
                # handler so local ENOSPC/I/O failures stay local errors.
                destination.write(chunk)
                digest.update(chunk)
                received = next_received
            expected_sha256 = response.getheader("X-Backup-Sha256")
            if (expected_length is not None and expected_length != received) or (
                expected_sha256 and expected_sha256.strip().lower() != digest.hexdigest()
            ):
                return SchedulerResponse(
                    status=502,
                    payload={"detail": "The downloaded backup did not match its recorded checksum."},
                )
            return SchedulerResponse(
                status=200,
                payload={
                    "filename": _filename(response.getheader("Content-Disposition")),
                    "sha256": response.getheader("X-Backup-Sha256"),
                },
            )
        finally:
            connection.close()

    def stream(self, artifact_id: str) -> tuple[SchedulerResponse, Iterator[bytes] | None]:
        """Open a streaming download; the iterator closes the connection when exhausted."""

        connection = self._connection(DOWNLOAD_TIMEOUT_SECONDS)
        try:
            connection.request("GET", f"/internal/backups/{artifact_id}/download")
            response = _getresponse(connection)
        except _InvalidContentLengthError:
            connection.close()
            return _invalid_content_length_response(), None
        except (OSError, http.client.HTTPException) as exc:
            connection.close()
            raise SchedulerUnavailableError("The backup scheduler service did not answer.") from exc
        if response.status != 200:
            try:
                try:
                    raw = response.read(MAX_JSON_BYTES)
                except (OSError, http.client.HTTPException) as exc:
                    raise SchedulerUnavailableError("The backup scheduler service did not answer.") from exc
                try:
                    payload = json.loads(raw or b"{}")
                except ValueError:
                    payload = {"detail": "The backup could not be read."}
                return SchedulerResponse(status=response.status, payload=payload), None
            finally:
                connection.close()

        def chunks() -> Iterator[bytes]:
            try:
                while chunk := response.read(CHUNK_SIZE):
                    yield chunk
                # Bounded HTTPResponse reads leave the missing byte count at EOF.
                if response.length:
                    raise http.client.IncompleteRead(b"", response.length)
            finally:
                connection.close()

        meta = {
            "filename": _filename(response.getheader("Content-Disposition")),
            "sha256": response.getheader("X-Backup-Sha256"),
            "length": response.getheader("Content-Length"),
        }
        return SchedulerResponse(status=200, payload=meta), chunks()


def _filename(disposition: str | None) -> str:
    text = str(disposition or "")
    marker = 'filename="'
    if marker in text:
        candidate = text.split(marker, 1)[1].split('"', 1)[0]
        if candidate and "/" not in candidate and "\\" not in candidate:
            return candidate
    return "backup.archive"
