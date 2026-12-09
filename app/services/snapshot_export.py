from __future__ import annotations

import asyncio
import base64
import io
import hashlib
import json
import re
import time
import zipfile
from collections import Counter, OrderedDict
from collections.abc import Awaitable, Callable, Hashable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from math import ceil
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import Request
from starlette.templating import Jinja2Templates

from app import __version__
from app.config import Settings
from app.metrics import (
    observe_snapshot_export_cache_eviction,
    observe_snapshot_export_cache_rejection,
    observe_snapshot_export_cache_request,
    observe_snapshot_export_cache_size,
)
from app.models.domain import InventorySnapshot, SasFabricSnapshot, StorageViewRuntimePayload
from app.perf import add_perf_metadata, perf_stage
from app.services.history_backend import HistoryBackendClient
from history_service.operation_bounds import (
    MAX_REQUEST_BYTES,
    HistoryBudgetExceeded,
    HistoryRequestShapeError,
    build_history_read_plan,
)


BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
DEFAULT_EXPORT_SIZE_LIMIT_BYTES = 24 * 1024 * 1024
DEFAULT_EXPORT_WORK_CONCURRENCY = 2
DEFAULT_EXPORT_PENDING_KEYS = 8
DEFAULT_EXPORT_PENDING_BYTES = 32 * 1024 * 1024
DEFAULT_EXPORT_RENDER_RESERVATION_BYTES = DEFAULT_EXPORT_PENDING_BYTES // DEFAULT_EXPORT_PENDING_KEYS
EXPORT_MAX_CONFIGURED_HOSTNAMES = 256
EXPORT_MAX_CONFIGURED_HOSTNAME_CHARS = 1024
AOC_SLG4_2H8M2_CARD_IMAGE = "images/aoc-slg4-2h8m2.jpg"
NVME_CARRIER_CARD_IMAGE = "images/hyper-m2-gen3-card.png"
SATADOM_CARD_IMAGE = "images/satadom-ml-3ie3-v2.png"
OFFLINE_IMAGE_ASSETS = {
    AOC_SLG4_2H8M2_CARD_IMAGE: "image/jpeg",
    NVME_CARRIER_CARD_IMAGE: "image/png",
    SATADOM_CARD_IMAGE: "image/png",
}
# The main UI picks a card photo from these identities (see nvmeCarrierBoardLayout
# and isSatadomBootTemplate in app.js); the exporter mirrors that choice so an
# export only carries the photos its views and enclosures can draw.
AOC_SLG4_2H8M2_TEMPLATE_ID = "aoc-slg4-2h8m2-2"
AOC_SLG4_2H8M2_PROFILE_ID = "supermicro-aoc-slg4-2h8m2"
SATADOM_PAIR_TEMPLATE_ID = "satadom-pair-2"
NVME_CARRIER_FACE_STYLE = "nvme-carrier"
# Locate whole address candidates; ip_address validates them before masking.
# IPv6 comes first so an embedded IPv4 tail is not masked independently.
IPV4_ADDRESS_BODY = r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}"
IP_ADDRESS_PATTERN = re.compile(
    r"(?<![\w.:%-])"
    r"(?P<ip>(?:[A-Za-z_][A-Za-z_-]*:)?"
    r"(?:[0-9A-Fa-f]*:[0-9A-Fa-f:.]+(?!:)(?:%[A-Za-z0-9_.~-]+)?"
    rf"|{IPV4_ADDRESS_BODY}\.*))"
    r"(?![\w.%-])"
)
IPV4_RANGE_PATTERN = re.compile(
    rf"(?<![\w.:%-])(?P<start>{IPV4_ADDRESS_BODY})-(?P<end>{IPV4_ADDRESS_BODY})(?P<suffix>\.*)(?![\w.%-])"
)
ZERO_HEX_SENTINEL_PATTERN = re.compile(r"(?:0[xX])?0+")
ZERO_DELIMITED_SENTINEL_PATTERN = re.compile(r"0+(?P<separator>[:-])0+(?:(?P=separator)0+)*")
ADDRESS_PREFIX_LABEL_PATTERN = re.compile(r"[A-Za-z_][A-Za-z_-]*")
ADDRESS_NON_HEX_PATTERN = re.compile(r"[^a-fA-F]")
ADDRESS_IPV4_REMAINDER_PATTERN = re.compile(rf"{IPV4_ADDRESS_BODY}\.*")
ADDRESS_TRAILING_COLON_FOLLOW_PATTERN = re.compile(r"\s+[A-Za-z0-9]")
# Trailing DNS labels appended to a hostname token, so a redacted host swallows
# its own domain suffix instead of leaving it behind.
FQDN_CONTINUATION_PATTERN = r"(?:\.[A-Za-z0-9-]+)*"
_ModelDumpCache = dict[int, tuple[Any, dict[str, Any]]]
_CompiledTokenRule = tuple[str, str, bool, bool, bool, Callable[[re.Match[str]], str]]
SERIAL_PATH_KEYS = {"serial", "serial_hint"}
PARTIAL_ID_PATH_KEYS = {
    "gptid",
    "logical_unit_id",
    "lunid",
    "sas_address",
    "attached_sas_address",
    "sas_address_hint",
    "transport_address",
    "wwn",
    "namespace_eui64",
    "namespace_nguid",
    "uuid",
    "partuuid",
    "enclosure_identifier",
}
ROLLUP_INTERVAL_CHOICES_SECONDS = (
    300,
    900,
    1800,
    3600,
    7200,
    10800,
    14400,
    21600,
    43200,
    86400,
    172800,
    604800,
)
TEMPERATURE_METRIC_NAMES = {"temperature_c"}


@dataclass(slots=True)
class RenderedSnapshotExport:
    cache_key: str
    filename: str
    html: str
    size_bytes: int
    snapshot: InventorySnapshot
    history_cache: dict[str, dict[str, Any]]
    smart_summary_cache: dict[str, dict[str, Any]]
    history_available: bool
    export_meta: dict[str, Any]
    history_summary: dict[str, Any]


@dataclass(slots=True)
class PackagedSnapshotExport:
    filename: str
    content: bytes
    media_type: str
    size_bytes: int
    html_size_bytes: int
    packaging: str
    redaction: str
    size_limit_bytes: int


@dataclass(slots=True)
class SnapshotExportCacheEntry:
    stored_at_monotonic: float
    last_access_sequence: int
    size_bytes: int
    value: Any


@dataclass(slots=True)
class SnapshotExportPendingWork:
    retained_bytes: int
    task: asyncio.Task[Any] | None = None
    waiters: int = 0
    started: bool = False
    exclusive_group: str | None = None


class SnapshotExportBusyError(RuntimeError):
    public_detail = "The server is busy. Try again in a moment."

    def __init__(self) -> None:
        super().__init__(self.public_detail)


class SnapshotExportWorkCoordinator:
    """Process-wide single-flight admission for export source, render and ZIP work."""

    def __init__(
        self,
        *,
        max_concurrency: int,
        max_pending_keys: int,
        max_retained_bytes: int,
    ) -> None:
        self.max_concurrency = max(1, int(max_concurrency))
        self.max_pending_keys = max(1, int(max_pending_keys))
        self.max_retained_bytes = max(1, int(max_retained_bytes))
        self._loop: asyncio.AbstractEventLoop | None = None
        self._semaphore = asyncio.Semaphore(self.max_concurrency)
        self._pending: dict[Hashable, SnapshotExportPendingWork] = {}
        self._active_count = 0
        self._retained_bytes = 0
        self._reservation_sequence = 0

    @property
    def pending_key_count(self) -> int:
        return len(self._pending)

    @property
    def retained_bytes(self) -> int:
        return self._retained_bytes

    @property
    def active_count(self) -> int:
        return self._active_count

    @property
    def queued_count(self) -> int:
        return sum(
            1
            for pending in self._pending.values()
            if not pending.started and pending.task is not None and not pending.task.done()
        )

    def has_pending(self, key: Hashable) -> bool:
        return key in self._pending

    def _bind_running_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is loop:
            return
        if self._pending:
            raise SnapshotExportBusyError()
        self._loop = loop
        self._semaphore = asyncio.Semaphore(self.max_concurrency)

    def _has_initial_capacity(self, retained_bytes: int = 0) -> bool:
        return (
            len(self._pending) < self.max_pending_keys
            and retained_bytes <= self.max_retained_bytes
            and self._retained_bytes + retained_bytes <= self.max_retained_bytes
        )

    async def run(
        self,
        *,
        key: Hashable,
        retained_bytes: int | Callable[[], int],
        work: Callable[[], Awaitable[Any]],
        exclusive_group: str | None = None,
    ) -> Any:
        self._bind_running_loop()
        pending = self._pending.get(key)
        if pending is None:
            # Different scopes cannot materialize the same large source in parallel.
            if exclusive_group is not None and any(p.exclusive_group == exclusive_group for p in self._pending.values()):
                raise SnapshotExportBusyError()
            pending = self._admit(key, retained_bytes, work)
            pending.exclusive_group = exclusive_group
        elif exclusive_group is not None and pending.waiters >= self.max_pending_keys:
            raise SnapshotExportBusyError()
        return await self._wait(pending)

    async def run_deferred(
        self,
        *,
        key_factory: Callable[[], Hashable],
        reservation_bytes: int,
        retained_bytes: int | Callable[[], int],
        work: Callable[[], Awaitable[Any]],
    ) -> Any:
        self._bind_running_loop()
        reservation_bytes = max(0, int(reservation_bytes))
        if not self._has_initial_capacity(reservation_bytes):
            raise SnapshotExportBusyError()
        # Reserve both a distinct-key slot and provisional retained bytes before
        # any source traversal, fingerprinting, or retained-byte estimation.
        # There is no await between this reservation and publication of the
        # canonical key.
        self._reservation_sequence += 1
        reservation_key = ("render-key-reservation", self._reservation_sequence)
        reservation = SnapshotExportPendingWork(retained_bytes=reservation_bytes)
        self._pending[reservation_key] = reservation
        self._retained_bytes += reservation_bytes

        def release_reservation() -> None:
            if self._pending.pop(reservation_key, None) is reservation:
                self._retained_bytes -= reservation_bytes

        try:
            key = key_factory()
            pending = self._pending.get(key)
            if pending is not None:
                release_reservation()
                return await self._wait(pending)
            resolved_bytes = retained_bytes() if callable(retained_bytes) else retained_bytes
            resolved_bytes = max(0, int(resolved_bytes))
            retained_without_reservation = self._retained_bytes - reservation_bytes
            if (
                resolved_bytes > self.max_retained_bytes
                or retained_without_reservation + resolved_bytes > self.max_retained_bytes
            ):
                raise SnapshotExportBusyError()
            release_reservation()
            pending = self._start_pending(key, resolved_bytes, work)
        except BaseException:
            release_reservation()
            raise
        return await self._wait(pending)

    def _admit(
        self,
        key: Hashable,
        retained_bytes: int | Callable[[], int],
        work: Callable[[], Awaitable[Any]],
    ) -> SnapshotExportPendingWork:
        if not self._has_initial_capacity():
            raise SnapshotExportBusyError()
        resolved_bytes = self._resolve_retained_bytes(retained_bytes)
        return self._start_pending(key, resolved_bytes, work)

    def _resolve_retained_bytes(self, retained_bytes: int | Callable[[], int]) -> int:
        resolved_bytes = retained_bytes() if callable(retained_bytes) else retained_bytes
        resolved_bytes = max(0, int(resolved_bytes))
        if (
            resolved_bytes > self.max_retained_bytes
            or self._retained_bytes + resolved_bytes > self.max_retained_bytes
        ):
            raise SnapshotExportBusyError()
        return resolved_bytes

    def _start_pending(
        self,
        key: Hashable,
        resolved_bytes: int,
        work: Callable[[], Awaitable[Any]],
    ) -> SnapshotExportPendingWork:
        pending = SnapshotExportPendingWork(retained_bytes=resolved_bytes)
        task = asyncio.create_task(self._run_work(pending, work))
        pending.task = task
        self._pending[key] = pending
        self._retained_bytes += resolved_bytes

        def cleanup(completed: asyncio.Task[Any]) -> None:
            if self._pending.get(key) is pending:
                self._pending.pop(key, None)
                self._retained_bytes -= pending.retained_bytes
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(cleanup)
        return pending

    async def _wait(self, pending: SnapshotExportPendingWork) -> Any:
        task = pending.task
        if task is None:
            raise RuntimeError("Snapshot export work was admitted without a task.")
        pending.waiters += 1
        try:
            # wait() does not forward caller cancellation into executor-backed
            # work, so admission remains owned by the retained task until done.
            await asyncio.wait((task,))
            return task.result()
        finally:
            pending.waiters -= 1
            if pending.waiters == 0 and not pending.started and not task.done():
                task.cancel()

    async def _run_work(
        self,
        pending: SnapshotExportPendingWork,
        work: Callable[[], Awaitable[Any]],
    ) -> Any:
        async with self._semaphore:
            pending.started = True
            self._active_count += 1
            try:
                return await work()
            finally:
                self._active_count -= 1


EXPORT_HISTORY_CACHE: OrderedDict[str, SnapshotExportCacheEntry] = OrderedDict()
EXPORT_RENDER_CACHE: OrderedDict[str, SnapshotExportCacheEntry] = OrderedDict()
EXPORT_ZIP_CACHE: OrderedDict[str, SnapshotExportCacheEntry] = OrderedDict()
EXPORT_CACHE_ACCESS_SEQUENCE = 0
EXPORT_WORK_COORDINATOR = SnapshotExportWorkCoordinator(
    max_concurrency=DEFAULT_EXPORT_WORK_CONCURRENCY,
    max_pending_keys=DEFAULT_EXPORT_PENDING_KEYS,
    max_retained_bytes=DEFAULT_EXPORT_PENDING_BYTES,
)


def _next_export_cache_access_sequence() -> int:
    global EXPORT_CACHE_ACCESS_SEQUENCE
    EXPORT_CACHE_ACCESS_SEQUENCE += 1
    return EXPORT_CACHE_ACCESS_SEQUENCE


class SnapshotExportTooLargeError(RuntimeError):
    def __init__(self, *, html_size_bytes: int, archive_size_bytes: int | None, size_limit_bytes: int) -> None:
        self.html_size_bytes = html_size_bytes
        self.archive_size_bytes = archive_size_bytes
        self.size_limit_bytes = size_limit_bytes
        parts = [
            f"This export is too large: HTML {format_bytes(html_size_bytes)}"
            + (f", ZIP {format_bytes(archive_size_bytes)}" if archive_size_bytes is not None else "")
            + f" (limit {format_bytes(size_limit_bytes)}).",
            "Choose ZIP or allow a larger file.",
        ]
        super().__init__(" ".join(parts))


class SnapshotRedactor:
    def __init__(
        self,
        snapshot: InventorySnapshot,
        history_cache: dict[str, dict[str, Any]],
        smart_summary_cache: dict[str, dict[str, Any]],
        extra_payloads: list[Any] | None = None,
        extra_snapshots: list[InventorySnapshot] | None = None,
        configured_hostnames: list[str] | None = None,
        _precomputed_snapshot_dumps: _ModelDumpCache | None = None,
    ) -> None:
        self.serial_values: list[str] = []
        self.partial_identifier_values: list[str] = []
        self._precomputed_snapshot_dumps: _ModelDumpCache = _precomputed_snapshot_dumps or {}
        self._token_replacements: list[tuple[str, str]] = []
        self._token_pattern_cache: dict[tuple[str, bool, bool], re.Pattern[str]] = {}
        self._compiled_token_prefilter: re.Pattern[str] | None = None
        self._compiled_token_rules: list[_CompiledTokenRule] = []
        self._compiled_has_configured = False
        self._compiled_token_ready = False
        self._compiled_token_count = -1
        self._non_system_dotted_tokens: set[str] = set()
        alias_snapshots = [snapshot, *(extra_snapshots or [])]
        self.configured_hostname_values = list(dict.fromkeys(configured_hostnames or []))
        self.configured_hostname_keys = {hostname.casefold() for hostname in self.configured_hostname_values}
        self.raw_identifier_reservations = {
            value.casefold()
            for value in (
                *self.configured_hostname_values,
                *self._configured_hostname_short_forms(self.configured_hostname_values),
            )
        }
        snapshot_payloads = [self._dump_snapshot(candidate) for candidate in alias_snapshots]
        payloads = [
            *snapshot_payloads,
            history_cache,
            smart_summary_cache,
            *(extra_payloads or []),
        ]
        for payload in payloads:
            self._collect_identifier_reservations(payload)
        self.system_aliases = self._build_system_aliases(
            alias_snapshots,
            self.raw_identifier_reservations,
        )
        self.enclosure_aliases = self._build_enclosure_aliases(
            alias_snapshots,
            self.raw_identifier_reservations,
        )
        self._add_configured_hostname_aliases(snapshot)
        for payload in payloads:
            self._collect_known_values(payload)
        distinct_serials = {re.sub(r"\s+", "", value.strip()).upper() for value in self.serial_values}
        self.serial_suffix_counts = Counter(self._serial_suffix(value) for value in distinct_serials if self._serial_suffix(value))
        self.token_replacements = self._build_token_replacements()

    def _dump_snapshot(self, snapshot: InventorySnapshot) -> dict[str, Any]:
        entry = self._precomputed_snapshot_dumps.get(id(snapshot))
        if entry is not None and entry[0] is snapshot:
            return entry[1]
        return snapshot.model_dump(mode="json")

    @property
    def token_replacements(self) -> list[tuple[str, str]]:
        return self._token_replacements

    @token_replacements.setter
    def token_replacements(self, value: list[tuple[str, str]]) -> None:
        self._token_replacements = list(value)
        self._invalidate_compiled_token_matcher()

    def _invalidate_compiled_token_matcher(self) -> None:
        self._compiled_token_prefilter = None
        self._compiled_token_rules = []
        self._compiled_has_configured = False
        self._compiled_token_ready = False
        self._compiled_token_count = -1
        self._non_system_dotted_tokens = set()

    def redact_snapshot(self, snapshot: InventorySnapshot) -> InventorySnapshot:
        redacted = self.redact_object(self._dump_snapshot(snapshot))
        return InventorySnapshot.model_validate(redacted)

    def redact_history_cache(self, history_cache: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        return self.redact_object(history_cache)

    def redact_smart_summary_cache(self, smart_summary_cache: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        return self.redact_object(smart_summary_cache)

    def redact_object(self, value: Any, path: tuple[Any, ...] = ()) -> Any:
        if isinstance(value, dict):
            return {key: self.redact_object(item, path + (key,)) for key, item in value.items()}
        if isinstance(value, list):
            return [self.redact_object(item, path + (index,)) for index, item in enumerate(value)]
        if isinstance(value, str):
            if path and path[-1] == "details_json":
                return self._redact_details_json(value, path)
            return self._redact_string(value, path)
        return value

    def _redact_details_json(self, value: str, path: tuple[Any, ...]) -> str:
        # SlotEvent producers JSON-encode changes; the browser decodes them.
        # Mask decoded text so JSON escapes cannot change address boundaries.
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return self._redact_string(value, path)

        def redact_text(item: Any) -> Any:
            # This field previously received general text replacement, including
            # keys, not path-based serial masking or identifier alias minting.
            # Keep that policy and do not parse arbitrary nested string values.
            if isinstance(item, dict):
                return {self._redact_string(key, ()): redact_text(child) for key, child in item.items()}
            if isinstance(item, list):
                return [redact_text(child) for child in item]
            if isinstance(item, str):
                return self._redact_string(item, ())
            return item

        redacted = redact_text(parsed)
        return value if redacted == parsed else json.dumps(redacted)

    def _collect_known_values(self, value: Any, path: tuple[Any, ...] = ()) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                next_path = path + (key,)
                if key == "details_json" and isinstance(item, str):
                    try:
                        parsed = json.loads(item)
                    except json.JSONDecodeError:
                        parsed = None
                    if parsed is not None:
                        self._collect_known_values(parsed, next_path + ("parsed",))
                self._collect_known_values(item, next_path)
            return
        if isinstance(value, list):
            for index, item in enumerate(value):
                self._collect_known_values(item, path + (index,))
            return
        if not isinstance(value, str):
            return

        bucket = self._classify_path(path)
        normalized = value.strip()
        if not normalized:
            return
        if self._is_zero_identifier_sentinel(normalized):
            return
        if bucket == "system":
            self._alias_for_identifier(normalized, self.system_aliases, "host", value)
        elif bucket == "enclosure":
            self._alias_for_identifier(normalized, self.enclosure_aliases, "enc", value)
        elif len(normalized) < 5:
            return
        elif bucket == "serial":
            self.serial_values.append(normalized)
        elif bucket == "partial_id":
            self.partial_identifier_values.append(normalized)

    def _collect_identifier_reservations(self, value: Any, path: tuple[Any, ...] = ()) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                next_path = path + (key,)
                if key == "details_json" and isinstance(item, str):
                    try:
                        parsed = json.loads(item)
                    except json.JSONDecodeError:
                        parsed = None
                    if parsed is not None:
                        self._collect_identifier_reservations(parsed, next_path + ("parsed",))
                self._collect_identifier_reservations(item, next_path)
            return
        if isinstance(value, list):
            for index, item in enumerate(value):
                self._collect_identifier_reservations(item, path + (index,))
            return
        if not isinstance(value, str):
            return
        normalized = value.strip()
        if not normalized or self._is_zero_identifier_sentinel(normalized):
            return
        bucket = self._classify_path(path)
        if bucket in {"system", "enclosure"}:
            self.raw_identifier_reservations.add(normalized.casefold())

    def _classify_path(self, path: tuple[Any, ...]) -> str | None:
        if not path:
            return None
        leaf = str(path[-1]).lower()
        parent = str(path[-2]).lower() if len(path) >= 2 else ""
        grandparent = str(path[-3]).lower() if len(path) >= 3 else ""

        if leaf in SERIAL_PATH_KEYS or parent == "serials":
            return "serial"
        if leaf in PARTIAL_ID_PATH_KEYS:
            return "partial_id"
        if leaf in {
            "selected_system_id",
            "selected_system_label",
            "system_id",
            "system_label",
            "target_system_id",
            "target_system_label",
        }:
            return "system"
        if (
            leaf
            in {
                "selected_enclosure_id",
                "selected_enclosure_label",
                "selected_enclosure_name",
                "enclosure_id",
                "enclosure_label",
                "enclosure_name",
                "backing_enclosure_id",
                "backing_enclosure_label",
                "snapshot_enclosure_id",
            }
            or parent == "enclosure_ids"
        ):
            return "enclosure"
        if parent == "systems" and leaf in {"id", "label"}:
            return "system"
        if parent == "enclosures" and leaf in {"id", "label", "raw_label", "alias", "name"}:
            return "enclosure"
        if grandparent == "systems" and leaf in {"id", "label"}:
            return "system"
        if grandparent == "enclosures" and leaf in {"id", "label", "raw_label", "alias", "name"}:
            return "enclosure"
        return None

    @classmethod
    def _build_system_aliases(
        cls,
        snapshots: list[InventorySnapshot],
        reserved_alias_values: set[str],
    ) -> dict[str, str]:
        groups: list[list[str]] = []
        for snapshot in snapshots:
            for system in snapshot.systems:
                groups.append([system.id, system.label])
            if snapshot.selected_system_id or snapshot.selected_system_label:
                groups.append([snapshot.selected_system_id or "", snapshot.selected_system_label or ""])
        return cls._build_group_aliases(groups, "host", reserved_alias_values)

    @classmethod
    def _build_enclosure_aliases(
        cls,
        snapshots: list[InventorySnapshot],
        reserved_alias_values: set[str],
    ) -> dict[str, str]:
        groups: list[list[str]] = []
        for snapshot in snapshots:
            for enclosure in snapshot.enclosures:
                groups.append(
                    [
                        enclosure.id,
                        enclosure.label,
                        enclosure.raw_label or "",
                        enclosure.alias or "",
                        enclosure.name or "",
                    ]
                )
            if snapshot.selected_enclosure_id or snapshot.selected_enclosure_label or snapshot.selected_enclosure_name:
                groups.append(
                    [
                        snapshot.selected_enclosure_id or "",
                        snapshot.selected_enclosure_label or "",
                        snapshot.selected_enclosure_name or "",
                    ]
                )
            for slot in snapshot.slots:
                groups.append([slot.enclosure_id or "", slot.enclosure_label or "", slot.enclosure_name or ""])
        return cls._build_group_aliases(groups, "enc", reserved_alias_values)

    @classmethod
    def _collect_configured_hostnames(cls, source_config: dict[str, Any] | None) -> list[str]:
        if not source_config:
            return []
        truenas = source_config.get("truenas") or {}
        ssh = source_config.get("ssh") or {}
        bmc = source_config.get("bmc") or {}
        raw_values = [
            truenas.get("host"),
            truenas.get("tls_server_name"),
            ssh.get("host"),
            *(ssh.get("extra_hosts") or []),
            *((node or {}).get("host") for node in (ssh.get("ha_nodes") or [])),
            bmc.get("host"),
        ]
        hostnames: list[str] = []
        seen: set[str] = set()
        for raw_value in raw_values:
            hostname = cls._hostname_from_config_value(raw_value)
            if not hostname or cls._is_zero_identifier_sentinel(hostname):
                continue
            try:
                ip_address(hostname)
            except ValueError:
                pass
            else:
                continue
            folded = hostname.casefold()
            if folded in seen:
                continue
            seen.add(folded)
            hostnames.append(hostname)
        return hostnames

    @staticmethod
    def _hostname_from_config_value(value: Any) -> str | None:
        if not isinstance(value, str) or not value.strip():
            return None
        candidate = value.strip()
        try:
            parsed = urlsplit(candidate if "://" in candidate else f"//{candidate}")
            hostname = parsed.hostname
            return hostname.rstrip(".") if hostname else None
        except ValueError:
            return None

    def _add_configured_hostname_aliases(self, snapshot: InventorySnapshot) -> None:
        selected_alias = next(
            (
                self.system_aliases[token]
                for token in (snapshot.selected_system_id, snapshot.selected_system_label)
                if token and token in self.system_aliases
            ),
            None,
        )
        if selected_alias is None:
            selected_alias = next(
                iter(self.system_aliases.values()),
                self._next_identifier_alias(self.system_aliases, "host"),
            )
        for hostname in self.configured_hostname_values:
            self.system_aliases[hostname] = selected_alias
        # A host configured by FQDN is still written as its bare first label in
        # collector warnings and raw fields (and the reverse), so register both
        # forms against the same alias. The matching rule below then folds any
        # domain suffix into whichever form it started from.
        for short_form in self._configured_hostname_short_forms(self.configured_hostname_values):
            self.system_aliases.setdefault(short_form, selected_alias)
            if short_form not in self.configured_hostname_values:
                self.configured_hostname_values.append(short_form)
            self.configured_hostname_keys.add(short_form.casefold())

    @staticmethod
    def _configured_hostname_short_forms(hostnames: list[str]) -> list[str]:
        short_forms: list[str] = []
        seen: set[str] = set()
        for hostname in hostnames:
            short_form = hostname.split(".", 1)[0].strip()
            if not short_form or short_form == hostname:
                continue
            folded = short_form.casefold()
            if folded in seen:
                continue
            seen.add(folded)
            short_forms.append(short_form)
        return short_forms

    @staticmethod
    def _build_group_aliases(
        groups: list[list[str]],
        prefix: str,
        reserved_alias_values: set[str],
    ) -> dict[str, str]:
        aliases: dict[str, str] = {}
        alias_index = 0
        for group in groups:
            tokens = [token.strip() for token in group if token and token.strip()]
            if not tokens:
                continue
            existing_alias = next((aliases[token] for token in tokens if token in aliases), None)
            if existing_alias is None:
                while True:
                    alias_index += 1
                    existing_alias = f"{prefix}-{alias_index:02d}"
                    if existing_alias.casefold() not in reserved_alias_values:
                        break
            for token in tokens:
                aliases[token] = existing_alias
        return aliases

    def _build_token_replacements(self) -> list[tuple[str, str]]:
        replacements: dict[str, str] = {}
        for value, alias in self.system_aliases.items():
            replacements[value] = alias
        for value, alias in self.enclosure_aliases.items():
            replacements[value] = alias
        for value in self.serial_values:
            replacements[value] = self._mask_serial(value)
        for value in self.partial_identifier_values:
            replacements[value] = self._mask_partial_identifier(value)
        return sorted(replacements.items(), key=lambda item: len(item[0]), reverse=True)

    @staticmethod
    def _build_trie_pattern(tokens: Iterable[str]) -> str:
        """Build a prefix-compressed regex alternation iteratively for prefiltering."""
        root: list[Any] = [{}, False]  # [children, is_terminal]
        for token in tokens:
            if not token:
                continue
            node = root
            for ch in token:
                node = node[0].setdefault(ch, [{}, False])
            node[1] = True

        results: dict[int, str] = {}
        stack: list[tuple[list[Any], bool]] = [(root, False)]
        while stack:
            node, visited = stack.pop()
            children: dict[str, list[Any]] = node[0]
            if not visited:
                stack.append((node, True))
                stack.extend((child, False) for child in children.values())
                continue

            branches: list[str] = []
            single_chars: list[str] = []
            for ch, child in children.items():
                child_pat = results.pop(id(child))  # Only the parent needs this suffix.
                escaped = re.escape(ch)
                if not child_pat:
                    single_chars.append(escaped)
                else:
                    branches.append(escaped + child_pat)
            if single_chars:
                branches.append(single_chars[0] if len(single_chars) == 1 else f"[{''.join(single_chars)}]")

            children_pat = "" if not branches else (branches[0] if len(branches) == 1 else f"(?:{'|'.join(branches)})")
            if node[1] and children_pat:
                is_atom = len(branches) == 1 and (
                    (len(single_chars) == 1 and branches[0] == single_chars[0])
                    or (len(single_chars) > 1 and branches[0].startswith("[") and branches[0].endswith("]"))
                )
                pattern = f"{children_pat}?" if is_atom else f"(?:{children_pat})?"
            else:
                pattern = children_pat
            results[id(node)] = pattern
        return results[id(root)]

    def _get_token_pattern(
        self,
        original: str,
        is_configured: bool,
        is_dotted_system: bool,
    ) -> re.Pattern[str]:
        cache_key = (original, is_configured, is_dotted_system)
        pattern = self._token_pattern_cache.get(cache_key)
        if pattern is None:
            if is_configured:
                # Swallow any domain suffix so a short configured host also
                # covers its FQDN. `-`/`_` continuations stay excluded because
                # `nas01-mgmt` is a different host.
                pattern = re.compile(
                    rf"(?<![A-Za-z0-9_.-]){re.escape(original)}{FQDN_CONTINUATION_PATTERN}(?![A-Za-z0-9_-])",
                    re.IGNORECASE,
                )
            else:
                continuation = FQDN_CONTINUATION_PATTERN if is_dotted_system else ""
                pattern = re.compile(
                    rf"(?<![A-Za-z0-9]){re.escape(original)}{continuation}(?![A-Za-z0-9])"
                )
            self._token_pattern_cache[cache_key] = pattern
        return pattern

    def _get_compiled_token_plan(
        self,
    ) -> tuple[re.Pattern[str] | None, list[_CompiledTokenRule], bool]:
        if self._compiled_token_ready and self._compiled_token_count == len(self._token_replacements):
            return (
                self._compiled_token_prefilter,
                self._compiled_token_rules,
                self._compiled_has_configured,
            )

        configured_tokens: list[str] = []
        cs_tokens: list[str] = []
        rules: list[_CompiledTokenRule] = []
        non_system_dotted: set[str] = set()

        for original, replacement in self._token_replacements:
            is_configured = original.casefold() in self.configured_hostname_keys
            if is_configured:
                configured_tokens.append(original)
                rules.append(
                    (original, original.lower(), original.isascii(), True, False, lambda _m, r=replacement: r)
                )
            elif original:
                is_dotted_system = "." in original and original in self.system_aliases
                if "." in original and not is_dotted_system:
                    non_system_dotted.add(original)
                cs_tokens.append(original)
                rules.append(
                    (original, "", True, False, is_dotted_system, lambda _m, r=replacement: r)
                )

        # The prefilter is optional; bound its construction, never the redaction rules.
        within_budget = (
            len(self._token_replacements) <= 2048
            and all(len(token) <= 256 for token, _ in self._token_replacements)
            and sum(len(token) for token, _ in self._token_replacements) <= 32_768
        )
        branches: list[str] = []
        try:
            if within_budget and configured_tokens:
                ascii_hosts = [h.lower() for h in configured_tokens if h and h.isascii()]
                host_parts = [re.escape(h) for h in configured_tokens if not h or not h.isascii()]
                if ascii_hosts:
                    host_parts.append(self._build_trie_pattern(ascii_hosts))
                host_body = host_parts[0] if len(host_parts) == 1 else f"(?:{'|'.join(host_parts)})"
                branches.append(rf"(?<![A-Za-z0-9_.-])(?i:{host_body})(?![A-Za-z0-9_-])")
            if within_budget and cs_tokens:
                branches.append(rf"(?<![A-Za-z0-9])(?:{self._build_trie_pattern(cs_tokens)})(?![A-Za-z0-9])")
            self._compiled_token_prefilter = re.compile("|".join(branches)) if branches else None
        except (RecursionError, re.error):
            self._compiled_token_prefilter = None
        self._compiled_token_rules = rules
        self._compiled_has_configured = bool(configured_tokens)
        self._compiled_token_ready = True
        self._compiled_token_count = len(self._token_replacements)
        self._non_system_dotted_tokens = non_system_dotted
        return (
            self._compiled_token_prefilter,
            self._compiled_token_rules,
            self._compiled_has_configured,
        )

    def _redact_string(self, value: str, path: tuple[Any, ...]) -> str:
        normalized = value.strip()
        if not normalized:
            return value

        bucket = self._classify_path(path)
        if bucket == "system":
            return self._alias_for_identifier(normalized, self.system_aliases, "host", value)
        if bucket == "enclosure":
            return self._alias_for_identifier(normalized, self.enclosure_aliases, "enc", value)
        if bucket == "serial":
            return value if self._is_zero_identifier_sentinel(normalized) else self._mask_serial(normalized)
        if bucket == "partial_id":
            return value if self._is_zero_identifier_sentinel(normalized) else self._mask_partial_identifier(normalized)

        redacted = value
        prefilter, token_rules, has_configured = self._get_compiled_token_plan()
        if prefilter is None or prefilter.search(redacted) is not None:
            redacted_lower = redacted.lower() if (has_configured and redacted.isascii()) else ""
            for original, token_lower, is_ascii, is_configured, is_dotted_system, replacer in token_rules:
                if is_configured:
                    if not (is_ascii and redacted.isascii()) or token_lower in redacted_lower:
                        updated = self._get_token_pattern(original, True, False).sub(replacer, redacted)
                        if updated != redacted:
                            redacted = updated
                            if redacted.isascii():
                                redacted_lower = redacted.lower()
                elif original in redacted:
                    updated = self._get_token_pattern(original, False, is_dotted_system).sub(replacer, redacted)
                    if updated != redacted:
                        redacted = updated
                        if has_configured and redacted.isascii():
                            redacted_lower = redacted.lower()
        if "." in redacted and "-" in redacted:
            redacted = IPV4_RANGE_PATTERN.sub(self._redact_ipv4_range_match, redacted)
        if "." in redacted or ":" in redacted:
            redacted = IP_ADDRESS_PATTERN.sub(self._redact_address_match, redacted)
        return redacted

    def _redact_ipv4_range_match(self, match: re.Match[str]) -> str:
        start_text = match.group("start")
        end_text = match.group("end")
        try:
            start = ip_address(start_text)
            end = ip_address(end_text)
        except ValueError:
            return match.group(0)
        if start.version != 4 or end.version != 4 or int(start) == 0 or int(end) == 0:
            return match.group(0)
        return f"{self._mask_ipv4(start_text)}-{self._mask_ipv4(end_text)}{match.group('suffix')}"

    def _redact_address_match(self, match: re.Match[str]) -> str:
        value = match.group("ip")
        # A non-hexadecimal word label is prose, never an IPv6 component.
        # Do not search for a valid suffix inside an invalid address token.
        prefix = ""
        label, separator, remainder = value.partition(":")
        if (
            separator and ADDRESS_PREFIX_LABEL_PATTERN.fullmatch(label)
            and (
                ADDRESS_NON_HEX_PATTERN.search(label)
                or ADDRESS_IPV4_REMAINDER_PATTERN.fullmatch(remainder)
            )
        ):
            prefix = label + separator
            value = remainder
        # A sentence-ending period belongs to the prose, not the address.
        address_text = value.rstrip(".")
        suffix = value[len(address_text):]
        if (
            address_text.endswith(":") and not address_text.endswith("::")
            and (
                ADDRESS_TRAILING_COLON_FOLLOW_PATTERN.match(match.string, match.end())
                or match.string.startswith("/", match.end())
            )
        ):
            address_text = address_text[:-1]
            suffix = ":" + suffix
        # Reject timestamps/MACs without raising inside ip_address(): every valid
        # IPv6 address either uses `::` or has at least 6 colons.
        if ":" in address_text and "::" not in address_text and address_text.count(":") < 6:
            return match.group(0)
        try:
            address = ip_address(address_text)
        except ValueError:
            # Times, MACs and other colon-delimited identifiers are not IPs.
            return match.group(0)
        if int(address) == 0:
            return match.group(0)
        masked = (
            self._mask_ipv4(address_text)
            if address.version == 4
            else self._mask_ipv6(address_text)
        )
        return prefix + masked + suffix

    def _alias_for_identifier(
        self,
        normalized: str,
        aliases: dict[str, str],
        prefix: str,
        value: str,
    ) -> str:
        """Alias an identifier field, minting a new alias when it is unknown.

        A history row can name a system or enclosure the snapshot no longer
        lists. Returning it unchanged would ship the real identifier, so mint a
        fresh alias and keep it for the life of this redactor.
        """
        existing = aliases.get(normalized)
        if existing is not None:
            return existing
        if self._is_zero_identifier_sentinel(normalized):
            return value
        self.raw_identifier_reservations.add(normalized.casefold())
        minted = self._next_identifier_alias(aliases, prefix)
        aliases[normalized] = minted
        if aliases is self.system_aliases and normalized in self._non_system_dotted_tokens:
            self._invalidate_compiled_token_matcher()
        return minted

    def _next_identifier_alias(self, aliases: dict[str, str], prefix: str) -> str:
        used = {alias.casefold() for alias in aliases.values()}
        reserved = self.raw_identifier_reservations
        index = 1
        while True:
            candidate = f"{prefix}-{index:02d}"
            if candidate.casefold() not in used and candidate.casefold() not in reserved:
                return candidate
            index += 1

    @staticmethod
    def _is_zero_identifier_sentinel(value: str) -> bool:
        normalized = value.strip()
        if not normalized or normalized[0] not in ("0", ":"):
            return False
        if ZERO_HEX_SENTINEL_PATTERN.fullmatch(normalized):
            return True
        try:
            return int(ip_address(normalized)) == 0
        except ValueError:
            return bool(ZERO_DELIMITED_SENTINEL_PATTERN.fullmatch(normalized))

    @staticmethod
    def _serial_suffix(value: str) -> str:
        cleaned = re.sub(r"\s+", "", value.strip())
        return cleaned[-4:].upper() if cleaned else ""

    def _mask_serial(self, value: str) -> str:
        cleaned = re.sub(r"\s+", "", value.strip())
        if not cleaned:
            return value
        suffix = cleaned[-4:]
        if len(cleaned) <= 4:
            return f"...{suffix}"
        if self.serial_suffix_counts.get(suffix.upper(), 0) > 1 and len(cleaned) > 6:
            return f"{cleaned[:2]}...{suffix}"
        return f"...{suffix}"

    @staticmethod
    def _mask_partial_identifier(value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            return value
        if len(cleaned) <= 8:
            return f"{cleaned[:2]}...{cleaned[-2:]}"
        return f"{cleaned[:4]}...{cleaned[-4:]}"

    @staticmethod
    def _mask_ipv4(value: str) -> str:
        parts = value.split(".")
        if len(parts) != 4:
            return value
        return f"x.x.x.{parts[-1]}"

    @staticmethod
    def _mask_ipv6(value: str) -> str:
        parts = value.split(":")
        if len(parts) < 2:
            return value
        tail = [part for part in parts if part][-2:]
        return f"x:x:{':'.join(tail)}" if tail else "x:x"


def collect_configured_hostnames(source_config: dict[str, Any] | None) -> list[str]:
    return SnapshotRedactor._collect_configured_hostnames(source_config)


class SnapshotExportService:
    def __init__(
        self,
        settings: Settings,
        history_backend: HistoryBackendClient,
        templates: Jinja2Templates,
        *,
        size_limit_bytes: int = DEFAULT_EXPORT_SIZE_LIMIT_BYTES,
        metrics_service_name: str = "enclosure-ui",
        work_coordinator: SnapshotExportWorkCoordinator | None = None,
        embed_all_images: bool = False,
        demo_systems_json: str | None = None,
    ) -> None:
        self.settings = settings
        self.history_backend = history_backend
        self.templates = templates
        self.size_limit_bytes = size_limit_bytes
        self.metrics_service_name = metrics_service_name
        # Public-demo source parity requires all declared image substitutions.
        # Ordinary exports retain hardware-selective embedding.
        self._embed_all_images = embed_all_images
        self._demo_systems_json = demo_systems_json
        self._history_cache = EXPORT_HISTORY_CACHE
        self._render_cache = EXPORT_RENDER_CACHE
        self._zip_cache = EXPORT_ZIP_CACHE
        self._work_coordinator = work_coordinator or EXPORT_WORK_COORDINATOR
        # Static text and photo data URLs are read once per service and reused by
        # every render, including the repeated passes of an oversize export.
        self._static_text_cache: dict[str, str] = {}
        self._image_data_url_cache: dict[str, str] = {}

    async def build_enclosure_snapshot_export(
        self,
        *,
        request: Request,
        snapshot: InventorySnapshot,
        smart_summary_cache: dict[str, dict[str, Any]] | None = None,
        live_enclosure_snapshots: dict[str, InventorySnapshot] | None = None,
        live_enclosure_smart_summary_cache: dict[str, dict[str, dict[str, Any]]] | None = None,
        storage_view_runtime: StorageViewRuntimePayload | None = None,
        storage_view_smart_summary_cache: dict[str, dict[str, dict[str, Any]]] | None = None,
        selected_slot: int | None,
        selected_storage_view_id: str | None = None,
        history_window_hours: int | None,
        history_panel_open: bool = False,
        io_chart_mode: str,
        redact_sensitive: bool = False,
        configured_hostnames: list[str] | None = None,
        packaging: str = "auto",
        allow_oversize: bool = False,
    ) -> PackagedSnapshotExport:
        with perf_stage("snapshot_export.render_html"):
            rendered = await self.build_enclosure_snapshot_html(
                request=request,
                snapshot=snapshot,
                smart_summary_cache=smart_summary_cache,
                live_enclosure_snapshots=live_enclosure_snapshots,
                live_enclosure_smart_summary_cache=live_enclosure_smart_summary_cache,
                storage_view_runtime=storage_view_runtime,
                storage_view_smart_summary_cache=storage_view_smart_summary_cache,
                selected_slot=selected_slot,
                selected_storage_view_id=selected_storage_view_id,
                history_window_hours=history_window_hours,
                history_panel_open=history_panel_open,
                io_chart_mode=io_chart_mode,
                redact_sensitive=redact_sensitive,
                configured_hostnames=configured_hostnames,
                requested_packaging=packaging,
            )
        html_bytes = await asyncio.to_thread(rendered.html.encode, "utf-8")
        html_size_bytes = len(html_bytes)
        normalized_packaging = self._normalize_packaging(packaging)

        if normalized_packaging == "html":
            if html_size_bytes > self.size_limit_bytes and not allow_oversize:
                raise SnapshotExportTooLargeError(
                    html_size_bytes=html_size_bytes,
                    archive_size_bytes=None,
                    size_limit_bytes=self.size_limit_bytes,
                )
            return PackagedSnapshotExport(
                filename=rendered.filename,
                content=html_bytes,
                media_type="text/html; charset=utf-8",
                size_bytes=html_size_bytes,
                html_size_bytes=html_size_bytes,
                packaging="html",
                redaction=rendered.export_meta["redaction"],
                size_limit_bytes=self.size_limit_bytes,
            )

        if normalized_packaging == "auto" and html_size_bytes <= self.size_limit_bytes:
            return PackagedSnapshotExport(
                filename=rendered.filename,
                content=html_bytes,
                media_type="text/html; charset=utf-8",
                size_bytes=html_size_bytes,
                html_size_bytes=html_size_bytes,
                packaging="html",
                redaction=rendered.export_meta["redaction"],
                size_limit_bytes=self.size_limit_bytes,
            )

        with perf_stage("snapshot_export.build_zip_archive"):
            zip_bytes = await self._build_zip_archive_cached(rendered, html_bytes)
        zip_filename = f"{Path(rendered.filename).stem}.zip"
        zip_size_bytes = len(zip_bytes)

        if normalized_packaging == "zip":
            if zip_size_bytes > self.size_limit_bytes and not allow_oversize:
                raise SnapshotExportTooLargeError(
                    html_size_bytes=html_size_bytes,
                    archive_size_bytes=zip_size_bytes,
                    size_limit_bytes=self.size_limit_bytes,
                )
            return PackagedSnapshotExport(
                filename=zip_filename,
                content=zip_bytes,
                media_type="application/zip",
                size_bytes=zip_size_bytes,
                html_size_bytes=html_size_bytes,
                packaging="zip",
                redaction=rendered.export_meta["redaction"],
                size_limit_bytes=self.size_limit_bytes,
            )

        if zip_size_bytes <= self.size_limit_bytes or allow_oversize:
            return PackagedSnapshotExport(
                filename=zip_filename,
                content=zip_bytes,
                media_type="application/zip",
                size_bytes=zip_size_bytes,
                html_size_bytes=html_size_bytes,
                packaging="zip",
                redaction=rendered.export_meta["redaction"],
                size_limit_bytes=self.size_limit_bytes,
            )

        raise SnapshotExportTooLargeError(
            html_size_bytes=html_size_bytes,
            archive_size_bytes=zip_size_bytes,
            size_limit_bytes=self.size_limit_bytes,
        )

    async def estimate_enclosure_snapshot_export(
        self,
        *,
        request: Request,
        snapshot: InventorySnapshot,
        smart_summary_cache: dict[str, dict[str, Any]] | None = None,
        live_enclosure_snapshots: dict[str, InventorySnapshot] | None = None,
        live_enclosure_smart_summary_cache: dict[str, dict[str, dict[str, Any]]] | None = None,
        storage_view_runtime: StorageViewRuntimePayload | None = None,
        storage_view_smart_summary_cache: dict[str, dict[str, dict[str, Any]]] | None = None,
        selected_slot: int | None,
        selected_storage_view_id: str | None = None,
        history_window_hours: int | None,
        history_panel_open: bool = False,
        io_chart_mode: str,
        redact_sensitive: bool = False,
        configured_hostnames: list[str] | None = None,
        packaging: str = "auto",
        allow_oversize: bool = False,
        partial_preview: bool = False,
    ) -> dict[str, Any]:
        with perf_stage("snapshot_export.estimate.render_html"):
            rendered = await self.build_enclosure_snapshot_html(
                partial_preview=partial_preview,
                request=request,
                snapshot=snapshot,
                smart_summary_cache=smart_summary_cache,
                live_enclosure_snapshots=live_enclosure_snapshots,
                live_enclosure_smart_summary_cache=live_enclosure_smart_summary_cache,
                storage_view_runtime=storage_view_runtime,
                storage_view_smart_summary_cache=storage_view_smart_summary_cache,
                selected_slot=selected_slot,
                selected_storage_view_id=selected_storage_view_id,
                history_window_hours=history_window_hours,
                history_panel_open=history_panel_open,
                io_chart_mode=io_chart_mode,
                redact_sensitive=redact_sensitive,
                configured_hostnames=configured_hostnames,
                requested_packaging=packaging,
            )
        html_bytes = await asyncio.to_thread(rendered.html.encode, "utf-8")
        html_size_bytes = len(html_bytes)
        with perf_stage("snapshot_export.estimate.measure_zip"):
            zip_bytes = await self._build_zip_archive_cached(rendered, html_bytes)
            zip_size_bytes = len(zip_bytes)
        normalized_packaging = self._normalize_packaging(packaging)
        auto_packaging = self._determine_auto_packaging(html_size_bytes, zip_size_bytes)
        effective_packaging = self._determine_estimated_packaging(
            requested_packaging=normalized_packaging,
            auto_packaging=auto_packaging,
            allow_oversize=allow_oversize,
        )
        selected_size_bytes = self._size_for_packaging(effective_packaging, html_size_bytes, zip_size_bytes)
        selected_within_limit = selected_size_bytes is not None and selected_size_bytes <= self.size_limit_bytes
        selected_allowed = bool(selected_size_bytes is not None and (selected_within_limit or allow_oversize))
        return {
            "ok": True,
            "scope_label": rendered.export_meta.get("scope_label"),
            "selected_slot": rendered.export_meta.get("selected_slot"),
            "selected_storage_view_id": rendered.export_meta.get("selected_storage_view_id"),
            "html_size_bytes": html_size_bytes,
            "html_size_label": format_bytes(html_size_bytes),
            "html_within_limit": html_size_bytes <= self.size_limit_bytes,
            "zip_size_bytes": zip_size_bytes,
            "zip_size_label": format_bytes(zip_size_bytes),
            "zip_within_limit": zip_size_bytes <= self.size_limit_bytes,
            "selected_packaging": normalized_packaging,
            "effective_packaging": effective_packaging,
            "selected_size_bytes": selected_size_bytes,
            "selected_size_label": format_bytes(selected_size_bytes) if selected_size_bytes is not None else None,
            "selected_within_limit": selected_within_limit,
            "selected_allowed": selected_allowed,
            "auto_packaging": auto_packaging,
            "auto_within_limit": auto_packaging in {"html", "zip"},
            "size_limit_bytes": self.size_limit_bytes,
            "size_limit_label": format_bytes(self.size_limit_bytes),
            "redaction": rendered.export_meta.get("redaction"),
            "redaction_label": rendered.export_meta.get("redaction_label"),
            "downsampling_label": rendered.export_meta.get("downsampling_label"),
            "downsampling_note": rendered.export_meta.get("downsampling_note"),
            "history_omitted": not rendered.history_available,
            "history_coverage": rendered.export_meta.get("history_coverage"),
            "history_coverage_note": rendered.export_meta.get("history_coverage_note") if rendered.history_available else None,
            "enclosure_count": rendered.export_meta.get("enclosure_count"),
            "storage_view_count": rendered.export_meta.get("storage_view_count"),
            "metric_sample_count": rendered.export_meta.get("metric_sample_count"),
            "event_count": rendered.export_meta.get("event_count"),
            "allow_oversize": allow_oversize,
        }

    @staticmethod
    def _dump_model_cached(
        model: Any,
        dump_cache: _ModelDumpCache | None,
    ) -> dict[str, Any]:
        if dump_cache is None:
            return model.model_dump(mode="json")
        key = id(model)
        entry = dump_cache.get(key)
        if entry is not None and entry[0] is model:
            return entry[1]
        dumped = model.model_dump(mode="json")
        dump_cache[key] = (model, dumped)
        return dumped

    async def build_enclosure_snapshot_html(
        self,
        *,
        request: Request,
        snapshot: InventorySnapshot,
        smart_summary_cache: dict[str, dict[str, Any]] | None = None,
        live_enclosure_snapshots: dict[str, InventorySnapshot] | None = None,
        live_enclosure_smart_summary_cache: dict[str, dict[str, dict[str, Any]]] | None = None,
        storage_view_runtime: StorageViewRuntimePayload | None = None,
        storage_view_smart_summary_cache: dict[str, dict[str, dict[str, Any]]] | None = None,
        sas_fabric: SasFabricSnapshot | None = None,
        selected_slot: int | None,
        selected_storage_view_id: str | None = None,
        history_window_hours: int | None,
        history_panel_open: bool = False,
        io_chart_mode: str,
        redact_sensitive: bool = False,
        configured_hostnames: list[str] | None = None,
        requested_packaging: str = "auto",
        generated_at: datetime | None = None,
        identifier_policy_label: str | None = None,
        identifier_policy_note: str | None = None,
        partial_preview: bool = False,
        _coordinated: bool = False,
        _dump_cache: _ModelDumpCache | None = None,
        _precomputed_render_key: str | None = None,
    ) -> RenderedSnapshotExport:
        if not _coordinated:
            dump_cache: _ModelDumpCache = {}
            render_key_holder: list[str] = []
            shared_kwargs: dict[str, Any] = {
                "snapshot": snapshot, "smart_summary_cache": smart_summary_cache,
                "live_enclosure_snapshots": live_enclosure_snapshots,
                "live_enclosure_smart_summary_cache": live_enclosure_smart_summary_cache,
                "storage_view_runtime": storage_view_runtime,
                "storage_view_smart_summary_cache": storage_view_smart_summary_cache,
                "sas_fabric": sas_fabric, "selected_slot": selected_slot,
                "selected_storage_view_id": selected_storage_view_id,
                "history_window_hours": history_window_hours, "history_panel_open": history_panel_open,
                "io_chart_mode": io_chart_mode, "redact_sensitive": redact_sensitive,
                "configured_hostnames": configured_hostnames, "generated_at": generated_at,
                "identifier_policy_label": identifier_policy_label,
                "identifier_policy_note": identifier_policy_note, "_dump_cache": dump_cache,
            }

            def build_work_key() -> tuple[bool, str]:
                key = self._build_render_work_key(**shared_kwargs)
                render_key_holder.append(key)
                return (partial_preview, key)

            return await self._work_coordinator.run_deferred(
                key_factory=build_work_key,
                reservation_bytes=DEFAULT_EXPORT_RENDER_RESERVATION_BYTES,
                retained_bytes=lambda: self._render_work_retained_bytes(
                    snapshot=snapshot, smart_summary_cache=smart_summary_cache,
                    live_enclosure_snapshots=live_enclosure_snapshots,
                    live_enclosure_smart_summary_cache=live_enclosure_smart_summary_cache,
                    storage_view_runtime=storage_view_runtime,
                    storage_view_smart_summary_cache=storage_view_smart_summary_cache,
                    configured_hostnames=configured_hostnames, _dump_cache=dump_cache,
                ),
                work=lambda: self.build_enclosure_snapshot_html(
                    request=request, requested_packaging=requested_packaging,
                    partial_preview=partial_preview, _coordinated=True,
                    _precomputed_render_key=render_key_holder[0] if render_key_holder else None,
                    **shared_kwargs,
                ),
            )
        dump_cache = _dump_cache if _dump_cache is not None else {}
        normalized_storage_view_id, normalized_slot = self._normalize_initial_selection(
            snapshot, storage_view_runtime, selected_storage_view_id, selected_slot,
        )
        selected_storage_view_index = (
            next(
                (i for i, view in enumerate(storage_view_runtime.views) if view.id == normalized_storage_view_id),
                None,
            )
            if normalized_storage_view_id is not None and storage_view_runtime is not None
            else None
        )
        normalized_window_hours = self._normalize_history_window_hours(history_window_hours)
        normalized_chart_mode = "average" if io_chart_mode == "average" else "total"
        live_enclosure_snapshots_for_render = self._normalize_live_enclosure_snapshots(snapshot, live_enclosure_snapshots)
        live_enclosure_smart_summary_cache_for_render = self._normalize_live_enclosure_smart_summary_cache(
            snapshot=snapshot, smart_summary_cache=smart_summary_cache,
            live_enclosure_snapshots=live_enclosure_snapshots_for_render,
            live_enclosure_smart_summary_cache=live_enclosure_smart_summary_cache,
        )
        render_cache_key = (
            _precomputed_render_key
            if _precomputed_render_key is not None
            else self._build_render_cache_key(
                snapshot=snapshot, smart_summary_cache=smart_summary_cache,
                live_enclosure_snapshots=live_enclosure_snapshots_for_render,
                live_enclosure_smart_summary_cache=live_enclosure_smart_summary_cache_for_render,
                storage_view_runtime=storage_view_runtime,
                storage_view_smart_summary_cache=storage_view_smart_summary_cache,
                sas_fabric=sas_fabric, selected_slot=normalized_slot,
                selected_storage_view_id=normalized_storage_view_id,
                history_window_hours=normalized_window_hours, history_panel_open=history_panel_open,
                io_chart_mode=normalized_chart_mode, redact_sensitive=redact_sensitive,
                configured_hostnames=configured_hostnames, generated_at=generated_at,
                identifier_policy_label=identifier_policy_label,
                identifier_policy_note=identifier_policy_note, _dump_cache=dump_cache,
            )
        )
        if partial_preview:
            render_cache_key += "|preview"
        cached_render = self._get_cached_value(self._render_cache, render_cache_key)
        if cached_render is not None:
            add_perf_metadata(
                snapshot_export_render_cache="hit",
                snapshot_export_render_cache_key=render_cache_key[:12],
                snapshot_export_render_cache_entries=len(self._render_cache),
            )
            return cached_render

        add_perf_metadata(
            snapshot_export_render_cache="miss",
            snapshot_export_render_cache_key=render_cache_key[:12],
            snapshot_export_render_cache_entries=len(self._render_cache),
        )
        generated_at = generated_at or datetime.now(timezone.utc)

        if live_enclosure_snapshots_for_render:
            live_slot_count = sum(len(candidate.slots) for candidate in live_enclosure_snapshots_for_render.values())
            with perf_stage(
                "snapshot_export.collect_live_enclosure_histories",
                enclosure_count=len(live_enclosure_snapshots_for_render), slot_count=live_slot_count,
            ):
                raw_history_cache = await self._collect_live_enclosure_histories(
                    live_enclosure_snapshots_for_render,
                    history_window_hours=normalized_window_hours, _dump_cache=dump_cache,
                )
        else:
            with perf_stage("snapshot_export.collect_slot_histories", slot_count=len(snapshot.slots)):
                raw_history_cache = await self._collect_slot_histories(
                    snapshot, history_window_hours=normalized_window_hours, _dump_cache=dump_cache,
                )
        if storage_view_runtime is not None and storage_view_runtime.views:
            with perf_stage("snapshot_export.collect_storage_view_histories", view_count=len(storage_view_runtime.views)):
                raw_storage_view_history_cache = await self._collect_storage_view_histories(
                    snapshot, storage_view_runtime,
                    history_window_hours=normalized_window_hours, _dump_cache=dump_cache,
                )
            raw_history_cache = {**raw_history_cache, **raw_storage_view_history_cache}

        prepared = await asyncio.to_thread(
            self._prepare_export_render_state_sync,
            request=request, snapshot=snapshot, smart_summary_cache=smart_summary_cache,
            live_enclosure_snapshots_for_render=live_enclosure_snapshots_for_render,
            live_enclosure_smart_summary_cache_for_render=live_enclosure_smart_summary_cache_for_render,
            storage_view_runtime=storage_view_runtime,
            storage_view_smart_summary_cache=storage_view_smart_summary_cache,
            sas_fabric=sas_fabric, raw_history_cache=raw_history_cache,
            normalized_storage_view_id=normalized_storage_view_id,
            selected_storage_view_index=selected_storage_view_index,
            normalized_slot=normalized_slot, normalized_window_hours=normalized_window_hours,
            normalized_chart_mode=normalized_chart_mode, redact_sensitive=redact_sensitive,
            configured_hostnames=configured_hostnames, generated_at=generated_at,
            identifier_policy_label=identifier_policy_label,
            identifier_policy_note=identifier_policy_note, dump_cache=dump_cache,
        )

        rendered_candidate: RenderedSnapshotExport | None = None
        cache_size_bytes: int | None = None
        strategies = self._build_downsampling_strategies()
        for strategy_index, strategy in enumerate(strategies):
            rendered_candidate, cache_size_bytes = await asyncio.to_thread(
                self._render_export_strategy_pass_sync,
                request=request, render_cache_key=render_cache_key, prepared=prepared,
                strategy=strategy, is_last_strategy=(strategy_index == len(strategies) - 1),
                history_window_hours=normalized_window_hours, history_panel_open=history_panel_open,
                generated_at=generated_at,
            )
            if rendered_candidate.size_bytes <= self.size_limit_bytes:
                break

        if rendered_candidate is None:
            raise RuntimeError("Unable to render enclosure snapshot export.")
        self._store_cached_value(self._render_cache, render_cache_key, rendered_candidate, size_bytes=cache_size_bytes)
        add_perf_metadata(snapshot_export_render_cache_entries=len(self._render_cache))
        return rendered_candidate

    def _prepare_export_render_state_sync(
        self,
        *,
        request: Request,
        snapshot: InventorySnapshot,
        smart_summary_cache: dict[str, dict[str, Any]] | None,
        live_enclosure_snapshots_for_render: dict[str, InventorySnapshot],
        live_enclosure_smart_summary_cache_for_render: dict[str, dict[str, dict[str, Any]]],
        storage_view_runtime: StorageViewRuntimePayload | None,
        storage_view_smart_summary_cache: dict[str, dict[str, dict[str, Any]]] | None,
        sas_fabric: SasFabricSnapshot | None,
        raw_history_cache: dict[str, dict[str, Any]],
        normalized_storage_view_id: str | None,
        selected_storage_view_index: int | None,
        normalized_slot: int | None,
        normalized_window_hours: int,
        normalized_chart_mode: str,
        redact_sensitive: bool,
        configured_hostnames: list[str] | None,
        generated_at: datetime,
        identifier_policy_label: str | None,
        identifier_policy_note: str | None,
        dump_cache: _ModelDumpCache,
    ) -> dict[str, Any]:
        base_smart_summary_cache = {
            str(slot_number): summary
            for slot_number, summary in (smart_summary_cache or {}).items()
        }
        base_live_enclosure_smart_summary_cache = {
            str(enclosure_id): {str(slot_number): summary for slot_number, summary in slot_cache.items()}
            for enclosure_id, slot_cache in live_enclosure_smart_summary_cache_for_render.items()
        }
        base_storage_view_smart_summary_cache = {
            str(view_id): {str(slot_index): summary for slot_index, summary in slot_cache.items()}
            for view_id, slot_cache in (storage_view_smart_summary_cache or {}).items()
        }
        redactor = None
        storage_view_aliases: dict[str, str] = {}
        if redact_sensitive:
            self._dump_model_cached(snapshot, dump_cache)
            extra_snapshots_unique: list[InventorySnapshot] = []
            seen_snapshot_ids = {id(snapshot)}
            for live_snapshot in live_enclosure_snapshots_for_render.values():
                self._dump_model_cached(live_snapshot, dump_cache)
                if id(live_snapshot) not in seen_snapshot_ids:
                    seen_snapshot_ids.add(id(live_snapshot))
                    extra_snapshots_unique.append(live_snapshot)
            storage_view_dump = (
                self._dump_model_cached(storage_view_runtime, dump_cache)
                if storage_view_runtime is not None
                else {}
            )
            redactor = SnapshotRedactor(
                snapshot,
                raw_history_cache,
                base_smart_summary_cache,
                extra_snapshots=extra_snapshots_unique,
                configured_hostnames=configured_hostnames,
                extra_payloads=[
                    base_live_enclosure_smart_summary_cache,
                    storage_view_dump,
                    base_storage_view_smart_summary_cache,
                ],
                _precomputed_snapshot_dumps=dump_cache,
            )
            # Keep a structural virtual namespace shared by browser-derived
            # targets and embedded history. Physical targets retain enc aliases.
            for view in storage_view_runtime.views if storage_view_runtime else []:
                scope = f"storage-view:{view.id}"
                alias = redactor.redact_object({"enclosure_id": scope})["enclosure_id"]
                storage_view_aliases[view.id] = alias
            # Allocate every alias before replacing values with structural keys;
            # otherwise a later view could reuse an earlier alias's bare name.
            for view_id, alias in storage_view_aliases.items():
                redactor.enclosure_aliases[f"storage-view:{view_id}"] = f"storage-view:{alias}"
            redactor.token_replacements = redactor._build_token_replacements()
        template = self.templates.env.get_template("index.html")

        # Everything below is the same for every downsampling pass; only the history
        # cache, its counts, and the export summary change per pass.
        smart_summary_cache_for_export = dict(base_smart_summary_cache)
        live_enclosure_smart_summary_cache_for_export = {
            enclosure_id: dict(slot_cache)
            for enclosure_id, slot_cache in base_live_enclosure_smart_summary_cache.items()
        }
        storage_view_smart_summary_cache_for_export = {
            view_id: dict(slot_cache)
            for view_id, slot_cache in base_storage_view_smart_summary_cache.items()
        }
        live_enclosure_snapshots_for_export = dict(live_enclosure_snapshots_for_render)
        storage_view_runtime_for_export = storage_view_runtime
        snapshot_for_export = snapshot
        if redactor is not None:
            snapshot_for_export = redactor.redact_snapshot(snapshot)
            smart_summary_cache_for_export = redactor.redact_smart_summary_cache(smart_summary_cache_for_export)
            live_enclosure_snapshots_for_export = {}
            redacted_live_enclosure_smart_summary_cache: dict[str, dict[str, dict[str, Any]]] = {}
            for enclosure_id, live_snapshot in live_enclosure_snapshots_for_render.items():
                redacted_live_snapshot = (
                    snapshot_for_export
                    if live_snapshot is snapshot
                    else redactor.redact_snapshot(live_snapshot)
                )
                redacted_enclosure_id = redacted_live_snapshot.selected_enclosure_id or redactor.redact_object(enclosure_id)
                if not redacted_enclosure_id:
                    continue
                live_enclosure_snapshots_for_export[redacted_enclosure_id] = redacted_live_snapshot
                redacted_live_enclosure_smart_summary_cache[redacted_enclosure_id] = redactor.redact_object(
                    live_enclosure_smart_summary_cache_for_export.get(enclosure_id, {})
                )
            live_enclosure_smart_summary_cache_for_export = redacted_live_enclosure_smart_summary_cache
            if storage_view_runtime_for_export is not None:
                storage_view_runtime_for_export = StorageViewRuntimePayload.model_validate(
                    redactor.redact_object(self._dump_model_cached(storage_view_runtime_for_export, dump_cache))
                )
                for original, exported in zip(storage_view_runtime.views, storage_view_runtime_for_export.views, strict=True):
                    exported.id = storage_view_aliases[original.id]

                # Map order entries from the original ids. Token redaction can
                # rewrite a view id that equals an enclosure id to the
                # enclosure alias, which no longer keys storage_view_aliases.
                def export_order_entry(entry: str) -> str:
                    if entry.startswith("view:"):
                        view_id = entry.removeprefix("view:")
                        if view_id in storage_view_aliases:
                            return f"view:{storage_view_aliases[view_id]}"
                    return redactor.redact_object({"view_order": [entry]})["view_order"][0]

                storage_view_runtime_for_export.view_order = [
                    export_order_entry(item) for item in storage_view_runtime.view_order
                ]
                storage_view_runtime_for_export.default_selection = (
                    export_order_entry(storage_view_runtime.default_selection)
                    if storage_view_runtime.default_selection
                    else storage_view_runtime.default_selection
                )
            storage_view_smart_summary_cache_for_export = {
                storage_view_aliases.get(view_id, view_id): redactor.redact_object(slot_cache)
                for view_id, slot_cache in storage_view_smart_summary_cache_for_export.items()
            }
        storage_view_runtime_for_context = storage_view_runtime_for_export or StorageViewRuntimePayload(
            system_id=snapshot_for_export.selected_system_id,
            system_label=snapshot_for_export.selected_system_label,
            views=[],
        )

        initial_selected_storage_view_id = None
        if (
            selected_storage_view_index is not None
            and storage_view_runtime_for_export is not None
            and selected_storage_view_index < len(storage_view_runtime_for_export.views)
        ):
            initial_selected_storage_view_id = storage_view_runtime_for_export.views[
                selected_storage_view_index
            ].id
        initial_selected_slot = normalized_slot
        if normalized_storage_view_id is not None and initial_selected_storage_view_id is None:
            initial_selected_slot = None

        smart_summary_count = sum(1 for payload in smart_summary_cache_for_export.values() if payload)
        live_enclosure_smart_summary_count = sum(
            1
            for slot_cache in live_enclosure_smart_summary_cache_for_export.values()
            for payload in slot_cache.values()
            if payload
        )
        live_smart_summary_count = live_enclosure_smart_summary_count or smart_summary_count
        storage_view_smart_summary_count = sum(
            1
            for slot_cache in storage_view_smart_summary_cache_for_export.values()
            for payload in slot_cache.values()
            if payload
        )
        total_smart_summary_count = live_smart_summary_count + storage_view_smart_summary_count
        live_enclosure_count = len(live_enclosure_snapshots_for_export) or 1
        visible_bay_count = (
            sum(
                live_snapshot.layout_slot_count or len(live_snapshot.slots)
                for live_snapshot in live_enclosure_snapshots_for_export.values()
            )
            if live_enclosure_snapshots_for_export
            else snapshot_for_export.layout_slot_count or len(snapshot_for_export.slots)
        )
        redaction_level = "partial" if redact_sensitive else "none"
        redaction_label = "Serials hidden" if redact_sensitive else (identifier_policy_label or "Serials shown")
        redaction_note = (
            "Host names replaced with aliases; serial numbers partly hidden"
            if redact_sensitive
            else identifier_policy_note or "Real host names and serial numbers included"
        )
        export_meta_base = {
            "generated_at": generated_at.isoformat(),
            "app_version": __version__,
            "scope_kind": "system" if live_enclosure_count > 1 else "enclosure",
            "scope_label": (
                f"{snapshot_for_export.selected_system_label or snapshot_for_export.selected_system_id or 'Selected system'} ({live_enclosure_count} live enclosures)"
                if live_enclosure_count > 1
                else snapshot_for_export.selected_enclosure_label or snapshot_for_export.selected_enclosure_id or "Current Enclosure"
            ),
            "system_label": snapshot_for_export.selected_system_label,
            "enclosure_count": live_enclosure_count,
            "visible_bay_count": visible_bay_count,
            "history_window_hours": normalized_window_hours,
            "history_window_label": self._format_history_window_label(normalized_window_hours),
            "smart_summary_count": total_smart_summary_count,
            "storage_view_count": len(storage_view_runtime_for_export.views) if storage_view_runtime_for_export else 0,
            "selected_slot": initial_selected_slot,
            "selected_storage_view_id": initial_selected_storage_view_id,
            "io_chart_mode": normalized_chart_mode,
            "redaction": redaction_level,
            "redaction_label": redaction_label,
            "redaction_note": redaction_note,
            "offline": True,
            "size_limit_bytes": self.size_limit_bytes,
            "size_limit_label": format_bytes(self.size_limit_bytes),
        }
        with perf_stage("snapshot_export.serialize_invariant_payloads"):
            snapshot_for_export_dump = self._dump_model_cached(snapshot_for_export, dump_cache)
            storage_view_context_dump = (
                self._dump_model_cached(storage_view_runtime_for_context, dump_cache)
                if storage_view_runtime_for_export is not None
                else storage_view_runtime_for_context.model_dump(mode="json")
            )
            live_snapshot_dumps = {
                enclosure_id: (
                    snapshot_for_export_dump
                    if live_snapshot is snapshot_for_export
                    else self._dump_model_cached(live_snapshot, dump_cache)
                )
                for enclosure_id, live_snapshot in live_enclosure_snapshots_for_export.items()
            }
            sas_fabric_dump = (
                self._dump_model_cached(sas_fabric, dump_cache)
                if sas_fabric is not None
                else None
            )
            context_base = {
                "request": request,
                "sas_fabric_view_url": "#sas-fabric-panel",
                "snapshot": snapshot_for_export,
                "storage_view_runtime": storage_view_runtime_for_context,
                "settings": self.settings,
                "app_version": __version__,
                "initial_snapshot_json": json.dumps(snapshot_for_export_dump),
                "demo_systems_json": self._demo_systems_json,
                "initial_storage_view_runtime_json": json.dumps(storage_view_context_dump),
                "snapshot_mode": True,
                "preloaded_smart_summary_json": json.dumps(smart_summary_cache_for_export),
                "preloaded_snapshots_json": json.dumps(live_snapshot_dumps),
                "preloaded_snapshot_smart_summary_json": json.dumps(live_enclosure_smart_summary_cache_for_export),
                "preloaded_storage_view_smart_summary_json": json.dumps(storage_view_smart_summary_cache_for_export),
                "preloaded_sas_fabric_json": json.dumps(sas_fabric_dump),
                "initial_selected_slot_json": json.dumps(initial_selected_slot),
                "initial_selected_storage_view_id_json": json.dumps(initial_selected_storage_view_id),
                "initial_history_timeframe_hours_json": json.dumps(normalized_window_hours),
                "initial_history_io_chart_mode_json": json.dumps(normalized_chart_mode),
            }
        image_assets = None if self._embed_all_images else self._referenced_image_assets(
            (snapshot_for_export, *live_enclosure_snapshots_for_export.values()),
            storage_view_runtime_for_export,
        )
        filename = self._build_filename(snapshot_for_export, generated_at)
        raw_coverage_statuses = self._collect_history_coverage_statuses(raw_history_cache)
        base_history_cache, sample_timestamps_by_key = self._prepare_base_history_cache_for_export(
            raw_history_cache,
            history_window_hours=normalized_window_hours,
            reference_time=generated_at,
        )
        if redactor is not None:
            base_history_cache = redactor.redact_history_cache(base_history_cache)
            base_history_cache, sample_timestamps_by_key = self._rekey_history_cache_with_timestamps(
                base_history_cache,
                sample_timestamps_by_key,
            )
        return {
            "template": template,
            "context_base": context_base,
            "export_meta_base": export_meta_base,
            "snapshot_for_export": snapshot_for_export,
            "snapshot_for_export_dump": snapshot_for_export_dump,
            "smart_summary_cache_for_export": smart_summary_cache_for_export,
            "total_smart_summary_count": total_smart_summary_count,
            "initial_selected_slot": initial_selected_slot,
            "image_assets": image_assets,
            "filename": filename,
            "base_history_cache": base_history_cache,
            "sample_timestamps_by_key": sample_timestamps_by_key,
            "raw_coverage_statuses": raw_coverage_statuses,
        }

    def _render_export_strategy_pass_sync(
        self,
        *,
        request: Request,
        render_cache_key: str,
        prepared: dict[str, Any],
        strategy: dict[str, int | None],
        is_last_strategy: bool,
        history_window_hours: int,
        history_panel_open: bool,
        generated_at: datetime,
    ) -> tuple[RenderedSnapshotExport, int | None]:
        with perf_stage(
            "snapshot_export.prepare_history_cache",
            target_points_per_series=strategy["target_points_per_series"],
            max_events_per_slot=strategy["max_events_per_slot"],
        ):
            history_cache_for_export, downsampling_meta = self._downsample_prepared_history_cache(
                prepared["base_history_cache"],
                sample_timestamps_by_key=prepared["sample_timestamps_by_key"],
                raw_coverage_statuses=prepared["raw_coverage_statuses"],
                history_window_hours=history_window_hours,
                target_points_per_series=strategy["target_points_per_series"],
                max_events_per_slot=strategy["max_events_per_slot"],
            )

        tracked_slots = sum(1 for payload in history_cache_for_export.values() if payload.get("available"))
        metric_sample_count = sum(
            len(samples) for payload in history_cache_for_export.values() for samples in (payload.get("metrics") or {}).values()
        )
        event_count = sum(len(payload.get("events") or []) for payload in history_cache_for_export.values())
        history_available = tracked_slots > 0
        export_meta = {
            **prepared["export_meta_base"],
            "history_available": history_available, "tracked_slots": tracked_slots,
            "metric_sample_count": metric_sample_count, "event_count": event_count,
            "downsampling_label": downsampling_meta["label"], "downsampling_note": downsampling_meta["note"],
            "history_coverage": downsampling_meta["coverage"], "history_coverage_note": downsampling_meta["coverage_note"],
        }
        history_summary = {
            "counts": {
                "tracked_slots": tracked_slots, "metric_sample_count": metric_sample_count,
                "smart_summary_count": prepared["total_smart_summary_count"], "event_count": event_count,
            },
            "collector": {"last_completed_at": generated_at.isoformat()},
        }
        context = {
            **prepared["context_base"],
            "history_configured": history_available, "snapshot_export_meta": export_meta,
            "snapshot_export_meta_json": json.dumps(export_meta),
            "preloaded_history_json": json.dumps(history_cache_for_export),
            "preloaded_history_summary_json": json.dumps(history_summary),
            "initial_history_panel_open_json": json.dumps(
                bool(history_panel_open and prepared["initial_selected_slot"] is not None and history_available)
            ),
        }
        with perf_stage("snapshot_export.render_template"):
            html = self._render_template_with_assets(request, prepared["template"], context, prepared["image_assets"])
        rendered_candidate = RenderedSnapshotExport(
            cache_key=render_cache_key, filename=prepared["filename"], html=html,
            size_bytes=len(html.encode("utf-8")), snapshot=prepared["snapshot_for_export"],
            history_cache=history_cache_for_export, smart_summary_cache=prepared["smart_summary_cache_for_export"],
            history_available=history_available, export_meta=export_meta, history_summary=history_summary,
        )
        cache_size_bytes: int | None = None
        if rendered_candidate.size_bytes <= self.size_limit_bytes or is_last_strategy:
            cache_size_bytes = sum((
                rendered_candidate.size_bytes,
                len(rendered_candidate.cache_key.encode("utf-8")),
                len(rendered_candidate.filename.encode("utf-8")),
                self._compact_json_size_bytes(prepared["snapshot_for_export_dump"]),
                self._compact_json_size_bytes(rendered_candidate.history_cache),
                self._compact_json_size_bytes(rendered_candidate.smart_summary_cache),
                self._compact_json_size_bytes(rendered_candidate.export_meta),
                self._compact_json_size_bytes(rendered_candidate.history_summary),
            ))
        return rendered_candidate, cache_size_bytes

    def _render_template_with_assets(
        self,
        request: Request,
        template: Any,
        context: dict[str, Any],
        image_assets: frozenset[str] | None = None,
    ) -> str:
        return self._inline_static_assets(request, template.render(context), image_assets)

    @staticmethod
    def _referenced_image_assets(
        snapshots: Iterable[InventorySnapshot],
        storage_view_runtime: StorageViewRuntimePayload | None,
    ) -> frozenset[str]:
        """Card photos the main UI can draw for this export.

        The script keeps all three photo paths in its source, so the choice has to
        come from what is exported: a carrier board photo behind every
        ``nvme_carrier`` view or NVMe-carrier enclosure profile (the AOC-SLG4-2H8M2
        has its own), and the SATADOM photo for a ``satadom-pair-2`` boot view.
        """
        referenced: set[str] = set()

        def add_carrier_board(*identities: str | None) -> None:
            if AOC_SLG4_2H8M2_TEMPLATE_ID in identities or AOC_SLG4_2H8M2_PROFILE_ID in identities:
                referenced.add(AOC_SLG4_2H8M2_CARD_IMAGE)
            else:
                referenced.add(NVME_CARRIER_CARD_IMAGE)

        for view in storage_view_runtime.views if storage_view_runtime is not None else []:
            if view.kind == "nvme_carrier":
                add_carrier_board(view.template_id, view.id)
            elif view.kind == "boot_devices" and view.template_id == SATADOM_PAIR_TEMPLATE_ID:
                referenced.add(SATADOM_CARD_IMAGE)
        for candidate in snapshots:
            profile = candidate.selected_profile
            if profile is not None and profile.face_style == NVME_CARRIER_FACE_STYLE:
                add_carrier_board(profile.id)
        return frozenset(referenced)

    @staticmethod
    def _build_downsampling_strategies() -> list[dict[str, int | None]]:
        return [
            {"target_points_per_series": None, "max_events_per_slot": None},
            {"target_points_per_series": 96, "max_events_per_slot": 50},
            {"target_points_per_series": 48, "max_events_per_slot": 25},
            {"target_points_per_series": 24, "max_events_per_slot": 10},
        ]

    @staticmethod
    def _collect_history_coverage_statuses(raw_history_cache: dict[str, dict[str, Any]]) -> list[str]:
        statuses: list[str] = []
        for payload in raw_history_cache.values():
            coverage = payload.get("coverage")
            if not payload.get("available") or not isinstance(coverage, dict):
                statuses.append("unknown")
                continue
            metrics = coverage.get("metrics")
            statuses.extend(metrics.values() if isinstance(metrics, dict) and metrics else ["unknown"])
            statuses.append(coverage.get("events", "unknown"))
        return statuses

    def _finalize_downsampling_meta(
        self,
        *,
        raw_coverage_statuses: list[str],
        history_window_hours: int | None,
        rollup_seconds: int | None,
        metric_rollup_applied: bool,
        event_trim_applied: bool,
        max_events_per_slot: int | None,
    ) -> dict[str, Any]:
        downsampling = self._build_downsampling_meta(
            history_window_hours=history_window_hours,
            rollup_seconds=rollup_seconds,
            metric_rollup_applied=metric_rollup_applied,
            event_trim_applied=event_trim_applied,
            max_events_per_slot=max_events_per_slot,
        )
        if "truncated" in raw_coverage_statuses or event_trim_applied:
            coverage_status = "truncated"
            coverage_note = "History is incomplete: bounded reads or export limits omitted older samples or events."
        elif not raw_coverage_statuses or any(status != "complete" for status in raw_coverage_statuses):
            coverage_status = "unknown"
            coverage_note = "History coverage is unverified; the source did not confirm all samples and events in the selected window."
        elif metric_rollup_applied:
            coverage_status = "aggregated"
            coverage_note = "Selected-window history is included as averaged samples, not every recorded sample."
        else:
            coverage_status = "complete"
            coverage_note = "All available samples and events in the selected window are included."
        if metric_rollup_applied and coverage_status in {"truncated", "unknown"}:
            coverage_note += " Displayed metric history uses averaged samples, not every recorded sample."
        if coverage_status != "complete" and downsampling["label"] == "None":
            downsampling["note"] = coverage_note
        downsampling.update(coverage=coverage_status, coverage_note=coverage_note)
        return downsampling

    @classmethod
    def _build_exported_history_entry(
        cls,
        payload: dict[str, Any],
        metrics: dict[str, list[dict[str, Any]]],
        events: list[dict[str, Any]],
    ) -> dict[str, Any]:
        observations = payload.get("metric_observations") or {}
        exported = dict(payload)
        exported["metrics"] = metrics
        exported["events"] = events
        exported["sample_counts"] = {name: len(samples) for name, samples in metrics.items()}
        exported["latest_values"] = {
            name: cls._history_sample_value(samples[-1]) if samples and name not in observations else None
            for name, samples in metrics.items()
        }
        return exported

    def _prepare_base_history_cache_for_export(
        self,
        raw_history_cache: dict[str, dict[str, Any]],
        *,
        history_window_hours: int | None,
        reference_time: datetime,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, list[datetime]]]]:
        base_cache: dict[str, dict[str, Any]] = {}
        timestamps_by_key: dict[str, dict[str, list[datetime]]] = {}
        for cache_key, payload in raw_history_cache.items():
            metrics: dict[str, list[dict[str, Any]]] = {}
            metric_timestamps: dict[str, list[datetime]] = {}
            for metric_name, raw_samples in (payload.get("metrics") or {}).items():
                filtered = self._filter_history_samples_for_window(
                    raw_samples, history_window_hours=history_window_hours, reference_time=reference_time,
                )
                valid_samples: list[dict[str, Any]] = []
                valid_ts: list[datetime] = []
                for sample in filtered:
                    ts = self._history_timestamp(sample)
                    if ts is not None and self._history_sample_value(sample) is not None:
                        valid_samples.append(sample)
                        valid_ts.append(ts)
                metrics[metric_name] = valid_samples
                metric_timestamps[metric_name] = valid_ts
            filtered_events = self._filter_history_events_for_window(
                payload.get("events") or [], history_window_hours=history_window_hours, reference_time=reference_time,
            )
            base_cache[cache_key] = self._build_exported_history_entry(payload, metrics, filtered_events)
            timestamps_by_key[cache_key] = metric_timestamps
        return base_cache, timestamps_by_key

    def _downsample_prepared_history_cache(
        self,
        base_history_cache: dict[str, dict[str, Any]],
        *,
        sample_timestamps_by_key: dict[str, dict[str, list[datetime]]],
        raw_coverage_statuses: list[str],
        history_window_hours: int | None,
        target_points_per_series: int | None,
        max_events_per_slot: int | None,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
        if target_points_per_series is None and max_events_per_slot is None:
            return base_history_cache, self._finalize_downsampling_meta(
                raw_coverage_statuses=raw_coverage_statuses, history_window_hours=history_window_hours,
                rollup_seconds=None, metric_rollup_applied=False, event_trim_applied=False, max_events_per_slot=None,
            )
        prepared_cache: dict[str, dict[str, Any]] = {}
        rollup_seconds_used = 0
        metric_rollup_applied = False
        event_trim_applied = False
        for cache_key, payload in base_history_cache.items():
            key_timestamps = sample_timestamps_by_key.get(cache_key, {})
            metrics: dict[str, list[dict[str, Any]]] = {}
            for metric_name, samples in (payload.get("metrics") or {}).items():
                rolled, rollup_seconds, changed = self._downsample_metric_samples(
                    metric_name, samples,
                    target_points_per_series=target_points_per_series,
                    _parsed_timestamps=key_timestamps.get(metric_name),
                )
                metrics[metric_name] = rolled
                metric_rollup_applied = metric_rollup_applied or changed
                rollup_seconds_used = max(rollup_seconds_used, rollup_seconds or 0)
            events = payload.get("events") or []
            if max_events_per_slot is not None and len(events) > max_events_per_slot:
                events = events[-max_events_per_slot:]
                event_trim_applied = True
            prepared_cache[cache_key] = self._build_exported_history_entry(payload, metrics, events)
        return prepared_cache, self._finalize_downsampling_meta(
            raw_coverage_statuses=raw_coverage_statuses, history_window_hours=history_window_hours,
            rollup_seconds=rollup_seconds_used or None, metric_rollup_applied=metric_rollup_applied,
            event_trim_applied=event_trim_applied, max_events_per_slot=max_events_per_slot,
        )

    def _prepare_history_cache_for_export(
        self,
        raw_history_cache: dict[str, dict[str, Any]],
        *,
        history_window_hours: int | None,
        reference_time: datetime,
        target_points_per_series: int | None,
        max_events_per_slot: int | None,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
        raw_coverage_statuses = self._collect_history_coverage_statuses(raw_history_cache)
        base_cache, sample_timestamps_by_key = self._prepare_base_history_cache_for_export(
            raw_history_cache, history_window_hours=history_window_hours, reference_time=reference_time,
        )
        return self._downsample_prepared_history_cache(
            base_cache, sample_timestamps_by_key=sample_timestamps_by_key,
            raw_coverage_statuses=raw_coverage_statuses, history_window_hours=history_window_hours,
            target_points_per_series=target_points_per_series, max_events_per_slot=max_events_per_slot,
        )

    def _build_downsampling_meta(
        self,
        *,
        history_window_hours: int | None,
        rollup_seconds: int | None,
        metric_rollup_applied: bool,
        event_trim_applied: bool,
        max_events_per_slot: int | None,
    ) -> dict[str, str]:
        if not metric_rollup_applied and not event_trim_applied:
            return {
                # "None" is an API sentinel, not display copy: app.js treats any
                # other label as adaptive downsampling (see buildEstimateAdvice
                # and the export-dialog note). Changing it needs an explicit
                # applied flag and every consumer updated.
                "label": "None",
                "note": "Every recorded sample is included",
            }

        note_parts: list[str] = []
        if history_window_hours is not None:
            note_parts.append(f"Limited to the exported {self._format_history_window_label(history_window_hours)} window")
        if metric_rollup_applied and rollup_seconds:
            interval_label = self._format_rollup_interval_label(rollup_seconds)
            label = f"Averaged ({interval_label})"
            note_parts.append(f"Samples averaged over {interval_label} periods")
        else:
            label = "Events trimmed"
        if event_trim_applied and max_events_per_slot is not None:
            note_parts.append(f"Up to {max_events_per_slot} recent events per slot")

        return {
            "label": label,
            "note": ". ".join(note_parts) + ".",
        }

    def _filter_history_samples_for_window(
        self,
        samples: list[dict[str, Any]],
        *,
        history_window_hours: int | None,
        reference_time: datetime,
    ) -> list[dict[str, Any]]:
        ordered = sorted(
            samples,
            key=lambda sample: self._history_timestamp(sample) or datetime.min.replace(tzinfo=timezone.utc),
        )
        if history_window_hours is None:
            return ordered
        cutoff = reference_time.timestamp() - (history_window_hours * 3600)
        before_cutoff: list[dict[str, Any]] = []
        within_window: list[dict[str, Any]] = []
        for sample in ordered:
            timestamp = self._history_timestamp(sample)
            if timestamp is None:
                continue
            if timestamp.timestamp() < cutoff:
                before_cutoff.append(sample)
            else:
                within_window.append(sample)
        if before_cutoff:
            return [before_cutoff[-1], *within_window]
        return within_window

    def _filter_history_events_for_window(
        self,
        events: list[dict[str, Any]],
        *,
        history_window_hours: int | None,
        reference_time: datetime,
    ) -> list[dict[str, Any]]:
        ordered = sorted(
            events,
            key=lambda event: self._history_timestamp(event) or datetime.min.replace(tzinfo=timezone.utc),
        )
        if history_window_hours is None:
            return ordered
        cutoff = reference_time.timestamp() - (history_window_hours * 3600)
        return [
            event
            for event in ordered
            if (timestamp := self._history_timestamp(event)) is not None and timestamp.timestamp() >= cutoff
        ]

    def _downsample_metric_samples(
        self,
        metric_name: str,
        samples: list[dict[str, Any]],
        *,
        target_points_per_series: int | None,
        _parsed_timestamps: list[datetime] | None = None,
    ) -> tuple[list[dict[str, Any]], int | None, bool]:
        if _parsed_timestamps is not None and len(_parsed_timestamps) == len(samples):
            ordered = samples
            timestamps = _parsed_timestamps
        else:
            ordered = []
            timestamps = []
            for sample in samples:
                timestamp = self._history_timestamp(sample)
                if timestamp is not None and self._history_sample_value(sample) is not None:
                    ordered.append(sample)
                    timestamps.append(timestamp)
        if target_points_per_series is None or len(ordered) <= target_points_per_series:
            return ordered, None, False

        first_timestamp = timestamps[0]
        last_timestamp = timestamps[-1]
        span_seconds = max(1, int((last_timestamp - first_timestamp).total_seconds()))
        bucket_seconds = self._select_rollup_interval_seconds(span_seconds, target_points_per_series)
        buckets: dict[int, list[dict[str, Any]]] = {}
        for sample, timestamp in zip(ordered, timestamps, strict=True):
            bucket_key = int(timestamp.timestamp()) // bucket_seconds
            buckets.setdefault(bucket_key, []).append(sample)

        aggregated = [
            self._aggregate_metric_bucket(metric_name, bucket_samples)
            for _, bucket_samples in sorted(buckets.items())
        ]
        return aggregated, bucket_seconds, len(aggregated) < len(ordered)

    def _aggregate_metric_bucket(self, metric_name: str, bucket_samples: list[dict[str, Any]]) -> dict[str, Any]:
        representative = dict(bucket_samples[-1])
        representative["rolled_up"] = True
        representative["rollup_count"] = len(bucket_samples)
        if metric_name in TEMPERATURE_METRIC_NAMES:
            numeric_values = [
                float(value)
                for sample in bucket_samples
                if (value := self._history_sample_value(sample)) is not None
            ]
            if numeric_values:
                averaged_value = round(sum(numeric_values) / len(numeric_values))
                representative["value"] = averaged_value
                if "value_integer" in representative:
                    representative["value_integer"] = averaged_value
                if "value_real" in representative:
                    representative["value_real"] = None
        return representative

    @staticmethod
    def _history_sample_value(sample: dict[str, Any]) -> Any:
        if "value" in sample:
            return sample.get("value")
        if sample.get("value_integer") is not None:
            return sample.get("value_integer")
        return sample.get("value_real")

    @staticmethod
    def _history_timestamp(item: dict[str, Any]) -> datetime | None:
        observed_at = item.get("observed_at")
        if not observed_at:
            return None
        try:
            return datetime.fromisoformat(str(observed_at))
        except ValueError:
            return None

    @staticmethod
    def _select_rollup_interval_seconds(span_seconds: int, target_points_per_series: int) -> int:
        desired_interval = max(60, ceil(span_seconds / max(1, target_points_per_series)))
        for candidate in ROLLUP_INTERVAL_CHOICES_SECONDS:
            if candidate >= desired_interval:
                return candidate
        return desired_interval

    @staticmethod
    def _format_rollup_interval_label(interval_seconds: int) -> str:
        if interval_seconds % 86400 == 0:
            days = interval_seconds // 86400
            return f"~{days}d"
        if interval_seconds % 3600 == 0:
            hours = interval_seconds // 3600
            return f"~{hours}h"
        if interval_seconds % 60 == 0:
            minutes = interval_seconds // 60
            return f"~{minutes}m"
        return f"~{interval_seconds}s"

    async def _collect_slot_histories(
        self,
        snapshot: InventorySnapshot,
        *,
        history_window_hours: int | None,
        _dump_cache: _ModelDumpCache | None = None,
    ) -> dict[str, dict[str, Any]]:
        if not self.history_backend.configured:
            return {}

        system_id = snapshot.selected_system_id
        enclosure_id = snapshot.selected_enclosure_id
        slot_numbers = [slot.slot for slot in snapshot.slots]
        history_cache_key = self._build_history_snapshot_cache_key(
            snapshot,
            history_window_hours=history_window_hours,
            _dump_cache=_dump_cache,
        )
        cached_history = self._get_cached_value(self._history_cache, history_cache_key)
        if cached_history is not None:
            add_perf_metadata(
                snapshot_export_history_cache="hit",
                snapshot_export_history_cache_key=history_cache_key[:12],
                snapshot_export_history_cache_entries=len(self._history_cache),
            )
            return cached_history

        add_perf_metadata(
            snapshot_export_history_cache="miss",
            snapshot_export_history_cache_key=history_cache_key[:12],
            snapshot_export_history_cache_entries=len(self._history_cache),
        )
        get_status = getattr(self.history_backend, "get_status", None)
        if callable(get_status):
            status = await get_status()
            if not status.get("available"):
                detail = status.get("detail") or "History backend is unavailable."
                return {
                    self._build_history_cache_key(system_id, enclosure_id, slot.slot): self._build_unavailable_history_payload(
                        slot=slot.slot,
                        system_id=system_id,
                        enclosure_id=enclosure_id,
                        detail=detail,
                    )
                    for slot in snapshot.slots
                }

        scope_arguments: dict[str, Any] = {
            "system_id": system_id,
            "enclosure_id": enclosure_id,
            "slots": slot_numbers,
            "window_hours": history_window_hours if isinstance(history_window_hours, int) else 8760,
        }
        if hasattr(self.history_backend, "get_scopes_history"):
            scope_arguments.update(
                metrics=[
                    "temperature_c", "bytes_read", "bytes_written",
                    "annualized_bytes_read", "annualized_bytes_written", "power_on_hours",
                ],
                event_limit=11,
                metric_limit=15,
            )
        scope_history = await self.history_backend.get_scope_history(**scope_arguments)
        payload = {
            self._build_history_cache_key(system_id, enclosure_id, slot_number): scope_history.get(
                slot_number,
                self._build_unavailable_history_payload(
                    slot=slot_number,
                    system_id=system_id,
                    enclosure_id=enclosure_id,
                    detail="History backend did not return data for this slot.",
                ),
            )
            for slot_number in slot_numbers
        }
        payload_size = await asyncio.to_thread(self._cache_value_size_bytes, payload) if self._cache_enabled() else None
        self._store_cached_value(self._history_cache, history_cache_key, payload, size_bytes=payload_size)
        add_perf_metadata(snapshot_export_history_cache_entries=len(self._history_cache))
        return payload

    async def _collect_live_enclosure_histories(
        self,
        snapshots_by_enclosure: dict[str, InventorySnapshot],
        *,
        history_window_hours: int | None,
        _dump_cache: _ModelDumpCache | None = None,
    ) -> dict[str, dict[str, Any]]:
        if hasattr(self.history_backend, "get_scopes_history") and snapshots_by_enclosure:
            window_hours = history_window_hours if isinstance(history_window_hours, int) else 8760
            window_hours = max(1, min(8760, window_hours))
            scopes = [
                {
                    "system_id": snapshot.selected_system_id or "",
                    "enclosure_id": snapshot.selected_enclosure_id,
                    "slots": [slot.slot for slot in snapshot.slots],
                }
                for snapshot in snapshots_by_enclosure.values()
                if snapshot.slots
            ]
            if not scopes:
                return {}
            scope_payloads = await self._get_batched_scopes_history(
                scopes=scopes,
                window_hours=window_hours,
                metrics=[
                    "temperature_c", "bytes_read", "bytes_written",
                    "annualized_bytes_read", "annualized_bytes_written", "power_on_hours",
                ],
                event_limit=11,
                metric_limit=15,
            )
            payload: dict[str, dict[str, Any]] = {}
            for scope_payload in scope_payloads:
                if not isinstance(scope_payload, dict) or not isinstance(scope_payload.get("histories"), dict):
                    continue
                for slot, history in scope_payload["histories"].items():
                    if isinstance(history, dict):
                        payload[self._build_history_cache_key(
                            scope_payload.get("system_id"), scope_payload.get("enclosure_id"), int(slot)
                        )] = history
            return payload
        payload: dict[str, dict[str, Any]] = {}
        for snapshot in snapshots_by_enclosure.values():
            payload.update(
                await self._collect_slot_histories(
                    snapshot,
                    history_window_hours=history_window_hours,
                    _dump_cache=_dump_cache,
                )
            )
        return payload

    async def _collect_storage_view_histories(
        self,
        snapshot: InventorySnapshot,
        storage_view_runtime: StorageViewRuntimePayload,
        *,
        history_window_hours: int | None,
        _dump_cache: _ModelDumpCache | None = None,
    ) -> dict[str, dict[str, Any]]:
        if not self.history_backend.configured:
            return {}

        system_id = snapshot.selected_system_id
        cache_key_basis = {
            "system_id": system_id,
            "window": history_window_hours if history_window_hours is not None else "all",
            "storage_view_runtime": self._dump_model_cached(storage_view_runtime, _dump_cache),
        }
        history_cache_key = "storage-views|" + hashlib.sha1(
            json.dumps(cache_key_basis, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        cached_history = self._get_cached_value(self._history_cache, history_cache_key)
        if cached_history is not None:
            add_perf_metadata(
                snapshot_export_storage_view_history_cache="hit",
                snapshot_export_history_cache_entries=len(self._history_cache),
            )
            return cached_history

        add_perf_metadata(
            snapshot_export_storage_view_history_cache="miss",
            snapshot_export_history_cache_entries=len(self._history_cache),
        )
        get_status = getattr(self.history_backend, "get_status", None)
        if callable(get_status):
            status = await get_status()
            if not status.get("available"):
                detail = status.get("detail") or "History backend is unavailable."
                payload: dict[str, dict[str, Any]] = {}
                for runtime_view in storage_view_runtime.views:
                    for runtime_slot in runtime_view.slots:
                        history_slot, history_enclosure_id = self._storage_view_history_target(
                            runtime_view,
                            runtime_slot,
                            fallback_enclosure_id=snapshot.selected_enclosure_id,
                        )
                        payload[self._build_history_cache_key(system_id, history_enclosure_id, history_slot)] = (
                            self._build_unavailable_history_payload(
                                slot=history_slot,
                                system_id=system_id,
                                enclosure_id=history_enclosure_id,
                                detail=detail,
                            )
                        )
                return payload

        payload: dict[str, dict[str, Any]] = {}
        all_slots_by_enclosure: dict[str | None, set[int]] = {}
        all_display_targets: dict[tuple[str | None, int], list[int]] = {}
        for runtime_view in storage_view_runtime.views:
            for runtime_slot in runtime_view.slots:
                history_slot, history_enclosure_id = self._storage_view_history_target(
                    runtime_view,
                    runtime_slot,
                    fallback_enclosure_id=snapshot.selected_enclosure_id,
                )
                all_slots_by_enclosure.setdefault(history_enclosure_id, set()).add(history_slot)
                all_display_targets.setdefault((history_enclosure_id, history_slot), []).append(runtime_slot.slot_index)
        if hasattr(self.history_backend, "get_scopes_history") and all_slots_by_enclosure:
            window_hours = history_window_hours if isinstance(history_window_hours, int) else 8760
            window_hours = max(1, min(8760, window_hours))
            scope_payloads = await self._get_batched_scopes_history(
                scopes=[
                    {
                        "system_id": system_id or "",
                        "enclosure_id": history_enclosure_id,
                        "slots": sorted(history_slots),
                    }
                    for history_enclosure_id, history_slots in all_slots_by_enclosure.items()
                ],
                window_hours=window_hours,
                metrics=[
                    "temperature_c", "bytes_read", "bytes_written",
                    "annualized_bytes_read", "annualized_bytes_written", "power_on_hours",
                ],
                event_limit=11,
                metric_limit=15,
            )
            for scope_payload in scope_payloads:
                if not isinstance(scope_payload, dict) or not isinstance(scope_payload.get("histories"), dict):
                    continue
                history_enclosure_id = scope_payload.get("enclosure_id")
                for history_slot, history_payload in scope_payload["histories"].items():
                    if not isinstance(history_payload, dict):
                        continue
                    slot_number = int(history_slot)
                    for display_slot in all_display_targets.get((history_enclosure_id, slot_number), []):
                        cache_slot = display_slot if str(history_enclosure_id).startswith("storage-view:") else slot_number
                        payload[self._build_history_cache_key(system_id, history_enclosure_id, cache_slot)] = history_payload
            payload_size = await asyncio.to_thread(self._cache_value_size_bytes, payload) if self._cache_enabled() else None
            self._store_cached_value(self._history_cache, history_cache_key, payload, size_bytes=payload_size)
            return payload
        for runtime_view in storage_view_runtime.views:
            display_slot_by_target: dict[tuple[str | None, int], list[int]] = {}
            slots_by_enclosure: dict[str | None, set[int]] = {}
            for runtime_slot in runtime_view.slots:
                history_slot, history_enclosure_id = self._storage_view_history_target(
                    runtime_view,
                    runtime_slot,
                    fallback_enclosure_id=snapshot.selected_enclosure_id,
                )
                slots_by_enclosure.setdefault(history_enclosure_id, set()).add(history_slot)
                display_slot_by_target.setdefault((history_enclosure_id, history_slot), []).append(runtime_slot.slot_index)

            for history_enclosure_id, history_slots in slots_by_enclosure.items():
                scope_history = await self.history_backend.get_scope_history(
                    system_id=system_id,
                    enclosure_id=history_enclosure_id,
                    slots=sorted(history_slots),
                    window_hours=history_window_hours,
                )
                for history_slot in history_slots:
                    history_payload = scope_history.get(
                        history_slot,
                        self._build_unavailable_history_payload(
                            slot=history_slot,
                            system_id=system_id,
                            enclosure_id=history_enclosure_id,
                            detail="History backend did not return data for this storage-view slot.",
                        ),
                    )
                    for display_slot in display_slot_by_target.get((history_enclosure_id, history_slot), []):
                        cache_slot = display_slot if history_enclosure_id == f"storage-view:{runtime_view.id}" else history_slot
                        payload[self._build_history_cache_key(system_id, history_enclosure_id, cache_slot)] = history_payload

        payload_size = await asyncio.to_thread(self._cache_value_size_bytes, payload) if self._cache_enabled() else None
        self._store_cached_value(self._history_cache, history_cache_key, payload, size_bytes=payload_size)
        add_perf_metadata(snapshot_export_history_cache_entries=len(self._history_cache))
        return payload

    async def _get_batched_scopes_history(
        self,
        *,
        scopes: list[dict[str, Any]],
        window_hours: int,
        metrics: list[str],
        event_limit: int,
        metric_limit: int,
    ) -> list[dict[str, Any]]:
        scope_payloads: list[dict[str, Any]] = []
        for batch in self._history_scope_batches(
            scopes=scopes,
            window_hours=window_hours,
            metrics=metrics,
            event_limit=event_limit,
            metric_limit=metric_limit,
        ):
            response = await self.history_backend.get_scopes_history(
                scopes=batch,
                since=self._history_since_for_window(window_hours),
                metrics=metrics,
                event_limit=event_limit,
                metric_limit=metric_limit,
            )
            response_scopes = response.get("scopes", [])
            if isinstance(response_scopes, list):
                scope_payloads.extend(
                    scope_payload
                    for scope_payload in response_scopes
                    if isinstance(scope_payload, dict)
                )
        return scope_payloads

    @staticmethod
    def _history_scope_batches(
        *,
        scopes: list[dict[str, Any]],
        window_hours: int,
        metrics: list[str],
        event_limit: int,
        metric_limit: int,
    ) -> list[list[dict[str, Any]]]:
        batches: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        seen_scope_identities: set[tuple[str, str | None]] = set()

        def validate(candidate: list[dict[str, Any]]) -> None:
            plan = build_history_read_plan(
                scopes=candidate,
                metrics=metrics,
                since=SnapshotExportService._history_since_for_window(window_hours),
                event_limit=event_limit,
                metric_limit=metric_limit,
            )
            document = {
                "scopes": [
                    {
                        "system_id": scope.system_id,
                        "enclosure_id": scope.enclosure_id,
                        "slots": list(scope.slots),
                    }
                    for scope in plan.scopes
                ],
                "metrics": list(plan.metrics),
                "since": plan.since,
                "event_limit": plan.event_limit,
                "metric_limit": plan.metric_limit,
            }
            request_bytes = len(json.dumps(document, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
            if request_bytes > MAX_REQUEST_BYTES:
                raise HistoryBudgetExceeded("request_bytes", request_bytes, MAX_REQUEST_BYTES)

        for source_scope in scopes:
            source_slots = source_scope.get("slots")
            if not isinstance(source_slots, list) or not source_slots:
                validate([source_scope])
                raise AssertionError("History scope validation unexpectedly accepted missing slots.")

            identity_plan = build_history_read_plan(
                scopes=[{**source_scope, "slots": [source_slots[0]]}],
                metrics=metrics,
                since=SnapshotExportService._history_since_for_window(window_hours),
                event_limit=event_limit,
                metric_limit=metric_limit,
            )
            identity_scope = identity_plan.scopes[0]
            identity = (identity_scope.system_id, identity_scope.enclosure_id)
            if identity in seen_scope_identities:
                raise HistoryRequestShapeError("Duplicate history scope identities are not allowed.")
            seen_scope_identities.add(identity)

            for slot in source_slots:
                candidate = [
                    {**scope, "slots": list(scope["slots"])}
                    for scope in current
                ]
                if candidate and candidate[-1]["system_id"] == source_scope["system_id"] and candidate[-1].get(
                    "enclosure_id"
                ) == source_scope.get("enclosure_id"):
                    candidate[-1]["slots"].append(slot)
                else:
                    candidate.append({**source_scope, "slots": [slot]})
                try:
                    validate(candidate)
                except HistoryBudgetExceeded:
                    if not current:
                        raise
                    batches.append(current)
                    current = [{**source_scope, "slots": [slot]}]
                    validate(current)
                else:
                    current = candidate

        if current:
            batches.append(current)
        return batches

    @staticmethod
    def _history_since_for_window(window_hours: int) -> str:
        return (datetime.now(timezone.utc) - timedelta(hours=window_hours)).isoformat()

    @staticmethod
    def _storage_view_history_target(runtime_view: Any, runtime_slot: Any, *, fallback_enclosure_id: str | None) -> tuple[int, str | None]:
        enclosure_id = runtime_view.backing_enclosure_id or fallback_enclosure_id
        # A bay number only names a disk inside its own enclosure; a candidate
        # from another enclosure keys the view's own history scope instead.
        if runtime_slot.snapshot_slot is not None and runtime_slot.snapshot_enclosure_id in {None, enclosure_id}:
            return int(runtime_slot.snapshot_slot), enclosure_id
        return int(runtime_slot.slot_index), f"storage-view:{runtime_view.id}"

    @staticmethod
    def _build_unavailable_history_payload(
        *,
        slot: int,
        system_id: str | None,
        enclosure_id: str | None,
        detail: str,
    ) -> dict[str, Any]:
        return {
            "configured": True,
            "available": False,
            "detail": detail,
            "slot": slot,
            "system_id": system_id,
            "enclosure_id": enclosure_id,
            "metrics": {},
            "events": [],
            "sample_counts": {},
            "latest_values": {},
        }

    async def _build_zip_archive_cached(
        self,
        rendered: RenderedSnapshotExport,
        html_content: bytes,
    ) -> bytes:
        cache_key = f"{rendered.cache_key}|zip"
        cached_zip = self._get_cached_value(self._zip_cache, cache_key)
        if cached_zip is not None:
            add_perf_metadata(
                snapshot_export_zip_cache="hit",
                snapshot_export_zip_cache_entries=len(self._zip_cache),
            )
            return cached_zip

        work_key = f"zip:{cache_key}"
        if self._work_coordinator.has_pending(work_key):
            self._observe_cache_request(self._zip_cache, "pending-hit")
            add_perf_metadata(
                snapshot_export_zip_cache="pending-hit",
                snapshot_export_zip_cache_entries=len(self._zip_cache),
            )
        else:
            add_perf_metadata(
                snapshot_export_zip_cache="miss",
                snapshot_export_zip_cache_entries=len(self._zip_cache),
            )
        return await self._work_coordinator.run(
            key=work_key,
            retained_bytes=len(html_content),
            work=lambda: self._build_and_cache_zip_archive(
                cache_key,
                rendered.filename,
                html_content,
            ),
        )

    async def _build_and_cache_zip_archive(
        self,
        cache_key: str,
        html_filename: str,
        html_content: bytes,
    ) -> bytes:
        zip_bytes = await asyncio.to_thread(
            self._build_zip_archive,
            html_filename,
            html_content,
        )
        cached_zip = self._get_cached_value(self._zip_cache, cache_key)
        if cached_zip is not None:
            return cached_zip
        self._store_cached_value(self._zip_cache, cache_key, zip_bytes)
        add_perf_metadata(snapshot_export_zip_cache_entries=len(self._zip_cache))
        return zip_bytes

    def _cache_enabled(self) -> bool:
        return (
            self.settings.app.export_cache_ttl_seconds > 0
            and self.settings.app.export_cache_max_entries > 0
            and self.settings.app.export_cache_max_bytes > 0
        )

    def _named_caches(self) -> tuple[tuple[str, OrderedDict[str, SnapshotExportCacheEntry]], ...]:
        return (
            ("history", self._history_cache),
            ("render", self._render_cache),
            ("zip", self._zip_cache),
        )

    def _cache_name(self, cache: OrderedDict[str, SnapshotExportCacheEntry]) -> str:
        for cache_name, candidate in self._named_caches():
            if cache is candidate:
                return cache_name
        raise ValueError("Unknown snapshot-export cache")

    @staticmethod
    def _compact_json_size_bytes(value: Any) -> int:
        return len(
            json.dumps(
                value,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                default=str,
            ).encode("utf-8")
        )

    @classmethod
    def _render_work_retained_bytes(
        cls,
        *,
        snapshot: InventorySnapshot,
        smart_summary_cache: dict[str, dict[str, Any]] | None,
        live_enclosure_snapshots: dict[str, InventorySnapshot] | None,
        live_enclosure_smart_summary_cache: dict[str, dict[str, dict[str, Any]]] | None,
        storage_view_runtime: StorageViewRuntimePayload | None,
        storage_view_smart_summary_cache: dict[str, dict[str, dict[str, Any]]] | None,
        configured_hostnames: list[str] | None,
        _dump_cache: _ModelDumpCache | None = None,
    ) -> int:
        retained_bytes = cls._compact_json_size_bytes(cls._dump_model_cached(snapshot, _dump_cache))
        retained_bytes += cls._compact_json_size_bytes(smart_summary_cache or {})
        for candidate in (live_enclosure_snapshots or {}).values():
            retained_bytes += cls._compact_json_size_bytes(cls._dump_model_cached(candidate, _dump_cache))
        retained_bytes += cls._compact_json_size_bytes(live_enclosure_smart_summary_cache or {})
        if storage_view_runtime is not None:
            retained_bytes += cls._compact_json_size_bytes(cls._dump_model_cached(storage_view_runtime, _dump_cache))
        retained_bytes += cls._compact_json_size_bytes(storage_view_smart_summary_cache or {})
        retained_bytes += cls._compact_json_size_bytes(configured_hostnames or [])
        return retained_bytes

    @staticmethod
    def _validate_configured_hostnames(configured_hostnames: list[str] | None) -> None:
        if configured_hostnames is None:
            return
        if type(configured_hostnames) is not list or len(configured_hostnames) > EXPORT_MAX_CONFIGURED_HOSTNAMES:
            raise SnapshotExportBusyError()
        if any(
            type(hostname) is not str or len(hostname) > EXPORT_MAX_CONFIGURED_HOSTNAME_CHARS
            for hostname in configured_hostnames
        ):
            raise SnapshotExportBusyError()

    def _build_render_work_key(
        self,
        *,
        snapshot: InventorySnapshot,
        smart_summary_cache: dict[str, dict[str, Any]] | None,
        live_enclosure_snapshots: dict[str, InventorySnapshot] | None,
        live_enclosure_smart_summary_cache: dict[str, dict[str, dict[str, Any]]] | None,
        storage_view_runtime: StorageViewRuntimePayload | None,
        storage_view_smart_summary_cache: dict[str, dict[str, dict[str, Any]]] | None,
        sas_fabric: SasFabricSnapshot | None,
        selected_slot: int | None,
        selected_storage_view_id: str | None,
        history_window_hours: int | None,
        history_panel_open: bool,
        io_chart_mode: str,
        redact_sensitive: bool,
        configured_hostnames: list[str] | None,
        generated_at: datetime | None,
        identifier_policy_label: str | None,
        identifier_policy_note: str | None,
        _dump_cache: _ModelDumpCache | None = None,
    ) -> str:
        self._validate_configured_hostnames(configured_hostnames)
        normalized_storage_view_id, normalized_slot = self._normalize_initial_selection(
            snapshot,
            storage_view_runtime,
            selected_storage_view_id,
            selected_slot,
        )
        normalized_live_snapshots = self._normalize_live_enclosure_snapshots(
            snapshot,
            live_enclosure_snapshots,
        )
        normalized_live_smart = self._normalize_live_enclosure_smart_summary_cache(
            snapshot=snapshot,
            smart_summary_cache=smart_summary_cache,
            live_enclosure_snapshots=normalized_live_snapshots,
            live_enclosure_smart_summary_cache=live_enclosure_smart_summary_cache,
        )
        return self._build_render_cache_key(
            snapshot=snapshot,
            smart_summary_cache=smart_summary_cache,
            live_enclosure_snapshots=normalized_live_snapshots,
            live_enclosure_smart_summary_cache=normalized_live_smart,
            storage_view_runtime=storage_view_runtime,
            storage_view_smart_summary_cache=storage_view_smart_summary_cache,
            sas_fabric=sas_fabric,
            selected_slot=normalized_slot,
            selected_storage_view_id=normalized_storage_view_id,
            history_window_hours=self._normalize_history_window_hours(history_window_hours),
            history_panel_open=history_panel_open,
            io_chart_mode="average" if io_chart_mode == "average" else "total",
            redact_sensitive=redact_sensitive,
            configured_hostnames=configured_hostnames,
            generated_at=generated_at,
            identifier_policy_label=identifier_policy_label,
            identifier_policy_note=identifier_policy_note,
            _dump_cache=_dump_cache,
        )

    @classmethod
    def _cache_value_size_bytes(cls, value: Any) -> int:
        if isinstance(value, bytes):
            return len(value)
        if isinstance(value, (bytearray, memoryview)):
            return len(value)
        if isinstance(value, str):
            return len(value.encode("utf-8"))
        if isinstance(value, RenderedSnapshotExport):
            return sum(
                (
                    value.size_bytes,
                    len(value.cache_key.encode("utf-8")),
                    len(value.filename.encode("utf-8")),
                    cls._compact_json_size_bytes(value.snapshot.model_dump(mode="json")),
                    cls._compact_json_size_bytes(value.history_cache),
                    cls._compact_json_size_bytes(value.smart_summary_cache),
                    cls._compact_json_size_bytes(value.export_meta),
                    cls._compact_json_size_bytes(value.history_summary),
                )
            )
        return cls._compact_json_size_bytes(value)

    def _cache_total_size_bytes(self) -> int:
        return sum(
            entry.size_bytes
            for _cache_name, cache in self._named_caches()
            for entry in cache.values()
        )

    @staticmethod
    def _cache_size_bytes(cache: OrderedDict[str, SnapshotExportCacheEntry]) -> int:
        return sum(entry.size_bytes for entry in cache.values())

    def _observe_cache_states(self) -> None:
        metadata: dict[str, int] = {
            "snapshot_export_cache_total_bytes": self._cache_total_size_bytes(),
        }
        for cache_name, cache in self._named_caches():
            size_bytes = self._cache_size_bytes(cache)
            observe_snapshot_export_cache_size(
                service_name=self.metrics_service_name,
                cache_name=cache_name,
                entries=len(cache),
                size_bytes=size_bytes,
            )
            metadata[f"snapshot_export_{cache_name}_cache_entries"] = len(cache)
            metadata[f"snapshot_export_{cache_name}_cache_bytes"] = size_bytes
        add_perf_metadata(**metadata)

    def _observe_cache_request(
        self,
        cache: OrderedDict[str, SnapshotExportCacheEntry],
        cache_state: str,
    ) -> None:
        observe_snapshot_export_cache_request(
            service_name=self.metrics_service_name,
            cache_name=self._cache_name(cache),
            cache_state=cache_state,
        )

    def _observe_cache_eviction(
        self,
        cache: OrderedDict[str, SnapshotExportCacheEntry],
        reason: str,
    ) -> None:
        observe_snapshot_export_cache_eviction(
            service_name=self.metrics_service_name,
            cache_name=self._cache_name(cache),
            reason=reason,
        )

    def _observe_cache_rejection(
        self,
        cache: OrderedDict[str, SnapshotExportCacheEntry],
        reason: str,
    ) -> None:
        observe_snapshot_export_cache_rejection(
            service_name=self.metrics_service_name,
            cache_name=self._cache_name(cache),
            reason=reason,
        )

    def _clear_all_caches(self) -> None:
        for _cache_name, cache in self._named_caches():
            cache.clear()

    def _get_cached_value(
        self,
        cache: OrderedDict[str, SnapshotExportCacheEntry],
        cache_key: str,
    ) -> Any | None:
        if not self._cache_enabled():
            self._clear_all_caches()
            self._observe_cache_request(cache, "disabled")
            self._observe_cache_states()
            return None
        self._evict_all_stale_cache_entries()
        entry = cache.get(cache_key)
        if entry is None:
            self._observe_cache_request(cache, "miss")
            self._observe_cache_states()
            return None
        entry.last_access_sequence = _next_export_cache_access_sequence()
        cache.move_to_end(cache_key)
        self._observe_cache_request(cache, "hit")
        self._observe_cache_states()
        return entry.value

    def _store_cached_value(
        self,
        cache: OrderedDict[str, SnapshotExportCacheEntry],
        cache_key: str,
        value: Any,
        *,
        size_bytes: int | None = None,
    ) -> bool:
        if not self._cache_enabled():
            self._clear_all_caches()
            self._observe_cache_states()
            return False
        self._evict_all_stale_cache_entries()
        if size_bytes is None:
            size_bytes = self._cache_value_size_bytes(value)
        if size_bytes > self.settings.app.export_cache_max_bytes:
            self._observe_cache_rejection(cache, "oversized")
            self._observe_cache_states()
            return False
        cache.pop(cache_key, None)
        cache[cache_key] = SnapshotExportCacheEntry(
            stored_at_monotonic=time.monotonic(),
            last_access_sequence=_next_export_cache_access_sequence(),
            size_bytes=size_bytes,
            value=value,
        )
        cache.move_to_end(cache_key)
        while len(cache) > self.settings.app.export_cache_max_entries:
            cache.popitem(last=False)
            self._observe_cache_eviction(cache, "entries")
        self._evict_to_shared_byte_budget()
        self._observe_cache_states()
        return cache_key in cache

    def _evict_to_shared_byte_budget(self) -> None:
        max_bytes = self.settings.app.export_cache_max_bytes
        while self._cache_total_size_bytes() > max_bytes:
            candidates = [
                (entry.last_access_sequence, cache_name, cache_key, cache)
                for cache_name, cache in self._named_caches()
                for cache_key, entry in cache.items()
            ]
            if not candidates:
                return
            _sequence, _cache_name, cache_key, cache = min(
                candidates,
                key=lambda candidate: (candidate[0], candidate[1], candidate[2]),
            )
            cache.pop(cache_key, None)
            self._observe_cache_eviction(cache, "bytes")

    def _evict_all_stale_cache_entries(self) -> None:
        now = time.monotonic()
        for _cache_name, cache in self._named_caches():
            self._evict_stale_cache_entries(cache, now=now)

    def _evict_stale_cache_entries(
        self,
        cache: OrderedDict[str, SnapshotExportCacheEntry],
        *,
        now: float | None = None,
    ) -> None:
        if not self._cache_enabled():
            self._clear_all_caches()
            return
        ttl_seconds = self.settings.app.export_cache_ttl_seconds
        observed_at = time.monotonic() if now is None else now
        stale_keys = [
            key
            for key, entry in cache.items()
            if observed_at - entry.stored_at_monotonic > ttl_seconds
        ]
        for key in stale_keys:
            cache.pop(key, None)
            self._observe_cache_eviction(cache, "ttl")

    @classmethod
    def _build_snapshot_signature(
        cls,
        snapshot: InventorySnapshot,
        _dump_cache: _ModelDumpCache | None = None,
    ) -> str:
        if _dump_cache is not None:
            full_payload = cls._dump_model_cached(snapshot, _dump_cache)
            payload = {
                key: value
                for key, value in full_payload.items()
                if key not in ("generated_at", "last_updated")
            }
        else:
            payload = snapshot.model_dump(
                mode="json",
                exclude={"generated_at", "last_updated"},
            )
        rendered = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha1(rendered.encode("utf-8")).hexdigest()

    @staticmethod
    def _normalize_live_enclosure_snapshots(
        snapshot: InventorySnapshot,
        live_enclosure_snapshots: dict[str, InventorySnapshot] | None,
    ) -> dict[str, InventorySnapshot]:
        if not live_enclosure_snapshots:
            return {}
        normalized: dict[str, InventorySnapshot] = {}
        primary_enclosure_id = snapshot.selected_enclosure_id
        if primary_enclosure_id:
            normalized[primary_enclosure_id] = snapshot
        for enclosure_id, live_snapshot in live_enclosure_snapshots.items():
            resolved_enclosure_id = live_snapshot.selected_enclosure_id or str(enclosure_id)
            if resolved_enclosure_id:
                normalized[resolved_enclosure_id] = live_snapshot
        return normalized

    @staticmethod
    def _normalize_live_enclosure_smart_summary_cache(
        *,
        snapshot: InventorySnapshot,
        smart_summary_cache: dict[str, dict[str, Any]] | None,
        live_enclosure_snapshots: dict[str, InventorySnapshot],
        live_enclosure_smart_summary_cache: dict[str, dict[str, dict[str, Any]]] | None,
    ) -> dict[str, dict[str, dict[str, Any]]]:
        if not live_enclosure_snapshots:
            return {}
        normalized: dict[str, dict[str, dict[str, Any]]] = {}
        primary_enclosure_id = snapshot.selected_enclosure_id
        if primary_enclosure_id:
            normalized[primary_enclosure_id] = {
                str(slot_number): summary
                for slot_number, summary in (smart_summary_cache or {}).items()
            }
        for enclosure_id, slot_cache in (live_enclosure_smart_summary_cache or {}).items():
            normalized[str(enclosure_id)] = {
                str(slot_number): summary
                for slot_number, summary in slot_cache.items()
            }
        for enclosure_id in live_enclosure_snapshots:
            normalized.setdefault(enclosure_id, {})
        return normalized

    @classmethod
    def _live_enclosure_snapshots_fingerprint(
        cls,
        live_enclosure_snapshots: dict[str, InventorySnapshot] | None,
        _dump_cache: _ModelDumpCache | None = None,
    ) -> str:
        normalized_snapshots = {
            str(enclosure_id): cls._build_snapshot_signature(snapshot, _dump_cache)
            for enclosure_id, snapshot in (live_enclosure_snapshots or {}).items()
        }
        rendered = json.dumps(normalized_snapshots, sort_keys=True, separators=(",", ":"))
        return hashlib.sha1(rendered.encode("utf-8")).hexdigest()

    @staticmethod
    def _smart_summary_cache_fingerprint(smart_summary_cache: dict[str, dict[str, Any]] | None) -> str:
        normalized_cache = {
            str(slot): summary
            for slot, summary in (smart_summary_cache or {}).items()
        }
        rendered = json.dumps(normalized_cache, sort_keys=True, separators=(",", ":"))
        return hashlib.sha1(rendered.encode("utf-8")).hexdigest()

    @classmethod
    def _storage_view_runtime_fingerprint(
        cls,
        storage_view_runtime: StorageViewRuntimePayload | None,
        _dump_cache: _ModelDumpCache | None = None,
    ) -> str:
        payload = cls._dump_model_cached(storage_view_runtime, _dump_cache) if storage_view_runtime is not None else {}
        rendered = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha1(rendered.encode("utf-8")).hexdigest()

    @staticmethod
    def _storage_view_smart_summary_cache_fingerprint(
        storage_view_smart_summary_cache: dict[str, dict[str, dict[str, Any]]] | None,
    ) -> str:
        normalized_cache = {
            str(view_id): {str(slot): summary for slot, summary in slot_cache.items()}
            for view_id, slot_cache in (storage_view_smart_summary_cache or {}).items()
        }
        rendered = json.dumps(normalized_cache, sort_keys=True, separators=(",", ":"))
        return hashlib.sha1(rendered.encode("utf-8")).hexdigest()

    @staticmethod
    def _configured_hostname_fingerprint(configured_hostnames: list[str] | None) -> str:
        hostnames = sorted(hostname.casefold() for hostname in (configured_hostnames or []))
        rendered = json.dumps(hostnames, separators=(",", ":"))
        return hashlib.sha1(rendered.encode("utf-8")).hexdigest()

    @classmethod
    def _build_render_source_signature(
        cls,
        snapshot: InventorySnapshot,
        configured_hostnames: list[str] | None,
        _dump_cache: _ModelDumpCache | None = None,
    ) -> str:
        payload = (
            f"{cls._build_snapshot_signature(snapshot, _dump_cache)}|"
            f"{cls._configured_hostname_fingerprint(configured_hostnames)}"
        )
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()

    def _build_render_cache_key(
        self,
        *,
        snapshot: InventorySnapshot,
        smart_summary_cache: dict[str, dict[str, Any]] | None,
        live_enclosure_snapshots: dict[str, InventorySnapshot] | None,
        live_enclosure_smart_summary_cache: dict[str, dict[str, dict[str, Any]]] | None,
        storage_view_runtime: StorageViewRuntimePayload | None,
        storage_view_smart_summary_cache: dict[str, dict[str, dict[str, Any]]] | None,
        sas_fabric: SasFabricSnapshot | None,
        selected_slot: int | None,
        selected_storage_view_id: str | None,
        history_window_hours: int | None,
        history_panel_open: bool,
        io_chart_mode: str,
        redact_sensitive: bool,
        configured_hostnames: list[str] | None,
        generated_at: datetime | None,
        identifier_policy_label: str | None,
        identifier_policy_note: str | None,
        _dump_cache: _ModelDumpCache | None = None,
    ) -> str:
        return "|".join(
            [
                "render",
                f"images={'all' if self._embed_all_images else 'selected'}",
                hashlib.sha256(self._demo_systems_json.encode()).hexdigest() if self._demo_systems_json else "",
                self._build_render_source_signature(snapshot, configured_hostnames, _dump_cache),
                f"smart={self._smart_summary_cache_fingerprint(smart_summary_cache)}",
                f"live={self._live_enclosure_snapshots_fingerprint(live_enclosure_snapshots, _dump_cache)}",
                f"livesmart={self._storage_view_smart_summary_cache_fingerprint(live_enclosure_smart_summary_cache)}",
                f"views={self._storage_view_runtime_fingerprint(storage_view_runtime, _dump_cache)}",
                f"viewsmart={self._storage_view_smart_summary_cache_fingerprint(storage_view_smart_summary_cache)}",
                f"fabric={self._sas_fabric_fingerprint(sas_fabric, _dump_cache)}",
                f"slot={selected_slot if selected_slot is not None else 'none'}",
                f"selected-view={selected_storage_view_id or 'none'}",
                f"window={history_window_hours if history_window_hours is not None else 'all'}",
                f"panel={'open' if history_panel_open else 'closed'}",
                f"io={io_chart_mode}",
                f"redact={'partial' if redact_sensitive else 'none'}",
                f"generated={generated_at.isoformat() if generated_at is not None else 'auto'}",
                f"id-label={identifier_policy_label or ''}",
                f"id-note={identifier_policy_note or ''}",
            ]
        )

    @classmethod
    def _sas_fabric_fingerprint(
        cls,
        sas_fabric: SasFabricSnapshot | None,
        _dump_cache: _ModelDumpCache | None = None,
    ) -> str:
        if sas_fabric is None:
            return "none"
        return hashlib.sha256(
            json.dumps(cls._dump_model_cached(sas_fabric, _dump_cache), sort_keys=True).encode("utf-8")
        ).hexdigest()

    def _build_history_snapshot_cache_key(
        self,
        snapshot: InventorySnapshot,
        *,
        history_window_hours: int | None,
        _dump_cache: _ModelDumpCache | None = None,
    ) -> str:
        window = history_window_hours if history_window_hours is not None else "all"
        return f"history|window={window}|{self._build_snapshot_signature(snapshot, _dump_cache)}"

    def _inline_static_assets(
        self,
        request: Request,
        html: str,
        image_assets: Iterable[str] | None = None,
    ) -> str:
        """Embed the stylesheet, the script, and the card photos named by ``image_assets``.

        ``None`` embeds every known photo; renders pass the set the export can draw.
        """
        inline_css = self._static_text("style.css")
        inline_js = self._static_text("app.js")
        stylesheet_href = f"{request.url_for('static', path='style.css')}?v={__version__}"
        script_src = f"{request.url_for('static', path='app.js')}?v={__version__}"

        html = self._replace_once(
            html,
            f'<link rel="stylesheet" href="{stylesheet_href}">',
            f"<style>\n{inline_css}\n</style>",
        )
        # Preserve the base template's load order in an offline copy.
        for name in ("app_smart_formatters.js", "app_storage_view_tiles.js"):
            src = f"{request.url_for('static', path=name)}?v={__version__}"
            html = self._replace_once(
                html,
                f'<script src="{src}" defer></script>',
                f'<script data-inline-source="{name}">\n{self._static_text(name)}\n</script>',
            )
        html = self._replace_once(
            html,
            f'<script src="{script_src}" defer></script>',
            f"<script>\n{inline_js}\n</script>",
        )
        html = self._inline_static_image_assets(html, image_assets)
        return html

    def _static_text(self, name: str) -> str:
        text = self._static_text_cache.get(name)
        if text is None:
            text = (STATIC_DIR / name).read_text(encoding="utf-8")
            self._static_text_cache[name] = text
        return text

    def _image_data_url(self, relative_path: str) -> str:
        data_url = self._image_data_url_cache.get(relative_path)
        if data_url is None:
            encoded = base64.b64encode((STATIC_DIR / relative_path).read_bytes()).decode("ascii")
            data_url = f"data:{OFFLINE_IMAGE_ASSETS[relative_path]};base64,{encoded}"
            self._image_data_url_cache[relative_path] = data_url
        return data_url

    def _inline_static_image_assets(self, html: str, image_assets: Iterable[str] | None = None) -> str:
        for relative_path in OFFLINE_IMAGE_ASSETS if image_assets is None else image_assets:
            data_url = self._image_data_url(relative_path)
            html = html.replace(f'"/static/{relative_path}"', f'"{data_url}"')
            html = html.replace(f"'/static/{relative_path}'", f"'{data_url}'")
        return html

    @staticmethod
    def _build_zip_archive(html_filename: str, html_content: bytes) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            archive.writestr(html_filename, html_content)
        return buffer.getvalue()

    @classmethod
    def _rekey_history_cache(cls, history_cache: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        rekeyed, _ = cls._rekey_history_cache_with_timestamps(history_cache, None)
        return rekeyed

    @classmethod
    def _rekey_history_cache_with_timestamps(
        cls,
        history_cache: dict[str, dict[str, Any]],
        sample_timestamps_by_key: dict[str, dict[str, list[datetime]]] | None,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, list[datetime]]]]:
        rekeyed: dict[str, dict[str, Any]] = {}
        rekeyed_timestamps: dict[str, dict[str, list[datetime]]] = {}
        for original_key, payload in history_cache.items():
            slot_number = payload.get("slot")
            cache_key = (
                cls._build_history_cache_key(payload.get("system_id"), payload.get("enclosure_id"), slot_number)
                if isinstance(slot_number, int)
                else original_key
            )
            rekeyed[cache_key] = payload
            if sample_timestamps_by_key is not None and original_key in sample_timestamps_by_key:
                rekeyed_timestamps[cache_key] = sample_timestamps_by_key[original_key]
        return rekeyed, rekeyed_timestamps

    def _determine_auto_packaging(self, html_size_bytes: int, zip_size_bytes: int) -> str:
        if html_size_bytes <= self.size_limit_bytes:
            return "html"
        if zip_size_bytes <= self.size_limit_bytes:
            return "zip"
        return "oversize"

    @staticmethod
    def _size_for_packaging(packaging: str, html_size_bytes: int, zip_size_bytes: int) -> int | None:
        if packaging == "html":
            return html_size_bytes
        if packaging == "zip":
            return zip_size_bytes
        return None

    @staticmethod
    def _determine_estimated_packaging(
        *,
        requested_packaging: str,
        auto_packaging: str,
        allow_oversize: bool,
    ) -> str | None:
        if requested_packaging == "html":
            return "html"
        if requested_packaging == "zip":
            return "zip"
        if auto_packaging in {"html", "zip"}:
            return auto_packaging
        if allow_oversize:
            return "zip"
        return None

    @staticmethod
    def _replace_once(content: str, needle: str, replacement: str) -> str:
        if needle not in content:
            fallback = needle.replace("http://testserver", "")
            if fallback in content:
                return content.replace(fallback, replacement, 1)
            raise RuntimeError(f"Unable to inline expected asset tag: {needle}")
        return content.replace(needle, replacement, 1)

    @staticmethod
    def _normalize_packaging(packaging: str | None) -> str:
        return "zip" if packaging == "zip" else "html" if packaging == "html" else "auto"

    @classmethod
    def _normalize_initial_selection(
        cls,
        snapshot: InventorySnapshot,
        storage_view_runtime: StorageViewRuntimePayload | None,
        selected_storage_view_id: str | None,
        selected_slot: int | None,
    ) -> tuple[str | None, int | None]:
        if selected_storage_view_id:
            selected_view = next(
                (
                    view
                    for view in (storage_view_runtime.views if storage_view_runtime is not None else [])
                    if view.id == selected_storage_view_id
                ),
                None,
            )
            if selected_view is None:
                return None, None
            valid_slots = {slot.slot_index for slot in selected_view.slots}
            normalized_slot = selected_slot if selected_slot in valid_slots else None
            return selected_view.id, normalized_slot
        return None, cls._normalize_selected_slot(snapshot, selected_slot)

    @staticmethod
    def _normalize_selected_slot(snapshot: InventorySnapshot, selected_slot: int | None) -> int | None:
        if selected_slot is None:
            return None
        valid_slots = {slot.slot for slot in snapshot.slots}
        return selected_slot if selected_slot in valid_slots else None

    @staticmethod
    def _normalize_history_window_hours(history_window_hours: int | None) -> int:
        if history_window_hours is None:
            return 24 * 365
        try:
            numeric_value = int(history_window_hours)
        except (TypeError, ValueError):
            return 24
        return max(1, min(numeric_value, 24 * 365))

    @staticmethod
    def _build_history_cache_key(system_id: str | None, enclosure_id: str | None, slot_number: int) -> str:
        system_part = system_id or "system"
        enclosure_part = enclosure_id or "all-enclosures"
        return f"{system_part}|{enclosure_part}|{slot_number}"

    @staticmethod
    def _format_history_window_label(history_window_hours: int | None) -> str:
        if history_window_hours is None:
            return "All"
        if history_window_hours == 24:
            return "24h"
        if history_window_hours < 24:
            return f"{history_window_hours}h"
        if history_window_hours == 24 * 365:
            return "1y"
        if history_window_hours % 24 == 0:
            return f"{history_window_hours // 24}d"
        return f"{history_window_hours}h"

    @staticmethod
    def _build_filename(snapshot: InventorySnapshot, generated_at: datetime) -> str:
        parts = [
            "jbod-snapshot",
            snapshot.selected_system_label or snapshot.selected_system_id or "system",
            snapshot.selected_enclosure_label or snapshot.selected_enclosure_id or "enclosure",
            generated_at.strftime("%Y%m%dT%H%M%SZ"),
        ]
        normalized = [
            re.sub(r"[^a-z0-9]+", "-", part.strip().lower()).strip("-")
            for part in parts
            if part and part.strip()
        ]
        return f"{'-'.join(normalized)}.html"


def format_bytes(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    units = ["KiB", "MiB", "GiB"]
    value = float(size_bytes)
    for unit in units:
        value /= 1024.0
        if value < 1024.0 or unit == units[-1]:
            return f"{value:.1f} {unit}"
    return f"{size_bytes} B"
