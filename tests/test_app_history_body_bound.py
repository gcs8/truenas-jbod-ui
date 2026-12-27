from __future__ import annotations

import json
import unittest
from collections import deque
from unittest.mock import ANY, AsyncMock, patch

from app import main as app_main
from app import routes as app_routes

MAX_HISTORY_SCOPES_REQUEST_BYTES = 64 * 1024


class MainHistoryScopesBodyBoundTests(unittest.IsolatedAsyncioTestCase):
    async def _post(
        self,
        chunks: list[bytes],
        *,
        path: str = "/api/history/scopes/bundle",
        content_length: int | None = None,
        content_type: bytes | None = b"application/json",
    ) -> tuple[int, dict[str, object], int]:
        messages = deque(
            {
                "type": "http.request",
                "body": chunk,
                "more_body": index < len(chunks) - 1,
            }
            for index, chunk in enumerate(chunks)
        )
        receive_calls = 0
        response_messages: list[dict[str, object]] = []

        async def receive() -> dict[str, object]:
            nonlocal receive_calls
            if not messages:
                return {"type": "http.disconnect"}
            receive_calls += 1
            return messages.popleft()

        async def send(message: dict[str, object]) -> None:
            response_messages.append(message)

        headers = [(b"host", b"localhost"), (b"origin", b"http://localhost")]
        if content_type is not None:
            headers.append((b"content-type", content_type))
        if content_length is not None:
            headers.append((b"content-length", str(content_length).encode("ascii")))
        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
            "app": app_main.app,
        }
        await app_main.app(scope, receive, send)

        start = next(message for message in response_messages if message["type"] == "http.response.start")
        body = b"".join(
            message.get("body", b"")
            for message in response_messages
            if message["type"] == "http.response.body"
        )
        return int(start["status"]), json.loads(body), receive_calls

    async def test_notice_limit_applies_before_json_parsing_without_a_length(self) -> None:
        path = "/api/upgrade-notice/dismiss"
        body = b'{"version":"1"}'.ljust(MAX_HISTORY_SCOPES_REQUEST_BYTES)
        with patch.object(app_routes.upgrade_notice, "dismiss_notice", return_value=True) as dismiss:
            self.assertEqual((await self._post([body], path=path))[0], 200)
            status, payload, reads = await self._post([body, b"!", b"unread"], path=path)
        self.assertEqual((status, reads), (413, 2))
        self.assertIn("65536", payload["detail"])
        dismiss.assert_called_once()

    async def test_both_import_steps_limit_the_number_of_assignments(self) -> None:
        bundle = {"mappings": [{"slot": 0}] * 65_537}
        confirmed = {"bundle": bundle, "expected_revision": "0" * 64, "import_digest": "0" * 64, "confirmed": True}
        for suffix, document in (("/preview", bundle), ("", confirmed)):
            status, payload, _ = await self._post([json.dumps(document).encode()], path="/api/mappings/import" + suffix)
            self.assertEqual(status, 413)
            self.assertIn("65536", payload["detail"])
        # A file full of broken rows names the first one, not every one.
        status, payload, _ = await self._post([json.dumps({"mappings": [{}] * 1000}).encode()], path="/api/mappings/import/preview")
        self.assertEqual((status, len(payload["detail"]) < 3000), (422, True))

    async def test_declared_oversize_is_rejected_without_receive_or_backend_work(self) -> None:
        with patch.object(app_routes, "get_history_backend") as get_history_backend:
            status, payload, receive_calls = await self._post(
                [b"ignored"],
                content_length=MAX_HISTORY_SCOPES_REQUEST_BYTES + 1,
            )

        self.assertEqual(status, 413)
        self.assertEqual(
            payload,
            {
                "ok": False,
                "detail": "The request body cannot exceed 65536 bytes.",
                "request_id": ANY,
            },
        )
        self.assertEqual(receive_calls, 0)
        get_history_backend.assert_not_called()

    async def test_chunked_oversize_stops_immediately_after_crossing_bound(self) -> None:
        with patch.object(app_routes, "get_history_backend") as get_history_backend:
            status, payload, receive_calls = await self._post(
                [b"x" * MAX_HISTORY_SCOPES_REQUEST_BYTES, b"y", b"unread"],
            )

        self.assertEqual(status, 413)
        self.assertEqual(
            payload,
            {
                "ok": False,
                "detail": "The request body cannot exceed 65536 bytes.",
                "request_id": ANY,
            },
        )
        self.assertEqual(receive_calls, 2)
        get_history_backend.assert_not_called()

    async def test_malformed_json_returns_stable_bounded_error(self) -> None:
        with patch.object(app_routes, "get_history_backend") as get_history_backend:
            status, payload, receive_calls = await self._post([b"{"])

        self.assertEqual(status, 422)
        self.assertEqual(
            payload,
            {
                "ok": False,
                "detail": "History request must be valid JSON.",
                "request_id": ANY,
            },
        )
        self.assertEqual(receive_calls, 1)
        get_history_backend.assert_not_called()

    async def test_in_limit_invalid_shape_returns_stable_bounded_error(self) -> None:
        with patch.object(app_routes, "get_history_backend") as get_history_backend:
            status, payload, receive_calls = await self._post([b"{}"])

        self.assertEqual(status, 422)
        self.assertEqual(
            payload,
            {
                "ok": False,
                "detail": "History request body is invalid.",
                "request_id": ANY,
            },
        )
        self.assertEqual(receive_calls, 1)
        get_history_backend.assert_not_called()

    async def test_valid_in_limit_body_still_reaches_backend(self) -> None:
        request_document = {
            "scopes": [
                {
                    "system_id": "synthetic",
                    "enclosure_id": "front",
                    "slots": [0],
                }
            ],
            "metrics": ["temperature_c"],
            "since": "2026-01-01T00:00:00+00:00",
            "event_limit": 0,
            "metric_limit": 24,
        }
        body = json.dumps(request_document).encode("utf-8")
        backend = AsyncMock()
        backend.get_scopes_history.return_value = {"ok": True}

        with patch.object(app_routes, "get_history_backend", return_value=backend):
            status, payload, receive_calls = await self._post(
                [body],
                content_length=len(body),
            )

        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True})
        self.assertEqual(receive_calls, 1)
        backend.get_scopes_history.assert_awaited_once_with(
            scopes=request_document["scopes"],
            metrics=request_document["metrics"],
            since=request_document["since"],
            event_limit=request_document["event_limit"],
            metric_limit=request_document["metric_limit"],
        )

    async def test_non_json_media_types_are_rejected_before_receive_or_backend_work(self) -> None:
        body = json.dumps(
            {
                "scopes": [
                    {
                        "system_id": "synthetic",
                        "enclosure_id": "front",
                        "slots": [0],
                    }
                ],
                "metrics": ["temperature_c"],
                "since": "2026-01-01T00:00:00+00:00",
                "event_limit": 0,
                "metric_limit": 24,
            }
        ).encode("utf-8")

        for content_type in (b"text/plain", b"application/octet-stream", None):
            backend = AsyncMock()
            backend.get_scopes_history.return_value = {"ok": True}
            with self.subTest(content_type=content_type), patch.object(
                app_routes,
                "get_history_backend",
                return_value=backend,
            ):
                status, payload, receive_calls = await self._post(
                    [body],
                    content_length=len(body),
                    content_type=content_type,
                )

            self.assertEqual(status, 415)
            self.assertEqual(
                payload,
                {
                    "ok": False,
                    "detail": "Send this request with Content-Type: application/json.",
                    "request_id": ANY,
                },
            )
            self.assertEqual(receive_calls, 0)
            backend.get_scopes_history.assert_not_awaited()

    async def test_json_compatible_media_types_reach_backend(self) -> None:
        request_document = {
            "scopes": [
                {
                    "system_id": "synthetic",
                    "enclosure_id": "front",
                    "slots": [0],
                }
            ],
            "metrics": ["temperature_c"],
            "since": "2026-01-01T00:00:00+00:00",
            "event_limit": 0,
            "metric_limit": 24,
        }
        body = json.dumps(request_document).encode("utf-8")

        for content_type in (
            b"application/json; charset=utf-8",
            b"application/vnd.truenas.history+json",
        ):
            backend = AsyncMock()
            backend.get_scopes_history.return_value = {"ok": True}
            with self.subTest(content_type=content_type), patch.object(
                app_routes,
                "get_history_backend",
                return_value=backend,
            ):
                status, payload, receive_calls = await self._post(
                    [body],
                    content_length=len(body),
                    content_type=content_type,
                )

            self.assertEqual(status, 200)
            self.assertEqual(payload, {"ok": True})
            self.assertEqual(receive_calls, 1)
            backend.get_scopes_history.assert_awaited_once()

    async def test_openapi_retains_the_history_scopes_request_contract(self) -> None:
        request_schema = app_main.app.openapi()["paths"]["/api/history/scopes/bundle"]["post"]["requestBody"][
            "content"
        ]["application/json"]["schema"]

        self.assertEqual(request_schema["title"], "HistoryScopesProxyRequest")
        self.assertEqual(
            request_schema["properties"]["scopes"]["items"]["title"],
            "HistoryScopeProxyRequest",
        )
        self.assertNotIn("$defs", request_schema)


if __name__ == "__main__":
    unittest.main()
