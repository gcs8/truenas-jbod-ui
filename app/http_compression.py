"""Pure ASGI HTTP compression."""

from __future__ import annotations

import asyncio
import gzip
import re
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
_OFFLOAD_BUDGET_BYTES = 64 * 1024 * 1024
_offload_bytes_in_use = 0


def accepts_gzip(headers: Headers) -> bool:
    wildcard = False
    for value in headers.getlist("accept-encoding"):
        for part in value.lower().split(","):
            coding, separator, weight = part.strip().partition(";")
            coding = coding.strip()
            if coding not in {"gzip", "*"}:
                continue
            allowed = True
            if separator:
                q = re.fullmatch(r"q\s*=\s*(0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)", weight.strip())
                allowed = q is not None and float(q[1]) > 0
            if coding == "gzip":
                return allowed
            wildcard = allowed
    return wildcard


async def compress_body(body: bytes, compresslevel: int) -> bytes | None:
    global _offload_bytes_in_use
    size = len(body)
    if size < 256 * 1024:
        return gzip.compress(body, compresslevel=compresslevel)
    if _offload_bytes_in_use + size > _OFFLOAD_BUDGET_BYTES:
        return None

    async def compress_and_release() -> bytes:
        global _offload_bytes_in_use
        try:
            return await asyncio.to_thread(gzip.compress, body, compresslevel=compresslevel)
        finally:
            _offload_bytes_in_use -= size

    _offload_bytes_in_use += size
    worker = asyncio.create_task(compress_and_release())
    # Cancelling the request cannot stop gzip's thread. Keep its bytes charged
    # and observe its result even if the request is no longer waiting.
    worker.add_done_callback(lambda done: None if done.cancelled() else done.exception())
    await asyncio.wait((worker,))
    return worker.result()


def _is_compressible_media_type(content_type: str | None) -> bool:
    if not content_type:
        return True
    media = content_type.split(";", 1)[0].strip().lower()
    if media in _INCOMPRESSIBLE_TYPES:
        return False
    return not media.startswith(_INCOMPRESSIBLE_PREFIXES)


class SmartGZipMiddleware:
    """Compress complete bodies and cache compressed static assets by their validators."""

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

    async def _get_or_compress_static(
        self,
        cache_key: tuple[str, str, str, int],
        body: bytes,
    ) -> bytes | None:
        with self._static_cache_lock:
            cached = self._static_cache.get(cache_key)
            if cached is not None:
                self._static_cache.move_to_end(cache_key)
                return cached
        compressed = await compress_body(body, self.compresslevel)
        if compressed is not None and len(compressed) <= _STATIC_GZIP_CACHE_MAX_BYTES // 4:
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
        if scope.get("type") != "http" or not accepts_gzip(Headers(scope=scope)):
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "")
        is_static = path.startswith("/static/")
        start_message: Message | None = None
        buffered_chunks: list[bytes] = []
        has_content_length = False
        static_cache_key: tuple[str, str, str, int] | None = None

        async def send_wrapper(message: Message) -> None:
            nonlocal start_message, has_content_length, static_cache_key
            msg_type = message["type"]
            if msg_type == "http.response.start":
                status = int(message.get("status", 200))
                raw_headers = Headers(raw=message.get("headers") or [])
                if (
                    status < 200 or status in (204, 206, 304)
                    or "content-range" in raw_headers or "content-encoding" in raw_headers
                    or not _is_compressible_media_type(raw_headers.get("content-type"))
                ):
                    await send(message)
                    return

                try:
                    content_length = int(raw_headers["content-length"])
                except (KeyError, ValueError):
                    content_length = None
                has_content_length = content_length is not None
                if content_length is not None and content_length < self.minimum_size:
                    await send(message)
                    return

                if is_static and status == 200:
                    etag = raw_headers.get("etag") or ""
                    last_mod = raw_headers.get("last-modified") or ""
                    if etag or last_mod:
                        static_cache_key = (path, etag, last_mod, content_length or 0)

                start_message = message
                return

            if msg_type == "http.response.body":
                if start_message is None:
                    await send(message)
                    return
                body = message.get("body", b"")
                if message.get("more_body", False):
                    if has_content_length:
                        buffered_chunks.append(body)
                    else:
                        # Unknown-length streams must deliver their first chunk immediately.
                        await send(start_message)
                        start_message = None
                        await send(message)
                    return

                if buffered_chunks:
                    buffered_chunks.append(body)
                    body = b"".join(buffered_chunks)
                    buffered_chunks.clear()
                headers = MutableHeaders(scope=start_message)
                if len(body) >= self.minimum_size:
                    if static_cache_key is not None:
                        compressed = await self._get_or_compress_static(static_cache_key, body)
                    else:
                        compressed = await compress_body(body, self.compresslevel)
                    if compressed is not None and len(compressed) < len(body):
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
