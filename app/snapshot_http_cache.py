"""Pre-serialized JSON and weak ETag response cache for immutable snapshot models.

Avoids repeated ``model_dump(mode="json")`` + ``json.dumps()`` work on hot read
routes when serving an unchanged cached Pydantic snapshot, and returns HTTP 304
Not Modified when ``If-None-Match`` matches.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import threading
import weakref
from collections import OrderedDict
from typing import Any

from fastapi import Request
from fastapi.responses import Response
from pydantic import BaseModel

_MAX_MODEL_JSON_ENTRIES = 64
_MAX_INVENTORY_RESPONSE_ENTRIES = 64
_GZIP_MIN_BYTES = 512
_GZIP_LEVEL = 5

_LOCK = threading.Lock()
# Maps obj_id -> [weakref, raw_bytes, etag, gzip_bytes_or_none, warnings_tuple]
_MODEL_JSON_CACHE: OrderedDict[int, list[Any]] = OrderedDict()
# Maps (obj_id, overlay_key) -> [weakref, raw_bytes, etag, gzip_bytes_or_none]
_INVENTORY_RESPONSE_CACHE: OrderedDict[tuple[int, str], list[Any]] = OrderedDict()


def _model_warnings_snapshot(model: BaseModel) -> tuple[str, ...]:
    """Capture mutable top-level ``warnings`` so in-place appends invalidate caches."""
    warnings = getattr(model, "warnings", None)
    if isinstance(warnings, list):
        return tuple(warnings)
    return ()


def _request_accepts_gzip(request: Request) -> bool:
    accept_encoding = request.headers.get("accept-encoding")
    if not accept_encoding:
        return False
    for part in accept_encoding.lower().split(","):
        token = part.split(";", 1)[0].strip()
        if token == "gzip":
            return ";q=0" not in part.replace(" ", "")
    return False


def _build_cached_response(
    request: Request,
    raw_bytes: bytes,
    etag: str,
    cache_slot: list[Any] | None = None,
) -> Response:
    headers = {"ETag": etag, "Cache-Control": "no-cache", "Vary": "Accept-Encoding"}
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    if len(raw_bytes) >= _GZIP_MIN_BYTES and _request_accepts_gzip(request):
        gz = cache_slot[3] if cache_slot is not None else None
        if gz is None:
            compressed = gzip.compress(raw_bytes, compresslevel=_GZIP_LEVEL)
            gz = compressed if len(compressed) < len(raw_bytes) else b""
            if cache_slot is not None:
                cache_slot[3] = gz
        if gz:
            headers["Content-Encoding"] = "gzip"
            return Response(content=gz, media_type="application/json", headers=headers)
    return Response(content=raw_bytes, media_type="application/json", headers=headers)


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    target = etag.removeprefix("W/").strip()
    for candidate in if_none_match.split(","):
        cleaned = candidate.strip()
        if cleaned == "*":
            return True
        if cleaned.removeprefix("W/").strip() == target:
            return True
    return False


def _cached_model_entry(
    model: BaseModel,
    warnings_snapshot: tuple[str, ...] | None = None,
) -> list[Any]:
    obj_id = id(model)
    if warnings_snapshot is None:
        warnings_snapshot = _model_warnings_snapshot(model)
    with _LOCK:
        entry = _MODEL_JSON_CACHE.get(obj_id)
        if entry is not None and entry[0]() is model and entry[4] == warnings_snapshot:
            _MODEL_JSON_CACHE.move_to_end(obj_id)
            return entry

    # Pydantic v2 Rust-backed JSON serializer avoids allocating thousands of
    # intermediate Python dicts/lists on large multi-hundred-bay snapshots.
    raw_bytes = model.model_dump_json().encode("utf-8")
    etag = f'W/"{hashlib.sha256(raw_bytes).hexdigest()[:16]}"'
    try:
        ref: weakref.ref[Any] = weakref.ref(model)
    except TypeError:
        return [None, raw_bytes, etag, None, warnings_snapshot]

    slot: list[Any] = [ref, raw_bytes, etag, None, warnings_snapshot]
    with _LOCK:
        _MODEL_JSON_CACHE[obj_id] = slot
        _MODEL_JSON_CACHE.move_to_end(obj_id)
        while len(_MODEL_JSON_CACHE) > _MAX_MODEL_JSON_ENTRIES:
            _MODEL_JSON_CACHE.popitem(last=False)
    return slot


def cached_model_response(request: Request, model: BaseModel) -> Response:
    """Return a cached JSON response (or 304 Not Modified) for ``model``."""
    slot = _cached_model_entry(model)
    return _build_cached_response(request, slot[1], slot[2], slot)


def cached_inventory_response(
    request: Request,
    snapshot: BaseModel,
    *,
    retention: Any | None,
    runtime_warnings: list[str],
    write_policy: dict[str, Any],
    app_version: str,
) -> Response:
    """Return a cached ``/api/inventory`` JSON response (or 304 Not Modified)."""
    retention_tuple = (
        None
        if retention is None
        else (
            retention.source_disk_count,
            retention.rendered_unique_disk_count,
            retention.duplicate_disk_view_count,
            retention.unplaced_disk_count,
        )
    )
    warnings_snapshot = _model_warnings_snapshot(snapshot)
    overlay_key = json.dumps(
        [
            retention_tuple,
            warnings_snapshot,
            runtime_warnings,
            write_policy,
            app_version,
        ],
        sort_keys=True,
        separators=(",", ":"),
    )
    obj_id = id(snapshot)
    cache_key = (obj_id, overlay_key)
    with _LOCK:
        entry = _INVENTORY_RESPONSE_CACHE.get(cache_key)
        if entry is not None and entry[0]() is snapshot:
            _INVENTORY_RESPONSE_CACHE.move_to_end(cache_key)
            return _build_cached_response(request, entry[1], entry[2], entry)

    base_bytes = _cached_model_entry(snapshot, warnings_snapshot)[1]
    if retention is None and not runtime_warnings and base_bytes.endswith(b"}"):
        # Fast path: splice the two dynamic top-level keys directly onto the
        # Rust-serialized JSON object without parsing or re-dumping the slots.
        tail = (
            ',"write_policy":'
            + json.dumps(write_policy, separators=(",", ":"), ensure_ascii=False)
            + ',"app_version":'
            + json.dumps(app_version, separators=(",", ":"), ensure_ascii=False)
            + "}"
        ).encode("utf-8")
        body_bytes = base_bytes[:-1] + tail
    else:
        payload = json.loads(base_bytes)
        if retention is not None:
            payload["summary"].update(
                source_disk_count=retention.source_disk_count,
                rendered_unique_disk_count=retention.rendered_unique_disk_count,
                duplicate_disk_view_count=retention.duplicate_disk_view_count,
                unplaced_disk_count=retention.unplaced_disk_count,
            )
        if runtime_warnings:
            payload["warnings"] = [*runtime_warnings, *payload.get("warnings", [])]
        payload["write_policy"] = write_policy
        payload["app_version"] = app_version
        body_bytes = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    etag = f'W/"{hashlib.sha256(body_bytes).hexdigest()[:16]}"'
    try:
        ref: weakref.ref[Any] | None = weakref.ref(snapshot)
    except TypeError:
        ref = None
    slot: list[Any] | None = None
    if ref is not None:
        slot = [ref, body_bytes, etag, None]
        with _LOCK:
            _INVENTORY_RESPONSE_CACHE[cache_key] = slot
            _INVENTORY_RESPONSE_CACHE.move_to_end(cache_key)
            while len(_INVENTORY_RESPONSE_CACHE) > _MAX_INVENTORY_RESPONSE_ENTRIES:
                _INVENTORY_RESPONSE_CACHE.popitem(last=False)

    return _build_cached_response(request, body_bytes, etag, slot)
