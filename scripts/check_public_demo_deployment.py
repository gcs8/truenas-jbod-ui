from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen


DEFAULT_MAX_BYTES = 8 * 1024 * 1024


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Read back a published public demo and require exact artifact bytes.")
    parser.add_argument("--url", required=True)
    parser.add_argument("--artifact", type=Path, default=Path("public-demo/index.html"))
    parser.add_argument("--llms", type=Path, help="Also check this file at llms.txt under the Pages URL.")
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    parser.add_argument("--max-attempts", type=int, default=6)
    parser.add_argument("--timeout-seconds", type=float, default=15.0)
    parser.add_argument("--retry-delay-seconds", type=float, default=5.0)
    return parser.parse_args()


def read_bounded(url: str, *, content_type: str, max_bytes: int, timeout_seconds: float) -> bytes:
    request = Request(
        url,
        headers={
            "Accept": content_type,
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "User-Agent": "truenas-jbod-ui-pages-readback/1",
        },
    )
    with urlopen(request, timeout=timeout_seconds) as response:
        if response.status != 200:
            raise ValueError(f"published URL returned HTTP {response.status}")
        actual_type = response.headers.get_content_type()
        if actual_type != content_type:
            raise ValueError(f"published URL returned {actual_type}, expected {content_type}")
        declared_length = response.headers.get("Content-Length")
        if declared_length is not None and int(declared_length) > max_bytes:
            raise ValueError("published response exceeds byte limit")
        payload = response.read(max_bytes + 1)
        if len(payload) > max_bytes:
            raise ValueError("published response exceeds byte limit")
        return payload


def validate_url(url: str) -> None:
    parsed = urlsplit(url)
    if parsed.scheme == "https":
        return
    if parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}:
        return
    raise ValueError("published URL must use HTTPS outside loopback tests")


def require_exact_bytes(url: str, artifact: bytes, *, name: str, content_type: str, args: argparse.Namespace) -> None:
    last_error: Exception | None = None
    for attempt in range(args.max_attempts):
        try:
            published = read_bounded(
                url, content_type=content_type, max_bytes=args.max_bytes, timeout_seconds=args.timeout_seconds
            )
            if published != artifact:
                raise ValueError(f"{name} bytes do not match the checked artifact")
            return
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
            last_error = exc
            if attempt + 1 < args.max_attempts:
                time.sleep(args.retry_delay_seconds)
            continue
    raise ValueError(f"{name} readback failed after {args.max_attempts} attempt(s): {last_error}")


def main() -> int:
    args = parse_args()
    llms_digest: str | None = None
    try:
        validate_url(args.url)
        if args.max_bytes < 1:
            raise ValueError("max bytes must be positive")
        if args.max_attempts < 1:
            raise ValueError("max attempts must be at least one")
        artifact = args.artifact.read_bytes()
        if len(artifact) > args.max_bytes:
            raise ValueError("artifact exceeds byte limit")
        if not artifact.startswith(b"<!-- public-demo-source-parity "):
            raise ValueError("artifact source parity manifest is missing")
        source_revision_match = re.search(rb'"source_revision":"([0-9a-f]{40})"', artifact[:16384])
        if source_revision_match is None:
            raise ValueError("artifact source revision is missing")

        require_exact_bytes(args.url, artifact, name="published", content_type="text/html", args=args)
        text = artifact.decode("utf-8")
        for marker in ("Demo data", "Source revision", "Build ID"):
            if marker not in text:
                raise ValueError(f"published demo is missing marker: {marker}")
        if args.llms is not None:
            llms = args.llms.read_bytes()
            if len(llms) > args.max_bytes:
                raise ValueError("llms.txt exceeds byte limit")
            require_exact_bytes(
                urljoin(args.url.rstrip("/") + "/", "llms.txt"),
                llms,
                name="llms.txt",
                content_type="text/plain",
                args=args,
            )
            llms_digest = hashlib.sha256(llms).hexdigest()
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"Public demo deployment check failed: {exc}", file=sys.stderr)
        return 1

    print(
        "Public demo deployment: PASS "
        f"(exact byte match, sha256={hashlib.sha256(artifact).hexdigest()}, "
        f"Source revision={source_revision_match.group(1).decode('ascii')})"
    )
    if llms_digest is not None:
        print(f"llms.txt exact byte match (sha256={llms_digest})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
