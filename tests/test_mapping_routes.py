from __future__ import annotations

import asyncio
import errno
import gzip
import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import ANY, AsyncMock, Mock, call, patch
from uuid import UUID, uuid4

from fastapi import HTTPException, Request

from app import main as app_main
from app import routes as app_routes
from app.config import Settings, SSHConfig, SystemConfig, TrueNASConfig
from app.models.domain import (
    EnclosureOption,
    InventorySnapshot,
    LedAction,
    LedRequest,
    ManualMapping,
    MappingBundle,
    MappingImportConfirmation,
    MappingRequest,
    SasFabricAliasRequest,
    SlotView,
)
from app.services.bootstrap_grants import BootstrapWritesUnavailable
from app.services.inventory import InventoryService, LedSessionBusyError, LedTargetMovedError
from app.services.mapping_store import (
    MappingDurabilityError,
    MappingImportDigestMismatch,
    MappingRevisionConflict,
    MappingScopeConflict,
    MappingStorageUnwritable,
    MappingStore,
    bind_mapping_revision,
)
from app.services.profile_registry import ProfileRegistry
from app.services.sas_fabric_alias_store import SasFabricAliasStorageUnwritable
from app.services.slot_detail_store import SlotDetailStore
from app.services.ssh_probe import SSHCommandResult
from app.services.truenas_ws import LocalServiceError, TrueNASAPIError


PRIVATE_EXCEPTION_DETAIL = "Traceback: /srv/private/mappings.json contained operator data"


def with_private_exception_detail(error: Exception) -> Exception:
    error.args = (PRIVATE_EXCEPTION_DETAIL,)
    return error


class MappingImportRouteTests(unittest.TestCase):
    def test_mapping_durability_failure_has_a_bounded_global_503_handler(self) -> None:
        handler = app_main.app.exception_handlers.get(MappingDurabilityError)
        self.assertIsNotNone(handler)
        assert handler is not None

        error = with_private_exception_detail(MappingDurabilityError())
        response = asyncio.run(handler(Mock(), error))

        self.assertEqual(response.status_code, 503)
        self.assertEqual(json.loads(response.body), {
            "ok": False,
            "request_id": ANY,
            "error": "mapping_durability_indeterminate",
            "detail": MappingDurabilityError.public_detail,
        })
        self.assertNotIn(PRIVATE_EXCEPTION_DETAIL, response.body.decode("utf-8"))

    def test_mapping_scope_conflict_has_a_bounded_global_409_handler(self) -> None:
        handler = app_main.app.exception_handlers.get(MappingScopeConflict)
        self.assertIsNotNone(handler)
        assert handler is not None

        response = asyncio.run(handler(Mock(), MappingScopeConflict()))

        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.body), {
            "ok": False,
            "request_id": ANY,
            "error": "mapping_scope_conflict",
            "detail": MappingScopeConflict.public_detail,
        })

    def test_real_inventory_service_preserves_drawer_view_and_returns_physical_mapping(self) -> None:
        save_route = next(
            route
            for route in app_main.app.routes
            if getattr(route, "path", "") == "/api/slots/{slot}/mapping"
            and "POST" in (getattr(route, "methods", None) or set())
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = Settings()
            system = SystemConfig(
                id="synthetic-system-a",
                truenas=TrueNASConfig(platform="scale"),
            )
            physical_id = "synthetic-shelf-a"
            top_id = f"{physical_id}::dell-md1280-drawer-top-42"
            bottom_id = f"{physical_id}::dell-md1280-drawer-bottom-42"
            service = InventoryService(
                settings,
                system,
                AsyncMock(),
                AsyncMock(),
                None,
                MappingStore(str(Path(temp_dir) / "mappings.json")),
                ProfileRegistry(settings),
                SlotDetailStore(str(Path(temp_dir) / "slot-details.json")),
            )

            def snapshot_for(view_id: str | None) -> InventorySnapshot:
                return InventorySnapshot(
                    slots=[SlotView(
                        slot=7,
                        slot_label="08",
                        row_index=0,
                        column_index=7,
                        enclosure_id=physical_id,
                    )],
                    layout_rows=[[7]],
                    layout_slot_count=1,
                    layout_columns=1,
                    refresh_interval_seconds=30,
                    selected_system_id=system.id,
                    selected_enclosure_id=view_id,
                    enclosures=[
                        EnclosureOption(id=top_id, label="Top"),
                        EnclosureOption(id=bottom_id, label="Bottom"),
                        EnclosureOption(id=physical_id, label="Full"),
                    ],
                )

            service.get_snapshot = AsyncMock(
                side_effect=lambda selected_enclosure_id=None, **_kwargs: snapshot_for(
                    selected_enclosure_id
                )
            )
            registry = Mock()
            registry.get_service.return_value = service
            # The editor's revision binds the (empty) bay's disk (#1141).
            revision = bind_mapping_revision(
                service.mapping_store.save_revision(system.id, top_id, 7),
                service._slot_disk_binding(snapshot_for(top_id).slots[0]),
            )
            payload = MappingRequest(
                expected_revision=revision,
                serial="SYNTHETIC",
                clear_identify_after_save=False,
            )

            with (
                patch.object(app_routes, "get_inventory_registry", return_value=registry),
                patch.object(app_routes, "ensure_slot_bounds"),
                patch.object(app_routes, "add_perf_metadata"),
            ):
                response = asyncio.run(save_route.endpoint(
                    slot=7,
                    payload=payload,
                    system_id=system.id,
                    enclosure_id=top_id,
                ))
                stale_response = asyncio.run(save_route.endpoint(
                    slot=7,
                    payload=payload,
                    system_id=system.id,
                    enclosure_id=bottom_id,
                ))

            body = json.loads(response.body)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(body["mapping"]["enclosure_id"], physical_id)
            self.assertEqual(body["snapshot"]["selected_enclosure_id"], top_id)
            self.assertEqual(stale_response.status_code, 409)
            self.assertEqual(
                json.loads(stale_response.body)["error"],
                "mapping_revision_conflict",
            )

    def test_mapping_import_preview_route_exists(self) -> None:
        routes = {
            (getattr(route, "path", ""), tuple(sorted(getattr(route, "methods", None) or [])))
            for route in app_main.app.routes
        }
        self.assertIn(("/api/mappings/import/preview", ("POST",)), routes)

    def test_mapping_import_preview_returns_service_diff_for_selected_scope(self) -> None:
        route = next(
            route
            for route in app_main.app.routes
            if getattr(route, "path", None) == "/api/mappings/import/preview"
        )
        bundle = MappingBundle(mappings=[ManualMapping(slot=2, serial="SANITIZED-2")])
        preview = {
            "revision": "a" * 64,
            "import_digest": "b" * 64,
            "system_id": "system-a",
            "enclosure_id": "enc-a",
            "additions": [{"enclosure_id": "enc-a", "slot": 2}],
            "updates": [],
            "removals": [],
            "unchanged": [],
        }
        service = Mock()
        service.preview_mapping_bundle = AsyncMock(return_value=preview)
        registry = Mock()
        registry.get_service.return_value = service

        with patch.object(app_routes, "get_inventory_registry", return_value=registry):
            response = asyncio.run(
                route.endpoint(payload=bundle, system_id="system-a", enclosure_id="enc-a")
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.body), preview)
        registry.get_service.assert_called_once_with("system-a")
        service.preview_mapping_bundle.assert_awaited_once_with(
            bundle,
            selected_enclosure_id="enc-a",
        )

    def test_virtual_mapping_import_routes_return_truthful_http_400_without_mutation(self) -> None:
        routes = {
            getattr(route, "path", ""): route
            for route in app_main.app.routes
        }
        reason = "Bay mapping is not available because this system has no known enclosure."
        bundle = MappingBundle(mappings=[ManualMapping(slot=0, serial="UNSTABLE")])
        confirmation = MappingImportConfirmation(
            bundle=bundle,
            expected_revision="a" * 64,
            import_digest="b" * 64,
            confirmed=True,
        )
        cases = [
            (routes["/api/mappings/import/preview"], {"payload": bundle}),
            (routes["/api/mappings/import"], {"payload": confirmation}),
        ]

        for route, arguments in cases:
            with self.subTest(path=route.path):
                service = Mock()
                # The service raises this refusal as its own fixed sentence.
                service.preview_mapping_bundle = AsyncMock(side_effect=LocalServiceError(reason))
                service.import_mapping_bundle = AsyncMock(side_effect=LocalServiceError(reason))
                service.get_snapshot = AsyncMock()
                registry = Mock()
                registry.get_service.return_value = service

                with (
                    patch.object(app_routes, "get_inventory_registry", return_value=registry),
                    self.assertRaises(HTTPException) as raised,
                ):
                    asyncio.run(
                        route.endpoint(
                            **arguments,
                            system_id="system-a",
                            enclosure_id="virtual-system:system-a",
                        )
                    )

                self.assertEqual(raised.exception.status_code, 400)
                self.assertEqual(raised.exception.detail, reason)
                service.invalidate_snapshot_cache.assert_not_called()
                service.get_snapshot.assert_not_awaited()

    def test_mapping_import_requires_exact_preview_confirmation_fields(self) -> None:
        app_main.app.openapi_schema = None
        schema = app_main.app.openapi()
        request_schema = schema["paths"]["/api/mappings/import"]["post"]["requestBody"]["content"][
            "application/json"
        ]["schema"]
        component_name = request_schema["$ref"].rsplit("/", 1)[-1]
        component = schema["components"]["schemas"][component_name]

        self.assertEqual(
            set(component.get("required", [])),
            {"bundle", "expected_revision", "import_digest", "confirmed"},
        )

    def test_single_mapping_mutations_require_scope_revision(self) -> None:
        app_main.app.openapi_schema = None
        schema = app_main.app.openapi()
        path = schema["paths"]["/api/slots/{slot}/mapping"]
        save_schema = path["post"]["requestBody"]["content"]["application/json"]["schema"]
        save_component = schema["components"]["schemas"][save_schema["$ref"].rsplit("/", 1)[-1]]
        clear_revision = next((
            parameter
            for parameter in path["delete"]["parameters"]
            if parameter["name"] == "expected_revision"
        ), None)

        self.assertIn("expected_revision", save_component.get("required", []))
        self.assertIsNotNone(clear_revision)
        self.assertTrue(clear_revision["required"])

    def test_single_mapping_mutations_forward_exact_scope_revision(self) -> None:
        save_route = next(
            route
            for route in app_main.app.routes
            if getattr(route, "path", "") == "/api/slots/{slot}/mapping"
            and "POST" in (getattr(route, "methods", None) or set())
        )
        clear_route = next(
            route
            for route in app_main.app.routes
            if getattr(route, "path", "") == "/api/slots/{slot}/mapping"
            and "DELETE" in (getattr(route, "methods", None) or set())
        )
        service = Mock()
        service.system.id = "system-a"
        service.system.truenas.platform = "core"
        service.save_mapping = AsyncMock(
            return_value=ManualMapping(
                system_id="system-a",
                enclosure_id="enc-a",
                slot=2,
                serial="SANITIZED",
            )
        )
        service.clear_mapping = AsyncMock(return_value=True)
        service.get_snapshot = AsyncMock(
            return_value=InventorySnapshot(slots=[], refresh_interval_seconds=30, selected_enclosure_id="enc-a")
        )
        registry = Mock()
        registry.get_service.return_value = service
        payload = MappingRequest(
            expected_revision="a" * 64,
            serial="SANITIZED",
            clear_identify_after_save=False,
        )

        with (
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "ensure_slot_bounds"),
            patch.object(app_routes, "add_perf_metadata"),
        ):
            asyncio.run(
                save_route.endpoint(
                    slot=2,
                    payload=payload,
                    system_id="system-a",
                    enclosure_id="enc-a",
                )
            )
            asyncio.run(
                clear_route.endpoint(
                    slot=2,
                    system_id="system-a",
                    enclosure_id="enc-a",
                    expected_revision="b" * 64,
                )
            )

        service.save_mapping.assert_awaited_once_with(
            2,
            {
                "serial": "SANITIZED",
                "device_name": None,
                "gptid": None,
                "notes": None,
            },
            selected_enclosure_id="enc-a",
            expected_revision="a" * 64,
            invalidate_snapshot=False,
        )
        service.clear_mapping.assert_awaited_once_with(
            2,
            selected_enclosure_id="enc-a",
            expected_revision="b" * 64,
            invalidate_snapshot=False,
        )
        self.assertEqual(service.invalidate_physical_enclosure_snapshot_cache.call_count, 2)
        service.invalidate_physical_enclosure_snapshot_cache.assert_any_call(
            reason="route.save_mapping",
            enclosure_id="enc-a",
            invalidate_source_bundle=False,
        )
        service.invalidate_physical_enclosure_snapshot_cache.assert_any_call(
            reason="route.clear_mapping",
            enclosure_id="enc-a",
        )

    def test_virtual_single_mapping_mutations_return_truthful_http_400(self) -> None:
        routes = [
            route
            for route in app_main.app.routes
            if getattr(route, "path", "") == "/api/slots/{slot}/mapping"
        ]
        reason = "Bay mapping is not available because this system has no known enclosure."
        payload = MappingRequest(
            expected_revision="a" * 64,
            serial="UNSTABLE",
            clear_identify_after_save=True,
        )

        for route in routes:
            method = next(iter(route.methods))
            with self.subTest(method=method):
                service = Mock()
                service.system.id = "system-a"
                service.system.truenas.platform = "core"
                service.save_mapping = AsyncMock(side_effect=TrueNASAPIError(reason))
                service.clear_mapping = AsyncMock(side_effect=TrueNASAPIError(reason))
                service.set_slot_led = AsyncMock()
                service.get_snapshot = AsyncMock()
                registry = Mock()
                registry.get_service.return_value = service
                arguments = {"payload": payload} if method == "POST" else {"expected_revision": "a" * 64}

                with (
                    patch.object(app_routes, "get_inventory_registry", return_value=registry),
                    patch.object(app_routes, "ensure_slot_bounds"),
                    patch.object(app_routes, "add_perf_metadata"),
                    self.assertRaises(HTTPException) as raised,
                ):
                    asyncio.run(
                        route.endpoint(
                            slot=0,
                            **arguments,
                            system_id="system-a",
                            enclosure_id="virtual-system:system-a",
                        )
                    )

                self.assertEqual(raised.exception.status_code, 400)
                self.assertEqual(raised.exception.detail, reason)
                service.set_slot_led.assert_not_awaited()
                service.invalidate_physical_enclosure_snapshot_cache.assert_not_called()
                service.get_snapshot.assert_not_awaited()

    def test_led_mutation_returns_readback_and_schedules_the_full_refresh(self) -> None:
        route = next(
            route
            for route in app_main.app.routes
            if getattr(route, "path", "") == "/api/slots/{slot}/led"
            and "POST" in (getattr(route, "methods", None) or set())
        )
        service = Mock()
        service.system.id = "system-a"
        service.system.truenas.platform = "core"
        service.set_slot_led = AsyncMock(
            return_value={
                "slot": 2,
                "slot_label": "02",
                "requested_active": True,
                "identify_active": True,
                "confirmed": True,
                "readback_supported": True,
                "paths": [
                    {
                        "ses_device": "/dev/ses0",
                        "ses_element_id": 7,
                        "identify_active": True,
                    }
                ],
            }
        )
        service.get_snapshot = AsyncMock(side_effect=AssertionError("LED POST must not build a snapshot"))
        registry = Mock()
        registry.get_service.return_value = service

        with (
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "ensure_slot_bounds") as ensure_bounds,
            patch.object(app_routes, "add_perf_metadata"),
        ):
            response = asyncio.run(
                route.endpoint(
                    request=Request({"type": "http"}),
                    slot=2,
                    payload=LedRequest(action=LedAction.identify),
                    system_id="system-a",
                    enclosure_id="enc-a::dell-md1280-drawer-top-42",
                )
            )

        self.assertEqual(
            json.loads(response.body),
            {
                "ok": True,
                "system_id": "system-a",
                "enclosure_id": "enc-a::dell-md1280-drawer-top-42",
                "slot": 2,
                "slot_label": "02",
                "requested_active": True,
                "identify_active": True,
                "confirmed": True,
                "readback_supported": True,
                "paths": [
                    {
                        "ses_device": "/dev/ses0",
                        "ses_element_id": 7,
                        "identify_active": True,
                    }
                ],
            },
        )
        ensure_bounds.assert_not_awaited()
        service.get_snapshot.assert_not_awaited()
        service.schedule_led_snapshot_refresh.assert_called_once_with(
            enclosure_id="enc-a::dell-md1280-drawer-top-42"
        )

    def test_led_lease_generation_orders_clear_after_identify_and_rejects_stale_identify(self) -> None:
        route: Any = next(
            route
            for route in app_main.app.routes
            if getattr(route, "path", "") == "/api/slots/{slot}/led"
            and "POST" in (getattr(route, "methods", None) or set())
        )
        service = Mock()
        service.system.id = "system-generation"
        service.peek_cached_snapshot.return_value = Mock(selected_enclosure_id="enc-generation", slots=[Mock(slot=i) for i in (2, 3)])
        service.system.truenas.platform = "core"
        service.schedule_led_snapshot_refresh = Mock()
        registry = Mock()
        registry.get_service.return_value = service
        generation = UUID("11111111-1111-4111-8111-111111111111")
        state = {"active": False}
        calls: list[str] = []

        async def scenario() -> tuple[dict[str, object], dict[str, object], HTTPException, HTTPException]:
            identify_started = asyncio.Event()
            release_identify = asyncio.Event()

            async def set_slot_led(
                _slot: int,
                action: LedAction,
                *,
                selected_enclosure_id: str | None,
                invalidate_snapshot: bool,
            ) -> dict[str, object]:
                del selected_enclosure_id, invalidate_snapshot
                calls.append(f"{action.value}:start")
                if action == LedAction.identify:
                    identify_started.set()
                    await release_identify.wait()
                    state["active"] = True
                else:
                    state["active"] = False
                calls.append(f"{action.value}:done")
                return {
                    "slot": 2,
                    "slot_label": "02",
                    "requested_active": action == LedAction.identify,
                    "identify_active": state["active"],
                    "confirmed": True,
                    "readback_supported": True,
                    "paths": [],
                }

            service.set_slot_led = set_slot_led
            issue_response = await route.endpoint(
                request=Request({"type": "http"}),
                slot=2,
                payload=LedRequest(action=LedAction.issue, lease_generation=generation),
                system_id="system-generation",
                enclosure_id="enc-generation",
            )
            issue_body = json.loads(issue_response.body)
            self.assertTrue(issue_body["lease_issued"])
            self.assertEqual(issue_body["lease_generation"], str(generation))
            boot_epoch = UUID(issue_body["lease_boot_epoch"])
            identify = asyncio.create_task(route.endpoint(
                request=Request({"type": "http"}),
                slot=2,
                payload=LedRequest(
                    action=LedAction.identify,
                    lease_generation=generation,
                    lease_boot_epoch=boot_epoch,
                ),
                system_id="system-generation",
                enclosure_id="enc-generation",
            ))
            await identify_started.wait()
            clear = asyncio.create_task(route.endpoint(
                request=Request({"type": "http"}),
                slot=2,
                payload=LedRequest(
                    action=LedAction.clear,
                    lease_generation=generation,
                    lease_boot_epoch=boot_epoch,
                ),
                system_id="system-generation",
                enclosure_id="enc-generation",
            ))
            await asyncio.sleep(0)
            self.assertFalse(clear.done(), "CLEAR must wait for this generation's in-flight IDENTIFY")
            release_identify.set()
            identify_response, clear_response = await asyncio.gather(identify, clear)

            with self.assertRaises(HTTPException) as stale:
                await route.endpoint(
                    request=Request({"type": "http"}),
                    slot=2,
                    payload=LedRequest(
                        action=LedAction.identify,
                        lease_generation=generation,
                        lease_boot_epoch=boot_epoch,
                    ),
                    system_id="system-generation",
                    enclosure_id="enc-generation",
                )

            reordered_generation = UUID("22222222-2222-4222-8222-222222222222")
            reordered_issue = await route.endpoint(
                request=Request({"type": "http"}),
                slot=3,
                payload=LedRequest(
                    action=LedAction.issue,
                    lease_generation=reordered_generation,
                ),
                system_id="system-generation",
                enclosure_id="enc-generation",
            )
            reordered_epoch = UUID(json.loads(reordered_issue.body)["lease_boot_epoch"])
            await route.endpoint(
                request=Request({"type": "http"}),
                slot=3,
                payload=LedRequest(
                    action=LedAction.clear,
                    lease_generation=reordered_generation,
                    lease_boot_epoch=reordered_epoch,
                ),
                system_id="system-generation",
                enclosure_id="enc-generation",
            )
            with self.assertRaises(HTTPException) as reordered:
                await route.endpoint(
                    request=Request({"type": "http"}),
                    slot=3,
                    payload=LedRequest(
                        action=LedAction.identify,
                        lease_generation=reordered_generation,
                        lease_boot_epoch=reordered_epoch,
                    ),
                    system_id="system-generation",
                    enclosure_id="enc-generation",
                )
            return (
                json.loads(identify_response.body),
                json.loads(clear_response.body),
                stale.exception,
                reordered.exception,
            )

        with (
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "add_perf_metadata"),
        ):
            identify_body, clear_body, stale, reordered = asyncio.run(scenario())

        self.assertEqual(calls[:4], ["IDENTIFY:start", "IDENTIFY:done", "CLEAR:start", "CLEAR:done"])
        self.assertFalse(state["active"], "the delayed identify must not relight the bay after cleanup")
        self.assertEqual(identify_body["lease_generation"], str(generation))
        self.assertEqual(clear_body["lease_generation"], str(generation))
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.headers, {"X-LED-Dispatch": "not-started"})
        self.assertEqual(reordered.status_code, 409)
        self.assertEqual(reordered.headers, {"X-LED-Dispatch": "not-started"})
        self.assertEqual(calls.count("IDENTIFY:start"), 1, "stale generations never reach the LED backend")

    def test_led_issue_requires_an_exact_cached_enclosure_and_bay(self) -> None:
        route: Any = next(r for r in app_routes.build_router().routes if getattr(r, "path", "") == "/api/slots/{slot}/led")
        service = Mock()
        service.system.id = "system-synthetic"
        service.system.truenas.platform = "core"
        service.peek_cached_snapshot.return_value = Mock(selected_enclosure_id="shelf", slots=[Mock(slot=42), Mock(slot=45)])
        registry = Mock()
        registry.get_service.return_value = service
        payload = LedRequest(action=LedAction.issue, lease_generation=UUID(int=1))
        request = Request({"type": "http", "client": ("peer-a", 1)})
        with (
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes._LedLeaseGenerationGate, "MAX_TARGETS_PER_CALLER", 1),
        ):
            for enclosure, slot in [("other", 42), ("shelf", 0), (None, 42), ("shelf", -1)]:
                with self.subTest(enclosure=enclosure, slot=slot):
                    with self.assertRaises(HTTPException) as refused:
                        asyncio.run(route.endpoint(slot=slot, payload=payload, request=request, enclosure_id=enclosure))
                    self.assertEqual(refused.exception.status_code, 404)
                    self.assertEqual(refused.exception.headers, {"X-LED-Dispatch": "not-started"})
            response = asyncio.run(route.endpoint(slot=42, payload=payload, request=request, enclosure_id="shelf"))
            self.assertTrue(json.loads(response.body)["lease_issued"])
            reconnect = Request({"type": "http", "client": ("peer-a", 2)})
            with self.assertRaises(HTTPException) as full:
                asyncio.run(route.endpoint(slot=45, payload=payload, request=reconnect, enclosure_id="shelf"))
            self.assertEqual(full.exception.status_code, 503)
            self.assertEqual(full.exception.headers, {"X-LED-Dispatch": "not-started"})
            other = Request({"type": "http", "client": ("peer-b", 1)})
            response = asyncio.run(route.endpoint(slot=45, payload=payload, request=other, enclosure_id="shelf"))
            self.assertTrue(json.loads(response.body)["lease_issued"])
        service.peek_cached_snapshot.assert_called_with(selected_enclosure_id="shelf", exact=True)
        service.get_snapshot.assert_not_called()
        service.set_slot_led.assert_not_called()

    def test_led_actions_accept_one_canonical_enclosureless_bay(self) -> None:
        route: Any = next(
            item
            for item in app_routes.build_router().routes
            if getattr(item, "path", "") == "/api/slots/{slot}/led"
        )
        service = Mock()
        service.system.id = "system-enclosureless"
        service.system.truenas.platform = "linux"
        service.peek_cached_snapshot.return_value = InventorySnapshot(
            selected_system_id="system-enclosureless",
            selected_enclosure_id=None,
            slots=[SlotView(slot=42, slot_label="42", row_index=0, column_index=0)],
            refresh_interval_seconds=30,
        )
        clear_attempts = {"count": 0}

        def led_result(slot: int, action: LedAction, **_kwargs: object) -> dict[str, object]:
            if action == LedAction.clear:
                clear_attempts["count"] += 1
            identify_active = action == LedAction.identify or (
                action == LedAction.clear and clear_attempts["count"] == 1
            )
            return {
                "slot": slot,
                "requested_active": action == LedAction.identify,
                "identify_active": identify_active,
                "confirmed": not identify_active,
                "readback_supported": True,
                "paths": [],
            }

        service.set_slot_led = AsyncMock(side_effect=led_result)
        service.schedule_led_snapshot_refresh = Mock()
        registry = Mock()
        registry.has_system.return_value = True
        registry.get_service.return_value = service
        request = Request({"type": "http", "client": ("peer-a", 1)})
        generation = UUID("11111111-1111-4111-8111-111111111111")

        async def scenario() -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
            issued = await route.endpoint(
                slot=42,
                payload=LedRequest(action=LedAction.issue, lease_generation=generation),
                request=request,
                system_id="system-enclosureless",
                enclosure_id=None,
            )
            boot_epoch = UUID(json.loads(issued.body)["lease_boot_epoch"])
            responses = []
            for action in (LedAction.identify, LedAction.clear, LedAction.clear):
                response = await route.endpoint(
                    slot=42,
                    payload=LedRequest(
                        action=action,
                        lease_generation=generation,
                        lease_boot_epoch=boot_epoch,
                    ),
                    request=request,
                    system_id="system-enclosureless",
                    enclosure_id=None,
                )
                responses.append(json.loads(response.body))
                if action == LedAction.identify:
                    # IDENTIFY invalidates this cache; matching cleanup must use
                    # the gate's active generation and retained LED target.
                    service.peek_cached_snapshot.return_value = None
            return responses[0], responses[1], responses[2]

        with (
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "add_perf_metadata"),
        ):
            identify, still_on, clear = asyncio.run(scenario())

        self.assertTrue(identify["identify_active"])
        self.assertTrue(still_on["identify_active"])
        self.assertFalse(clear["identify_active"])
        self.assertEqual(service.set_slot_led.await_count, 3)
        self.assertEqual(
            service.peek_cached_snapshot.call_args_list,
            [
                call(selected_enclosure_id=None, exact=True),
                call(selected_enclosure_id=None, exact=True),
                call(selected_enclosure_id=None, exact=True),
                call(selected_enclosure_id=None, exact=True),
            ],
        )

    def test_led_clear_retry_is_off_only_and_expired_issue_cannot_skip_validation(self) -> None:
        key = ("system-generation", "enc-generation", 2)
        generation = UUID("11111111-1111-4111-8111-111111111111")
        gate = app_routes._LedLeaseGenerationGate()

        async def scenario() -> tuple[HTTPException, object]:
            boot_epoch = await gate.issue(key=key, generation=generation)
            self.assertFalse(
                gate.matches_active_generation(key, generation),
                "an issued but never-identified lease cannot bypass target validation",
            )
            await gate.run(
                key=key,
                generation=generation,
                boot_epoch=boot_epoch,
                action=LedAction.identify,
                operation=AsyncMock(return_value={"identify_active": True}),
            )
            self.assertTrue(gate.matches_active_generation(key, generation))
            await gate.run(
                key=key,
                generation=generation,
                action=LedAction.clear,
                operation=AsyncMock(return_value={"identify_active": True}),
            )
            self.assertTrue(
                gate.matches_active_generation(key, generation),
                "explicit still-on readback must preserve an off-only retry grant",
            )
            identify_after_clear = AsyncMock(return_value={"identify_active": True})
            with self.assertRaises(HTTPException) as relight:
                await gate.run(
                    key=key,
                    generation=generation,
                    boot_epoch=boot_epoch,
                    action=LedAction.identify,
                    operation=identify_after_clear,
                )
            identify_after_clear.assert_not_awaited()
            await gate.run(
                key=key,
                generation=generation,
                action=LedAction.clear,
                operation=AsyncMock(return_value={"identify_active": False}),
            )
            self.assertFalse(gate.matches_active_generation(key, generation))

            expired = app_routes._LedLeaseGenerationGate()
            with patch.object(app_routes.time, "monotonic", return_value=10.0):
                await expired.issue(key=key, generation=generation)
            with patch.object(
                app_routes.time,
                "monotonic",
                return_value=10.0 + expired.ISSUED_TTL_SECONDS + 1,
            ):
                self.assertFalse(expired.matches_active_generation(key, generation))
            off = AsyncMock(return_value={"identify_active": False})
            result = await expired.run(
                key=key,
                generation=generation,
                action=LedAction.clear,
                operation=off,
            )
            off.assert_awaited_once_with()
            return relight.exception, result

        relight, expired_clear = asyncio.run(scenario())

        self.assertEqual(relight.status_code, 409)
        self.assertEqual(relight.headers, {"X-LED-Dispatch": "not-started"})
        self.assertEqual(expired_clear, {"identify_active": False})

    def test_led_partial_clear_preserves_off_only_retry_until_confirmed_off(self) -> None:
        key = ("system-generation", "enc-generation", 2)
        generation = UUID("11111111-1111-4111-8111-111111111111")
        gate = app_routes._LedLeaseGenerationGate()

        async def scenario() -> tuple[HTTPException, HTTPException]:
            boot_epoch = await gate.issue(key=key, generation=generation)
            await gate.run(
                key=key,
                generation=generation,
                boot_epoch=boot_epoch,
                action=LedAction.identify,
                operation=AsyncMock(return_value={"identify_active": True}),
            )
            partial = await gate.run(
                key=key,
                generation=generation,
                action=LedAction.clear,
                operation=AsyncMock(
                    return_value={
                        "identify_active": None,
                        "confirmed": False,
                        "readback_supported": True,
                        "partial": True,
                    }
                ),
            )
            self.assertIsNone(partial["identify_active"])
            self.assertTrue(
                gate.matches_active_generation(key, generation),
                "unconfirmed CLEAR must keep cleanup-retry eligibility",
            )
            self.assertNotIn(str(generation), gate._targets[key]["retired"])

            identify_after_partial = AsyncMock(return_value={"identify_active": True})
            with self.assertRaises(HTTPException) as relight:
                await gate.run(
                    key=key,
                    generation=generation,
                    boot_epoch=boot_epoch,
                    action=LedAction.identify,
                    operation=identify_after_partial,
                )
            identify_after_partial.assert_not_awaited()

            with self.assertRaises(HTTPException) as reissue:
                await gate.issue(key=key, generation=generation)

            await gate.run(
                key=key,
                generation=generation,
                action=LedAction.clear,
                operation=AsyncMock(
                    return_value={
                        "identify_active": False,
                        "confirmed": True,
                        "readback_supported": True,
                    }
                ),
            )
            self.assertFalse(gate.matches_active_generation(key, generation))
            self.assertIn(str(generation), gate._targets[key]["retired"])
            return relight.exception, reissue.exception

        relight, reissue = asyncio.run(scenario())

        self.assertEqual(relight.status_code, 409)
        self.assertEqual(relight.headers, {"X-LED-Dispatch": "not-started"})
        self.assertEqual(reissue.status_code, 409)
        self.assertEqual(reissue.headers, {"X-LED-Dispatch": "not-started"})

    def test_led_route_allows_cache_miss_clear_after_partial_clear_or_dispatched_identify_error(self) -> None:
        for mode in ("partial_clear", "failed_identify"):
            with self.subTest(mode=mode):
                route: Any = next(
                    item
                    for item in app_routes.build_router().routes
                    if getattr(item, "path", "") == "/api/slots/{slot}/led"
                )
                service = Mock()
                service.system.id = "system-enclosureless"
                service.system.truenas.platform = "linux"
                service.peek_cached_snapshot.return_value = InventorySnapshot(
                    selected_system_id="system-enclosureless",
                    selected_enclosure_id=None,
                    slots=[SlotView(slot=42, slot_label="42", row_index=0, column_index=0)],
                    refresh_interval_seconds=30,
                )
                clear_attempts = {"count": 0}

                def led_result(
                    slot: int,
                    action: LedAction,
                    *,
                    case: str = mode,
                    **_kwargs: object,
                ) -> dict[str, object]:
                    if action == LedAction.identify:
                        if case == "failed_identify":
                            raise TrueNASAPIError("SSH LED action failed after dispatch.")
                        return {
                            "slot": slot,
                            "requested_active": True,
                            "identify_active": True,
                            "confirmed": True,
                            "readback_supported": True,
                            "paths": [],
                        }
                    clear_attempts["count"] += 1
                    if case == "partial_clear" and clear_attempts["count"] == 1:
                        return {
                            "slot": slot,
                            "requested_active": False,
                            "identify_active": None,
                            "confirmed": False,
                            "readback_supported": True,
                            "partial": True,
                            "paths": [],
                        }
                    return {
                        "slot": slot,
                        "requested_active": False,
                        "identify_active": False,
                        "confirmed": True,
                        "readback_supported": True,
                        "paths": [],
                    }

                service.set_slot_led = AsyncMock(side_effect=led_result)
                service.schedule_led_snapshot_refresh = Mock()
                registry = Mock()
                registry.has_system.return_value = True
                registry.get_service.return_value = service
                request = Request({"type": "http", "client": ("peer-a", 1)})
                generation = UUID("33333333-3333-4333-8333-333333333333")

                async def scenario(case: str = mode) -> dict[str, object]:
                    issued = await route.endpoint(
                        slot=42,
                        payload=LedRequest(action=LedAction.issue, lease_generation=generation),
                        request=request,
                        system_id="system-enclosureless",
                        enclosure_id=None,
                    )
                    boot_epoch = UUID(json.loads(issued.body)["lease_boot_epoch"])
                    if case == "failed_identify":
                        with self.assertRaises(HTTPException) as failed:
                            await route.endpoint(
                                slot=42,
                                payload=LedRequest(
                                    action=LedAction.identify,
                                    lease_generation=generation,
                                    lease_boot_epoch=boot_epoch,
                                ),
                                request=request,
                                system_id="system-enclosureless",
                                enclosure_id=None,
                            )
                        self.assertEqual(failed.exception.status_code, 400)
                        service.peek_cached_snapshot.return_value = None
                        cleared = await route.endpoint(
                            slot=42,
                            payload=LedRequest(
                                action=LedAction.clear,
                                lease_generation=generation,
                                lease_boot_epoch=boot_epoch,
                            ),
                            request=request,
                            system_id="system-enclosureless",
                            enclosure_id=None,
                        )
                        return json.loads(cleared.body)
                    await route.endpoint(
                        slot=42,
                        payload=LedRequest(
                            action=LedAction.identify,
                            lease_generation=generation,
                            lease_boot_epoch=boot_epoch,
                        ),
                        request=request,
                        system_id="system-enclosureless",
                        enclosure_id=None,
                    )
                    service.peek_cached_snapshot.return_value = None
                    partial = await route.endpoint(
                        slot=42,
                        payload=LedRequest(
                            action=LedAction.clear,
                            lease_generation=generation,
                            lease_boot_epoch=boot_epoch,
                        ),
                        request=request,
                        system_id="system-enclosureless",
                        enclosure_id=None,
                    )
                    self.assertIsNone(json.loads(partial.body)["identify_active"])
                    cleared = await route.endpoint(
                        slot=42,
                        payload=LedRequest(
                            action=LedAction.clear,
                            lease_generation=generation,
                            lease_boot_epoch=boot_epoch,
                        ),
                        request=request,
                        system_id="system-enclosureless",
                        enclosure_id=None,
                    )
                    return json.loads(cleared.body)

                with (
                    patch.object(app_routes, "get_inventory_registry", return_value=registry),
                    patch.object(app_routes, "add_perf_metadata"),
                ):
                    cleared_body = asyncio.run(scenario())

                self.assertFalse(cleared_body["identify_active"])
                self.assertEqual(cleared_body["lease_generation"], str(generation))

    def test_led_failed_identify_distinguishes_dispatched_from_not_dispatched(self) -> None:
        key = ("system-generation", "enc-generation", 2)
        generation = UUID("11111111-1111-4111-8111-111111111111")
        other_generation = UUID("22222222-2222-4222-8222-222222222222")

        dispatched_busy = LedSessionBusyError("SSH session busy after earlier path.")
        dispatched_busy.not_dispatched = False
        dispatched_errors: tuple[Exception, ...] = (
            TrueNASAPIError("SSH LED action failed."),
            dispatched_busy,
            BootstrapWritesUnavailable("API attempt failed before SSH fallback.", not_dispatched=False),
        )
        for error in dispatched_errors:
            with self.subTest(dispatched_error=type(error).__name__):
                gate = app_routes._LedLeaseGenerationGate()

                async def dispatched_scenario(exc: Exception = error) -> HTTPException:
                    with patch.object(app_routes.time, "monotonic", return_value=10.0):
                        boot_epoch = await gate.issue(key=key, generation=generation)
                        with self.assertRaises(type(exc)):
                            await gate.run(
                                key=key,
                                generation=generation,
                                boot_epoch=boot_epoch,
                                action=LedAction.identify,
                                operation=AsyncMock(side_effect=exc),
                            )
                    target = gate._targets[key]
                    self.assertTrue(target["identified"])
                    self.assertIsNone(target["current_expires"])
                    with patch.object(
                        app_routes.time,
                        "monotonic",
                        return_value=10.0 + gate.ISSUED_TTL_SECONDS + 1,
                    ):
                        self.assertTrue(
                            gate.matches_active_generation(key, generation),
                            "dispatched IDENTIFY failure must stay clearable after TTL",
                        )
                        with self.assertRaises(HTTPException) as blocked:
                            await gate.issue(key=key, generation=other_generation)
                        await gate.run(
                            key=key,
                            generation=generation,
                            action=LedAction.clear,
                            operation=AsyncMock(return_value={"identify_active": False}),
                        )
                        self.assertFalse(gate.matches_active_generation(key, generation))
                        await gate.issue(key=key, generation=other_generation)
                    return blocked.exception

                blocked = asyncio.run(dispatched_scenario())
                self.assertEqual(blocked.status_code, 409)
                self.assertEqual(blocked.headers, {"X-LED-Dispatch": "not-started"})

        pre_dispatch_busy = LedSessionBusyError("No SSH session opened.")
        pre_dispatch_busy.not_dispatched = True
        not_dispatched_errors: tuple[Exception, ...] = (
            pre_dispatch_busy,
            BootstrapWritesUnavailable("Bootstrap writes unavailable.", not_dispatched=True),
        )
        for error in not_dispatched_errors:
            with self.subTest(not_dispatched_error=type(error).__name__):
                gate = app_routes._LedLeaseGenerationGate()

                async def not_dispatched_scenario(exc: Exception = error) -> None:
                    with patch.object(app_routes.time, "monotonic", return_value=10.0):
                        boot_epoch = await gate.issue(key=key, generation=generation)
                        with self.assertRaises(type(exc)):
                            await gate.run(
                                key=key,
                                generation=generation,
                                boot_epoch=boot_epoch,
                                action=LedAction.identify,
                                operation=AsyncMock(side_effect=exc),
                            )
                        target = gate._targets[key]
                        self.assertFalse(target["identified"])
                        self.assertIsNotNone(target["current_expires"])
                        self.assertFalse(gate.matches_active_generation(key, generation))
                    with patch.object(
                        app_routes.time,
                        "monotonic",
                        return_value=10.0 + gate.ISSUED_TTL_SECONDS + 1,
                    ):
                        self.assertFalse(gate.matches_active_generation(key, generation))
                        self.assertIsNone(gate._targets[key]["current"])
                        self.assertIn(str(generation), gate._targets[key]["retired"])

                asyncio.run(not_dispatched_scenario())

    def test_led_in_flight_identify_does_not_expire_at_ttl_during_cache_miss_clear_probe(self) -> None:
        key = ("system-inflight", "enc-inflight", 5)
        generation = UUID("44444444-4444-4444-8444-444444444444")
        next_generation = UUID("55555555-5555-4555-8555-555555555555")
        gate = app_routes._LedLeaseGenerationGate()
        clock = [10.0]

        async def scenario() -> list[str]:
            events: list[str] = []
            identify_started = asyncio.Event()
            release_identify = asyncio.Event()

            async def slow_identify() -> dict[str, object]:
                events.append("identify-start")
                identify_started.set()
                await release_identify.wait()
                events.append("identify-end")
                return {"identify_active": True, "confirmed": True, "readback_supported": True}

            async def clear_op() -> dict[str, object]:
                events.append("clear")
                return {"identify_active": False, "confirmed": True, "readback_supported": True}

            with patch.object(app_routes.time, "monotonic", side_effect=lambda: clock[0]):
                boot_epoch = await gate.issue(key=key, generation=generation)
                identify_task = asyncio.create_task(
                    gate.run(
                        key=key,
                        generation=generation,
                        boot_epoch=boot_epoch,
                        action=LedAction.identify,
                        operation=slow_identify,
                    )
                )
                await identify_started.wait()
                clock[0] = 10.0 + gate.ISSUED_TTL_SECONDS + 5.0

                self.assertTrue(
                    gate.matches_active_generation(key, generation),
                    "in-flight IDENTIFY must stay active across TTL for cache-miss CLEAR",
                )
                target = gate._targets[key]
                self.assertEqual(target["current"], str(generation))
                self.assertTrue(target["in_flight"])
                self.assertNotIn(str(generation), target["retired"])

                clear_task = asyncio.create_task(
                    gate.run(
                        key=key,
                        generation=generation,
                        action=LedAction.clear,
                        operation=clear_op,
                    )
                )
                await asyncio.sleep(0)
                self.assertFalse(clear_task.done())

                release_identify.set()
                await identify_task
                await clear_task

                self.assertFalse(gate.matches_active_generation(key, generation))
                self.assertIn(str(generation), target["retired"])
                await gate.issue(key=key, generation=next_generation)
            return events

        events = asyncio.run(scenario())
        self.assertEqual(events, ["identify-start", "identify-end", "clear"])

    def test_led_cancelled_supermicro_bmc_identify_cannot_write_on_after_clear(self) -> None:
        route: Any = next(
            item
            for item in app_routes.build_router().routes
            if getattr(item, "path", "") == "/api/slots/{slot}/led"
        )
        bmc_calls: list[tuple[int, int, bool]] = []
        identify_entered = threading.Event()
        release_identify = threading.Event()

        class FakeBMCService:
            def set_drive_identify(self, controller_id: int, physical_index: int, active: bool) -> None:
                if active:
                    identify_entered.set()
                    assert release_identify.wait(timeout=5.0), "IDENTIFY worker barrier timed out"
                bmc_calls.append((controller_id, physical_index, active))

        with tempfile.TemporaryDirectory() as temp_dir:
            settings = Settings()
            system = SystemConfig(
                id="system-bmc",
                truenas=TrueNASConfig(platform="esxi"),
            )
            service = InventoryService(
                settings,
                system,
                AsyncMock(),
                AsyncMock(),
                FakeBMCService(),  # type: ignore[arg-type]
                MappingStore(str(Path(temp_dir) / "mappings.json")),
                ProfileRegistry(settings),
                SlotDetailStore(str(Path(temp_dir) / "slot-details.json")),
            )
            slot_view = SlotView(
                slot=2,
                slot_label="03",
                row_index=0,
                column_index=2,
                enclosure_id="enc-bmc",
                led_supported=True,
                led_backend="supermicro_bmc",
                raw_status={"bmc_controller_id": 0, "bmc_physical_index": 7},
            )
            snapshot = InventorySnapshot(
                selected_system_id="system-bmc",
                selected_enclosure_id="enc-bmc",
                slots=[slot_view],
                refresh_interval_seconds=30,
            )
            service._cache["enc-bmc"] = snapshot
            service.get_snapshot = AsyncMock(return_value=snapshot)  # type: ignore[method-assign]
            service.schedule_led_snapshot_refresh = Mock()  # type: ignore[method-assign]

            registry = Mock()
            registry.has_system.return_value = True
            registry.get_service.return_value = service
            request = Request({"type": "http", "client": ("peer-bmc", 1)})
            generation = UUID("66666666-6666-4666-8666-666666666666")

            async def scenario() -> dict[str, object]:
                issued = await route.endpoint(
                    slot=2,
                    payload=LedRequest(action=LedAction.issue, lease_generation=generation),
                    request=request,
                    system_id="system-bmc",
                    enclosure_id="enc-bmc",
                )
                boot_epoch = UUID(json.loads(issued.body)["lease_boot_epoch"])
                identify_task = asyncio.create_task(
                    route.endpoint(
                        slot=2,
                        payload=LedRequest(
                            action=LedAction.identify,
                            lease_generation=generation,
                            lease_boot_epoch=boot_epoch,
                        ),
                        request=request,
                        system_id="system-bmc",
                        enclosure_id="enc-bmc",
                    )
                )
                for _ in range(200):
                    if identify_entered.is_set():
                        break
                    await asyncio.sleep(0.01)
                self.assertTrue(identify_entered.is_set(), "BMC IDENTIFY thread never started")

                identify_task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await identify_task

                # Simulate cache miss right after cancelled IDENTIFY.
                service._cache.clear()
                clear_task = asyncio.create_task(
                    route.endpoint(
                        slot=2,
                        payload=LedRequest(
                            action=LedAction.clear,
                            lease_generation=generation,
                            lease_boot_epoch=boot_epoch,
                        ),
                        request=request,
                        system_id="system-bmc",
                        enclosure_id="enc-bmc",
                    )
                )
                await asyncio.sleep(0.05)
                self.assertFalse(
                    clear_task.done(),
                    "CLEAR must wait for the cancelled BMC IDENTIFY thread to finish",
                )
                self.assertEqual(bmc_calls, [])

                release_identify.set()
                cleared = await clear_task
                return json.loads(cleared.body)

            with (
                patch.object(app_routes, "get_inventory_registry", return_value=registry),
                patch.object(app_routes, "add_perf_metadata"),
            ):
                cleared_body = asyncio.run(scenario())

        self.assertEqual(bmc_calls, [(0, 7, True), (0, 7, False)])
        self.assertFalse(cleared_body["requested_active"])
        self.assertFalse(cleared_body["readback_supported"])

    def test_led_pre_dispatch_unsupported_bay_refusal_preserves_issue_ttl(self) -> None:
        key = ("system-unsupported", "enc-unsupported", 3)
        generation = UUID("77777777-7777-4777-8777-777777777777")
        replacement = UUID("88888888-8888-4888-8888-888888888888")

        with tempfile.TemporaryDirectory() as temp_dir:
            settings = Settings()
            system = SystemConfig(
                id="system-unsupported",
                truenas=TrueNASConfig(platform="scale"),
            )
            truenas_client = AsyncMock()
            service = InventoryService(
                settings,
                system,
                truenas_client,
                AsyncMock(),
                None,
                MappingStore(str(Path(temp_dir) / "mappings.json")),
                ProfileRegistry(settings),
                SlotDetailStore(str(Path(temp_dir) / "slot-details.json")),
            )
            unsupported_slot = SlotView(
                slot=3,
                slot_label="04",
                row_index=0,
                column_index=3,
                enclosure_id="enc-unsupported",
                led_supported=False,
                led_backend=None,
                led_reason="Bay LED control is unsupported on this chassis.",
            )
            service._cache["enc-unsupported"] = InventorySnapshot(
                selected_system_id="system-unsupported",
                selected_enclosure_id="enc-unsupported",
                slots=[unsupported_slot],
                refresh_interval_seconds=30,
            )

            gate = app_routes._LedLeaseGenerationGate()

            async def unsupported_scenario() -> None:
                with patch.object(app_routes.time, "monotonic", return_value=10.0):
                    boot_epoch = await gate.issue(key=key, generation=generation)
                    with self.assertRaises(TrueNASAPIError) as refused:
                        await gate.run(
                            key=key,
                            generation=generation,
                            boot_epoch=boot_epoch,
                            action=LedAction.identify,
                            operation=lambda: service.set_slot_led(
                                3,
                                LedAction.identify,
                                selected_enclosure_id="enc-unsupported",
                                invalidate_snapshot=False,
                            ),
                        )
                    self.assertTrue(refused.exception.not_dispatched)
                    target = gate._targets[key]
                    self.assertFalse(target["identified"])
                    self.assertFalse(target["in_flight"])
                    self.assertIsNotNone(target["current_expires"])
                    self.assertFalse(gate.matches_active_generation(key, generation))
                with patch.object(
                    app_routes.time,
                    "monotonic",
                    return_value=10.0 + gate.ISSUED_TTL_SECONDS + 1.0,
                ):
                    await gate.issue(key=key, generation=replacement)
                    self.assertIn(str(generation), gate._targets[key]["retired"])
                    self.assertEqual(gate._targets[key]["current"], str(replacement))

            asyncio.run(unsupported_scenario())

            # API fallback to disabled SSH must stay dispatched (not_dispatched=False)
            # because the TrueNAS API call ran before SSH validation failed.
            api_slot = SlotView(
                slot=4,
                slot_label="05",
                row_index=0,
                column_index=4,
                enclosure_id="enc-api",
                led_supported=True,
                led_backend="api",
                ssh_ses_device="/dev/sg1",
                ssh_ses_element_id=4,
                ssh_ses_targets=[
                    {
                        "ses_device": "/dev/sg1",
                        "ses_element_id": 4,
                        "ses_slot_number": 4,
                        "enclosure_id": "enc-api",
                    }
                ],
            )
            service._cache["enc-api"] = InventorySnapshot(
                selected_system_id="system-unsupported",
                selected_enclosure_id="enc-api",
                slots=[api_slot],
                refresh_interval_seconds=30,
            )
            truenas_client.set_slot_status = AsyncMock(side_effect=TrueNASAPIError("API failed"))
            service.require_bootstrap_writes = Mock()  # type: ignore[method-assign]

            async def api_fallback_scenario() -> None:
                with self.assertRaises(TrueNASAPIError) as fallback_error:
                    await service.set_slot_led(
                        4,
                        LedAction.identify,
                        selected_enclosure_id="enc-api",
                        invalidate_snapshot=False,
                    )
                truenas_client.set_slot_status.assert_awaited_once()
                self.assertIn("SSH is off", str(fallback_error.exception))
                self.assertFalse(fallback_error.exception.not_dispatched)

            asyncio.run(api_fallback_scenario())

    def test_led_cache_miss_clear_refuses_after_in_flight_identify_pre_dispatch_refusal(self) -> None:
        sg_aes_moved = (
            "  ExampleCo SgShelf 0001\n"
            "  Primary enclosure logical identifier (hex): synthetic-shelf-b\n"
            "Additional element status diagnostic page:\n"
        )
        scenarios = (
            (
                "moved_shelf",
                lambda command: SSHCommandResult(command=command, ok=True, stdout=sg_aes_moved, exit_code=0),
            ),
            (
                "failed_shelf_read",
                lambda command: SSHCommandResult(
                    command=command, ok=False, stderr="synthetic preflight failure", exit_code=1
                ),
            ),
        )
        for label, preflight_reply in scenarios:
            with self.subTest(preflight=label):
                route: Any = next(
                    item
                    for item in app_routes.build_router().routes
                    if getattr(item, "path", "") == "/api/slots/{slot}/led"
                )
                sent_commands: list[str] = []
                identify_entered = asyncio.Event()
                release_identify = asyncio.Event()

                async def run_ssh_command(command: str, _host: str | None = None) -> SSHCommandResult:
                    sent_commands.append(command)
                    if " -p aes " in command:
                        identify_entered.set()
                        await release_identify.wait()
                        return preflight_reply(command)
                    raise AssertionError(f"Unexpected locate command after preflight refusal: {command}")

                with tempfile.TemporaryDirectory() as temp_dir:
                    settings = Settings()
                    system = SystemConfig(
                        id="system-ses-race",
                        truenas=TrueNASConfig(platform="scale"),
                        ssh=SSHConfig(enabled=True, host="scale.example.test", username="jbodmap"),
                    )
                    service = InventoryService(
                        settings,
                        system,
                        AsyncMock(),
                        AsyncMock(),
                        None,
                        MappingStore(str(Path(temp_dir) / "mappings.json")),
                        ProfileRegistry(settings),
                        SlotDetailStore(str(Path(temp_dir) / "slot-details.json")),
                    )
                    slot_view = SlotView(
                        slot=2,
                        slot_label="03",
                        row_index=0,
                        column_index=2,
                        enclosure_id="enc-ses",
                        led_supported=True,
                        led_backend="scale_sg_ses",
                        ssh_ses_device="/dev/sg27",
                        ssh_ses_element_id=0,
                        ssh_ses_targets=[
                            {
                                "ses_device": "/dev/sg27",
                                "ses_element_id": 0,
                                "ses_slot_number": 0,
                                "enclosure_id": "synthetic-shelf-a",
                            }
                        ],
                    )
                    service._cache["enc-ses"] = InventorySnapshot(
                        selected_system_id="system-ses-race",
                        selected_enclosure_id="enc-ses",
                        slots=[slot_view],
                        refresh_interval_seconds=30,
                    )
                    service.require_bootstrap_writes = Mock()  # type: ignore[method-assign]
                    service._ssh_destination_authority_approved = Mock(return_value=True)  # type: ignore[method-assign]
                    service._ssh_probe_for_host = Mock(return_value=None)  # type: ignore[method-assign]
                    service._run_ssh_command = AsyncMock(side_effect=run_ssh_command)  # type: ignore[method-assign]
                    service.schedule_led_snapshot_refresh = Mock()  # type: ignore[method-assign]

                    registry = Mock()
                    registry.has_system.return_value = True
                    registry.get_service.return_value = service
                    request = Request({"type": "http", "client": ("peer-ses", 1)})
                    generation = uuid4()

                    async def scenario() -> tuple[HTTPException, HTTPException]:
                        issued = await route.endpoint(
                            slot=2,
                            payload=LedRequest(action=LedAction.issue, lease_generation=generation),
                            request=request,
                            system_id="system-ses-race",
                            enclosure_id="enc-ses",
                        )
                        boot_epoch = UUID(json.loads(issued.body)["lease_boot_epoch"])
                        identify_task = asyncio.create_task(
                            route.endpoint(
                                slot=2,
                                payload=LedRequest(
                                    action=LedAction.identify,
                                    lease_generation=generation,
                                    lease_boot_epoch=boot_epoch,
                                ),
                                request=request,
                                system_id="system-ses-race",
                                enclosure_id="enc-ses",
                            )
                        )
                        await identify_entered.wait()

                        # Simulate cache miss while IDENTIFY is still in flight.
                        service._cache.clear()
                        clear_task = asyncio.create_task(
                            route.endpoint(
                                slot=2,
                                payload=LedRequest(
                                    action=LedAction.clear,
                                    lease_generation=generation,
                                    lease_boot_epoch=boot_epoch,
                                ),
                                request=request,
                                system_id="system-ses-race",
                                enclosure_id="enc-ses",
                            )
                        )
                        await asyncio.sleep(0)
                        self.assertFalse(clear_task.done())

                        release_identify.set()
                        with self.assertRaises(HTTPException) as identify_refused:
                            await identify_task
                        with self.assertRaises(HTTPException) as clear_refused:
                            await clear_task
                        return identify_refused.exception, clear_refused.exception

                    with (
                        patch.object(app_routes, "get_inventory_registry", return_value=registry),
                        patch.object(app_routes, "add_perf_metadata"),
                    ):
                        identify_exc, clear_exc = asyncio.run(scenario())

                self.assertEqual(identify_exc.status_code, 400)
                self.assertEqual(identify_exc.headers, {"X-LED-Dispatch": "not-started"})
                self.assertEqual(clear_exc.status_code, 404)
                self.assertEqual(clear_exc.headers, {"X-LED-Dispatch": "not-started"})
                self.assertEqual(sent_commands, ["sudo -n /usr/bin/sg_ses -p aes /dev/sg27"])
                self.assertFalse(any("--clear=ident" in cmd or "--set=ident" in cmd for cmd in sent_commands))

    def test_led_ses_preflight_refusals_preserve_not_dispatched_and_allow_reissue_after_ttl(self) -> None:
        sg_aes_moved = (
            "  ExampleCo SgShelf 0001\n"
            "  Primary enclosure logical identifier (hex): synthetic-shelf-b\n"
            "Additional element status diagnostic page:\n"
        )
        cases = (
            (
                "moved_shelf",
                LedTargetMovedError,
                lambda command: SSHCommandResult(command=command, ok=True, stdout=sg_aes_moved, exit_code=0),
            ),
            (
                "failed_shelf_read",
                TrueNASAPIError,
                lambda command: SSHCommandResult(
                    command=command, ok=False, stderr="synthetic read failure", exit_code=1
                ),
            ),
        )
        for label, expected_exc, preflight_reply in cases:
            with self.subTest(preflight=label), tempfile.TemporaryDirectory() as temp_dir:
                key = ("system-ses-ttl", "enc-ses-ttl", 2)
                generation = uuid4()
                replacement = uuid4()
                settings = Settings()
                system = SystemConfig(
                    id="system-ses-ttl",
                    truenas=TrueNASConfig(platform="scale"),
                    ssh=SSHConfig(enabled=True, host="scale.example.test", username="jbodmap"),
                )
                service = InventoryService(
                    settings,
                    system,
                    AsyncMock(),
                    AsyncMock(),
                    None,
                    MappingStore(str(Path(temp_dir) / "mappings.json")),
                    ProfileRegistry(settings),
                    SlotDetailStore(str(Path(temp_dir) / "slot-details.json")),
                )
                slot_view = SlotView(
                    slot=2,
                    slot_label="03",
                    row_index=0,
                    column_index=2,
                    enclosure_id="enc-ses-ttl",
                    led_supported=True,
                    led_backend="scale_sg_ses",
                    ssh_ses_device="/dev/sg27",
                    ssh_ses_element_id=0,
                    ssh_ses_targets=[
                        {
                            "ses_device": "/dev/sg27",
                            "ses_element_id": 0,
                            "ses_slot_number": 0,
                            "enclosure_id": "synthetic-shelf-a",
                        }
                    ],
                )
                service._cache["enc-ses-ttl"] = InventorySnapshot(
                    selected_system_id="system-ses-ttl",
                    selected_enclosure_id="enc-ses-ttl",
                    slots=[slot_view],
                    refresh_interval_seconds=30,
                )
                service.require_bootstrap_writes = Mock()  # type: ignore[method-assign]
                service._ssh_destination_authority_approved = Mock(return_value=True)  # type: ignore[method-assign]
                service._ssh_probe_for_host = Mock(return_value=None)  # type: ignore[method-assign]
                service._run_ssh_command = AsyncMock(  # type: ignore[method-assign]
                    side_effect=lambda command, _host=None: preflight_reply(command)
                )
                service.schedule_led_snapshot_refresh = Mock()  # type: ignore[method-assign]
                gate = app_routes._LedLeaseGenerationGate()

                async def ttl_scenario() -> None:
                    with patch.object(app_routes.time, "monotonic", return_value=20.0):
                        boot_epoch = await gate.issue(key=key, generation=generation)
                        with self.assertRaises(expected_exc) as refused:
                            await gate.run(
                                key=key,
                                generation=generation,
                                boot_epoch=boot_epoch,
                                action=LedAction.identify,
                                operation=lambda: service.set_slot_led(
                                    2,
                                    LedAction.identify,
                                    selected_enclosure_id="enc-ses-ttl",
                                    invalidate_snapshot=False,
                                ),
                            )
                        self.assertTrue(refused.exception.not_dispatched)
                        target = gate._targets[key]
                        self.assertFalse(target["identified"])
                        self.assertIsNotNone(target["current_expires"])
                        self.assertFalse(gate.matches_active_generation(key, generation))
                    with patch.object(
                        app_routes.time,
                        "monotonic",
                        return_value=20.0 + gate.ISSUED_TTL_SECONDS + 1.0,
                    ):
                        await gate.issue(key=key, generation=replacement)
                        self.assertIn(str(generation), gate._targets[key]["retired"])
                        self.assertEqual(gate._targets[key]["current"], str(replacement))

                asyncio.run(ttl_scenario())

    def test_led_400_refusal_forwards_not_started_header_only_when_not_dispatched(self) -> None:
        route: Any = next(
            item
            for item in app_routes.build_router().routes
            if getattr(item, "path", "") == "/api/slots/{slot}/led"
        )
        for not_dispatched in (True, False):
            with self.subTest(not_dispatched=not_dispatched):
                error = TrueNASAPIError("Locate light failed.")
                error.not_dispatched = not_dispatched
                service = Mock()
                service.system = Mock(id="system-400", truenas=Mock(platform="scale"))
                service.set_slot_led = AsyncMock(side_effect=error)
                service.schedule_led_snapshot_refresh = Mock()
                registry = Mock()
                registry.has_system.return_value = True
                registry.get_service.return_value = service

                with (
                    patch.object(app_routes, "get_inventory_registry", return_value=registry),
                    patch.object(app_routes, "add_perf_metadata"),
                    self.assertRaises(HTTPException) as raised,
                ):
                    asyncio.run(
                        route.endpoint(
                            slot=5,
                            payload=LedRequest(action=LedAction.identify),
                            request=Request({"type": "http"}),
                            system_id="system-400",
                            enclosure_id="enc-400",
                        )
                    )
                self.assertEqual(raised.exception.status_code, 400)
                if not_dispatched:
                    self.assertEqual(raised.exception.headers, {"X-LED-Dispatch": "not-started"})
                else:
                    self.assertNotIn("X-LED-Dispatch", raised.exception.headers or {})

    def test_led_failed_preflight_then_busy_second_host_preserves_not_dispatched_and_refuses_clear(self) -> None:
        from app.services.inventory import LedSessionBusyError

        gate = app_routes._LedLeaseGenerationGate()
        with patch.object(app_routes, "_LedLeaseGenerationGate", return_value=gate):
            route: Any = next(
                item
                for item in app_routes.build_router().routes
                if getattr(item, "path", "") == "/api/slots/{slot}/led"
            )
        with tempfile.TemporaryDirectory() as temp_dir:
            key = ("system-ses-busy", "enc-ses-busy", 2)
            generation = uuid4()
            settings = Settings()
            system = SystemConfig(
                id="system-ses-busy",
                truenas=TrueNASConfig(platform="scale"),
                ssh=SSHConfig(
                    enabled=True,
                    host="scale-a.example.test",
                    extra_hosts=["scale-b.example.test"],
                    username="jbodmap",
                ),
            )
            service = InventoryService(
                settings,
                system,
                AsyncMock(),
                AsyncMock(),
                None,
                MappingStore(str(Path(temp_dir) / "mappings.json")),
                ProfileRegistry(settings),
                SlotDetailStore(str(Path(temp_dir) / "slot-details.json")),
            )
            slot_view = SlotView(
                slot=2,
                slot_label="03",
                row_index=0,
                column_index=2,
                enclosure_id="enc-ses-busy",
                led_supported=True,
                led_backend="scale_sg_ses",
                ssh_ses_device="/dev/sg27",
                ssh_ses_element_id=0,
                ssh_ses_targets=[
                    {
                        "ses_device": "/dev/sg27",
                        "ses_element_id": 0,
                        "ses_slot_number": 0,
                        "enclosure_id": "synthetic-shelf-a",
                        "ssh_host": "scale-a.example.test",
                    },
                    {
                        "ses_device": "/dev/sg28",
                        "ses_element_id": 0,
                        "ses_slot_number": 0,
                        "enclosure_id": "synthetic-shelf-a",
                        "ssh_host": "scale-b.example.test",
                    },
                ],
            )
            service._cache["enc-ses-busy"] = InventorySnapshot(
                selected_system_id="system-ses-busy",
                selected_enclosure_id="enc-ses-busy",
                slots=[slot_view],
                refresh_interval_seconds=30,
            )
            service.require_bootstrap_writes = Mock()  # type: ignore[method-assign]
            service._ssh_destination_authority_approved = Mock(return_value=True)  # type: ignore[method-assign]
            service._ssh_probe_for_host = Mock(return_value=None)  # type: ignore[method-assign]
            service.schedule_led_snapshot_refresh = Mock()  # type: ignore[method-assign]
            commands_seen: list[tuple[str | None, list[str]]] = []

            async def fake_sequence(host, preflight_commands, *, then=None, reads_first=False):
                commands_seen.append((host, list(preflight_commands)))
                if host == "scale-a.example.test":
                    err = TrueNASAPIError("synthetic shelf read failed")
                    err.not_dispatched = True
                    raise err
                busy = LedSessionBusyError("SSH admission busy.")
                busy.not_dispatched = True
                raise busy

            service._run_led_ssh_sequence = AsyncMock(side_effect=fake_sequence)  # type: ignore[method-assign]
            registry = Mock()
            registry.has_system.return_value = True
            registry.get_service.return_value = service

            async def scenario() -> None:
                boot_epoch = await gate.issue(key=key, generation=generation)
                with (
                    patch.object(app_routes, "get_inventory_registry", return_value=registry),
                    patch.object(app_routes, "add_perf_metadata"),
                ):
                    with self.assertRaises(HTTPException) as identify_err:
                        await route.endpoint(
                            slot=2,
                            payload=LedRequest(
                                action=LedAction.identify,
                                lease_generation=generation,
                                lease_boot_epoch=boot_epoch,
                            ),
                            request=Request({"type": "http"}),
                            system_id="system-ses-busy",
                            enclosure_id="enc-ses-busy",
                        )
                    self.assertEqual(identify_err.exception.status_code, 503)
                    self.assertEqual((identify_err.exception.headers or {}).get("X-LED-Dispatch"), "not-started")
                    target = gate._targets[key]
                    self.assertFalse(target["identified"])
                    self.assertIsNotNone(target["current_expires"])

                    # Evict snapshot cache: cache-miss CLEAR must be refused and send no commands.
                    service._cache.clear()
                    with self.assertRaises(HTTPException) as clear_err:
                        await route.endpoint(
                            slot=2,
                            payload=LedRequest(
                                action=LedAction.clear,
                                lease_generation=generation,
                                lease_boot_epoch=boot_epoch,
                            ),
                            request=Request({"type": "http"}),
                            system_id="system-ses-busy",
                            enclosure_id="enc-ses-busy",
                        )
                    self.assertEqual(clear_err.exception.status_code, 404)
                    self.assertEqual(clear_err.exception.headers, {"X-LED-Dispatch": "not-started"})
                    self.assertEqual(len(commands_seen), 2)

            asyncio.run(scenario())

    def test_led_clear_without_readback_retires_and_does_not_exhaust_64_bay_cap(self) -> None:
        gate = app_routes._LedLeaseGenerationGate()
        no_readback_clear = {
            "identify_active": None,
            "confirmed": None,
            "readback_supported": False,
            "paths": [],
        }

        async def capacity_scenario() -> None:
            for slot in range(gate.MAX_TARGETS_PER_CALLER + 6):
                key = ("system-noreadback", "enc-noreadback", slot)
                generation = uuid4()
                boot_epoch = await gate.issue(key=key, generation=generation, caller="peer-a")
                await gate.run(
                    key=key,
                    generation=generation,
                    boot_epoch=boot_epoch,
                    action=LedAction.identify,
                    operation=AsyncMock(return_value={
                        "identify_active": None,
                        "confirmed": None,
                        "readback_supported": False,
                        "paths": [],
                    }),
                    caller="peer-a",
                )
                await gate.run(
                    key=key,
                    generation=generation,
                    action=LedAction.clear,
                    operation=AsyncMock(return_value=dict(no_readback_clear)),
                    caller="peer-a",
                )
                self.assertFalse(gate.matches_active_generation(key, generation))
                self.assertIsNone(gate._targets[key]["clear_retry"])

        asyncio.run(capacity_scenario())

        unconfirmed_results: tuple[tuple[str, Any], ...] = (
            ("non_dict_none", None),
            ("non_dict_str", "ok"),
            ("partial_true", {"identify_active": None, "confirmed": None, "readback_supported": False, "partial": True}),
            ("confirmed_false", {"identify_active": False, "confirmed": False, "readback_supported": False}),
            ("identify_active_true", {"identify_active": True, "confirmed": None, "readback_supported": False}),
            ("readback_true_none", {"identify_active": None, "confirmed": None, "readback_supported": True}),
            ("readback_true_missing", {"readback_supported": True}),
            ("readback_omitted_none", {"identify_active": None}),
        )
        for label, clear_payload in unconfirmed_results:
            with self.subTest(unconfirmed=label):
                retry_gate = app_routes._LedLeaseGenerationGate()
                key = ("system-unconfirmed", "enc-unconfirmed", 1)
                generation = uuid4()

                async def unconfirmed_scenario(payload: Any = clear_payload) -> None:
                    boot_epoch = await retry_gate.issue(key=key, generation=generation)
                    await retry_gate.run(
                        key=key,
                        generation=generation,
                        boot_epoch=boot_epoch,
                        action=LedAction.identify,
                        operation=AsyncMock(return_value={"identify_active": True}),
                    )
                    await retry_gate.run(
                        key=key,
                        generation=generation,
                        action=LedAction.clear,
                        operation=AsyncMock(return_value=payload),
                    )
                    self.assertTrue(retry_gate.matches_active_generation(key, generation))
                    self.assertEqual(retry_gate._targets[key]["clear_retry"], str(generation))
                    self.assertNotIn(str(generation), retry_gate._targets[key]["retired"])

                asyncio.run(unconfirmed_scenario())

    def test_led_identify_and_clear_refuse_unknown_or_ambiguous_targets(self) -> None:
        for action in (LedAction.identify, LedAction.clear):
            for slots, status in (
                ([SlotView(slot=41, slot_label="41", row_index=0, column_index=0)], 404),
                (
                    [
                        SlotView(slot=42, slot_label="42-a", row_index=0, column_index=0),
                        SlotView(slot=42, slot_label="42-b", row_index=1, column_index=0),
                    ],
                    409,
                ),
            ):
                with self.subTest(action=action, status=status):
                    route: Any = next(
                        item
                        for item in app_routes.build_router().routes
                        if getattr(item, "path", "") == "/api/slots/{slot}/led"
                    )
                    service = Mock()
                    service.system.id = "system-enclosureless"
                    service.system.truenas.platform = "linux"
                    service.peek_cached_snapshot.return_value = InventorySnapshot(
                        selected_system_id="system-enclosureless",
                        selected_enclosure_id=None,
                        slots=slots,
                        refresh_interval_seconds=30,
                    )
                    service.set_slot_led = AsyncMock(return_value={})
                    registry = Mock()
                    registry.has_system.return_value = True
                    registry.get_service.return_value = service
                    with (
                        patch.object(app_routes, "get_inventory_registry", return_value=registry),
                        patch.object(app_routes, "add_perf_metadata"),
                        self.assertRaises(HTTPException) as refused,
                    ):
                        asyncio.run(
                            route.endpoint(
                                slot=42,
                                payload=LedRequest(
                                    action=action,
                                    lease_generation=UUID("44444444-4444-4444-8444-444444444444"),
                                    lease_boot_epoch=UUID("55555555-5555-4555-8555-555555555555"),
                                ),
                                request=Request({"type": "http", "client": ("peer-a", 1)}),
                                system_id="system-enclosureless",
                                enclosure_id=None,
                            )
                        )
                    self.assertEqual(refused.exception.status_code, status)
                    self.assertEqual(refused.exception.headers, {"X-LED-Dispatch": "not-started"})
                    service.set_slot_led.assert_not_awaited()
                    service.schedule_led_snapshot_refresh.assert_not_called()

    def test_led_filter_saturation_rotates_archive_and_seals_affected_bay(self) -> None:
        key = ("system-generation", "enc-generation", 2)
        other_key = ("system-generation", "enc-generation", 3)
        first = UUID("11111111-1111-4111-8111-111111111111")
        second = UUID("22222222-2222-4222-8222-222222222222")
        third = UUID("33333333-3333-4333-8333-333333333333")
        operation = AsyncMock(return_value={})

        with patch.object(
            app_routes,
            "observe_led_retired_generation_filter_saturation",
            create=True,
        ) as observe_saturation:
            gate = app_routes._LedLeaseGenerationGate()
            gate.MAX_RETIRED_PER_TARGET = 1
            setattr(gate, "_archive_saturation_bits", 1)

            async def scenario() -> tuple[HTTPException, HTTPException]:
                for generation in (first, second):
                    await gate.issue(key=key, generation=generation)
                    await gate.run(
                        key=key,
                        generation=generation,
                        boot_epoch=gate.boot_epoch,
                        action=LedAction.clear,
                        operation=operation,
                    )
                with self.assertRaises(HTTPException) as fresh:
                    await gate.issue(key=key, generation=third)
                with self.assertRaises(HTTPException) as replay:
                    await gate.issue(key=key, generation=first)
                await gate.issue(key=other_key, generation=third)
                return fresh.exception, replay.exception

            fresh, replay = asyncio.run(scenario())

        observe_saturation.assert_called_once_with()
        self.assertIn(key, getattr(gate, "_retired_generation_floor", set()))
        self.assertFalse(any(gate._retired_archive))
        self.assertEqual(fresh.status_code, 503)
        self.assertEqual(replay.status_code, 503)
        self.assertEqual(fresh.headers, {"X-LED-Dispatch": "not-started"})
        self.assertEqual(replay.headers, {"X-LED-Dispatch": "not-started"})

    def test_led_issue_leaves_capacity_for_other_callers(self) -> None:
        gate = app_routes._LedLeaseGenerationGate()
        gate.MAX_TARGETS_PER_CALLER = 1
        generation = UUID(int=1)
        first = ("system", "shelf", 1)
        second = ("system", "shelf", 2)

        async def scenario() -> None:
            await gate.issue(key=first, generation=generation, caller="peer-a")
            # An idempotent repeat occupies no additional entry.
            await gate.issue(key=first, generation=generation, caller="peer-a")
            with self.assertRaises(HTTPException) as full:
                await gate.issue(key=second, generation=generation, caller="peer-a")
            self.assertEqual(full.exception.status_code, 503)
            self.assertEqual(full.exception.headers, {"X-LED-Dispatch": "not-started"})
            self.assertNotIn(second, gate._targets)
            await gate.issue(key=second, generation=generation, caller="peer-b")
            await gate.run(
                key=first,
                generation=generation,
                action=LedAction.clear,
                operation=AsyncMock(return_value={}),
            )
            await gate.issue(key=("system", "shelf", 3), generation=generation, caller="peer-a")
            self.assertNotIn(first, gate._targets)
            # An idle entry owned by another peer cannot shelter another grant.
            await gate.run(
                key=second,
                generation=generation,
                action=LedAction.clear,
                operation=AsyncMock(return_value={}),
            )
            with self.assertRaises(HTTPException) as transfer:
                await gate.issue(key=second, generation=UUID(int=2), caller="peer-a")
            self.assertEqual(transfer.exception.status_code, 503)
            await gate.issue(key=second, generation=UUID(int=2), caller="peer-b")

        asyncio.run(scenario())

    def test_led_gate_rejects_an_older_generation_after_a_newer_cycle(self) -> None:
        gate = app_routes._LedLeaseGenerationGate()
        key = ("system-generation", "enc-generation", 2)
        older = "11111111-1111-4111-8111-111111111111"
        newer = "22222222-2222-4222-8222-222222222222"
        operation = AsyncMock(return_value={})

        async def scenario() -> HTTPException:
            for generation in (older, newer):
                boot_epoch = await gate.issue(key=key, generation=UUID(generation))
                await gate.run(
                    key=key,
                    generation=UUID(generation),
                    boot_epoch=boot_epoch,
                    action=LedAction.identify,
                    operation=operation,
                )
                await gate.run(
                    key=key,
                    generation=UUID(generation),
                    boot_epoch=boot_epoch,
                    action=LedAction.clear,
                    operation=operation,
                )
            with self.assertRaises(HTTPException) as stale:
                await gate.run(
                    key=key,
                    generation=UUID(older),
                    boot_epoch=gate.boot_epoch,
                    action=LedAction.identify,
                    operation=operation,
                )
            return stale.exception

        stale = asyncio.run(scenario())

        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.headers, {"X-LED-Dispatch": "not-started"})
        self.assertEqual(operation.await_count, 4, "the older generation never reaches the LED backend")

    def test_led_gate_rejects_a_pre_restart_generation_after_restart(self) -> None:
        key = ("system-generation", "enc-generation", 2)
        generation = UUID("11111111-1111-4111-8111-111111111111")
        operation = AsyncMock(return_value={})

        async def scenario() -> HTTPException:
            before_restart = app_routes._LedLeaseGenerationGate()
            boot_epoch = await before_restart.issue(key=key, generation=generation)
            await before_restart.run(
                key=key,
                generation=generation,
                boot_epoch=boot_epoch,
                action=LedAction.identify,
                operation=operation,
            )
            await before_restart.run(
                key=key,
                generation=generation,
                boot_epoch=boot_epoch,
                action=LedAction.clear,
                operation=operation,
            )
            after_restart = app_routes._LedLeaseGenerationGate()
            with self.assertRaises(HTTPException) as stale:
                await after_restart.run(
                    key=key,
                    generation=generation,
                    boot_epoch=boot_epoch,
                    action=LedAction.identify,
                    operation=operation,
                )
            return stale.exception

        stale = asyncio.run(scenario())

        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.headers, {"X-LED-Dispatch": "not-started"})
        self.assertEqual(operation.await_count, 2, "a pre-restart identify never reaches the backend")

    def test_led_gate_evicts_idle_targets_without_reopening_retired_generations(self) -> None:
        with patch.object(app_routes._LedLeaseGenerationGate, "MAX_TARGETS", 2):
            gate = app_routes._LedLeaseGenerationGate()
            operation = AsyncMock(return_value={})
            generation = UUID("11111111-1111-4111-8111-111111111111")

            async def scenario() -> HTTPException:
                for slot in (1, 2):
                    await gate.issue(key=("system-generation", "enc-generation", slot), generation=generation)
                    await gate.run(
                        key=("system-generation", "enc-generation", slot),
                        generation=generation,
                        action=LedAction.clear,
                        operation=operation,
                    )
                await gate.run(
                    key=("system-generation", "enc-generation", 3),
                    generation=generation,
                    action=LedAction.clear,
                    operation=operation,
                )
                with self.assertRaises(HTTPException) as stale:
                    await gate.run(
                        key=("system-generation", "enc-generation", 1),
                        generation=generation,
                        boot_epoch=gate.boot_epoch,
                        action=LedAction.identify,
                        operation=operation,
                    )
                with self.assertRaises(HTTPException) as replay:
                    await gate.issue(key=("system-generation", "enc-generation", 1), generation=generation)
                self.assertEqual(replay.exception.status_code, 409)
                self.assertEqual(replay.exception.headers, {"X-LED-Dispatch": "not-started"})
                return stale.exception

            stale = asyncio.run(scenario())

        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.headers, {"X-LED-Dispatch": "not-started"})
        self.assertEqual(operation.await_count, 3)

    def test_led_gate_evicts_an_expired_unactivated_issue(self) -> None:
        first_key = ("system-generation", "enc-generation", 1)
        second_key = ("system-generation", "enc-generation", 2)
        generation = UUID("11111111-1111-4111-8111-111111111111")
        operation = AsyncMock(return_value={})
        with patch.object(app_routes._LedLeaseGenerationGate, "MAX_TARGETS", 1):
            gate = app_routes._LedLeaseGenerationGate()

            async def scenario() -> HTTPException:
                boot_epoch = await gate.issue(key=first_key, generation=generation)
                gate._targets[first_key]["current_expires"] = time.monotonic() - 1
                await gate.run(
                    key=second_key,
                    generation=generation,
                    action=LedAction.clear,
                    operation=operation,
                )
                with self.assertRaises(HTTPException) as stale:
                    await gate.run(
                        key=first_key,
                        generation=generation,
                        boot_epoch=boot_epoch,
                        action=LedAction.identify,
                        operation=operation,
                    )
                with self.assertRaises(HTTPException) as replay:
                    await gate.issue(key=first_key, generation=generation)
                self.assertEqual(replay.exception.status_code, 409)
                self.assertEqual(replay.exception.headers, {"X-LED-Dispatch": "not-started"})
                return stale.exception

            stale = asyncio.run(scenario())

        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.headers, {"X-LED-Dispatch": "not-started"})
        self.assertEqual(operation.await_count, 1)

    def test_led_gate_bounds_retired_generations_without_reopening_pruned_ones(self) -> None:
        key = ("system-generation", "enc-generation", 2)
        operation = AsyncMock(return_value={})
        generations = [UUID(f"00000000-0000-4000-8000-{number:012d}") for number in range(1, 4)]
        with patch.object(app_routes._LedLeaseGenerationGate, "MAX_RETIRED_PER_TARGET", 2):
            gate = app_routes._LedLeaseGenerationGate()

            async def scenario() -> HTTPException:
                for generation in generations:
                    boot_epoch = await gate.issue(key=key, generation=generation)
                    await gate.run(
                        key=key,
                        generation=generation,
                        boot_epoch=boot_epoch,
                        action=LedAction.clear,
                        operation=operation,
                    )
                self.assertLessEqual(len(gate._targets[key]["retired"]), 2)
                with self.assertRaises(HTTPException) as stale:
                    await gate.run(
                        key=key,
                        generation=generations[0],
                        boot_epoch=gate.boot_epoch,
                        action=LedAction.identify,
                        operation=operation,
                    )
                with self.assertRaises(HTTPException) as replay:
                    await gate.issue(key=key, generation=generations[0])
                self.assertEqual(replay.exception.status_code, 409)
                self.assertEqual(replay.exception.headers, {"X-LED-Dispatch": "not-started"})
                return stale.exception

            stale = asyncio.run(scenario())

        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.headers, {"X-LED-Dispatch": "not-started"})
        self.assertEqual(operation.await_count, 3)

    def test_led_refusal_logs_the_bay_and_reason(self) -> None:
        route = next(
            route
            for route in app_main.app.routes
            if getattr(route, "path", "") == "/api/slots/{slot}/led"
            and "POST" in (getattr(route, "methods", None) or set())
        )
        service = Mock()
        service.system.id = "system-a"
        service.system.truenas.platform = "core"
        service.set_slot_led = AsyncMock(side_effect=TrueNASAPIError("Synthetic refusal."))
        service.printed_bay.return_value = "03"
        registry = Mock()
        registry.get_service.return_value = service

        with (
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "ensure_slot_bounds"),
            patch.object(app_routes, "add_perf_metadata"),
            self.assertLogs(app_routes.logger, level="INFO") as logged,
            self.assertRaises(HTTPException) as raised,
        ):
            asyncio.run(
                route.endpoint(
                    request=Request({"type": "http"}),
                    slot=2,
                    payload=LedRequest(action=LedAction.identify),
                    system_id="system-a",
                    enclosure_id="enc-a",
                )
            )

        self.assertEqual(raised.exception.status_code, 400)
        self.assertIn("system-a", " ".join(logged.output))
        self.assertIn("bay 03", " ".join(logged.output))
        self.assertIn("Synthetic refusal.", " ".join(logged.output))
        service.schedule_led_snapshot_refresh.assert_not_called()

    def test_mapping_save_that_clears_identify_invalidates_the_source_bundle(self) -> None:
        route = next(
            route
            for route in app_main.app.routes
            if getattr(route, "path", "") == "/api/slots/{slot}/mapping"
            and "POST" in (getattr(route, "methods", None) or set())
        )
        service = Mock()
        service.system.id = "system-a"
        service.system.truenas.platform = "scale"
        service.save_mapping = AsyncMock(
            return_value=ManualMapping(
                system_id="system-a",
                enclosure_id="enc-a",
                slot=2,
                serial="SANITIZED",
            )
        )
        service.set_slot_led = AsyncMock(return_value={"identify_active": False, "confirmed": True})
        service.get_snapshot = AsyncMock(
            return_value=InventorySnapshot(slots=[], refresh_interval_seconds=30, selected_enclosure_id="enc-a::dell-md1280-drawer-top-42")
        )
        registry = Mock()
        registry.get_service.return_value = service

        with (
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "ensure_slot_bounds"),
            patch.object(app_routes, "add_perf_metadata"),
        ):
            asyncio.run(
                route.endpoint(
                    slot=2,
                    payload=MappingRequest(
                        expected_revision="a" * 64,
                        serial="SANITIZED",
                        clear_identify_after_save=True,
                    ),
                    system_id="system-a",
                    enclosure_id="enc-a::dell-md1280-drawer-top-42",
                )
            )

        service.invalidate_physical_enclosure_snapshot_cache.assert_called_once_with(
            reason="route.save_mapping",
            enclosure_id="enc-a",
            invalidate_source_bundle=True,
        )

    def test_stale_single_mapping_mutations_redact_exception_details(self) -> None:
        save_route = next(
            route
            for route in app_main.app.routes
            if getattr(route, "path", "") == "/api/slots/{slot}/mapping"
            and "POST" in (getattr(route, "methods", None) or set())
        )
        clear_route = next(
            route
            for route in app_main.app.routes
            if getattr(route, "path", "") == "/api/slots/{slot}/mapping"
            and "DELETE" in (getattr(route, "methods", None) or set())
        )
        payload = MappingRequest(
            expected_revision="a" * 64,
            serial="STALE",
            clear_identify_after_save=True,
        )
        cases = [
            (save_route, {"payload": payload}),
            (clear_route, {"expected_revision": "a" * 64}),
        ]

        for route, arguments in cases:
            with self.subTest(method=next(iter(route.methods))):
                service = Mock()
                service.system.id = "system-a"
                service.system.truenas.platform = "core"
                service.save_mapping = AsyncMock(
                    side_effect=with_private_exception_detail(
                        MappingRevisionConflict("c" * 64)
                    )
                )
                service.clear_mapping = AsyncMock(
                    side_effect=with_private_exception_detail(
                        MappingRevisionConflict("c" * 64)
                    )
                )
                service.set_slot_led = AsyncMock()
                service.get_snapshot = AsyncMock()
                registry = Mock()
                registry.get_service.return_value = service
                with (
                    patch.object(app_routes, "get_inventory_registry", return_value=registry),
                    patch.object(app_routes, "ensure_slot_bounds"),
                    patch.object(app_routes, "add_perf_metadata"),
                ):
                    response = asyncio.run(
                        route.endpoint(
                            slot=2,
                            **arguments,
                            system_id="system-a",
                            enclosure_id="enc-a",
                        )
                    )

                body = json.loads(response.body)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(body["error"], "mapping_revision_conflict")
                self.assertEqual(body["current_revision"], "c" * 64)
                self.assertEqual(
                    body["detail"],
                    "Mapping scope revision changed before this write.",
                )
                self.assertNotIn(PRIVATE_EXCEPTION_DETAIL, response.body.decode("utf-8"))
                service.set_slot_led.assert_not_awaited()
                service.invalidate_snapshot_cache.assert_not_called()
                service.get_snapshot.assert_not_awaited()

    def test_mapping_scope_conflicts_return_bounded_409(self) -> None:
        save_route = next(
            route
            for route in app_main.app.routes
            if getattr(route, "path", "") == "/api/slots/{slot}/mapping"
            and "POST" in (getattr(route, "methods", None) or set())
        )
        service = Mock()
        service.system.id = "synthetic-system-a"
        service.system.truenas.platform = "scale"
        service.save_mapping = AsyncMock(
            side_effect=with_private_exception_detail(MappingScopeConflict())
        )
        service.set_slot_led = AsyncMock()
        service.get_snapshot = AsyncMock()
        registry = Mock()
        registry.get_service.return_value = service

        with (
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "ensure_slot_bounds"),
            patch.object(app_routes, "add_perf_metadata"),
        ):
            response = asyncio.run(save_route.endpoint(
                slot=7,
                payload=MappingRequest(
                    expected_revision="a" * 64,
                    serial="SYNTHETIC",
                    clear_identify_after_save=False,
                ),
                system_id="synthetic-system-a",
                enclosure_id="synthetic-shelf-a::dell-md1280-drawer-top-42",
            ))

        body = json.loads(response.body)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(body, {
            "ok": False,
            "error": "mapping_scope_conflict",
            "detail": MappingScopeConflict.public_detail,
        })
        self.assertNotIn(PRIVATE_EXCEPTION_DETAIL, response.body.decode("utf-8"))
        service.set_slot_led.assert_not_awaited()
        service.get_snapshot.assert_not_awaited()

    def test_confirmed_mapping_import_applies_exact_preview_then_returns_snapshot(self) -> None:
        route = next(
            route
            for route in app_main.app.routes
            if getattr(route, "path", None) == "/api/mappings/import"
        )
        bundle = MappingBundle(mappings=[ManualMapping(slot=2, serial="SANITIZED-2")])
        payload = MappingImportConfirmation(
            bundle=bundle,
            expected_revision="a" * 64,
            import_digest="b" * 64,
            confirmed=True,
        )
        service = Mock()
        service.import_mapping_bundle = AsyncMock(
            return_value={
                "imported": 1,
                "previous_revision": "a" * 64,
                "revision": "c" * 64,
                "preview": {"additions": [{"enclosure_id": "enc-a", "slot": 2}]},
            }
        )
        service.get_snapshot = AsyncMock(
            return_value=InventorySnapshot(slots=[], refresh_interval_seconds=30, selected_enclosure_id="enc-a")
        )
        registry = Mock()
        registry.get_service.return_value = service

        with patch.object(app_routes, "get_inventory_registry", return_value=registry):
            response = asyncio.run(
                route.endpoint(payload=payload, system_id="system-a", enclosure_id="enc-a")
            )

        body = json.loads(response.body)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["imported"], 1)
        self.assertEqual(body["revision"], "c" * 64)
        service.import_mapping_bundle.assert_awaited_once_with(
            bundle,
            selected_enclosure_id="enc-a",
            expected_revision="a" * 64,
            import_digest="b" * 64,
            invalidate_snapshot=False,
        )
        service.invalidate_snapshot_cache.assert_called_once_with(reason="route.import_mappings")
        service.get_snapshot.assert_awaited_once_with(selected_enclosure_id="enc-a")

    def test_mapping_import_conflicts_return_current_version_without_mutation(self) -> None:
        route = next(
            route
            for route in app_main.app.routes
            if getattr(route, "path", None) == "/api/mappings/import"
        )
        payload = MappingImportConfirmation(
            bundle=MappingBundle(mappings=[]),
            expected_revision="a" * 64,
            import_digest="b" * 64,
            confirmed=True,
        )
        revision_error = with_private_exception_detail(
            MappingRevisionConflict("c" * 64)
        )
        digest_error = with_private_exception_detail(
            MappingImportDigestMismatch("c" * 64, "d" * 64)
        )
        cases = [
            (
                revision_error,
                {
                    "error": "mapping_revision_conflict",
                    "detail": "Mapping scope revision changed before this write.",
                    "current_revision": "c" * 64,
                },
            ),
            (
                digest_error,
                {
                    "error": "mapping_import_digest_mismatch",
                    "detail": "Mapping import digest does not match the confirmed preview.",
                    "current_revision": "c" * 64,
                    "current_import_digest": "d" * 64,
                },
            ),
        ]

        for error, expected in cases:
            with self.subTest(error=type(error).__name__):
                service = Mock()
                service.import_mapping_bundle = AsyncMock(side_effect=error)
                service.get_snapshot = AsyncMock()
                registry = Mock()
                registry.get_service.return_value = service
                with patch.object(app_routes, "get_inventory_registry", return_value=registry):
                    response = asyncio.run(
                        route.endpoint(payload=payload, system_id="system-a", enclosure_id="enc-a")
                    )

                body = json.loads(response.body)
                self.assertEqual(response.status_code, 409)
                for key, value in expected.items():
                    self.assertEqual(body[key], value)
                self.assertNotIn(PRIVATE_EXCEPTION_DETAIL, response.body.decode("utf-8"))
                service.invalidate_snapshot_cache.assert_not_called()
                service.get_snapshot.assert_not_awaited()

    def test_invalid_mapping_bundles_return_generic_422_without_mutation(self) -> None:
        routes = {
            getattr(route, "path", ""): route
            for route in app_main.app.routes
        }
        bundle = MappingBundle(
            mappings=[
                ManualMapping(slot=2, enclosure_id="source-a", serial="FIRST"),
                ManualMapping(slot=2, enclosure_id="source-b", serial="SECOND"),
            ]
        )
        confirmation = MappingImportConfirmation(
            bundle=bundle,
            expected_revision="a" * 64,
            import_digest="b" * 64,
            confirmed=True,
        )
        cases = [
            (routes["/api/mappings/import/preview"], {"payload": bundle}),
            (routes["/api/mappings/import"], {"payload": confirmation}),
        ]

        for route, arguments in cases:
            with self.subTest(path=route.path):
                service = Mock()
                service.preview_mapping_bundle = AsyncMock(
                    side_effect=ValueError(PRIVATE_EXCEPTION_DETAIL)
                )
                service.import_mapping_bundle = AsyncMock(
                    side_effect=ValueError(PRIVATE_EXCEPTION_DETAIL)
                )
                service.get_snapshot = AsyncMock()
                registry = Mock()
                registry.get_service.return_value = service
                with patch.object(app_routes, "get_inventory_registry", return_value=registry):
                    response = asyncio.run(
                        route.endpoint(
                            **arguments,
                            system_id="system-a",
                            enclosure_id="enc-a",
                        )
                    )

                self.assertEqual(response.status_code, 422)
                self.assertEqual(
                    json.loads(response.body)["detail"],
                    "Mapping bundle is invalid.",
                )
                self.assertNotIn(PRIVATE_EXCEPTION_DETAIL, response.body.decode("utf-8"))
                service.invalidate_snapshot_cache.assert_not_called()
                service.get_snapshot.assert_not_awaited()


class UnwritableDataDirectoryRouteTests(unittest.TestCase):
    """#429: a read-only data directory must not read as a generic 500."""

    def _mapping_routes(self) -> list:
        return [
            route
            for route in app_main.app.routes
            if getattr(route, "path", "") == "/api/slots/{slot}/mapping"
        ]

    def test_mapping_save_and_clear_answer_503_with_plain_words(self) -> None:
        payload = MappingRequest(
            expected_revision="a" * 64,
            serial="SANITIZED",
            clear_identify_after_save=False,
        )
        for route in self._mapping_routes():
            method = next(iter(route.methods))
            with self.subTest(method=method):
                error = with_private_exception_detail(
                    MappingStorageUnwritable(Path("/app/data"))
                )
                service = Mock()
                service.system.id = "system-a"
                service.system.truenas.platform = "core"
                service.save_mapping = AsyncMock(side_effect=error)
                service.clear_mapping = AsyncMock(side_effect=error)
                service.set_slot_led = AsyncMock()
                service.get_snapshot = AsyncMock()
                registry = Mock()
                registry.get_service.return_value = service
                arguments = (
                    {"payload": payload}
                    if method == "POST"
                    else {"expected_revision": "a" * 64}
                )

                with (
                    patch.object(app_routes, "get_inventory_registry", return_value=registry),
                    patch.object(app_routes, "ensure_slot_bounds"),
                    patch.object(app_routes, "add_perf_metadata"),
                ):
                    response = asyncio.run(
                        route.endpoint(
                            slot=2,
                            **arguments,
                            system_id="system-a",
                            enclosure_id="enc-a",
                        )
                    )

                self.assertEqual(response.status_code, 503)
                body = json.loads(response.body)
                self.assertEqual(body["error"], "data_directory_unwritable")
                self.assertEqual(
                    body["detail"],
                    "Could not save: the data folder is not writable by the app. "
                    "See Troubleshooting.",
                )
                self.assertNotIn(PRIVATE_EXCEPTION_DETAIL, response.body.decode("utf-8"))
                service.get_snapshot.assert_not_awaited()

    def test_real_store_capacity_failures_reach_both_save_routes_with_private_safe_503(self) -> None:
        from app.models.domain import SasFabricAlias
        from app.services.sas_fabric_alias_store import SasFabricAliasStore

        for kind in ("mapping", "alias"):
            stages = ("_create_temp_file", "_write_temp_file", "_replace_temp_file") if kind == "mapping" else ("open", "replace")
            for stage in stages:
                for number in (errno.ENOSPC, errno.EDQUOT):
                    with self.subTest(kind=kind, stage=stage, errno=number), tempfile.TemporaryDirectory() as raw:
                        path = Path(raw) / f"{kind}.json"
                        error = OSError(number, PRIVATE_EXCEPTION_DETAIL)
                        if kind == "mapping":
                            store = MappingStore(path)
                            store._commit_v2({})
                            fault = patch.object(store, stage, side_effect=error)

                            async def save(*args, **kwargs):
                                store._commit_v2({})
                        else:
                            store = SasFabricAliasStore(path)
                            store._write({})
                            original = getattr(Path, stage)

                            def fail_temp(target, *args, **kwargs):
                                if target.name.startswith(f"{path.name}.") and target.name.endswith(".tmp"):
                                    raise error
                                return original(target, *args, **kwargs)

                            fault = patch.object(Path, stage, fail_temp)

                            async def save(*args, **kwargs):
                                store.save_alias(SasFabricAlias(
                                    object_id="enclosure-1", object_kind="enclosure", label="Shelf A",
                                ))
                        before = path.read_bytes()
                        service = Mock()
                        service.system.id = "system-a"
                        service.system.truenas.platform = "core"
                        service.save_mapping = AsyncMock(side_effect=save)
                        service.save_sas_fabric_alias_async = AsyncMock(side_effect=save)
                        registry = Mock()
                        registry.get_service.return_value = service
                        registry.has_system.return_value = True
                        route_path = "/api/slots/{slot}/mapping" if kind == "mapping" else "/api/sas-fabric/aliases"
                        route = next(r for r in app_main.app.routes
                                     if getattr(r, "path", "") == route_path
                                     and "POST" in (getattr(r, "methods", None) or set()))
                        arguments = {"slot": 2, "payload": MappingRequest(
                            expected_revision="a" * 64, serial="SANITIZED", clear_identify_after_save=False,
                        )} if kind == "mapping" else {"payload": SasFabricAliasRequest(
                            object_id="enclosure-1", object_kind="enclosure", label="Shelf A",
                        )}
                        with (
                            fault,
                            patch.object(app_routes, "get_inventory_registry", return_value=registry),
                            patch.object(app_routes, "ensure_slot_bounds"),
                            patch.object(app_routes, "add_perf_metadata"),
                            self.assertLogs("app.routes", level="ERROR") as logs,
                        ):
                            response = asyncio.run(route.endpoint(
                                **arguments, system_id="system-a", enclosure_id="enc-a",
                            ))
                        self.assertEqual(response.status_code, 503)
                        self.assertEqual(json.loads(response.body), {
                            "ok": False, "error": "data_directory_capacity_exhausted",
                            "detail": "Could not save: the data folder has insufficient capacity. See Troubleshooting.",
                        })
                        self.assertNotIn(raw, response.body.decode())
                        self.assertNotIn(PRIVATE_EXCEPTION_DETAIL, response.body.decode())
                        self.assertIn(raw, logs.output[0])
                        self.assertIn("free space or inodes", logs.output[0])
                        self.assertNotIn("chown", logs.output[0])
                        self.assertNotIn("restart the history", logs.output[0])
                        self.assertEqual(path.read_bytes(), before)
                        if kind == "mapping":
                            self.assertEqual(list(path.parent.glob("*.tmp")), [])
                        service.get_snapshot.assert_not_called()

    def test_the_alias_save_route_answers_503_too(self) -> None:
        route = next(
            route
            for route in app_main.app.routes
            if getattr(route, "path", "") == "/api/sas-fabric/aliases"
            and "POST" in (getattr(route, "methods", None) or set())
        )
        service = Mock()
        service.system.id = "system-a"
        service.system.truenas.platform = "core"
        service.save_sas_fabric_alias_async = AsyncMock(
            side_effect=SasFabricAliasStorageUnwritable(Path("/app/data"))
        )
        registry = Mock()
        registry.get_service.return_value = service
        registry.has_system.return_value = True

        with (
            patch.object(app_routes, "get_inventory_registry", return_value=registry),
            patch.object(app_routes, "add_perf_metadata"),
        ):
            response = asyncio.run(
                route.endpoint(
                    payload=SasFabricAliasRequest(
                        object_id="enclosure-1",
                        object_kind="enclosure",
                        label="Shelf A",
                    ),
                    system_id="system-a",
                    enclosure_id="enc-a",
                )
            )

        self.assertEqual(response.status_code, 503)
        body = json.loads(response.body)
        self.assertEqual(body["error"], "data_directory_unwritable")
        self.assertEqual(
            body["detail"],
            "Could not save: the data folder is not writable by the app. See Troubleshooting.",
        )


class HttpCompressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_wire_encoding_respects_q_values_and_partial_responses(self) -> None:
        from starlette.responses import Response
        from app.http_compression import SmartGZipMiddleware

        body = b"x" * 1024
        for status, headers, accept, encoded in (
            (200, {}, b"gzip;q=0.5", True),
            (200, {}, b"*;q=0.5", True),
            (200, {}, b"*;q=1, gzip;q=0", False),
            (206, {}, b"gzip", False),
            (200, {"Content-Range": "bytes 0-1023/2048"}, b"gzip", False),
        ):
            with self.subTest(status=status, headers=headers, accept=accept):
                source = Response(body, status_code=status, headers=headers)
                original_headers = dict(source.raw_headers)
                scope = {"type": "http", "headers": [(b"accept-encoding", accept)]}
                send = AsyncMock()
                await SmartGZipMiddleware(source)(scope, AsyncMock(), send)
                start, data = (c.args[0] for c in send.await_args_list)
                wire_headers, wire_body = dict(start["headers"]), data["body"]
                self.assertEqual(start["status"], status)
                if encoded:
                    self.assertEqual(wire_headers[b"content-encoding"], b"gzip")
                    self.assertEqual(int(wire_headers[b"content-length"]), len(wire_body))
                    self.assertEqual(gzip.decompress(wire_body), body)
                else:
                    self.assertEqual((wire_headers, wire_body), (original_headers, body))

    async def test_unknown_length_stream_forwards_first_chunk_before_producer_finishes(self) -> None:
        from starlette.responses import StreamingResponse
        from app.http_compression import SmartGZipMiddleware

        first = b"a" * 1024
        send = AsyncMock()

        async def chunks():
            yield first
            self.assertEqual(send.await_count, 2, "headers and first chunk must already be on the wire")
            yield b"end"

        scope = {"type": "http", "asgi": {"spec_version": "2.4"}, "headers": [(b"accept-encoding", b"gzip")]}
        await SmartGZipMiddleware(StreamingResponse(chunks()))(scope, AsyncMock(), send)
        start, *chunks_sent = (c.args[0] for c in send.await_args_list)
        self.assertNotIn(b"content-encoding", dict(start["headers"]))
        self.assertEqual([(c["body"], c["more_body"]) for c in chunks_sent], [(first, True), (b"end", True), (b"", False)])

    async def test_cancelled_gzip_keeps_budget_until_worker_exits(self) -> None:
        from starlette.responses import Response
        from app import http_compression

        body = b"x" * (256 * 1024)
        source = Response(body, headers={"Vary": "Origin"})
        headers = list(source.raw_headers)
        app = http_compression.SmartGZipMiddleware(source)
        scope = {"type": "http", "path": "/example", "headers": [(b"accept-encoding", b"gzip")]}
        entered = asyncio.get_running_loop().create_future()
        release = asyncio.Event()

        async def failing_worker(*args, **kwargs):
            if not entered.done():
                entered.set_result(asyncio.current_task())
                await release.wait()
            raise RuntimeError("gzip failed")

        # Leave exactly one worker-sized slot under the real 64 MiB cap.
        occupied = 64 * 1024 * 1024 - len(body)
        with (
            patch.object(http_compression, "_offload_bytes_in_use", occupied),
            patch.object(asyncio, "to_thread", failing_worker),
        ):
            caller = asyncio.create_task(http_compression.compress_body(body, 5))
            worker = await asyncio.wait_for(entered, 5)
            try:
                caller.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await caller
                send = AsyncMock()
                await app(scope, AsyncMock(), send)
                start, data = send.await_args_list
                self.assertEqual(start.args[0]["headers"], headers)
                self.assertEqual(data.args[0]["body"], body)
            finally:
                release.set()
                await asyncio.wait((worker,))
            self.assertEqual(http_compression._offload_bytes_in_use, occupied)
            self.assertIsNone(await http_compression.compress_body(body + b"x", 5))
            with self.assertRaisesRegex(RuntimeError, "gzip failed"):
                await http_compression.compress_body(body, 5)
            self.assertEqual(http_compression._offload_bytes_in_use, occupied)


class InventoryResponseCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_snapshot_http_cache_invalidates_on_in_place_warnings_mutation(self) -> None:
        from pydantic import BaseModel
        from starlette.requests import Request
        from app.snapshot_http_cache import cached_inventory_response

        class FakeSnap(BaseModel):
            warnings: list[str]
            name: str = "s1"

        def make_request(if_none_match: str | None = None) -> Request:
            headers = [(b"if-none-match", if_none_match.encode())] if if_none_match else []
            return Request({"type": "http", "method": "GET", "path": "/api/inventory", "headers": headers})

        snap = FakeSnap(warnings=["initial"])

        async def response(etag: str | None = None):
            return await cached_inventory_response(
                make_request(etag), snap, retention=None, runtime_warnings=[], write_policy={}, app_version="1.0"
            )

        first = await response()
        etag1 = first.headers["etag"]
        self.assertEqual(json.loads(bytes(first.body))["warnings"], ["initial"])
        with patch("app.snapshot_http_cache.utcnow", return_value=datetime(2026, 1, 2, tzinfo=timezone.utc)):
            unchanged = await response(etag1)
        self.assertEqual(unchanged.status_code, 304)
        self.assertEqual(unchanged.headers["x-server-time"], "2026-01-02T00:00:00+00:00")
        self.assertNotEqual(first.headers["x-server-time"], unchanged.headers["x-server-time"])

        snap.warnings.append("opening-order fallback")
        mutated = await response(etag1)
        self.assertEqual(mutated.status_code, 200)
        self.assertNotEqual(mutated.headers["etag"], etag1)
        self.assertEqual(json.loads(bytes(mutated.body))["warnings"], ["initial", "opening-order fallback"])


if __name__ == "__main__":
    unittest.main()
