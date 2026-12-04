from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest


ROOT = Path(__file__).resolve().parents[1]


class _Handler(BaseHTTPRequestHandler):
    payload = b""
    llms: bytes | None = None
    llms_content_type = "text/plain"

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] != "/truenas-jbod-ui/":
            if self.path != "/truenas-jbod-ui/llms.txt" or self.llms is None:
                self.send_response(404)
                self.end_headers()
                return
            payload, content_type = self.llms, self.llms_content_type
        else:
            payload, content_type = self.payload, "text/html"
        self.send_response(200)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        del format, args
        return


class PublicDemoDeploymentCheckTests(unittest.TestCase):
    def run_checker(self, url: str, artifact: Path, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "scripts/check_public_demo_deployment.py",
                "--url",
                url,
                "--artifact",
                str(artifact),
                "--max-attempts",
                "1",
                "--timeout-seconds",
                "3",
                *extra,
            ],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_exact_published_bytes_pass_at_pages_subpath(self) -> None:
        payload = (ROOT / "public-demo/index.html").read_bytes()
        _Handler.payload = payload
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = self.run_checker(
                f"http://127.0.0.1:{server.server_port}/truenas-jbod-ui/",
                ROOT / "public-demo/index.html",
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("exact byte match", result.stdout)
        self.assertIn("Source revision", result.stdout)

    def test_changed_published_bytes_fail_closed(self) -> None:
        payload = (ROOT / "public-demo/index.html").read_bytes()
        _Handler.payload = payload + b"\n"
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = self.run_checker(
                f"http://127.0.0.1:{server.server_port}/truenas-jbod-ui/",
                ROOT / "public-demo/index.html",
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("published bytes do not match", result.stderr)

    def test_llms_readback_requires_exact_plain_text_at_the_pages_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            llms = Path(temp_dir) / "llms.txt"
            llms.write_bytes(b"# Project\n\n> Summary.\n")
            for label, payload, content_type, expected in (
                ("exact", llms.read_bytes(), "text/plain", "llms.txt exact byte match"),
                ("changed", b"# Changed\n", "text/plain", "llms.txt bytes do not match"),
                ("wrong type", llms.read_bytes(), "text/html", "expected text/plain"),
                ("missing", None, "text/plain", "HTTP Error 404"),
            ):
                with self.subTest(label=label):
                    class Handler(_Handler):
                        pass

                    Handler.payload = (ROOT / "public-demo/index.html").read_bytes()
                    Handler.llms = payload
                    Handler.llms_content_type = content_type
                    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
                        thread = threading.Thread(target=server.serve_forever, daemon=True)
                        thread.start()
                        try:
                            result = self.run_checker(
                                f"http://127.0.0.1:{server.server_port}/truenas-jbod-ui/",
                                ROOT / "public-demo/index.html",
                                "--llms", str(llms),
                            )
                        finally:
                            server.shutdown()
                            thread.join(timeout=3)
                    self.assertEqual(result.returncode, 0 if label == "exact" else 1, result.stderr)
                    self.assertIn(expected, result.stdout + result.stderr)

    def test_non_html_or_oversized_artifact_is_rejected_before_fetch(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            artifact = Path(temp_dir) / "index.html"
            artifact.write_bytes(b"x" * 1025)
            result = subprocess.run(
                [
                    sys.executable,
                    "scripts/check_public_demo_deployment.py",
                    "--url",
                    "http://127.0.0.1:1/truenas-jbod-ui/",
                    "--artifact",
                    str(artifact),
                    "--max-bytes",
                    "1024",
                    "--max-attempts",
                    "1",
                ],
                cwd=ROOT,
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("artifact exceeds byte limit", result.stderr)


if __name__ == "__main__":
    unittest.main()
