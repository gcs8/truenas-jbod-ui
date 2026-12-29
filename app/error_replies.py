"""One shape for every error reply: ``{"ok": false, "detail": ..., "request_id": ...}``."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.utils import is_body_allowed_for_status_code
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response

from app.request_context import REQUEST_ID_HEADER, current_request_id, generate_request_id


def error_reply(
    detail: Any,
    status_code: int,
    *,
    headers: Mapping[str, str] | None = None,
    request_id: str | None = None,
    **fields: Any,
) -> Response:
    """The one error reply of all three services; ``fields`` are extras such as ``error`` or ``limit``."""
    correlation_id = request_id or current_request_id() or generate_request_id()
    reply_headers = {REQUEST_ID_HEADER: correlation_id, **(headers or {})}
    if not is_body_allowed_for_status_code(status_code):
        return Response(status_code=status_code, headers=reply_headers)
    return JSONResponse(
        {"ok": False, "detail": detail, "request_id": correlation_id, **fields},
        status_code=status_code,
        headers=reply_headers,
    )


def install_error_replies(app: FastAPI) -> None:
    """Also for the errors the router raises itself: unknown path, wrong method, invalid input."""

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException) -> Response:
        return error_reply(exc.detail, exc.status_code, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> Response:
        return error_reply(jsonable_encoder(exc.errors()), 422)
