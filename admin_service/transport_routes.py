"""SSH key and TLS trust endpoints of the admin service.

``admin_service.routes.build_router`` composes the admin router and calls
``add_transport_routes`` at the place these routes have always had in its route
table. It adds them to that router; this module never imports
``admin_service.routes``.

``admin_service.routes`` passes itself in as ``routes``. The settings reload,
the SSH key manager, the TLS trust store service and the TLS host check are
read from it when a request runs, so a replacement made on
``admin_service.routes`` still takes effect. Request model classes are imported
from the module that defines them; they are the same objects
``admin_service.routes`` imports.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import ModuleType

from fastapi import (
    APIRouter,
    HTTPException,
    Query,
)
from fastapi.responses import JSONResponse

from admin_service.services.tls_trust import TLSRemoteLookupError
from app.services.ssh_key_manager import list_keys_with_warnings
from app.services.ssh_probe import TrustGroupReadError
from app.models.domain import (
    SSHHostKeyTrustRequest,
    SSHLoginCheckRequest,
    SSHKeyGenerateRequest,
    TLSCertificateImportRequest,
    TLSCertificateInspectRequest,
    TLSRemoteCertificateTrustRequest,
)


def add_transport_routes(router: APIRouter, routes: ModuleType) -> None:
    """Add the SSH key and TLS trust routes, between ESXi host prep and QuantaStor discovery."""

    @router.get("/api/admin/ssh-keys")
    async def list_ssh_keys() -> JSONResponse:
        settings = routes.reload_app_settings()
        key_manager = routes.SSHKeyManager(settings.config_file)
        keys, warnings = await asyncio.to_thread(list_keys_with_warnings, key_manager, settings)
        return JSONResponse({"ok": True, "keys": keys, "ssh_key_warnings": warnings})

    @router.post("/api/admin/ssh-keys/generate")
    async def generate_ssh_key(payload: SSHKeyGenerateRequest) -> JSONResponse:
        settings = routes.reload_app_settings()
        key_manager = routes.SSHKeyManager(settings.config_file)
        try:
            generated_key = await asyncio.to_thread(key_manager.generate_keypair, payload.name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        keys, warnings = await asyncio.to_thread(list_keys_with_warnings, key_manager, settings)
        return JSONResponse({"ok": True, "key": generated_key, "keys": keys, "ssh_key_warnings": warnings})

    @router.post("/api/admin/ssh-keys/trust-host")
    async def trust_ssh_host_key(payload: SSHHostKeyTrustRequest) -> JSONResponse:
        settings = routes.reload_app_settings()
        host, path = routes.bootstrap_ssh_target(settings, payload.target_host, payload.system_id, payload.new_system)
        service = routes.ServiceAccountBootstrapService(settings.config_file, known_hosts_path=path)
        try:
            await asyncio.to_thread(service.trust_host_key, host, payload.port,
                                    payload.fingerprint, payload.previous_fingerprint)
        except TrustGroupReadError:
            raise HTTPException(status_code=409, detail=(
                "Admin cannot preserve group read access to the trust file. "
                "Add Admin to the file's group before retrying."
            )) from None
        except Exception:
            # Transport and file errors can contain key material and private paths.
            raise HTTPException(status_code=409, detail=(
                "Could not confirm the SSH host key. Check the host, port and trust file, then run Check setup again."
            )) from None
        return JSONResponse({"ok": True, "fingerprint": payload.fingerprint, "action": payload.action})

    @router.post("/api/admin/ssh-keys/check-login")
    async def check_ssh_login(payload: SSHLoginCheckRequest) -> JSONResponse:
        settings = routes.reload_app_settings()
        await routes._check_admin_key(settings, payload.key_path)
        payload = routes.with_saved_ssh_password(settings, payload)
        host, path = routes.bootstrap_ssh_target(settings, payload.host, payload.system_id, payload.new_system)
        service = routes.ServiceAccountBootstrapService(settings.config_file, known_hosts_path=path)
        try:
            result = await asyncio.to_thread(service.check_login, payload.model_copy(update={"host": host}))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(result)

    @router.post("/api/admin/tls/inspect")
    async def inspect_tls_certificate(payload: TLSCertificateInspectRequest) -> JSONResponse:
        settings = routes.reload_app_settings()
        trust_service = routes.TLSTrustStoreService(settings.config_file)
        try:
            inspection = await asyncio.to_thread(
                trust_service.inspect_remote_certificate,
                payload.host,
                payload.timeout_seconds,
                tls_server_name=payload.tls_server_name,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except TLSRemoteLookupError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        return JSONResponse({"ok": True, "inspection": inspection})

    @router.post("/api/admin/tls/import")
    async def import_tls_bundle(payload: TLSCertificateImportRequest) -> JSONResponse:
        settings = routes.reload_app_settings()
        trust_service = routes.TLSTrustStoreService(settings.config_file)
        try:
            imported = await asyncio.to_thread(
                trust_service.import_pem_bundle,
                payload.pem_text,
                bundle_name=payload.bundle_name,
                system_id=payload.system_id,
                host=payload.host,
            )
            validation = None
            if payload.host:
                validation = await asyncio.to_thread(
                    trust_service.validate_bundle_for_host,
                    payload.host,
                    imported["bundle_path"],
                    tls_server_name=payload.tls_server_name,
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse({"ok": True, **imported, "validation": validation})

    @router.post("/api/admin/tls/trust-remote")
    async def trust_remote_tls_certificate(payload: TLSRemoteCertificateTrustRequest) -> JSONResponse:
        settings = routes.reload_app_settings()
        trust_service = routes.TLSTrustStoreService(settings.config_file)
        existing_bundle_path: str | None = None
        if payload.mode == "add":
            saved = next(
                (item.truenas for item in settings.systems if payload.system_id and item.id == payload.system_id),
                None,
            )
            saved_pin = (
                str(saved.tls_ca_bundle_path or "").strip()
                if saved is not None and saved.tls_pin_leaf
                else ""
            )
            requested = str(payload.existing_bundle_path or "").strip() or saved_pin
            if not requested:
                raise HTTPException(
                    status_code=400,
                    detail="Add requires an existing pinned certificate file.",
                )
            if bool(saved_pin) and requested == saved_pin:
                existing_bundle_path = saved_pin
            elif trust_service.trust_dir.is_dir():
                for entry in trust_service.trust_dir.iterdir():
                    if entry.suffix == ".pem" and not entry.is_symlink() and (requested == str(entry) or requested == str(entry.resolve())):
                        existing_bundle_path = str(entry)
                        break
            if not existing_bundle_path:
                raise HTTPException(
                    status_code=400,
                    detail="Add requires the saved pin file or a certificate in the local trust store.",
                )
        try:
            trusted = await asyncio.to_thread(
                trust_service.trust_remote_certificate,
                payload.host,
                expected_fingerprint=payload.expected_fingerprint,
                timeout_seconds=payload.timeout_seconds,
                bundle_name=payload.bundle_name,
                system_id=payload.system_id,
                tls_server_name=payload.tls_server_name,
                mode=payload.mode,
                existing_bundle_path=existing_bundle_path,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except TLSRemoteLookupError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        return JSONResponse({"ok": True, **trusted})

    @router.get("/api/admin/tls/saved-status")
    async def saved_tls_bundle_status(system_id: str = Query(..., max_length=128)) -> JSONResponse:
        # #954: a reload re-checks the saved bundle so the admin can show the real
        # failure (expired, name mismatch, unreachable) instead of "not validated
        # yet". No probe runs when verification is off or no bundle is saved.
        settings = routes.reload_app_settings()
        system = next((item for item in settings.systems if item.id == system_id), None)
        if system is None:
            raise HTTPException(status_code=404, detail="That system is not in the saved config.")
        truenas = system.truenas
        bundle_path = str(truenas.tls_ca_bundle_path or "").strip()
        if not truenas.verify_ssl or not bundle_path or not routes.host_uses_tls(str(truenas.host or "")):
            return JSONResponse({"ok": True, "system_id": system.id, "validation": None})
        trust_service = routes.TLSTrustStoreService(settings.config_file)
        try:
            validation = await asyncio.to_thread(
                trust_service.validate_bundle_for_host,
                truenas.host,
                bundle_path,
                timeout_seconds=min(int(truenas.timeout_seconds or 10), 10),
                tls_server_name=truenas.tls_server_name,
                tls_pin_leaf=truenas.tls_pin_leaf,
            )
        except ValueError:
            # Fixed wording only: the exception text is not echoed (CodeQL
            # py/stack-trace-exposure). The service raises ValueError for a
            # missing bundle or a non-HTTPS target.
            bundle_present = await asyncio.to_thread(Path(bundle_path).is_file)
            validation = {
                "validated": False,
                "host": truenas.host,
                "bundle_path": bundle_path,
                "detail": (
                    "The saved bundle could not be checked: the bundle file could not be found."
                    if not bundle_present
                    else "The saved bundle could not be checked against this host."
                ),
            }
        return JSONResponse({"ok": True, "system_id": system.id, "validation": validation})
