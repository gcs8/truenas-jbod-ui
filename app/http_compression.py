"""Pure ASGI HTTP compression and versioned static cache headers."""

from __future__ import annotations

import gzip
import threading
from collections import OrderedDict

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_INCOMPRESSIBLE_PREFIXES = (
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
    "video/",
    "audio/",
)
_INCOMPRESSIBLE_TYPES = frozenset(
    {
        "application/zip",
        "application/x-zip-compressed",
        "application/gzip",
        "application/x-gzip",
        "application/zstd",
        "application/x-zstd",
        "application/x-7z-compressed",
        "application/octet-stream",
        "application/x-tar",
        "font/woff2",
    }
)
_STATIC_GZIP_CACHE_MAX_ENTRIES = 64
_STATIC_GZIP_CACHE_MAX_BYTES = 16 * 1024 * 1024


def _accepts_gzip(scope: Scope) -> bool:
    for raw_key, raw_value in scope.get("headers") or ():
        if raw_key.lower() == b"accept-encoding":
            text = raw_value.decode("latin-1", errors="ignore").lower()
            for part in text.split(","):
                token = part.split(";", 1)[0].strip()
                if token == "gzip":
                    if ";q=0" in part.replace(" ", ""):
                        return False
                    return True
    return False


def _is_compressible_media_type(content_type: str | None) -> bool:
    if not content_type:
        return True
    media = content_type.split(";", 1)[0].strip().lower()
    if media in _INCOMPRESSIBLE_TYPES:
        return False
    return not media.startswith(_INCOMPRESSIBLE_PREFIXES)


def _has_version_query(scope: Scope) -> bool:
    raw_query = scope.get("query_string") or b""
    if not raw_query:
        return False
    for part in raw_query.split(b"&"):
        if part.startswith(b"v=") and len(part) > 2:
            return True
    return False


class SmartGZipMiddleware:
    """Pure ASGI gzip compression and immutable caching for versioned static assets.

    - Only compresses when the client sends ``Accept-Encoding: gzip``.
    - Never compresses already-compressed binary payloads (ZIP, 7z, zstd, PNG/JPEG).
    - Adds ``Cache-Control: public, max-age=31536000, immutable`` to versioned
      ``/static/*?v=...`` responses when no explicit Cache-Control header is set.
    - Caches compressed bytes of immutable static assets in a bounded LRU so
      repeated static requests skip re-compression.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        minimum_size: int = 512,
        compresslevel: int = 5,
    ) -> None:
        self.app = app
        self.minimum_size = max(0, int(minimum_size))
        self.compresslevel = max(1, min(9, int(compresslevel)))
        self._static_cache: OrderedDict[tuple[str, str, str, int], bytes] = OrderedDict()
        self._static_cache_bytes = 0
        self._static_cache_lock = threading.Lock()

    def _get_or_compress_static(
        self,
        cache_key: tuple[str, str, str, int],
        body: bytes,
    ) -> bytes:
        with self._static_cache_lock:
            cached = self._static_cache.get(cache_key)
            if cached is not None:
                self._static_cache.move_to_end(cache_key)
                return cached
        compressed = gzip.compress(body, compresslevel=self.compresslevel)
        if len(compressed) <= _STATIC_GZIP_CACHE_MAX_BYTES // 4:
            with self._static_cache_lock:
                existing = self._static_cache.get(cache_key)
                if existing is not None:
                    self._static_cache.move_to_end(cache_key)
                    return existing
                self._static_cache[cache_key] = compressed
                self._static_cache_bytes += len(compressed)
                while (
                    len(self._static_cache) > _STATIC_GZIP_CACHE_MAX_ENTRIES
                    or self._static_cache_bytes > _STATIC_GZIP_CACHE_MAX_BYTES
                ):
                    _, evicted = self._static_cache.popitem(last=False)
                    self._static_cache_bytes -= len(evicted)
        return compressed

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "")
        is_static = path.startswith("/static/")
        versioned_static = is_static and _has_version_query(scope)
        wants_gzip = _accepts_gzip(scope)

        if not wants_gzip and not versioned_static:
            await self.app(scope, receive, send)
            return

        start_message: Message | None = None
        buffered_chunks: list[bytes] = []
        buffered_len = 0
        passthrough = False
        static_cache_key: tuple[str, str, str, int] | None = None

        async def send_wrapper(message: Message) -> None:
            nonlocal start_message, buffered_len, passthrough, static_cache_key
            msg_type = message["type"]
            if msg_type == "http.response.start":
                status = int(message.get("status", 200))
                headers = MutableHeaders(scope=message)
                if versioned_static and status == 200 and "cache-control" not in headers:
                    headers["Cache-Control"] = "public, max-age=31536000, immutable"

                if not wants_gzip or status < 200 or status in (204, 304):
                    passthrough = True
                    await send(message)
                    return

                raw_headers = Headers(raw=message.get("headers") or [])
                if "content-encoding" in raw_headers or not _is_compressible_media_type(
                    raw_headers.get("content-type")
                ):
                    passthrough = True
                    await send(message)
                    return

                content_length_raw = raw_headers.get("content-length")
                if content_length_raw is not None:
                    try:
                        if int(content_length_raw) < self.minimum_size:
                            passthrough = True
                            await send(message)
                            return
                    except ValueError:
                        pass

                if is_static and status == 200:
                    etag = raw_headers.get("etag") or ""
                    last_mod = raw_headers.get("last-modified") or ""
                    if etag or last_mod:
                        try:
                            cl = int(content_length_raw) if content_length_raw else 0
                        except ValueError:
                            cl = 0
                        static_cache_key = (path, etag, last_mod, cl)

                start_message = message
                return

            if msg_type == "http.response.body":
                if passthrough or start_message is None:
                    await send(message)
                    return
                chunk = message.get("body", b"")
                if chunk:
                    buffered_chunks.append(chunk)
                    buffered_len += len(chunk)
                if message.get("more_body", False):
                    return

                body = b"".join(buffered_chunks) if len(buffered_chunks) > 1 else (buffered_chunks[0] if buffered_chunks else b"")
                buffered_chunks.clear()
                headers = MutableHeaders(scope=start_message)
                if len(body) >= self.minimum_size:
                    if static_cache_key is not None:
                        compressed = self._get_or_compress_static(static_cache_key, body)
                    else:
                        compressed = gzip.compress(body, compresslevel=self.compresslevel)
                    if len(compressed) < len(body):
                        body = compressed
                        headers["Content-Encoding"] = "gzip"
                        headers["Content-Length"] = str(len(body))
                        headers.add_vary_header("Accept-Encoding")
                await send(start_message)
                start_message = None
                await send({"type": "http.response.body", "body": body, "more_body": False})
                return

            await send(message)

        await self.app(scope, receive, send_wrapper)
