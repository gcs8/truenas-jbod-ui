"""Refusals for settings that Admin does not own or cannot save (#1863).

``ADMIN_CONFIG_SOURCE=managed`` says that something else supplies the settings.
Admin then refuses every action that would change them, or start, stop or
restart a container. Without it nothing is refused up front: Admin tries the
save, and only a save that the settings folder rejects is explained here.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

from fastapi import FastAPI, Request
from starlette.routing import Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from admin_service.config import AdminSettings
from admin_service.route_support import admin_error_response

# Route names. tests/test_route_contracts.py fails when a new Admin action is
# in none of these sets and not listed there as independent of the settings.
SETTINGS_ACTIONS = frozenset({
    "create_system", "delete_system", "create_demo_system", "save_profile", "delete_profile",
    "update_runtime_behavior", "save_backup_policy", "generate_ssh_key", "import_tls_bundle",
    "trust_remote_tls_certificate", "import_backup", "import_catalog_backup", "settle_interrupted_restore",
})
CONTAINER_ACTIONS = frozenset({"start_container", "stop_container", "restart_container"})
EXPORT_ACTIONS = frozenset({"export_backup", "export_debug_bundle"})
# Setting up the user records its result beside the settings, but changes none.
RECORDING_ACTIONS = frozenset({"bootstrap_service_account"})

MANAGED_DETAIL = (
    "This installation is managed outside Admin (ADMIN_CONFIG_SOURCE=managed), so nothing was changed. "
    "Make the change where it is managed."
)
MANAGED_EXPORT_DETAIL = (
    "This installation is managed outside Admin (ADMIN_CONFIG_SOURCE=managed), so Admin does not pause services. "
    "Export without pausing them."
)
_NOT_WRITABLE = frozenset({errno.EACCES, errno.EPERM, errno.EROFS})
_FALSE = frozenset({"false", "0", "no", "off", "n", "f"})


def _folder_refuses_writes(folder: Path) -> bool:
    return os.path.isdir(folder) and not os.access(folder, os.W_OK | os.X_OK)


def unwritable_settings_folder(config_file: str) -> str | None:
    """The settings folder, when it exists and Admin cannot write to it."""
    folder = Path(config_file).parent
    return str(folder) if _folder_refuses_writes(folder) else None


def _action(request: Request) -> str:
    for route in request.app.routes:
        if route.matches(request.scope)[0] == Match.FULL:
            return getattr(route, "name", "") or ""
    return ""


def _managed_detail(request: Request) -> str | None:
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return None
    action = _action(request)
    if action in SETTINGS_ACTIONS | CONTAINER_ACTIONS:
        return MANAGED_DETAIL
    if action in EXPORT_ACTIONS and request.query_params.get("stop_services", "false").lower() not in _FALSE:
        return MANAGED_EXPORT_DETAIL
    return None


def _refused_save_detail(request: Request, exc: OSError) -> str | None:
    if exc.errno in _NOT_WRITABLE and exc.filename and _action(request) in SETTINGS_ACTIONS | RECORDING_ACTIONS:
        folder = Path(os.fsdecode(exc.filename)).parent
        if _folder_refuses_writes(folder):
            return (
                f"Admin cannot write to {folder}, so this was not saved. Make that folder writable for Admin, "
                "or make the change where the settings are managed."
            )
    return None


class ManagedConfigMiddleware:
    """Refuse managed changes, and explain a save that the settings folder rejects.

    Not an exception handler for ``OSError``: Starlette would then replace every
    ``OSError`` raised after an answer has begun, for example by a download that
    breaks off. Here such an error passes through as it is.
    """

    def __init__(self, app: ASGIApp, managed: bool) -> None:
        self.app = app
        self.managed = managed

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        if self.managed and (detail := _managed_detail(request)):
            await admin_error_response(detail, 409, code="config_managed")(scope, receive, send)
            return
        started = False

        async def watch_start(message: Message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, receive, watch_start)
        except OSError as exc:
            if started or not (detail := _refused_save_detail(request, exc)):
                raise
            await admin_error_response(detail, 409, code="config_managed")(scope, receive, send)


def install_managed_config(app: FastAPI, settings: AdminSettings) -> None:
    """Call this before the sign-in middleware is added, so that sign-in still comes first."""
    app.add_middleware(ManagedConfigMiddleware, managed=settings.config_managed)
