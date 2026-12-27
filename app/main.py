from __future__ import annotations

import asyncio
import codecs
import json
import threading
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.requests import ClientDisconnect
from starlette.routing import get_route_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import __version__
from app.compose_profiles import profile_selected
from app.config import Settings, current_service_role, get_settings
from app.env_values import env_is_set
from app.error_replies import error_reply, install_error_replies
from app.http_compression import SmartGZipMiddleware
from app.http_auth import configured_origin_identity
from app.logging_config import configure_logging
from app.metrics import install_metrics
from app.perf import install_perf_timing_middleware
from app.read_ui_auth_config import load_read_ui_auth_settings
from app.route_support import (
    BASE_DIR,
    SETTINGS_RUNTIME,
    after_config_reload,
    EXCEPTION_RESPONSES,
    get_inventory_registry,
    get_release_status_service,
    logger,
    mapped_exception_handler,
    mapping_durability_exception_handler,
    mapping_read_busy_exception_handler,
    mapping_scope_conflict_exception_handler,
    split_known_hosts_paths,
    ui_writable_directories,
    warm_admin_probe,
)
from app.router_inclusion import include_router_preserving_route_objects
from app.routes import build_router, read_limited_request_body
from app.services.json_state_budget import MAX_JSON_STATE_FILE_BYTES
from app.settings_reload import install_config_reload
from app.services.backup_health import backup_status_available
from app.services.mapping_store import (
    MappingDurabilityError,
    MappingReadBusy,
    MappingScopeConflict,
)
from app.services.profile_registry import build_profile_reference_warnings
from app.services.ssh_key_manager import configured_key_paths, configured_platform_keys, private_key_warnings
from app.services.storage_writability import (
    check_known_hosts_files,
    probe_writable_directories,
)


def warn_if_history_checks_releases(settings: Settings) -> None:
    """History has no access to config.yaml, which holds credentials, so only .env reaches it (#2021)."""
    if (
        not settings.app.release_check_enabled
        and not env_is_set("RELEASE_CHECK_ENABLED")
        and settings.history.service_url
        and profile_selected("history", settings.history.service_url) is not False
    ):
        logger.warning(
            "app.release_check_enabled in config.yaml turns off the update check of the main UI and Admin only. "
            "History can still ask GitHub. Set RELEASE_CHECK_ENABLED=false in .env to turn it off everywhere."
        )


_IMPORT_PATHS = {"/api/mappings/import", "/api/mappings/import/preview"}
MAX_IMPORTED_MAPPINGS = 65_536  # Sixteen fully populated 4,096-bay shelves.


class _MappingCount:
    """Assignments are the only array in either import. Count its separators
    while reading, not the commas inside a row or quoted notes. JSON validation
    stays with FastAPI.
    """

    def __init__(self) -> None:
        self.prefix = b""
        self.decoder = None
        self.quoted = self.escaped = False
        self.depth = self.commas = 0

    def __call__(self, chunk: bytes) -> None:
        if self.decoder is None:
            chunk = self.prefix + chunk
            if len(chunk) < 4:
                self.prefix = chunk
                return
            # Match json.loads even when the encoding signature spans chunks.
            self.decoder = codecs.getincrementaldecoder(json.detect_encoding(chunk))(errors="replace")
        for char in self.decoder.decode(chunk):
            if self.escaped:
                self.escaped = False
            elif self.quoted and char == "\\":
                self.escaped = True
            elif char == '"':
                self.quoted = not self.quoted
            elif self.quoted:
                continue
            elif not self.depth and char == "[":
                self.depth, self.commas = 1, 0
            elif self.depth and char in "[{":
                self.depth += 1
            elif self.depth and char in "]}":
                self.depth -= 1
            elif self.depth == 1 and char == ",":
                self.commas += 1
                if self.commas >= MAX_IMPORTED_MAPPINGS:
                    raise HTTPException(413, f"Import at most {MAX_IMPORTED_MAPPINGS} bay assignments at a time.")


def _body_limit(path: str) -> int:
    if path in _IMPORT_PATHS:
        # Even a whole mapping store fits, with room for the confirmation.
        return MAX_JSON_STATE_FILE_BYTES + 1024 * 1024
    if path in {"/api/export/enclosure-snapshot", "/api/export/enclosure-snapshot/estimate"}:
        return 1024 * 1024  # Two lists of 128 identifiers, up to 256 characters each.
    if path.endswith("/smart-batch"):
        return 64 * 1024  # Up to 4,096 bay numbers.
    return 8192  # Includes four 256-character assignment fields, even JSON-escaped.


class RequestBodyLimit:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = get_route_path(scope)
        # History already uses the same reader after checking the media type.
        if scope["method"] == "POST" and path == "/api/history/scopes/bundle":
            return await self.app(scope, receive, send)
        limit = _body_limit(path)
        body: bytes | None
        try:
            body = await read_limited_request_body(
                Request(scope, receive), limit=limit, detail=f"The request body cannot exceed {limit} bytes.",
                check_chunk=_MappingCount() if path in _IMPORT_PATHS else None,
            )
        except ClientDisconnect:
            return
        except HTTPException as exc:
            return await error_reply(exc.detail, exc.status_code)(scope, receive, send)

        # Replay once for FastAPI, then let streaming responses watch for disconnects.
        async def replay() -> Message:
            nonlocal body
            if body is None:
                return await receive()
            data, body = body, None
            return {"type": "http.request", "body": data, "more_body": False}

        await self.app(scope, replay, send)


def create_app() -> FastAPI:
    # A misspelled APP_SERVICE_ROLE stops startup, not every later API call (#1072).
    current_service_role()
    startup_settings = get_settings()
    operator_auth_settings = load_read_ui_auth_settings()
    if (
        operator_auth_settings.auth_mode == "basic"
        and configured_origin_identity(startup_settings.app.public_origin) is None
    ):
        raise ValueError(
            "APP_PUBLIC_ORIGIN must be an absolute HTTP(S) origin when ADMIN_AUTH_MODE=basic."
        )
    configure_logging(startup_settings)
    warn_if_history_checks_releases(startup_settings)
    for warning in build_profile_reference_warnings(startup_settings):
        logger.warning("Configuration warning: %s", warning["message"])

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        warm_task: asyncio.Task[None] | None = None
        release_task: asyncio.Task[None] | None = None
        if startup_settings.app.startup_warm_cache_enabled:
            registry = get_inventory_registry()
            warm_task = asyncio.create_task(
                registry.prewarm_all(warm_smart=startup_settings.app.startup_warm_smart_enabled)
            )
        release_task = asyncio.create_task(get_release_status_service().run_periodic_refresh())
        # A daemon thread, so a slow DNS miss here never holds up shutdown.
        stopping = threading.Event()
        threading.Thread(
            target=warm_admin_probe, args=(startup_settings, stopping), name="admin-probe-warm", daemon=True,
        ).start()
        try:
            yield
        finally:
            stopping.set()
            if release_task is not None and not release_task.done():
                release_task.cancel()
                try:
                    await release_task
                except asyncio.CancelledError:
                    pass
            if warm_task is not None and not warm_task.done():
                warm_task.cancel()
                try:
                    await warm_task
                except asyncio.CancelledError:
                    pass

    app = FastAPI(
        title="TrueNAS JBOD Enclosure UI",
        version=__version__,
        docs_url="/docs" if startup_settings.app.debug else None,
        redoc_url="/redoc" if startup_settings.app.debug else None,
        lifespan=lifespan,
    )
    app.state.operator_auth_settings = operator_auth_settings
    app.state.read_ui_public_origin = startup_settings.app.public_origin
    writable_directories = tuple(ui_writable_directories(startup_settings))
    # On first run, create the data folder before checking its pin file.
    directory_problems = probe_writable_directories(writable_directories)
    _, files = split_known_hosts_paths(startup_settings)
    known_hosts_files = tuple(files)
    known_hosts_problems, known_hosts_read_only = check_known_hosts_files(known_hosts_files)
    startup_problems = [*directory_problems, *known_hosts_problems]
    for problem in startup_problems:
        logger.error("%s", problem)
    app.state.ssh_key_paths = configured_key_paths(startup_settings)
    app.state.platform_keys = configured_platform_keys(startup_settings)
    app.state.ssh_key_warnings = tuple(private_key_warnings(app.state.ssh_key_paths, app.state.platform_keys))
    for warning in (*known_hosts_read_only, *app.state.ssh_key_warnings):
        logger.warning("%s", warning)
    app.state.startup_problems = tuple(startup_problems)
    app.state.known_hosts_warnings = tuple(known_hosts_read_only)
    app.state.writable_directories = writable_directories
    app.state.known_hosts_files = known_hosts_files
    app.state.storage_checked_at_monotonic = time.monotonic()

    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
    app.add_middleware(SmartGZipMiddleware, minimum_size=512, compresslevel=5)
    app.add_middleware(RequestBodyLimit)
    install_metrics(
        app, service_name="enclosure-ui", version=__version__, backup_availability=backup_status_available,
    )
    install_perf_timing_middleware(app, startup_settings)

    include_router_preserving_route_objects(app, build_router())
    install_config_reload(app, SETTINGS_RUNTIME, startup_settings, on_applied=after_config_reload)
    for mapped_exception_type in EXCEPTION_RESPONSES:
        app.add_exception_handler(mapped_exception_type, mapped_exception_handler)
    app.add_exception_handler(MappingScopeConflict, mapping_scope_conflict_exception_handler)
    app.add_exception_handler(MappingDurabilityError, mapping_durability_exception_handler)
    app.add_exception_handler(MappingReadBusy, mapping_read_busy_exception_handler)

    install_error_replies(app)

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(_: Request, exc: Exception) -> JSONResponse:
        logger.error("Unhandled application error", exc_info=(type(exc), exc, exc.__traceback__))
        return error_reply("Something went wrong on the server. The application log has details.", 500)

    return app

app = create_app()
