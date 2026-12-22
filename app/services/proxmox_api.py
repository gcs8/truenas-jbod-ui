"""Passive Proxmox VE inventory. Node storage GETs can activate storage."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import re
import ssl
import stat
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit

from app.config import TrueNASConfig, normalized_proxmox_endpoint, proxmox_token_secret_path
from app.services.tls_context import (
    HostnameOverrideHTTPSConnection as HTTPSConnection,
    build_tls_client_context,
)

NODE = r"[a-zA-Z0-9][a-zA-Z0-9-]{0,62}"
DEVICE = r"(?:sd[a-z]{1,4}|nvme[0-9]{1,5}n[0-9]{1,8})"
MAX_BODY = 4 * 1024 * 1024
MAX_MEMBERS = 64
MAX_DISKS = 512
# One cluster read can wake disks on every member. Space even forced reads apart.
MIN_CLUSTER_REFRESH_SECONDS = 30


def allow_get(route: str) -> None:
    # Keep this hard refusal even if another node route is qualified later.
    if re.match(r"/nodes/[^/]+/storage(?:[/?]|$)", route):
        raise ValueError("Node storage reads can activate storage.")
    if route in ("/cluster/resources", "/storage"):
        return
    if not re.fullmatch(
        rf"/nodes/{NODE}/(?:status|disks/list\?skipsmart=1|"
        rf"disks/smart\?disk=%2Fdev%2F{DEVICE}&healthonly=1)",
        route,
    ):
        raise ValueError("Unqualified Proxmox GET.")


class ReadFailure(Exception):
    """A fixed local reason, never remote text, credentials or response bytes."""

    @classmethod
    def from_status(cls, status: int) -> ReadFailure:
        if 300 <= status < 400:
            return cls("redirect refused")
        return cls(
            {401: "authentication failed", 403: "denied", 501: "unsupported"}.get(status, "unavailable")
        )


def read_token_secret(path: str) -> str:
    # The caller admits only the mounted filename bound to this endpoint/token/pin.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ReadFailure("invalid token file")
            value = handle.read(1025)
    except OSError:
        raise ReadFailure("token file unavailable") from None
    if not re.fullmatch(rb"[!-~]{1,1022}(?:\r?\n)?", value):
        raise ReadFailure("invalid token file")
    return value.rstrip(b"\r\n").decode("ascii")


def read_bound_token(config: TrueNASConfig) -> str:
    expected = proxmox_token_secret_path(config.host, config.token_id, config.tls_leaf_sha256)
    if config.token_secret_file != expected:
        raise ReadFailure("invalid token binding")
    return read_token_secret(expected)


@dataclass
class LocalDisk:
    device_name: str
    serial: str | None
    model: str | None
    lunid: str | None
    size: int | None
    health: str | None = None
    smart_state: str = "not_read"


@dataclass
class Member:
    name: str
    cached_status: str
    uptime: int | None = None
    disk_census: str = "not_read"
    disks: list[LocalDisk] = field(default_factory=list)
    san: str = "not_read"


@dataclass
class Cluster:
    members: list[Member] = field(default_factory=list)
    storage: list[dict[str, str]] | None = None
    warnings: list[str] = field(default_factory=list)
    read_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


# TODO(#1612): a separately qualified member reader can report SAN coverage.
# Never call a SAN endpoint or fall back to SSH from the inventory client.
SanCoverageReader = Callable[[str], str]


def rows(value: object) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise ReadFailure("invalid response")
    return value


def text(value: object) -> str | None:
    return value if isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable() else None


def unsigned(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


def proxmox_request_destination(config: TrueNASConfig) -> tuple[str, str | None]:
    endpoint = normalized_proxmox_endpoint(config.host)
    url = urlsplit(endpoint)
    return endpoint + "/api2/json", config.tls_server_name or url.hostname


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ReadFailure("timed out")
    return remaining


class _DeadlineReader(io.RawIOBase):
    """Re-arm the socket for each receive, including HTTP header and chunk framing reads."""

    def __init__(self, stream, sock, timeout: float, deadline: float):
        self.stream = stream
        self.sock = sock
        self.timeout = timeout
        self.deadline = deadline

    def readable(self):
        return True

    def readinto(self, buf):
        self.sock.settimeout(min(self.timeout, _remaining(self.deadline)))
        # A buffered readinto() can issue multiple receives with the same timeout.
        return self.stream.readinto1(buf)

    def close(self):
        try:
            self.stream.close()
        finally:
            super().close()


def _response_class(timeout: float, deadline: float) -> type[http.client.HTTPResponse]:
    class DeadlineResponse(http.client.HTTPResponse):
        def __init__(self, sock, *args, **kwargs):
            super().__init__(sock, *args, **kwargs)
            # Keep the socket file's own reference even for Connection: close responses.
            self.fp = io.BufferedReader(_DeadlineReader(self.fp, sock, timeout, deadline))

    return DeadlineResponse


def _read_smart(get, prefix: str, member: Member, disk: LocalDisk, warnings: list[str]) -> None:
    try:
        data = get(prefix + "/disks/smart?" + urlencode({"disk": "/dev/" + disk.device_name,
                                                        "healthonly": 1}))
        health = text(data.get("health")) if isinstance(data, dict) else None
        if health == "FAILED!":
            health = "FAILED"
        if health not in ("PASSED", "OK", "FAILED", "SMART Disabled", "UNKNOWN"):
            raise ReadFailure("unknown")
        disk.smart_state = "observed"
        disk.health = health
    except ReadFailure as exc:
        disk.smart_state = str(exc)
        warnings.append(f"{member.name}: {disk.device_name} SMART {exc}.")


class ProxmoxClient:
    def __init__(self, config: TrueNASConfig):
        self.config = config

    def get(
        self, route: str, secret: str, *, timeout: float, context: ssl.SSLContext | None = None,
        deadline: float | None = None,
    ):
        allow_get(route)
        if deadline is None:
            deadline = time.monotonic() + timeout
        config = self.config
        base, server_name = proxmox_request_destination(config)
        url = urlsplit(base)
        assert url.hostname is not None
        conn = HTTPSConnection(
            url.hostname,
            port=url.port,
            timeout=min(timeout, _remaining(deadline)),
            context=context or build_tls_client_context(config),
            server_hostname=server_name,
        )
        conn.response_class = _response_class(timeout, deadline)
        try:
            conn.connect()
            cert = conn.sock.getpeercert(binary_form=True)
            if not cert or hashlib.sha256(cert).hexdigest() != config.tls_leaf_sha256:
                raise ReadFailure("certificate pin mismatch")
            conn.sock.settimeout(min(timeout, _remaining(deadline)))
            conn.auto_open = False  # only this authenticated socket may receive the token
            conn.request(
                "GET",
                "/api2/json" + route,
                headers={"Authorization": f"PVEAPIToken={config.token_id}={secret}"},
            )
            with closing(conn.getresponse()) as response:
                if response.status != 200:
                    raise ReadFailure.from_status(response.status)
                body = bytearray()
                while chunk := response.read(min(64 * 1024, MAX_BODY + 1 - len(body))):
                    body.extend(chunk)
                    if len(body) > MAX_BODY:
                        raise ReadFailure("response too large")
                _remaining(deadline)
            payload = json.loads(body)
            if not isinstance(payload, dict) or "data" not in payload:
                raise ReadFailure("invalid response")
            return payload["data"]
        except ssl.SSLCertVerificationError:
            raise ReadFailure("certificate verification failed") from None
        except TimeoutError:
            raise ReadFailure("timed out") from None
        except (OSError, http.client.HTTPException):
            raise ReadFailure("unavailable") from None
        except (ValueError, RecursionError):
            raise ReadFailure("invalid response") from None
        finally:
            conn.close()

    def collect(self, *, san_reader: SanCoverageReader | None = None) -> Cluster:
        """Collect local inventory. SAN hooks must raise only ReadFailure with a safe reason.

        Any other hook exception marks that member's SAN coverage unavailable without
        exposing the exception text or interrupting the rest of the collection.
        """
        config = self.config
        secret = read_bound_token(config)
        context = build_tls_client_context(config)
        deadline = time.monotonic() + min(max(1, config.timeout_seconds), 300)

        def get(route):
            return self.get(route, secret, timeout=10, context=context, deadline=deadline)

        cluster = Cluster()
        names = set()
        for row in rows(get("/cluster/resources")):
            if not text(row.get("type")):
                raise ReadFailure("invalid resource list")
            if row.get("type") != "node":
                continue
            node = text(row.get("node"))
            if not node or not re.fullmatch(NODE, node) or node in names or len(names) >= MAX_MEMBERS:
                raise ReadFailure("invalid or oversized membership")
            names.add(node)
            status = row.get("status")
            cluster.members.append(Member(node, status if status in ("online", "offline") else "unknown"))
        if not cluster.members:
            raise ReadFailure("no members visible to this token")
        cluster.members.sort(key=lambda member: member.name)
        try:
            definitions = []
            for row in rows(get("/storage")):
                name, kind = text(row.get("storage")), text(row.get("type"))
                if not name or not kind:
                    raise ReadFailure("invalid response")
                definitions.append({"storage": name, "type": kind})
            cluster.storage = definitions
        except ReadFailure as exc:
            cluster.warnings.append(f"Storage definitions: {exc}.")
        # A member that hangs must not spend the time of the members after it: each
        # readable member gets an equal share of what is left of the collection deadline.
        # A node the cluster already reports offline is kept in the inventory but not read.
        pending = []
        for member in cluster.members:
            if member.cached_status == "offline":
                member.disk_census = "offline"
            else:
                pending.append(member)
        remaining = len(pending)
        starved = []
        status_failed = set()
        for member in pending:
            prefix = "/nodes/" + member.name
            now = time.monotonic()
            left = deadline - now
            remaining -= 1
            if left <= 0:
                member.disk_census = "timed out"
                cluster.warnings.append(f"{member.name}: collection deadline exhausted.")
                starved.append(member)
                continue
            member_deadline = now + left / (remaining + 1)

            def get_member(route, member_deadline=member_deadline):
                return self.get(route, secret, timeout=10, context=context, deadline=member_deadline)

            try:
                status = get_member(prefix + "/status")
                if not isinstance(status, dict):
                    raise ReadFailure("invalid response")
                member.uptime = unsigned(status.get("uptime"))
            except ReadFailure as exc:
                member.disk_census = str(exc)
                cluster.warnings.append(f"{member.name}: node status {exc}.")
                status_failed.add(member.name)
                if str(exc) == "timed out":
                    starved.append(member)
                continue  # a member that did not answer its status is not asked for disks
            try:
                self._read_disks(get_member, prefix, member, cluster.warnings)
            except ReadFailure as exc:
                member.disk_census = str(exc)
                cluster.warnings.append(f"{member.name}: disk census {exc}.")
            if member.disk_census == "timed out" or any(
                    disk.smart_state == "timed out" for disk in member.disks):
                starved.append(member)
            if san_reader is not None:
                try:
                    member.san = san_reader(member.name)
                except ReadFailure as exc:
                    member.san = str(exc)
                except Exception:
                    member.san = "unavailable"
        # The time a fast member did not need goes to the members that ran out of their share.
        for index, member in enumerate(starved):
            now = time.monotonic()
            left = deadline - now
            if left <= 0:
                break
            member_deadline = now + left / (len(starved) - index)

            def get_member(route, member_deadline=member_deadline):
                return self.get(route, secret, timeout=10, context=context, deadline=member_deadline)

            prefix = "/nodes/" + member.name
            if member.name in status_failed:
                try:
                    status = get_member(prefix + "/status")
                    if not isinstance(status, dict):
                        raise ReadFailure("invalid response")
                    member.uptime = unsigned(status.get("uptime"))
                except ReadFailure as exc:
                    cluster.warnings.append(f"{member.name}: node status {exc}.")
                    continue
            if member.disk_census == "timed out" and not member.disks:
                try:
                    self._read_disks(get_member, prefix, member, cluster.warnings)
                except ReadFailure as exc:
                    member.disk_census = str(exc)
                    cluster.warnings.append(f"{member.name}: disk census {exc}.")
                continue
            for disk in member.disks:
                if disk.smart_state == "timed out":
                    _read_smart(get_member, prefix, member, disk, cluster.warnings)
        return cluster

    @staticmethod
    def _read_disks(get, prefix: str, member: Member, warnings: list[str]) -> None:
        census = rows(get(prefix + "/disks/list?skipsmart=1"))
        if len(census) > MAX_DISKS:
            raise ReadFailure("disk list too large")
        paths = set()
        unresolved = False
        for row in census:
            path = text(row.get("devpath"))
            if not path or path in paths:
                raise ReadFailure("invalid disk list")
            paths.add(path)
            if row.get("parent") or not re.fullmatch("/dev/" + DEVICE, path):
                continue
            transport = row.get("transport")
            if transport in ("fc", "fcoe", "iscsi", "nvme-fc", "nvme-rdma", "nvme-tcp"):
                continue
            # Older lists may omit transport. A udev ATA by-id link can still
            # identify a local ATA disk. An sdX or NVMe name alone cannot.
            if transport not in ("sata", "ata", "sas", "usb", "nvme", "pcie") and not (
                transport is None and (text(row.get("by_id_link")) or "").startswith("/dev/disk/by-id/ata-")
            ):
                unresolved = True
                continue
            disk = LocalDisk(
                path.removeprefix("/dev/"),
                text(row.get("serial")),
                text(row.get("model")),
                text(row.get("wwn")),
                unsigned(row.get("size")),
            )
            member.disks.append(disk)
            _read_smart(get, prefix, member, disk, warnings)
        member.disk_census = "partial" if unresolved else "observed"
        if unresolved:
            warnings.append(
                f"{member.name}: some disk transports were not identified; their SMART was not read."
            )
        member.disks.sort(key=lambda disk: disk.device_name)
