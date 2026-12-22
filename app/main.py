from __future__ import annotations

import asyncio
import threading
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.config import current_service_role, get_settings
from app.http_compression import SmartGZipMiddleware
from app.http_auth import configured_origin_identity
from app.logging_config import configure_logging
from app.metrics import install_metrics, metrics_path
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
from app.routes import build_router
from app.settings_reload import install_config_reload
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
from app.writer_claim import WriterLock, admit_ui


def _refused_ui(writer: WriterLock) -> FastAPI:
    """Keep liveness up without installing the UI, its tasks or its write routes."""
    logger.error("%s", writer.reason)
    refused = FastAPI(openapi_url=None, lifespan=writer.refused)
    install_metrics(refused, service_name="enclosure-ui", version=__version__)

    @refused.middleware("http")
    async def unavailable(request: Request, call_next):
        if request.url.path == "/livez" and request.method == "GET":
            return JSONResponse({"status": "ok", "version": __version__})
        if request.url.path == metrics_path():
            return await call_next(request)
        return JSONResponse({"status": "down", "reason": writer.reason}, status_code=503)

    return refused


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
    writer = admit_ui(startup_settings.paths)
    if writer.busy:
        return _refused_ui(writer)
    configure_logging(startup_settings)
    for warning in build_profile_reference_warnings(startup_settings):
        logger.warning("Configuration warning: %s", warning["message"])

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        writer.check_worker()
        warm_task: asyncio.Task[None] | None = None
        release_task: asyncio.Task[None] | None = None
        if startup_settings.app.startup_warm_cache_enabled:
            registry = get_inventory_registry()
            warm_task = asyncio.create_task(
                registry.prewarm_all(warm_smart=startup_settings.app.startup_warm_smart_enabled)
            )
        release_task = asyncio.create_task(get_release_status_service().run_periodic_refresh())
        # A daemon thread, so a slow DNS miss here never holds up shutdown.
        threading.Thread(
            target=warm_admin_probe, args=(startup_settings,), name="admin-probe-warm", daemon=True,
        ).start()
        try:
            yield
        finally:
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
    app.state.writer = writer
    app.state.operator_auth_settings = operator_auth_settings
    app.state.read_ui_public_origin = startup_settings.app.public_origin
    writable_directories = tuple(ui_writable_directories(startup_settings))
    # On first run, create the data folder before checking its pin file.
    directory_problems = probe_writable_directories(writable_directories)
    writer.probe_ui(directory_problems)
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
    install_metrics(app, service_name="enclosure-ui", version=__version__)
    install_perf_timing_middleware(app, startup_settings)

    include_router_preserving_route_objects(app, build_router())
    install_config_reload(app, SETTINGS_RUNTIME, startup_settings, on_applied=after_config_reload)
    for mapped_exception_type in EXCEPTION_RESPONSES:
        app.add_exception_handler(mapped_exception_type, mapped_exception_handler)
    app.add_exception_handler(MappingScopeConflict, mapping_scope_conflict_exception_handler)
    app.add_exception_handler(MappingDurabilityError, mapping_durability_exception_handler)
    app.add_exception_handler(MappingReadBusy, mapping_read_busy_exception_handler)

    @app.exception_handler(HTTPException)
    async def http_exception_handler(_: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse(
            {"ok": False, "detail": exc.detail},
            status_code=exc.status_code,
            headers=exc.headers,
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(_: Request, exc: Exception) -> JSONResponse:
        logger.error("Unhandled application error", exc_info=(type(exc), exc, exc.__traceback__))
        return JSONResponse(
            {"ok": False, "detail": "Something went wrong on the server. The application log has details."},
            status_code=500,
        )

    return app

app = create_app()
