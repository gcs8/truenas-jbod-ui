from __future__ import annotations

import hashlib
import heapq
import json
import os
import sqlite3
import stat
import threading
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from operator import itemgetter
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from history_service import segment_catalog
from history_service.segment_catalog import (
    MIGRATION_PENDING_MARKER,
    SEGMENT_ID_PATTERN,
    activation_pending_path,
    open_regular_file,
    path_entry_exists,
    read_descriptor,
    require_unchanged,
)
from history_service.hot_summary_counts import SUMMARY_TABLE_KEYS, HotSystemSummaryCounts, sqlite_order
from history_service.disk_history import add_previous, not_luns, own_homes
from history_service.operation_bounds import validate_store_scope_request
from history_service.metric_observations import apply_observations, has_observation_column
from history_service.segment_sealer import HISTORY_TABLE_TIMESTAMPS

MAX_SEGMENTS_PER_QUERY = 32
MAX_HISTORY_QUERY_LIMIT = 5_000
HASH_CHUNK_BYTES = 1024 * 1024


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb", buffering=0) as stream:
        while chunk := stream.read(HASH_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _reject_duplicate_catalog_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for key, value in pairs:
        if key in payload:
            raise ValueError("Segmented history catalog contains a duplicate JSON key.")
        payload[key] = value
    return payload


def _parse_catalog_timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Segmented history catalog coverage is invalid.")
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Segmented history catalog coverage is invalid.") from exc
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("Segmented history catalog coverage is invalid.")
    return timestamp


def _utc_day_start(value: str) -> str:
    return (
        _parse_catalog_timestamp(value)
        .astimezone(timezone.utc)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .isoformat()
    )


@dataclass(frozen=True)
class _CatalogSegment:
    path: Path
    size_bytes: int
    sha256: str
    coverage_start: datetime | None
    coverage_end: datetime | None


@dataclass(frozen=True)
class _AuthenticatedFileIdentity:
    device: int
    inode: int
    mode: int
    link_count: int
    owner: int
    group: int
    size_bytes: int
    modified_at_ns: int
    changed_at_ns: int


@dataclass(frozen=True)
class _VerifiedSegmentDigest:
    generation_id: str
    sha256: str
    identity: _AuthenticatedFileIdentity


class SegmentLimitError(ValueError):
    """The catalog names more segments than one query may read."""


class SegmentFileStateError(ValueError):
    """A file is of an unsupported kind or has SQLite files beside it, which says nothing about its content."""


class HistoryStorageUnavailableError(ValueError):
    """Stored history cannot be safely read, independently of request shape."""


class SegmentCatalogMissingError(HistoryStorageUnavailableError):
    """Segmented history is configured but its catalog file does not exist.

    A fresh segmented deployment is in this state until a migration or
    restore publishes the catalog. It stays a storage-unavailable error for
    every caller; only the dashboard and its overview present it as degraded
    content (#833) and /healthz as degraded (#663).
    """


_ROLLUP_COUNTER_METRICS = frozenset({"bytes_read", "bytes_written", "power_on_hours"})
LATEST_SCOPES_CTE = """
WITH latest AS (
    SELECT
        system_id, system_label, enclosure_id, enclosure_label,
        enclosure_key, last_seen_at,
        COUNT(*) OVER (PARTITION BY system_id, enclosure_key) AS tracked_slots,
        ROW_NUMBER() OVER (
            PARTITION BY system_id, enclosure_key
            ORDER BY julianday(last_seen_at) DESC, slot DESC
        ) AS row_number
    FROM slot_state_current
)
"""


def metric_sample_identity(item: dict[str, Any]) -> tuple[Any, ...]:
    """Deduplicate repeated fetches, not equal aggregate measurements."""
    if item.get("id") is not None:
        return (
            "id", item["id"], item.get("observed_at"),
            item.get("system_id"), item.get("enclosure_key"), item.get("slot"),
            item.get("metric_name"), item.get("disk_identity_key") or "",
        )
    return (
        "rollup", item.get("rollup_seconds"), item.get("bucket_start"),
        item.get("system_id"), item.get("enclosure_key"), item.get("slot"),
        item.get("metric_name"), item.get("disk_identity_key") or "",
    )


class _NewestRows:
    """The newest ``limit`` rows of each bay, whatever order the files are read in (#2043)."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._by_slot: dict[int, list[tuple[datetime, int, dict[str, Any]]]] = {}

    def rows(self, slot: int) -> list[dict[str, Any]]:
        return [row for _observed_at, _row_id, row in self._by_slot.get(slot, [])]

    def count(self, slot: int) -> int:
        return len(self._by_slot.get(slot, []))

    def oldest_observed_at(self, slot: int) -> str | None:
        kept = self._by_slot.get(slot)
        return str(kept[-1][2]["observed_at"]) if kept else None

    def wanted(self, slot: int, coverage_end: datetime | None) -> int:
        """How many rows of a file that ends at ``coverage_end`` can still be among the newest.

        A file that ends before every row kept so far can only fill the free
        places. Any other file, or one without coverage, can replace them all.
        """
        kept = self._by_slot.get(slot)
        if kept and coverage_end is not None and coverage_end < kept[-1][0]:
            return self.limit - len(kept)
        return self.limit

    def add(self, rows: Iterable[dict[str, Any]]) -> None:
        added: dict[int, list[tuple[datetime, int, dict[str, Any]]]] = {}
        for row in rows:
            added.setdefault(int(row["slot"]), []).append(
                (_parse_catalog_timestamp(row["observed_at"]), int(row["id"]), row)
            )
        for slot, entries in added.items():
            kept = [*self._by_slot.get(slot, []), *entries]
            kept.sort(key=itemgetter(0, 1), reverse=True)
            self._by_slot[slot] = kept[: self.limit]


class SegmentedHistoryReader:
    def __init__(
        self,
        *,
        hot_path: Path,
        segment_paths: Iterable[Path] = (),
        max_segments_per_query: int = MAX_SEGMENTS_PER_QUERY,
        activation_marker_path: Path | None = None,
        quiesced_hot: bool = False,
    ) -> None:
        if type(max_segments_per_query) is not int or max_segments_per_query < 1:
            raise ValueError("Segmented history query segment limit is invalid.")
        self.hot_path = self._require_regular_file(Path(hot_path), label="hot history")
        # Offline tools read a stopped service's hot database. Opening it
        # immutable never creates -wal/-shm sidecars; the in-service reader keeps
        # the default so it sees pending WAL frames.
        self.quiesced_hot = bool(quiesced_hot)
        self.segment_paths = tuple(
            self._require_regular_file(Path(path), label="history segment") for path in segment_paths
        )
        if len(self.segment_paths) > max_segments_per_query:
            raise ValueError("Segmented history query exceeds its segment limit.")
        self.max_segments_per_query = max_segments_per_query
        self.activation_marker_path = activation_marker_path
        self._catalog_segments: tuple[_CatalogSegment, ...] | None = None
        self._catalog_payload: dict[str, Any] | None = None
        self._catalog_generation_id: str | None = None
        self._verified_segment_digests: dict[tuple[str, Path], _VerifiedSegmentDigest] = {}
        self._verified_segment_digests_lock = threading.Lock()
        self._segment_system_summaries: dict[
            Path, tuple[_VerifiedSegmentDigest, tuple[tuple[str, sqlite3.Row], ...]]
        ] = {}
        # Per-table row counts of each catalogued segment, recorded while the
        # catalog's coverage is verified against every row (#1093).
        self._segment_row_counts: dict[Path, dict[str, int]] = {}

    @classmethod
    def from_catalog(
        cls,
        *,
        hot_path: Path,
        catalog_path: Path,
        max_segments_per_query: int = MAX_SEGMENTS_PER_QUERY,
        allow_pending_recovery: bool = False,
        allow_pending_activation: bool = False,
        quiesced_hot: bool = False,
    ) -> "SegmentedHistoryReader":
        try:
            return cls._from_catalog(
                hot_path=hot_path, catalog_path=catalog_path,
                max_segments_per_query=max_segments_per_query,
                allow_pending_recovery=allow_pending_recovery,
                allow_pending_activation=allow_pending_activation,
                quiesced_hot=quiesced_hot,
            )
        except (ValueError, OSError, sqlite3.Error) as exc:
            raise HistoryStorageUnavailableError(str(exc)) from exc

    @classmethod
    def load_catalog_metadata(
        cls,
        *,
        hot_path: Path,
        catalog_path: Path,
        max_segments_per_query: int = MAX_SEGMENTS_PER_QUERY,
        allow_pending_recovery: bool = False,
        allow_pending_activation: bool = False,
        enforce_segment_limit: bool = False,
    ) -> tuple[dict[str, Any], tuple[_CatalogSegment, ...], Path]:
        """Validate catalog JSON and segment file metadata without hashing or opening SQLite."""
        try:
            return cls._load_catalog_metadata(
                hot_path=hot_path,
                catalog_path=catalog_path,
                max_segments_per_query=max_segments_per_query,
                allow_pending_recovery=allow_pending_recovery,
                allow_pending_activation=allow_pending_activation,
                enforce_segment_limit=enforce_segment_limit,
            )
        except (ValueError, OSError, sqlite3.Error) as exc:
            raise HistoryStorageUnavailableError(str(exc)) from exc

    @classmethod
    def _load_catalog_metadata(
        cls,
        *,
        hot_path: Path,
        catalog_path: Path,
        max_segments_per_query: int,
        allow_pending_recovery: bool,
        allow_pending_activation: bool,
        enforce_segment_limit: bool = False,
    ) -> tuple[dict[str, Any], tuple[_CatalogSegment, ...], Path]:
        if type(max_segments_per_query) is not int or max_segments_per_query < 1:
            raise ValueError("Segmented history query segment limit is invalid.")
        cls._require_regular_file(Path(hot_path), label="hot history")
        marker_path = activation_pending_path(hot_path)
        if not allow_pending_activation and path_entry_exists(marker_path):
            raise ValueError("Segmented history activation is pending.")
        catalog_path = cls._require_regular_file(Path(catalog_path), label="segment catalog")
        if not allow_pending_recovery and path_entry_exists(catalog_path.parent / MIGRATION_PENDING_MARKER):
            raise ValueError("Segmented history migration recovery is pending.")
        invalid = "Segmented history catalog is invalid."
        try:
            # One bounded, non-blocking open, read through its descriptor: a
            # FIFO or other file swapped in after the check above is refused.
            with open_regular_file(
                catalog_path, invalid=invalid, single_link=False
            ) as (descriptor, opened):
                content = read_descriptor(
                    descriptor,
                    opened,
                    limit=segment_catalog.MAX_CATALOG_BYTES,
                    invalid=invalid,
                )
                require_unchanged(catalog_path, descriptor, opened, changed=invalid)
            catalog = json.loads(
                content.decode("utf-8"),
                object_pairs_hook=_reject_duplicate_catalog_keys,
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(invalid) from exc
        if (
            not isinstance(catalog, dict)
            or catalog.get("catalog_version") != 1
            or catalog.get("complete") is not True
            or not isinstance(catalog.get("segments"), list)
        ):
            raise ValueError("Segmented history catalog is invalid.")
        catalog_segments: list[_CatalogSegment] = []
        segment_ids: set[str] = set()
        for entry in catalog["segments"]:
            if not isinstance(entry, dict):
                raise ValueError("Segmented history catalog is invalid.")
            segment_id = entry.get("segment_id")
            file_name = entry.get("file_name")
            if (
                not isinstance(segment_id, str)
                or not SEGMENT_ID_PATTERN.fullmatch(segment_id)
                or segment_id in segment_ids
                or not isinstance(file_name, str)
                or file_name != f"{segment_id}.sqlite3"
            ):
                raise ValueError("Segmented history catalog is invalid.")
            segment_ids.add(segment_id)
            segment_path = cls._require_regular_file(catalog_path.parent / file_name, label="history segment")
            cls._require_no_sqlite_sidecars(segment_path)
            size_bytes = entry.get("size_bytes")
            sha256 = entry.get("sha256")
            if (
                type(size_bytes) is not int
                or size_bytes != segment_path.stat().st_size
                or not isinstance(sha256, str)
            ):
                raise ValueError("Segmented history catalog segment integrity check failed.")
            coverage_start_value = entry.get("coverage_start")
            coverage_end_value = entry.get("coverage_end")
            if (coverage_start_value is None) != (coverage_end_value is None):
                raise ValueError("Segmented history catalog coverage is invalid.")
            coverage_start = coverage_end = None
            if coverage_start_value is not None:
                coverage_start = _parse_catalog_timestamp(coverage_start_value)
                coverage_end = _parse_catalog_timestamp(coverage_end_value)
                if coverage_end < coverage_start:
                    raise ValueError("Segmented history catalog coverage is invalid.")
            catalog_segments.append(
                _CatalogSegment(
                    path=segment_path,
                    size_bytes=size_bytes,
                    sha256=sha256,
                    coverage_start=coverage_start,
                    coverage_end=coverage_end,
                )
            )
        if enforce_segment_limit and len(catalog_segments) > max_segments_per_query:
            raise SegmentLimitError("Segmented history query exceeds its segment limit.")
        if (
            len(catalog_segments) > max_segments_per_query
            and any(segment.coverage_start is None for segment in catalog_segments)
        ):
            raise ValueError("Segmented history catalog lacks bounded query coverage.")
        return catalog, tuple(catalog_segments), marker_path

    @classmethod
    def _from_catalog(
        cls,
        *,
        hot_path: Path,
        catalog_path: Path,
        max_segments_per_query: int,
        allow_pending_recovery: bool,
        allow_pending_activation: bool,
        quiesced_hot: bool,
    ) -> "SegmentedHistoryReader":
        catalog, catalog_segments, marker_path = cls._load_catalog_metadata(
            hot_path=hot_path,
            catalog_path=catalog_path,
            max_segments_per_query=max_segments_per_query,
            allow_pending_recovery=allow_pending_recovery,
            allow_pending_activation=allow_pending_activation,
        )
        reader = cls(
            hot_path=hot_path,
            segment_paths=(),
            max_segments_per_query=max_segments_per_query,
            activation_marker_path=None if allow_pending_activation else marker_path,
            quiesced_hot=quiesced_hot,
        )
        reader.segment_paths = tuple(segment.path for segment in catalog_segments)
        reader._catalog_segments = catalog_segments
        reader._catalog_payload = catalog
        generation_id = catalog.get("generation_id")
        reader._catalog_generation_id = (
            generation_id if isinstance(generation_id, str) else "legacy-v1"
        )
        reader._verify_catalog_coverage()
        return reader

    @staticmethod
    def _require_regular_file(path: Path, *, label: str) -> Path:
        metadata = path.stat(follow_symlinks=False)
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            raise SegmentFileStateError(f"Segmented history {label} must be a regular file.")
        return path.absolute()

    @contextmanager
    def _read_only_connection(
        self,
        path: Path,
        *,
        expected_size_bytes: int | None = None,
        expected_sha256: str | None = None,
        immutable: bool = False,
    ) -> Iterator[sqlite3.Connection]:
        self._require_activation_ready()
        if not immutable:
            if path == self.hot_path and self.quiesced_hot:
                # immutable=1 never creates -wal/-shm, but it also ignores an
                # existing WAL, so a hot database that is still open elsewhere is
                # refused instead of being read without its pending frames.
                for suffix in ("-wal", "-shm", "-journal"):
                    if path_entry_exists(Path(f"{path}{suffix}")):
                        raise ValueError(
                            "Segmented history hot database has SQLite sidecar state; "
                            "pass --live to read beside a running service."
                        )
                connection = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
            else:
                connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
            try:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA query_only = ON")
                yield connection
            finally:
                connection.close()
            return

        descriptor = os.open(
            path,
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0),
        )
        connection: sqlite3.Connection | None = None
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise ValueError("Segmented history segment must be a regular file.")
            try:
                connection = sqlite3.connect(
                    f"file:/proc/self/fd/{descriptor}?mode=ro&immutable=1",
                    uri=True,
                )
            except sqlite3.Error as exc:
                raise ValueError("Segmented history catalog segment integrity check failed.") from exc
            self._authenticated_segment_identity(path, descriptor)
            if expected_size_bytes is not None and metadata.st_size != expected_size_bytes:
                raise ValueError("Segmented history catalog segment integrity check failed.")
            if expected_sha256 is not None:
                cache_key = self._verified_digest_cache_key(path, expected_sha256)
                cache_lock = (
                    self._verified_segment_digests_lock
                    if cache_key is not None
                    else nullcontext()
                )
                with cache_lock:
                    current_identity = self._authenticated_segment_identity(path, descriptor)
                    if expected_size_bytes is not None and current_identity.size_bytes != expected_size_bytes:
                        raise ValueError("Segmented history catalog segment integrity check failed.")
                    verified = (
                        self._verified_segment_digests.get(cache_key)
                        if cache_key is not None
                        else None
                    )
                    expected_verification = _VerifiedSegmentDigest(
                        generation_id=cache_key[0] if cache_key is not None else "",
                        sha256=expected_sha256,
                        identity=current_identity,
                    )
                    if verified != expected_verification:
                        os.lseek(descriptor, 0, os.SEEK_SET)
                        digest = hashlib.sha256()
                        while chunk := os.read(descriptor, HASH_CHUNK_BYTES):
                            digest.update(chunk)
                        if digest.hexdigest() != expected_sha256:
                            raise ValueError("Segmented history catalog segment integrity check failed.")
                        if self._authenticated_segment_identity(path, descriptor) != current_identity:
                            raise ValueError("Segmented history catalog segment integrity check failed.")
                        if cache_key is not None:
                            self._verified_segment_digests[cache_key] = expected_verification
                    os.lseek(descriptor, 0, os.SEEK_SET)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            yield connection
        finally:
            if connection is not None:
                connection.close()
            os.close(descriptor)

    @staticmethod
    def _file_identity(metadata: os.stat_result) -> _AuthenticatedFileIdentity:
        return _AuthenticatedFileIdentity(
            device=int(metadata.st_dev),
            inode=int(metadata.st_ino),
            mode=int(metadata.st_mode),
            link_count=int(metadata.st_nlink),
            owner=int(metadata.st_uid),
            group=int(metadata.st_gid),
            size_bytes=int(metadata.st_size),
            modified_at_ns=int(metadata.st_mtime_ns),
            changed_at_ns=int(metadata.st_ctime_ns),
        )

    @classmethod
    def _authenticated_segment_identity(
        cls,
        path: Path,
        descriptor: int,
    ) -> _AuthenticatedFileIdentity:
        path_metadata = os.stat(path, follow_symlinks=False)
        pinned_metadata = os.fstat(descriptor)
        path_identity = cls._file_identity(path_metadata)
        pinned_identity = cls._file_identity(pinned_metadata)
        if (
            stat.S_ISLNK(path_metadata.st_mode)
            or not stat.S_ISREG(path_metadata.st_mode)
            or path_metadata.st_nlink != 1
            or pinned_metadata.st_nlink != 1
            or path_identity != pinned_identity
        ):
            raise ValueError("Segmented history catalog segment integrity check failed.")
        return pinned_identity

    def _verified_digest_cache_key(
        self,
        path: Path,
        expected_sha256: str,
    ) -> tuple[str, Path] | None:
        if self._catalog_generation_id is None:
            return None
        if any(
            segment.path == path and segment.sha256 == expected_sha256
            for segment in self._catalog_segments or ()
        ):
            return (self._catalog_generation_id, path)
        return None

    @staticmethod
    def _require_limit(limit: int) -> int:
        if type(limit) is not int or not 1 <= limit <= MAX_HISTORY_QUERY_LIMIT:
            raise ValueError("Segmented history query limit is invalid.")
        return limit

    @staticmethod
    def _rollup_key(row: dict[str, Any]) -> tuple[Any, ...]:
        return (
            int(row["rollup_seconds"]),
            str(row["_bucket_start"]),
            str(row["system_id"]),
            str(row["enclosure_key"]),
            int(row["slot"]),
            str(row["metric_name"]),
            str(row.get("disk_identity_key") or ""),
        )

    @classmethod
    def _merge_rollup_rows(cls, rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        merged: dict[tuple[Any, ...], dict[str, Any]] = {}
        for row in rows:
            key = cls._rollup_key(row)
            existing = merged.get(key)
            if existing is None:
                merged[key] = row
                continue
            existing["sample_count"] = int(existing["sample_count"]) + int(row["sample_count"])
            existing["_value_sum"] = float(existing["_value_sum"]) + float(row["_value_sum"])
            existing["value_min"] = min(float(existing["value_min"]), float(row["value_min"]))
            existing["value_max"] = max(float(existing["value_max"]), float(row["value_max"]))
            if _parse_catalog_timestamp(row["_last_observed_at"]) > _parse_catalog_timestamp(
                existing["_last_observed_at"]
            ):
                for field in (
                    "observed_at",
                    "system_label",
                    "enclosure_id",
                    "enclosure_label",
                    "slot_label",
                    "device_name",
                    "serial",
                    "model",
                    "state",
                    "gptid",
                    "persistent_id_label",
                    "disk_identity_key",
                    "logical_unit_id",
                    "sas_address",
                    "_last_value",
                    "_last_observed_at",
                ):
                    existing[field] = row[field]
        for row in merged.values():
            if row["metric_name"] in {"bytes_read", "bytes_written", "power_on_hours"}:
                value = float(row["_last_value"])
                row["observed_at"] = row["_last_observed_at"]
            else:
                value = float(row["_value_sum"]) / int(row["sample_count"])
                row["observed_at"] = row["_bucket_start"]
            row["value_real"] = value
            row["value"] = value
            row.pop("_value_sum", None)
            row.pop("_last_value", None)
            row.pop("_last_observed_at", None)
        return list(merged.values())

    @staticmethod
    def _require_no_sqlite_sidecars(path: Path) -> None:
        for suffix in ("-wal", "-shm", "-journal"):
            if path_entry_exists(Path(f"{path}{suffix}")):
                raise SegmentFileStateError("Segmented history immutable segment has SQLite sidecar state.")

    def _require_activation_ready(self) -> None:
        if self.activation_marker_path is not None and path_entry_exists(self.activation_marker_path):
            raise HistoryStorageUnavailableError("Segmented history activation is pending.")

    def _selected_segment_paths(self, *, since: str | None) -> tuple[Path, ...]:
        self._require_activation_ready()
        if self._catalog_segments is None:
            return self.segment_paths
        since_timestamp = _parse_catalog_timestamp(since) if since is not None else None
        candidates = tuple(
            segment
            for segment in self._catalog_segments
            if since_timestamp is None
            or segment.coverage_end is None
            or segment.coverage_end >= since_timestamp
        )
        if len(candidates) > self.max_segments_per_query:
            raise HistoryStorageUnavailableError("Segmented history query exceeds its segment limit.")
        return tuple(segment.path for segment in candidates)

    def _segment_coverage_ends(self) -> dict[Path, datetime | None]:
        # Catalog coverage is checked against the authenticated segment rows
        # when the reader loads. Uncatalogued sources have no coverage bound.
        return {segment.path: segment.coverage_end for segment in self._catalog_segments or ()}

    def _segment_paths_newest_first(self, *, since: str | None) -> tuple[Path, ...]:
        """Selected segments by coverage end; one without coverage can hold any time and goes first."""
        paths = tuple(reversed(self._selected_segment_paths(since=since)))
        coverage_ends = self._segment_coverage_ends()
        bounded = [(end, path) for path in paths if (end := coverage_ends.get(path)) is not None]
        bounded.sort(key=lambda item: item[0], reverse=True)
        return (
            *(path for path in paths if coverage_ends.get(path) is None),
            *(path for _end, path in bounded),
        )

    def _limited_source_rows(
        self,
        paths: tuple[Path, ...],
        *,
        limit: int,
        timestamp_field: str,
        fetch: Callable[[sqlite3.Connection], list[dict[str, Any]]],
        hot_connection: sqlite3.Connection | None = None,
        identity: Callable[[dict[str, Any]], Any] | None = None,
    ) -> list[list[dict[str, Any]]]:
        """Read a newest-first LIMIT query without opening sources that cannot win (#864).

        The hot database is read first, then catalog segments by coverage end,
        newest first. A segment whose coverage ends strictly before the current
        limit-th newest candidate cannot add a row to the merged result, so it
        is not opened. Equal instants are always read, as is a segment without
        coverage. Rows come back in the original source order, so merge tie
        order is unchanged. ``identity`` counts repeated logical rows once.
        """
        coverage_ends = self._segment_coverage_ends()
        unbounded: list[int] = []
        bounded: list[tuple[datetime, int]] = []
        for index in range(1, len(paths)):
            coverage_end = coverage_ends.get(paths[index])
            if coverage_end is None:
                unbounded.append(index)
            else:
                bounded.append((coverage_end, index))
        bounded.sort(key=lambda item: item[0], reverse=True)
        rows_by_source: dict[int, list[dict[str, Any]]] = {}
        newest: dict[Any, datetime] = {}
        threshold: datetime | None = None
        for index in (0, *unbounded, *(index for _, index in bounded)) if paths else ():
            coverage_end = coverage_ends.get(paths[index]) if index else None
            if coverage_end is not None and threshold is not None and coverage_end < threshold:
                continue
            with self._query_connection(paths[index], hot_connection) as connection:
                rows = fetch(connection)
            rows_by_source[index] = rows
            for position, row in enumerate(rows):
                key = identity(row) if identity is not None else (index, position)
                newest.setdefault(key, _parse_catalog_timestamp(row[timestamp_field]))
            if len(newest) >= limit:
                threshold = heapq.nlargest(limit, newest.values())[-1]
        return [rows_by_source[index] for index in sorted(rows_by_source)]

    @contextmanager
    def _query_connection(
        self, path: Path, hot_connection: sqlite3.Connection | None = None,
    ) -> Iterator[sqlite3.Connection]:
        try:
            with self._open_query_connection(path, hot_connection) as connection:
                yield connection
        except (ValueError, OSError, sqlite3.Error) as exc:
            raise HistoryStorageUnavailableError(str(exc)) from exc

    @contextmanager
    def _open_query_connection(
        self, path: Path, hot_connection: sqlite3.Connection | None = None,
    ) -> Iterator[sqlite3.Connection]:
        self._require_activation_ready()
        if path == self.hot_path:
            if hot_connection is not None:
                yield hot_connection
                return
            with self._read_only_connection(path) as connection:
                yield connection
            return
        self._require_no_sqlite_sidecars(path)
        catalog_segment = next(
            (
                segment
                for segment in (self._catalog_segments or ())
                if segment.path == path
            ),
            None,
        )
        with self._read_only_connection(
            path,
            expected_size_bytes=catalog_segment.size_bytes if catalog_segment is not None else None,
            expected_sha256=catalog_segment.sha256 if catalog_segment is not None else None,
            immutable=True,
        ) as connection:
            yield connection

    def verify_catalog_segments(self) -> tuple[Path, ...]:
        paths = self._selected_segment_paths(since=None)
        for path in paths:
            with self._query_connection(path):
                pass
        return paths

    def catalog_payload(self) -> dict[str, Any]:
        if self._catalog_payload is None:
            raise ValueError("Segmented history reader was not created from a catalog.")
        return self._catalog_payload

    @staticmethod
    def _scan_segment_coverage(
        connection: sqlite3.Connection,
        *,
        coverage_start: datetime | None,
        coverage_end: datetime | None,
    ) -> dict[str, int]:
        actual_start: datetime | None = None
        actual_end: datetime | None = None
        row_counts: dict[str, int] = {}
        group_by = {"metric_rollups": "bucket_seconds, bucket_start"}
        for table_name, timestamp_column in HISTORY_TABLE_TIMESTAMPS.items():
            # Group by the leading covering-index columns so SQLite streams the
            # timestamp index without a temp B-tree and Python parses each
            # distinct timestamp once instead of once per disk/metric row.
            rows = connection.execute(
                f"SELECT {timestamp_column}, COUNT(*) FROM {table_name} "
                f"GROUP BY {group_by.get(table_name, timestamp_column)}"
            )
            row_count = 0
            for raw_timestamp, count in rows:
                row_count += int(count)
                if raw_timestamp is None:
                    continue
                timestamp = _parse_catalog_timestamp(raw_timestamp)
                actual_start = timestamp if actual_start is None else min(actual_start, timestamp)
                actual_end = timestamp if actual_end is None else max(actual_end, timestamp)
            row_counts[table_name] = row_count
        if actual_start != coverage_start or actual_end != coverage_end:
            raise ValueError("Segmented history catalog coverage does not match segment contents.")
        return row_counts

    @classmethod
    def verify_segment_coverage(
        cls,
        segment_path: Path,
        *,
        coverage_start: datetime | None,
        coverage_end: datetime | None,
    ) -> dict[str, int]:
        """Verify SQLite readability and row coverage on an already-hashed segment file."""
        invalid = "Segmented history catalog segment integrity check failed."
        try:
            cls._require_no_sqlite_sidecars(segment_path)
            with open_regular_file(
                segment_path,
                invalid=invalid,
                single_link=True,
            ) as (descriptor, opened):
                connection = sqlite3.connect(
                    f"file:/proc/self/fd/{descriptor}?mode=ro&immutable=1",
                    uri=True,
                )
                try:
                    connection.row_factory = sqlite3.Row
                    connection.execute("PRAGMA query_only = ON")
                    row_counts = cls._scan_segment_coverage(
                        connection,
                        coverage_start=coverage_start,
                        coverage_end=coverage_end,
                    )
                finally:
                    connection.close()
                require_unchanged(segment_path, descriptor, opened, changed=invalid)
                return row_counts
        except (ValueError, OSError, sqlite3.Error) as exc:
            raise HistoryStorageUnavailableError(str(exc)) from exc

    def _verify_catalog_coverage(self) -> None:
        for segment in self._catalog_segments or ():
            with self._read_only_connection(
                segment.path,
                expected_size_bytes=segment.size_bytes,
                expected_sha256=segment.sha256,
                immutable=True,
            ) as connection:
                row_counts = self._scan_segment_coverage(
                    connection,
                    coverage_start=segment.coverage_start,
                    coverage_end=segment.coverage_end,
                )
            # This pass already read every row of the authenticated, immutable
            # segment, so its row counts come free; tracked_counts() reuses
            # them instead of scanning again (#1093).
            self._segment_row_counts[segment.path] = row_counts

    def counts(self) -> dict[str, int]:
        totals = {
            "tracked_slots": 0,
            "event_count": 0,
            "metric_sample_count": 0,
            "metric_rollup_count": 0,
        }
        for path in (self.hot_path, *self._selected_segment_paths(since=None)):
            with self._query_connection(path) as connection:
                if path == self.hot_path:
                    totals["tracked_slots"] = int(
                        connection.execute("SELECT COUNT(*) FROM slot_state_current").fetchone()[0]
                    )
                totals["event_count"] += int(
                    connection.execute("SELECT COUNT(*) FROM slot_events").fetchone()[0]
                )
                totals["metric_sample_count"] += int(
                    connection.execute("SELECT COUNT(*) FROM metric_samples").fetchone()[0]
                )
                totals["metric_rollup_count"] += int(
                    connection.execute("SELECT COUNT(*) FROM metric_rollups").fetchone()[0]
                )
        return totals

    def tracked_counts(self) -> dict[str, int]:
        """The totals without scanning a hot history table (#1093).

        The hot database answers from its trigger-maintained
        ``history_table_counts`` rows, as the unsegmented tracked path does.
        A catalogued segment answers from the row counts recorded when the
        reader verified its coverage. Only a segment this reader was given
        directly, without a catalog, is counted; segments are immutable files
        that no index build reads.
        """

        totals = {
            "tracked_slots": 0,
            "event_count": 0,
            "metric_sample_count": 0,
            "metric_rollup_count": 0,
        }
        keys = {
            "slot_events": "event_count",
            "metric_samples": "metric_sample_count",
            "metric_rollups": "metric_rollup_count",
        }
        with self._query_connection(self.hot_path) as connection:
            totals["tracked_slots"] = int(
                connection.execute("SELECT COUNT(*) FROM slot_state_current").fetchone()[0]
            )
            tracked: dict[str, int] = {}
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'history_table_counts'"
            ).fetchone():
                tracked = {
                    str(row[0]): int(row[1])
                    for row in connection.execute(
                        "SELECT table_name, row_count FROM history_table_counts"
                    ).fetchall()
                }
            for table_name, key in keys.items():
                if table_name in tracked:
                    totals[key] += tracked[table_name]
                else:
                    # A hot database the service has not started on yet has
                    # no seeded counter to read.
                    totals[key] += int(
                        connection.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]
                    )
        for path in self._selected_segment_paths(since=None):
            # Always enter the guarded connection: recorded counts do not
            # authenticate a segment, so the identity, digest and sidecar
            # checks still run before they are reused, as in
            # list_history_system_summaries().
            with self._query_connection(path) as connection:
                recorded = self._segment_row_counts.get(path)
                if recorded is None:
                    recorded = {
                        table_name: int(
                            connection.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]
                        )
                        for table_name in keys
                    }
            for table_name, key in keys.items():
                totals[key] += int(recorded.get(table_name, 0))
        return totals

    def database_size_bytes(self) -> int:
        total = 0
        for path in (
            self.hot_path,
            Path(f"{self.hot_path}-wal"),
            Path(f"{self.hot_path}-shm"),
        ):
            try:
                total += path.stat().st_size
            except FileNotFoundError:
                continue
        for path in self._selected_segment_paths(since=None):
            segment_path = self._require_regular_file(path, label="history segment")
            total += segment_path.stat().st_size
        return total

    def list_scopes(self, *, include_activity_counts: bool = True) -> list[dict[str, Any]]:
        with self._read_only_connection(self.hot_path) as connection:
            rows = connection.execute(
                f"""{LATEST_SCOPES_CTE}
                SELECT
                    system_id, system_label, enclosure_id, enclosure_label,
                    enclosure_key, tracked_slots, last_seen_at
                FROM latest
                WHERE row_number = 1
                ORDER BY system_label, enclosure_label
                """
            ).fetchall()
        scopes = [dict(row) for row in rows]
        if not include_activity_counts:
            for scope in scopes:
                scope.update(
                    {
                        "event_count": None,
                        "metric_sample_count": None,
                        "metric_rollup_count": None,
                        "activity_counts_deferred": 1,
                    }
                )
            return scopes
        activity: dict[tuple[str, str], dict[str, int]] = {}
        for path in (self.hot_path, *self._selected_segment_paths(since=None)):
            with self._query_connection(path) as connection:
                for table_name, key in (
                    ("slot_events", "event_count"),
                    ("metric_samples", "metric_sample_count"),
                    ("metric_rollups", "metric_rollup_count"),
                ):
                    for row in connection.execute(
                        f"""
                        SELECT system_id, enclosure_key, COUNT(*) AS row_count
                        FROM {table_name}
                        GROUP BY system_id, enclosure_key
                        """
                    ).fetchall():
                        values = activity.setdefault(
                            (str(row["system_id"]), str(row["enclosure_key"])),
                            {
                                "event_count": 0,
                                "metric_sample_count": 0,
                                "metric_rollup_count": 0,
                            },
                        )
                        values[key] += int(row["row_count"])
        for scope in scopes:
            values = activity.get(
                (str(scope["system_id"]), str(scope["enclosure_key"])),
                {
                    "event_count": 0,
                    "metric_sample_count": 0,
                    "metric_rollup_count": 0,
                },
            )
            scope.update(values)
        return scopes

    def list_history_system_summaries(
        self,
        exclude_system_ids: list[str] | tuple[str, ...] = (),
        *,
        hot_counts: HotSystemSummaryCounts | None = None,
    ) -> list[dict[str, Any]]:
        excludes = {
            system_id.strip()
            for system_id in exclude_system_ids
            if system_id and system_id.strip()
        }
        label_times: dict[str, float] = {}
        timestamps = {**HISTORY_TABLE_TIMESTAMPS, "slot_state_current": "last_seen_at", "metric_rollups": "last_observed_at"}
        summaries: dict[str, dict[str, Any]] = {}
        for path in (self.hot_path, *self._selected_segment_paths(since=None)):
            opened_identity = (
                hot_counts.file_identity(path)
                if path == self.hot_path and hot_counts is not None else None
            )
            with self._query_connection(path) as connection:
                # Always enter the guarded connection first: cached counts do
                # not authenticate a segment, bypass sidecars/activation, or
                # replace the digest check after file-identity changes. Only a
                # catalog-authenticated immutable source can reuse its rows;
                # the hot database and uncatalogued sources are counted fresh.
                verified = (
                    self._verified_segment_digests.get((self._catalog_generation_id, path))
                    if self._catalog_generation_id is not None and path != self.hot_path
                    else None
                )
                cached = self._segment_system_summaries.get(path)
                if verified is not None and cached is not None and cached[0] == verified:
                    table_rows = cached[1]
                elif path == self.hot_path and hot_counts is not None:
                    # The hot database changes under the reader; its exact
                    # counts are kept current incrementally (#664).
                    hot_table_counts = hot_counts.table_counts(
                        connection, path, opened_identity=opened_identity,
                    )
                    table_rows = tuple(
                        (key, {"system_id": system_id, "system_label": label, "row_count": count, "label_time": seen})
                        for table_name, key in SUMMARY_TABLE_KEYS
                        for system_id, (count, label, seen) in sorted(
                            hot_table_counts[table_name].items(),
                            key=lambda item: sqlite_order(item[0]),
                        )
                    )
                else:
                    table_rows = tuple(
                        (key, row)
                        for table_name, key in (
                            ("slot_state_current", "tracked_slots"),
                            ("slot_events", "event_count"),
                            ("metric_samples", "metric_sample_count"),
                            ("metric_rollups", "metric_rollup_count"),
                        )
                        for row in connection.execute(
                            f"""
                            -- SQLite takes the bare label from the row with the
                            -- single MAX. Count even rows without a label.
                            SELECT system_id, system_label, COUNT(*) AS row_count,
                                   MAX(CASE WHEN system_label != '' THEN julianday({timestamps[table_name]}) END) AS label_time
                            FROM {table_name}
                            GROUP BY system_id
                            """
                        ).fetchall()
                    )
                    if verified is not None:
                        self._segment_system_summaries[path] = (verified, table_rows)
                for key, row in table_rows:
                    system_id = str(row["system_id"])
                    if system_id in excludes:
                        continue
                    summary = summaries.setdefault(
                        system_id,
                        {
                            "system_id": system_id,
                            "system_label": row["system_label"],
                            "tracked_slots": 0,
                            "event_count": 0,
                            "metric_sample_count": 0,
                            "metric_rollup_count": 0,
                        },
                    )
                    # Hot current slots are visited first, so they win a tie.
                    if row["system_label"]:
                        stamp = row["label_time"] or 0
                        if stamp > label_times.get(system_id, float("-inf")):
                            label_times[system_id] = stamp
                            summary["system_label"] = row["system_label"]
                    summary[key] += int(row["row_count"])
        # Match the unsegmented summary shape; the admin page reads only
        # total_rows (#1082). Derived after merging, so cached per-segment
        # table rows keep their format and still produce current totals.
        for summary in summaries.values():
            summary["total_rows"] = (
                summary["tracked_slots"]
                + summary["event_count"]
                + summary["metric_sample_count"]
                + summary["metric_rollup_count"]
            )
        return sorted(
            summaries.values(),
            key=lambda summary: (
                str(summary.get("system_label") or "").casefold(),
                str(summary["system_id"]),
            ),
        )

    def list_slot_events(
        self,
        system_id: str,
        enclosure_id: str | None,
        slot: int,
        *,
        limit: int = 100,
        since: str | None = None,
        hot_connection: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        limit = self._require_limit(limit)
        enclosure_key = enclosure_id or ""
        where_clauses = ["system_id = ?", "enclosure_key = ?", "slot = ?"]
        parameters: list[Any] = [system_id, enclosure_key, slot]
        if since is not None:
            where_clauses.append("julianday(observed_at) >= julianday(?)")
            parameters.append(since)
        parameters.append(limit)
        rows: list[dict[str, Any]] = []
        for source_rows in self._limited_source_rows(
            (self.hot_path, *self._selected_segment_paths(since=since)),
            limit=limit,
            timestamp_field="observed_at",
            hot_connection=hot_connection,
            fetch=lambda connection: [
                dict(row)
                for row in connection.execute(
                    f"""
                    SELECT *
                    FROM slot_events
                    WHERE {' AND '.join(where_clauses)}
                    ORDER BY julianday(observed_at) DESC, id DESC
                    LIMIT ?
                    """,
                    parameters,
                ).fetchall()
            ],
        ):
            rows.extend(source_rows)
        return sorted(
            rows,
            key=lambda row: (_parse_catalog_timestamp(row["observed_at"]), int(row["id"])),
            reverse=True,
        )[:limit]

    def list_raw_metric_samples(
        self,
        system_id: str,
        enclosure_id: str | None,
        slot: int,
        *,
        metric_name: str | None = None,
        limit: int = 500,
        since: str | None = None,
    ) -> list[dict[str, Any]]:
        limit = self._require_limit(limit)
        enclosure_key = enclosure_id or ""
        base_where_clauses = ["system_id = ?", "enclosure_key = ?", "slot = ?"]
        base_parameters: list[Any] = [system_id, enclosure_key, slot]
        if metric_name:
            base_where_clauses.append("metric_name = ?")
            base_parameters.append(metric_name)
        return self._list_raw_metric_samples_by_filter(
            where_clauses=base_where_clauses,
            parameters=base_parameters,
            limit=limit,
            since=since,
        )

    def _list_raw_metric_samples_by_filter(
        self,
        *,
        where_clauses: list[str],
        parameters: list[Any],
        limit: int,
        since: str | None,
        hot_connection: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        query_where_clauses = list(where_clauses)
        query_parameters = list(parameters)
        if since:
            query_where_clauses.append("julianday(observed_at) >= julianday(?)")
            query_parameters.append(since)
        query_parameters.append(limit)
        query = f"""
            SELECT *
            FROM metric_samples
            WHERE {' AND '.join(query_where_clauses)}
            ORDER BY julianday(observed_at) DESC, id DESC
            LIMIT ?
        """
        rows: list[dict[str, Any]] = []
        for source_rows in self._limited_source_rows(
            (self.hot_path, *self._selected_segment_paths(since=since)),
            limit=limit,
            timestamp_field="observed_at",
            hot_connection=hot_connection,
            fetch=lambda connection: [
                dict(row) for row in connection.execute(query, query_parameters).fetchall()
            ],
        ):
            rows.extend(source_rows)
        for row in rows:
            row["value"] = row["value_integer"] if row["value_integer"] is not None else row["value_real"]
        return sorted(
            rows,
            key=lambda row: (_parse_catalog_timestamp(row["observed_at"]), int(row["id"])),
            reverse=True,
        )[:limit]

    def list_metric_samples(
        self,
        system_id: str,
        enclosure_id: str | None,
        slot: int,
        *,
        metric_name: str | None = None,
        limit: int = 500,
        since: str | None = None,
        hot_connection: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        limit = self._require_limit(limit)
        enclosure_key = enclosure_id or ""
        base_where_clauses = ["system_id = ?", "enclosure_key = ?", "slot = ?"]
        base_parameters: list[Any] = [system_id, enclosure_key, slot]
        if metric_name:
            base_where_clauses.append("metric_name = ?")
            base_parameters.append(metric_name)
        return self._list_metric_samples_by_filter(
            where_clauses=base_where_clauses,
            parameters=base_parameters,
            limit=limit,
            since=since,
            hot_connection=hot_connection,
        )

    def list_disk_metric_samples(
        self,
        disk_identity_key: str,
        *,
        metric_name: str | None = None,
        limit: int = 500,
        since: str | None = None,
        hot_connection: sqlite3.Connection | None = None,
        other_luns: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        normalized_identity_key = disk_identity_key.strip()
        if not normalized_identity_key:
            return []
        limit = self._require_limit(limit)
        where_clauses = ["disk_identity_key = ?"]
        parameters: list[Any] = [normalized_identity_key]
        if metric_name:
            where_clauses.append("metric_name = ?")
            parameters.append(metric_name)
        if other_luns:
            where_clauses.append(not_luns(other_luns))
            parameters.extend(other_luns)
        return self._list_metric_samples_by_filter(
            where_clauses=where_clauses,
            parameters=parameters,
            limit=limit,
            since=since,
            hot_connection=hot_connection,
        )

    def list_disk_metric_homes(
        self,
        disk_identity_key: str,
        *,
        since: str | None = None,
        limit: int = MAX_HISTORY_QUERY_LIMIT,
        hot_connection: sqlite3.Connection | None = None,
        include_luns: bool = False,
        other_luns: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        limit = self._require_limit(limit)
        normalized_identity_key = disk_identity_key.strip()
        if not normalized_identity_key:
            return []
        other_clause = f"AND {not_luns(other_luns)}" if other_luns else ""
        raw_since_clause = f"{'AND julianday(observed_at) >= julianday(?)' if since else ''} {other_clause}"
        rollup_since_clause = f"{'AND julianday(bucket_start) >= julianday(?)' if since else ''} {other_clause}"
        luns_column = "GROUP_CONCAT(DISTINCT logical_unit_id) AS luns," if include_luns else ""
        parameters: list[Any] = [normalized_identity_key, *([since] if since else []), *other_luns] * 3
        parameters.extend((normalized_identity_key, *other_luns))
        query = f"""
            SELECT
                system_id,
                MAX(system_label) AS system_label,
                enclosure_key,
                MAX(enclosure_id) AS enclosure_id,
                MAX(enclosure_label) AS enclosure_label,
                slot,
                MAX(slot_label) AS slot_label,
                {luns_column}
                strftime('%Y-%m-%dT%H:%M:%f+00:00', MIN(julianday(first_seen_at))) AS first_seen_at,
                strftime('%Y-%m-%dT%H:%M:%f+00:00', MAX(julianday(last_seen_at))) AS last_seen_at,
                SUM(sample_count) AS sample_count
            FROM (
                SELECT
                    system_id, system_label, enclosure_key, enclosure_id,
                    enclosure_label, slot, slot_label, logical_unit_id,
                    observed_at AS first_seen_at,
                    observed_at AS last_seen_at,
                    1 AS sample_count
                FROM metric_samples
                WHERE disk_identity_key = ? {raw_since_clause}
                UNION ALL
                SELECT
                    system_id, system_label, enclosure_key, enclosure_id,
                    enclosure_label, slot, slot_label, logical_unit_id,
                    bucket_start AS first_seen_at,
                    bucket_start AS last_seen_at,
                    sample_count
                FROM metric_rollups hourly
                WHERE disk_identity_key = ?
                  AND bucket_seconds = 3600
                  {rollup_since_clause}
                UNION ALL
                SELECT
                    system_id, system_label, enclosure_key, enclosure_id,
                    enclosure_label, slot, slot_label, logical_unit_id,
                    bucket_start AS first_seen_at,
                    bucket_start AS last_seen_at,
                    sample_count
                FROM metric_rollups daily
                WHERE disk_identity_key = ?
                  AND bucket_seconds = 86400
                  {rollup_since_clause}
                  -- Not correlated, so the hourly rows are read once, not once per day (#864).
                  AND (system_id, enclosure_key, slot, metric_name, substr(bucket_start, 1, 10)) NOT IN (
                      SELECT system_id, enclosure_key, slot, metric_name, substr(bucket_start, 1, 10)
                      FROM metric_rollups
                      WHERE disk_identity_key = ?
                        AND bucket_seconds = 3600 {other_clause}
                  )
            ) history
            GROUP BY system_id, enclosure_key, slot
            ORDER BY MIN(julianday(first_seen_at)), MAX(julianday(last_seen_at))
            LIMIT ?
        """
        merged: dict[tuple[str, str, int], dict[str, Any]] = {}
        for path in (self.hot_path, *self._selected_segment_paths(since=since)):
            with self._query_connection(path, hot_connection) as connection:
                for row in connection.execute(query, [*parameters, limit]).fetchall():
                    item = dict(row)
                    key = (str(item["system_id"]), str(item["enclosure_key"]), int(item["slot"]))
                    existing = merged.get(key)
                    if existing is None:
                        merged[key] = item
                        continue
                    item_first = _parse_catalog_timestamp(item["first_seen_at"])
                    existing_first = _parse_catalog_timestamp(existing["first_seen_at"])
                    if item_first < existing_first:
                        existing["first_seen_at"] = item["first_seen_at"]
                    item_last = _parse_catalog_timestamp(item["last_seen_at"])
                    existing_last = _parse_catalog_timestamp(existing["last_seen_at"])
                    if item_last > existing_last:
                        for label in (
                            "system_label",
                            "enclosure_id",
                            "enclosure_label",
                            "slot_label",
                            "last_seen_at",
                        ):
                            existing[label] = item[label]
                    if include_luns:
                        existing["luns"] = f"{existing['luns'] or ''},{item['luns'] or ''}"
                    existing["sample_count"] = int(existing["sample_count"]) + int(item["sample_count"])
        return sorted(
            merged.values(),
            key=lambda item: (
                _parse_catalog_timestamp(item["first_seen_at"]),
                _parse_catalog_timestamp(item["last_seen_at"]),
                str(item["system_id"]),
                str(item["enclosure_key"]),
                int(item["slot"]),
            ),
        )[:limit]

    def list_followed_metric_samples(
        self,
        system_id: str,
        enclosure_id: str | None,
        slot: int,
        disk_identity_key: str,
        *,
        metric_name: str | None = None,
        limit: int = 500,
        since: str | None = None,
        hot_connection: sqlite3.Connection | None = None,
        other_luns: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        limit = self._require_limit(limit)
        disk_samples = self.list_disk_metric_samples(
            disk_identity_key,
            metric_name=metric_name,
            limit=limit,
            since=since,
            hot_connection=hot_connection,
            other_luns=other_luns,
        )
        local_samples = self.list_metric_samples(
            system_id,
            enclosure_id,
            slot,
            metric_name=metric_name,
            limit=limit,
            since=since,
            hot_connection=hot_connection,
        )
        merged_by_key: dict[Any, dict[str, Any]] = {}
        for item in [*disk_samples, *local_samples]:
            merged_by_key[metric_sample_identity(item)] = item
        return sorted(
            merged_by_key.values(),
            key=lambda item: (
                _parse_catalog_timestamp(item.get("observed_at")),
                int(item.get("id") or 0),
            ),
            reverse=True,
        )[:limit]

    def get_slot_history_bundle(
        self,
        system_id: str,
        enclosure_id: str | None,
        slot: int,
        *,
        event_limit: int = 12,
        metric_limits: dict[str, int] | None = None,
        since: str | None = None,
    ) -> dict[str, Any]:
        # Only the mutable hot source needs a request-owned read snapshot.
        with self._read_only_connection(self.hot_path) as connection:
            connection.execute("BEGIN")
            return self._build_slot_history_bundle(
                connection, system_id, enclosure_id, slot,
                event_limit=event_limit, metric_limits=metric_limits, since=since,
            )

    def _build_slot_history_bundle(
        self,
        hot_connection: sqlite3.Connection,
        system_id: str,
        enclosure_id: str | None,
        slot: int,
        *,
        event_limit: int,
        metric_limits: dict[str, int] | None,
        since: str | None,
    ) -> dict[str, Any]:
        enclosure_key = enclosure_id or ""
        current_row = hot_connection.execute(
            """
            SELECT *
            FROM slot_state_current
            WHERE system_id = ? AND enclosure_key = ? AND slot = ?
            """,
            (system_id, enclosure_key, slot),
        ).fetchone()
        current = dict(current_row) if current_row is not None else None
        events = self.list_slot_events(
            system_id,
            enclosure_id,
            slot,
            limit=event_limit,
            hot_connection=hot_connection,
        )
        metric_limits = metric_limits or {}
        metrics: dict[str, list[dict[str, Any]]] = {}
        latest_values: dict[str, Any] = {}
        sample_counts: dict[str, int] = {}
        disk_history: dict[str, Any] = {
            "identity_available": False,
            "followed": False,
            "serial": current.get("serial") if current else None,
            "persistent_id_label": current.get("persistent_id_label") if current else None,
            "persistent_id": current.get("gptid") if current else None,
            "current_home": None,
            "homes": [],
            "prior_home_count": 0,
            "window_limited": bool(since),
        }
        disk_identity_key = current.get("disk_identity_key") if current else None
        if disk_identity_key:
            homes, other_luns = own_homes(current, lambda **luns: self.list_disk_metric_homes(
                str(disk_identity_key), since=since, hot_connection=hot_connection, **luns,
            ))
        for metric_name, limit in metric_limits.items():
            samples = (
                self.list_followed_metric_samples(
                    system_id,
                    enclosure_id,
                    slot,
                    str(disk_identity_key),
                    metric_name=metric_name,
                    limit=limit,
                    since=since,
                    hot_connection=hot_connection,
                    other_luns=other_luns,
                )
                if disk_identity_key
                else self.list_metric_samples(
                    system_id,
                    enclosure_id,
                    slot,
                    metric_name=metric_name,
                    limit=limit,
                    since=since,
                    hot_connection=hot_connection,
                )
            )
            metrics[metric_name] = samples
            latest_values[metric_name] = samples[0].get("value") if samples else None
            sample_counts[metric_name] = len(samples)
        if disk_identity_key:
            current_home_key = (system_id, enclosure_key, slot)

            def home_scope_key(home: dict[str, Any]) -> tuple[str, str, int]:
                slot_value = home.get("slot")
                normalized_slot = int(slot_value) if slot_value is not None else -1
                return (
                    str(home.get("system_id") or ""),
                    str(home.get("enclosure_key") or ""),
                    normalized_slot,
                )

            disk_history["identity_available"] = True
            disk_history["homes"] = homes
            disk_history["current_home"] = next(
                (home for home in homes if home_scope_key(home) == current_home_key),
                None,
            )
            disk_history["prior_home_count"] = sum(
                1 for home in homes if home_scope_key(home) != current_home_key
            )
            disk_history["followed"] = bool(disk_history["prior_home_count"])
        bundle = {
            "events": events,
            "metrics": metrics,
            "sample_counts": sample_counts,
            "latest_values": latest_values,
            "disk_history": disk_history,
        }
        if current and disk_identity_key and len(self.segment_paths) <= self.max_segments_per_query:
            for field in ("present", "identify_active"):
                current[field] = current[field] == 1
            paths = (self.hot_path, *self._selected_segment_paths(since=None))
            sources = (self._query_connection(path, hot_connection) for path in paths)
            add_previous(bundle, current, metric_limits, since, sources)
        return apply_observations(bundle, current.get("metric_observations_json") if current else None)

    def list_scope_history(
        self,
        system_id: str,
        enclosure_id: str | None,
        *,
        slots: list[int] | None = None,
        event_limit: int = 12,
        metric_limits: dict[str, int] | None = None,
        since: str | None = None,
        now: datetime | None = None,
    ) -> dict[int, dict[str, Any]]:
        validate_store_scope_request(
            slots=slots,
            event_limit=event_limit,
            metric_limits=metric_limits,
            since=since,
            now=now,
        )
        if type(event_limit) is not int or not 0 <= event_limit <= MAX_HISTORY_QUERY_LIMIT:
            raise ValueError("Segmented history query limit is invalid.")
        enclosure_key = enclosure_id or ""
        slot_numbers = sorted({int(slot) for slot in (slots or [])})
        metric_limits = metric_limits or {}
        for limit in metric_limits.values():
            self._require_limit(limit)
        where_clauses = ["system_id = ?", "enclosure_key = ?", "slot IN (SELECT value FROM json_each(?))"]
        parameters: list[Any] = [system_id, enclosure_key, json.dumps(slot_numbers, separators=(",", ":"))]
        newest_events = _NewestRows(event_limit)
        newest_raw = {metric_name: _NewestRows(limit) for metric_name, limit in metric_limits.items()}
        rollups_by_metric_interval_slot: dict[str, dict[int, dict[int, list[dict[str, Any]]]]] = {
            metric_name: {3600: {}, 86400: {}} for metric_name in metric_limits
        }
        rollup_paths_by_metric_interval: dict[str, dict[int, list[Path]]] = {
            metric_name: {3600: [], 86400: []} for metric_name in metric_limits
        }
        observations = {}
        coverage_ends = self._segment_coverage_ends()
        for path in (self.hot_path, *self._segment_paths_newest_first(since=since)):
            coverage_end = coverage_ends.get(path)
            events_wanted = any(newest_events.wanted(slot, coverage_end) for slot in slot_numbers)
            raw_quotas_by_metric = {
                metric_name: [
                    (slot, wanted)
                    for slot in slot_numbers
                    if (wanted := newest.wanted(slot, coverage_end))
                ]
                for metric_name, newest in newest_raw.items()
            }
            if not events_wanted and not any(raw_quotas_by_metric.values()):
                # This file and every later one end before the rows already kept.
                break
            with self._query_connection(path) as connection:
                if path == self.hot_path and metric_limits and has_observation_column(connection):
                    observations.update(connection.execute(
                        "SELECT slot, metric_observations_json FROM slot_state_current "
                        f"WHERE {' AND '.join(where_clauses)} AND metric_observations_json != '{{}}'", parameters,
                    ).fetchall())
                if events_wanted:
                    event_where = [*where_clauses]
                    event_parameters = [*parameters]
                    if since:
                        event_where.append("julianday(observed_at) >= julianday(?)")
                        event_parameters.append(since)
                    rows = connection.execute(
                        f"""
                        SELECT * FROM (
                            SELECT *, ROW_NUMBER() OVER (
                                PARTITION BY slot
                                ORDER BY julianday(observed_at) DESC, id DESC
                            ) AS row_number
                            FROM slot_events WHERE {' AND '.join(event_where)}
                        ) WHERE row_number <= ?
                        """,
                        [*event_parameters, event_limit],
                    ).fetchall()
                    events = [dict(row) for row in rows]
                    for item in events:
                        item.pop("row_number", None)
                    newest_events.add(events)
                for metric_name, raw_quotas in raw_quotas_by_metric.items():
                    if not raw_quotas:
                        continue
                    metric_where = [
                        "system_id = ?", "enclosure_key = ?", "slot = quotas.slot_number", "metric_name = ?",
                    ]
                    metric_parameters = [
                        json.dumps(raw_quotas, separators=(",", ":")),
                        system_id, enclosure_key, metric_name,
                    ]
                    if since:
                        metric_where.append("julianday(observed_at) >= julianday(?)")
                        metric_parameters.append(since)
                    metric_parameters.append(newest_raw[metric_name].limit)
                    # Pick each bay's newest rows by index first: the window
                    # alone reads every matching row once per bay (#864).
                    rows = connection.execute(
                        f"""
                        WITH quotas AS (
                            SELECT
                                CAST(json_extract(value, '$[0]') AS INTEGER) AS slot_number,
                                CAST(json_extract(value, '$[1]') AS INTEGER) AS remaining
                            FROM json_each(?)
                        )
                        SELECT * FROM (
                            SELECT metric_samples.*, quotas.remaining,
                                   ROW_NUMBER() OVER (
                                       PARTITION BY slot, metric_name
                                       ORDER BY julianday(observed_at) DESC, id DESC
                                   ) AS row_number
                            FROM quotas CROSS JOIN metric_samples
                            WHERE metric_samples.id IN (
                                SELECT id FROM metric_samples
                                WHERE {' AND '.join(metric_where)}
                                ORDER BY julianday(observed_at) DESC, id DESC
                                LIMIT ?
                            )
                        ) WHERE row_number <= remaining
                        """,
                        metric_parameters,
                    ).fetchall()
                    samples = [dict(row) for row in rows]
                    for item in samples:
                        item.pop("remaining", None)
                        item.pop("row_number", None)
                        item["value"] = (
                            item["value_integer"]
                            if item["value_integer"] is not None
                            else item["value_real"]
                        )
                    newest_raw[metric_name].add(samples)
                    for bucket_seconds in (3600, 86400):
                        rollup_where = [*where_clauses, "metric_name = ?", "bucket_seconds = ?"]
                        rollup_parameters: list[Any] = [*parameters, metric_name, bucket_seconds]
                        if since:
                            rollup_where.append("julianday(bucket_start) >= julianday(?)")
                            rollup_parameters.append(since)
                        if connection.execute(
                            f"""
                            SELECT EXISTS(
                                SELECT 1 FROM metric_rollups
                                WHERE {' AND '.join(rollup_where)}
                                LIMIT 1
                            )
                            """,
                            rollup_parameters,
                        ).fetchone()[0]:
                            rollup_paths_by_metric_interval[metric_name][bucket_seconds].append(path)

        for metric_name, limit in metric_limits.items():
            interval_rollups = rollups_by_metric_interval_slot[metric_name]
            for bucket_seconds in (3600, 86400):
                for path in rollup_paths_by_metric_interval[metric_name][bucket_seconds]:
                    current_rollups = interval_rollups[bucket_seconds]
                    retained_keys = sorted(
                        {
                            (
                                int(item["slot"]),
                                str(item["_bucket_start"]),
                                str(item.get("disk_identity_key") or ""),
                            )
                            for items in current_rollups.values()
                            for item in items
                        }
                    )
                    quotas: list[tuple[int, int, str | None, str | None]] = []
                    for slot in slot_numbers:
                        retained_count = newest_raw[metric_name].count(slot) + sum(
                            len(
                                {
                                    self._rollup_key(item)
                                    for item in interval_rollups[interval].get(slot, [])
                                }
                            )
                            for interval in (3600, 86400)
                        )
                        remaining = limit - retained_count
                        current_interval = current_rollups.get(slot, [])
                        current_keys = {self._rollup_key(item) for item in current_interval}
                        if remaining <= 0 and not current_keys:
                            continue
                        hourly = interval_rollups[3600].get(slot, []) if bucket_seconds == 86400 else []
                        before = (
                            _utc_day_start(
                                min(
                                    (str(item["observed_at"]) for item in hourly),
                                    key=_parse_catalog_timestamp,
                                )
                            )
                            if hourly
                            else newest_raw[metric_name].oldest_observed_at(slot)
                        )
                        oldest_kept = (
                            min(
                                (str(item["_bucket_start"]) for item in current_interval),
                                key=_parse_catalog_timestamp,
                            )
                            if current_interval
                            else None
                        )
                        quotas.append((slot, max(0, remaining), before, oldest_kept))
                    if not quotas:
                        break

                    quota_json = json.dumps(quotas, separators=(",", ":"))
                    boundary_column = (
                        "last_observed_at" if metric_name in _ROLLUP_COUNTER_METRICS else "bucket_start"
                    )
                    rollup_where = [
                        "system_id = ?",
                        "enclosure_key = ?",
                        "slot = quotas.slot_number",
                        "metric_name = ?",
                        "bucket_seconds = ?",
                    ]
                    rollup_parameters: list[Any] = [system_id, enclosure_key, metric_name, bucket_seconds]
                    if since:
                        rollup_where.append("julianday(bucket_start) >= julianday(?)")
                        rollup_parameters.append(since)
                    retained_expression = "0"
                    retained_key_set = set(retained_keys)
                    most_retained = max(map(len, current_rollups.values()), default=0)
                    if retained_keys:
                        retained_expression = """
                            _history_retained_rollup_key(
                                metric_rollups.slot,
                                metric_rollups.bucket_start,
                                COALESCE(metric_rollups.disk_identity_key, '')
                            )
                        """
                    with self._query_connection(path) as connection:
                        if retained_keys:
                            connection.create_function(
                                "_history_retained_rollup_key",
                                3,
                                lambda slot_number, bucket_start, disk_identity_key: int(
                                    (
                                        int(slot_number),
                                        str(bucket_start),
                                        str(disk_identity_key or ""),
                                    )
                                    in retained_key_set
                                ),
                                deterministic=True,
                            )
                        rows = connection.execute(
                            f"""
                            WITH bays AS (
                                SELECT
                                    CAST(json_extract(value, '$[0]') AS INTEGER) AS slot_number,
                                    CAST(json_extract(value, '$[1]') AS INTEGER) AS remaining,
                                    json_extract(value, '$[2]') AS boundary,
                                    json_extract(value, '$[3]') AS oldest_kept
                                FROM json_each(?)
                            ),
                            -- A bucket before the floor has enough newer ones here to miss the limit.
                            -- Without it, the window carries a bay's whole history (#864).
                            quotas AS MATERIALIZED (
                                SELECT quotas.*, (
                                    SELECT julianday(bucket_start) FROM metric_rollups
                                    WHERE {' AND '.join(rollup_where)}
                                      AND (boundary IS NULL OR julianday({boundary_column}) < julianday(boundary))
                                    ORDER BY julianday(bucket_start) DESC
                                    LIMIT 1 OFFSET {limit + most_retained - 1}
                                ) AS floor
                                FROM bays AS quotas
                            ),
                            candidates AS (
                                SELECT
                                    NULL AS id,
                                    CASE WHEN metric_name IN (
                                        'bytes_read', 'bytes_written', 'power_on_hours'
                                    ) THEN last_observed_at ELSE bucket_start END AS observed_at,
                                    bucket_start AS _bucket_start,
                                    system_id, system_label, enclosure_key, enclosure_id,
                                    enclosure_label, slot, slot_label, metric_name,
                                    NULL AS value_integer,
                                    CASE WHEN metric_name IN (
                                        'bytes_read', 'bytes_written', 'power_on_hours'
                                    ) THEN last_value ELSE value_sum / sample_count END AS value_real,
                                    device_name, serial, model, state, gptid,
                                    persistent_id_label,
                                    NULLIF(disk_identity_key, '') AS disk_identity_key,
                                    logical_unit_id, sas_address,
                                    bucket_seconds AS rollup_seconds,
                                    sample_count, value_min, value_max,
                                    value_sum AS _value_sum,
                                    last_value AS _last_value,
                                    last_observed_at AS _last_observed_at,
                                    quotas.remaining AS remaining,
                                    quotas.boundary AS boundary,
                                    quotas.oldest_kept AS oldest_kept,
                                    {retained_expression} AS retained
                                FROM quotas CROSS JOIN metric_rollups
                                WHERE {' AND '.join(rollup_where)}
                                  AND (floor IS NULL OR julianday(bucket_start) >= floor)
                            ),
                            ranked AS (
                                SELECT candidates.*,
                                       SUM(CASE WHEN retained = 0 THEN 1 ELSE 0 END) OVER (
                                           PARTITION BY slot, metric_name
                                           ORDER BY julianday(observed_at) DESC, julianday(_bucket_start) DESC
                                           ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                                       ) AS new_row_number
                                FROM candidates
                                WHERE retained = 1
                                   OR boundary IS NULL
                                   OR julianday(observed_at) < julianday(boundary)
                            )
                            SELECT * FROM ranked
                            WHERE retained = 1 OR new_row_number <= remaining
                               -- Buckets newer than one already kept can replace it (#2043).
                               OR (
                                   new_row_number <= {limit}
                                   AND julianday(_bucket_start) > julianday(oldest_kept)
                               )
                            """,
                            [
                                quota_json,
                                *rollup_parameters,
                                *rollup_parameters,
                            ],
                        ).fetchall()
                    for row in rows:
                        item = dict(row)
                        for query_field in (
                            "remaining",
                            "boundary",
                            "oldest_kept",
                            "retained",
                            "new_row_number",
                        ):
                            item.pop(query_field, None)
                        item["value"] = item["value_real"]
                        slot = int(item["slot"])
                        current_rollups.setdefault(slot, []).append(item)
        payload_by_slot: dict[int, dict[str, Any]] = {}
        for slot in slot_numbers:
            events = newest_events.rows(slot)
            metrics: dict[str, list[dict[str, Any]]] = {}
            sample_counts: dict[str, int] = {}
            latest_values: dict[str, Any] = {}
            for metric_name, limit in metric_limits.items():
                samples = newest_raw[metric_name].rows(slot)
                before = str(samples[-1]["observed_at"]) if samples else None
                hourly_added = False
                for bucket_seconds in (3600, 86400):
                    if len(samples) >= limit:
                        break
                    boundary = None
                    if before:
                        boundary = (
                            _utc_day_start(before)
                            if bucket_seconds == 86400 and hourly_added
                            else before
                        )
                    candidates = sorted(
                        self._merge_rollup_rows(
                            rollups_by_metric_interval_slot[metric_name][bucket_seconds].get(slot, [])
                        ),
                        key=lambda item: _parse_catalog_timestamp(item["observed_at"]),
                        reverse=True,
                    )
                    additions = [
                        item
                        for item in candidates
                        if boundary is None
                        or _parse_catalog_timestamp(item["observed_at"])
                        < _parse_catalog_timestamp(boundary)
                    ][: max(0, limit - len(samples))]
                    for item in additions:
                        item.pop("_bucket_start", None)
                    samples.extend(additions)
                    if additions:
                        hourly_added = hourly_added or bucket_seconds == 3600
                        before = str(additions[-1]["observed_at"])
                metrics[metric_name] = samples
                sample_counts[metric_name] = len(samples)
                latest_values[metric_name] = samples[0].get("value") if samples else None
            payload_by_slot[slot] = {
                "events": events,
                "metrics": metrics,
                "sample_counts": sample_counts,
                "latest_values": latest_values,
            }
            apply_observations(payload_by_slot[slot], observations.get(slot))
        return payload_by_slot

    def _list_metric_samples_by_filter(
        self,
        *,
        where_clauses: list[str],
        parameters: list[Any],
        limit: int,
        since: str | None,
        hot_connection: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        samples = self._list_raw_metric_samples_by_filter(
            where_clauses=where_clauses,
            parameters=parameters,
            limit=limit,
            since=since,
            hot_connection=hot_connection,
        )
        if len(samples) >= limit:
            return samples[:limit]

        before = str(samples[-1]["observed_at"]) if samples else None
        hourly_rollup_added = False
        for bucket_seconds in (3600, 86400):
            remaining = limit - len(samples)
            if remaining <= 0:
                break
            rollup_where = [*where_clauses, "bucket_seconds = ?"]
            rollup_parameters: list[Any] = [*parameters, bucket_seconds]
            if since is not None:
                rollup_where.append("julianday(bucket_start) >= julianday(?)")
                rollup_parameters.append(since)
            if before:
                boundary = (
                    _utc_day_start(before)
                    if bucket_seconds == 86400 and hourly_rollup_added
                    else before
                )
                rollup_where.append(
                    "julianday(CASE WHEN metric_name IN ('bytes_read', 'bytes_written', 'power_on_hours')"
                    " THEN last_observed_at ELSE bucket_start END) < julianday(?)"
                )
                rollup_parameters.append(boundary)
            paths = (self.hot_path, *self._selected_segment_paths(since=since))
            # Select logical points before hydrating fragments. As in the scope
            # reader, filling the quota must not stop completion of retained keys.
            # Each source contributes at most `remaining` keys, and the retained
            # set is trimmed after each source. Ties retain source precedence.
            retained_keys: dict[tuple[Any, ...], None] = {}
            for rows in self._limited_source_rows(
                paths,
                limit=remaining,
                timestamp_field="_bucket_start",
                hot_connection=hot_connection,
                identity=self._rollup_key,
                fetch=lambda connection: [
                    dict(row)
                    for row in connection.execute(
                        f"""
                        SELECT bucket_seconds AS rollup_seconds,
                               bucket_start AS _bucket_start, system_id,
                               enclosure_key, slot, metric_name, disk_identity_key
                        FROM metric_rollups
                        WHERE {' AND '.join(rollup_where)}
                        ORDER BY julianday(bucket_start) DESC, bucket_start,
                                 system_id, enclosure_key, slot, metric_name, disk_identity_key
                        LIMIT ?
                        """,
                        [*rollup_parameters, remaining],
                    ).fetchall()
                ],
            ):
                for row in rows:
                    retained_keys[self._rollup_key(row)] = None
                retained_keys = dict.fromkeys(sorted(
                    retained_keys, key=lambda key: _parse_catalog_timestamp(key[1]), reverse=True
                )[:remaining])
            if not retained_keys:
                continue
            # A fragment shares its key's bucket_start, so a segment whose
            # coverage ends before the oldest retained bucket holds none (#864).
            oldest_retained = min(_parse_catalog_timestamp(key[1]) for key in retained_keys)
            coverage_ends = self._segment_coverage_ends()
            paths = tuple(
                path
                for path in paths
                if (coverage_end := coverage_ends.get(path)) is None or coverage_end >= oldest_retained
            )
            # Drive hydration from retained keys. Tuple IN can scan the whole
            # interval on SQLite 3.45; CROSS JOIN keeps full primary-key lookups.
            query = """
                WITH retained(k0, k1, k2, k3, k4, k5, k6) AS (VALUES {key_values})
                SELECT
                    NULL AS id,
                    CASE
                        WHEN metric_name IN ('bytes_read', 'bytes_written', 'power_on_hours')
                        THEN last_observed_at
                        ELSE bucket_start
                    END AS observed_at,
                    bucket_start AS _bucket_start,
                    system_id,
                    system_label,
                    enclosure_key,
                    enclosure_id,
                    enclosure_label,
                    slot,
                    slot_label,
                    metric_name,
                    NULL AS value_integer,
                    CASE
                        WHEN metric_name IN ('bytes_read', 'bytes_written', 'power_on_hours')
                        THEN last_value
                        ELSE value_sum / sample_count
                    END AS value_real,
                    device_name,
                    serial,
                    model,
                    state,
                    gptid,
                    persistent_id_label,
                    NULLIF(disk_identity_key, '') AS disk_identity_key,
                    logical_unit_id,
                    sas_address,
                    bucket_seconds AS rollup_seconds,
                    sample_count,
                    value_min,
                    value_max,
                    value_sum AS _value_sum,
                    last_value AS _last_value,
                    last_observed_at AS _last_observed_at
                FROM retained
                CROSS JOIN metric_rollups
                    ON metric_rollups.bucket_seconds = retained.k0
                   AND metric_rollups.bucket_start = retained.k1
                   AND metric_rollups.system_id = retained.k2
                   AND metric_rollups.enclosure_key = retained.k3
                   AND metric_rollups.slot = retained.k4
                   AND metric_rollups.metric_name = retained.k5
                   AND metric_rollups.disk_identity_key = retained.k6
                LIMIT ?
            """
            rollups: list[dict[str, Any]] = []
            keys = list(retained_keys)
            for path in paths:
                with self._query_connection(path, hot_connection) as connection:
                    # Seven primary-key fields plus the LIMIT bind. Keep each
                    # statement compatible with SQLite's legacy 999-variable cap
                    # and with a lower connection-specific limit.
                    variable_limit = min(999, connection.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER))
                    chunk_size = (variable_limit - 1) // 7
                    if chunk_size < 1:
                        raise ValueError("Segmented history query SQLite variable limit is too small.")
                    for offset in range(0, len(keys), chunk_size):
                        chunk = keys[offset:offset + chunk_size]
                        key_values = ", ".join("(?, ?, ?, ?, ?, ?, ?)" for _ in chunk)
                        # The primary key guarantees at most one fragment per
                        # selected key per source. Unselected identities cannot
                        # consume this quota, even in the same bucket.
                        rows = connection.execute(
                            query.format(key_values=key_values),
                            [*(value for key in chunk for value in key), len(chunk)],
                        ).fetchall()
                        rollups.extend(dict(row) for row in rows)
            rollups = self._merge_rollup_rows(rollups)
            if before:
                boundary_dt = _parse_catalog_timestamp(boundary)
                rollups = [
                    row for row in rollups
                    if _parse_catalog_timestamp(row["observed_at"]) < boundary_dt
                ]
            rollups.sort(
                key=lambda row: _parse_catalog_timestamp(row["observed_at"]),
                reverse=True,
            )
            rollups = rollups[:remaining]
            for rollup in rollups:
                rollup["value"] = rollup["value_real"]
                rollup["bucket_start"] = rollup.pop("_bucket_start")
            samples.extend(rollups)
            if rollups:
                if bucket_seconds == 3600:
                    hourly_rollup_added = True
                before = str(rollups[-1]["observed_at"])
        return samples[:limit]
