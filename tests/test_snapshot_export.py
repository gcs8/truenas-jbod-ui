from __future__ import annotations

import asyncio
import base64
import json
import re
import tempfile
import threading
import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic import ValidationError
from starlette.datastructures import URLPath
from starlette.requests import Request

import app.services.snapshot_export as snapshot_export
from app.config import BMCConfig, HANodeConfig, HistoryConfig, SSHConfig, Settings, SystemConfig, TrueNASConfig, get_settings
from app.route_support import _filter_storage_view_runtime, templates
from app.models.domain import (
    EnclosureOption,
    EnclosureProfileView,
    InventorySnapshot,
    InventorySummary,
    SnapshotExportRequest,
    SlotState,
    SlotView,
    SourceStatus,
    StorageViewBindingRequest,
    StorageViewRuntimePayload,
    StorageViewRuntimeSlot,
    StorageViewRuntimeView,
    SystemOption,
)
from app.services.history_backend import (
    HISTORY_BACKEND_FAILURE_DETAIL,
    HistoryBackendClient,
    HistoryBackendResponseError,
    HistoryBackendUnavailableError,
)
from app.services.snapshot_export import (
    EXPORT_HISTORY_CACHE,
    EXPORT_RENDER_CACHE,
    EXPORT_ZIP_CACHE,
    SnapshotExportService,
    SnapshotRedactor,
    collect_configured_hostnames,
)
from history_service import main as history_main
from history_service.store import HistoryStore
from tests import test_history_bulk_bounds
from tests import wait_bounds
from history_service.operation_bounds import (
    MAX_EVENT_ROWS,
    MAX_REQUEST_BYTES,
    MAX_RETURNED_ROWS,
    MAX_SCOPES,
    MAX_TARGETS,
    build_history_read_plan,
)


class FakeHistoryBackend:
    configured = True

    async def get_slot_history(
        self,
        slot: int,
        system_id: str | None,
        enclosure_id: str | None,
    ) -> dict[str, object]:
        base_time = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        samples = [
            {"observed_at": (base_time - timedelta(minutes=10)).isoformat(), "value": 36},
            {"observed_at": (base_time - timedelta(minutes=5)).isoformat(), "value": 37},
        ]
        return {
            "configured": True,
            "available": True,
            "detail": None,
            "slot": slot,
            "system_id": system_id,
            "enclosure_id": enclosure_id,
            "metrics": {
                "temperature_c": samples,
                "bytes_read": [],
                "bytes_written": [],
                "annualized_bytes_read": [],
                "annualized_bytes_written": [],
                "power_on_hours": [],
            },
            "events": [],
            "sample_counts": {
                "temperature_c": 2,
                "bytes_read": 0,
                "bytes_written": 0,
                "annualized_bytes_read": 0,
                "annualized_bytes_written": 0,
                "power_on_hours": 0,
            },
            "latest_values": {
                "temperature_c": 37,
                "bytes_read": None,
                "bytes_written": None,
                "annualized_bytes_read": None,
                "annualized_bytes_written": None,
                "power_on_hours": None,
            },
        }

    async def get_scope_history(
        self,
        *,
        system_id: str | None,
        enclosure_id: str | None,
        slots: list[int],
        window_hours: int | None = None,
    ) -> dict[int, dict[str, object]]:
        return {
            slot: await self.get_slot_history(slot, system_id, enclosure_id)
            for slot in slots
        }


class CountingHistoryBackend(FakeHistoryBackend):
    def __init__(self) -> None:
        self.status_calls = 0
        self.scope_history_calls = 0
        self.last_window_hours: int | None = None

    async def get_status(self) -> dict[str, object]:
        self.status_calls += 1
        return {
            "configured": True,
            "available": True,
            "detail": None,
            "counts": {},
            "collector": {},
            "scopes": [],
        }

    async def get_scope_history(
        self,
        *,
        system_id: str | None,
        enclosure_id: str | None,
        slots: list[int],
        window_hours: int | None = None,
    ) -> dict[int, dict[str, object]]:
        self.scope_history_calls += 1
        self.last_window_hours = window_hours
        return await super().get_scope_history(
            system_id=system_id,
            enclosure_id=enclosure_id,
            slots=slots,
            window_hours=window_hours,
        )


class DenseHistoryBackend:
    configured = True

    async def get_slot_history(
        self,
        slot: int,
        system_id: str | None,
        enclosure_id: str | None,
    ) -> dict[str, object]:
        base_read = 1_000_000_000_000
        base_write = 250_000_000_000
        base_time = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        samples = []
        for index in range(288):
            observed_at = (base_time - timedelta(minutes=(287 - index) * 5)).isoformat()
            samples.append(
                {
                    "observed_at": observed_at,
                    "value": 30 + (index % 7),
                }
            )

        bytes_read_samples = [
            {
                "observed_at": sample["observed_at"],
                "value": base_read + (idx * 10_000_000),
            }
            for idx, sample in enumerate(samples)
        ]
        bytes_written_samples = [
            {
                "observed_at": sample["observed_at"],
                "value": base_write + (idx * 5_000_000),
            }
            for idx, sample in enumerate(samples)
        ]
        annualized_samples = [
            {
                "observed_at": sample["observed_at"],
                "value": 8_000_000_000_000 + (idx * 1_000_000),
            }
            for idx, sample in enumerate(samples)
        ]
        annualized_read_samples = [
            {
                "observed_at": sample["observed_at"],
                "value": 12_000_000_000_000 + (idx * 1_000_000),
            }
            for idx, sample in enumerate(samples)
        ]
        power_on_samples = [
            {
                "observed_at": sample["observed_at"],
                "value": 30_000 + (idx // 12),
            }
            for idx, sample in enumerate(samples)
        ]
        events = [
            {
                "observed_at": sample["observed_at"],
                "event_type": "Slot State Change",
                "summary": f"Change {idx}",
            }
            for idx, sample in enumerate(samples[:80])
        ]
        return {
            "configured": True,
            "available": True,
            "detail": None,
            "slot": slot,
            "system_id": system_id,
            "enclosure_id": enclosure_id,
            "metrics": {
                "temperature_c": samples,
                "bytes_read": bytes_read_samples,
                "bytes_written": bytes_written_samples,
                "annualized_bytes_read": annualized_read_samples,
                "annualized_bytes_written": annualized_samples,
                "power_on_hours": power_on_samples,
            },
            "events": events,
            "sample_counts": {
                "temperature_c": len(samples),
                "bytes_read": len(bytes_read_samples),
                "bytes_written": len(bytes_written_samples),
                "annualized_bytes_read": len(annualized_read_samples),
                "annualized_bytes_written": len(annualized_samples),
                "power_on_hours": len(power_on_samples),
            },
            "latest_values": {
                "temperature_c": samples[-1]["value"],
                "bytes_read": bytes_read_samples[-1]["value"],
                "bytes_written": bytes_written_samples[-1]["value"],
                "annualized_bytes_read": annualized_read_samples[-1]["value"],
                "annualized_bytes_written": annualized_samples[-1]["value"],
                "power_on_hours": power_on_samples[-1]["value"],
            },
        }

    async def get_scope_history(
        self,
        *,
        system_id: str | None,
        enclosure_id: str | None,
        slots: list[int],
        window_hours: int | None = None,
    ) -> dict[int, dict[str, object]]:
        return {
            slot: await self.get_slot_history(slot, system_id, enclosure_id)
            for slot in slots
        }


class UnavailableHistoryBackend:
    configured = True

    async def get_status(self) -> dict[str, object]:
        return {
            "configured": True,
            "available": False,
            "detail": "History backend request failed: connection refused",
            "counts": {},
            "collector": {},
            "scopes": [],
        }

    async def get_slot_history(
        self,
        slot: int,
        system_id: str | None,
        enclosure_id: str | None,
    ) -> dict[str, object]:
        return {
            "configured": True,
            "available": False,
            "detail": "History backend request failed: connection refused",
            "slot": slot,
            "system_id": system_id,
            "enclosure_id": enclosure_id,
            "metrics": {},
            "events": [],
            "sample_counts": {},
            "latest_values": {},
        }

    async def get_scope_history(
        self,
        *,
        system_id: str | None,
        enclosure_id: str | None,
        slots: list[int],
        window_hours: int | None = None,
    ) -> dict[int, dict[str, object]]:
        return {
            slot: await self.get_slot_history(slot, system_id, enclosure_id)
            for slot in slots
        }


class StatusUnavailableHistoryBackend:
    configured = True

    async def get_status(self) -> dict[str, object]:
        return {
            "configured": True,
            "available": False,
            "detail": "History backend request failed: connection refused",
            "counts": {},
            "collector": {},
            "scopes": [],
        }

    async def get_slot_history(
        self,
        slot: int,
        system_id: str | None,
        enclosure_id: str | None,
    ) -> dict[str, object]:
        raise AssertionError("Per-slot history fetch should be skipped when status is unavailable")

    async def get_scope_history(
        self,
        *,
        system_id: str | None,
        enclosure_id: str | None,
        slots: list[int],
        window_hours: int | None = None,
    ) -> dict[int, dict[str, object]]:
        raise AssertionError("Scope history fetch should be skipped when status is unavailable")


def build_smart_summary_cache() -> dict[str, dict[str, object]]:
    return {
        "0": {
            "available": True,
            "power_on_hours": 33105,
            "power_on_days": 1379,
            "logical_block_size": 512,
            "physical_block_size": 4096,
            "rotation_rate_rpm": 7200,
            "form_factor": "3.5 inches",
            "read_cache_enabled": True,
            "writeback_cache_enabled": True,
            "transport_protocol": "SCSI",
            "logical_unit_id": "5000c500c2a7f220",
            "sas_address": "5000c500c2a7f220",
            "attached_sas_address": "500304801f5a00bf",
            "negotiated_link_rate": "12 Gbps",
        }
    }


def build_storage_view_runtime() -> StorageViewRuntimePayload:
    return StorageViewRuntimePayload(
        system_id="archive-core",
        system_label="Archive CORE",
        views=[
            StorageViewRuntimeView(
                id="boot-doms",
                label="Boot SATADOMs",
                kind="boot_devices",
                template_id="boot-devices-2",
                template_label="Boot Devices",
                slot_layout=[[0, 1]],
                source="inventory_binding",
                backing_enclosure_id="front",
                backing_enclosure_label="Front Shelf",
                matched_count=1,
                slot_count=2,
                slots=[
                    StorageViewRuntimeSlot(
                        slot_index=0,
                        slot_label="Boot A",
                        target_system_id="archive-core",
                        target_system_label="Archive CORE",
                        occupied=True,
                        state="matched",
                        source="inventory_candidate",
                        match_reasons=["serial"],
                        placement_key="boot bay a",
                        assignment_rank=1,
                        device_name="ada0",
                        smart_device_names=["/dev/ada0"],
                        serial="SATADOM123456",
                        pool_name="freenas-boot",
                        model="SATADOM",
                        size_human="64 GB",
                        gptid="gptid/boot-a",
                        persistent_id_label="GPTID",
                        temperature_c=41,
                    ),
                    StorageViewRuntimeSlot(
                        slot_index=1,
                        slot_label="Boot B",
                        occupied=False,
                        state="empty",
                        source="placeholder",
                        assignment_rank=2,
                    ),
                ],
            )
        ],
    )


def build_storage_view_smart_summary_cache() -> dict[str, dict[str, dict[str, object]]]:
    return {
        "boot-doms": {
            "0": {
                "available": True,
                "temperature_c": 41,
                "power_on_hours": 12800,
                "logical_unit_id": "5000c500boot1234",
                "sas_address": "5000c500boot1235",
                "bytes_read": 8_000_000_000_000,
                "bytes_written": 2_000_000_000_000,
                "annualized_bytes_read": 600_000_000_000,
                "annualized_bytes_written": 150_000_000_000,
            }
        }
    }


def build_snapshot() -> InventorySnapshot:
    return InventorySnapshot(
        slots=[
            SlotView(
                slot=0,
                slot_label="00",
                row_index=0,
                column_index=0,
                enclosure_id="front",
                enclosure_label="Front Shelf",
                present=True,
                state=SlotState.healthy,
                device_name="da0",
                serial="ABC123456",
                model="Disk Model",
                size_human="1 TB",
                pool_name="tank",
                vdev_name="raidz2-0",
                health="ONLINE",
            )
        ],
        layout_rows=[[0]],
        layout_slot_count=1,
        layout_columns=1,
        refresh_interval_seconds=30,
        selected_system_id="archive-core",
        selected_system_label="Archive CORE",
        selected_enclosure_id="front",
        selected_enclosure_label="Front Shelf",
        systems=[SystemOption(id="archive-core", label="Archive CORE", platform="core")],
        enclosures=[EnclosureOption(id="front", label="Front Shelf", rows=1, columns=1, slot_count=1, slot_layout=[[0]])],
        sources={
            "api": SourceStatus(enabled=True, ok=True, message="API healthy on Archive CORE"),
            "ssh": SourceStatus(enabled=False, ok=True, message="SSH disabled for 192.168.1.174"),
        },
        summary=InventorySummary(
            disk_count=1,
            pool_count=1,
            enclosure_count=1,
            mapped_slot_count=1,
            manual_mapping_count=0,
            ssh_slot_hint_count=0,
        ),
        warnings=["SSH timed out for 192.168.1.174 on Archive CORE."],
    )


def build_snapshot_with_rear_option() -> InventorySnapshot:
    snapshot = build_snapshot().model_copy(deep=True)
    snapshot.enclosures = [
        EnclosureOption(id="front", label="Front Shelf", rows=1, columns=1, slot_count=1, slot_layout=[[0]]),
        EnclosureOption(id="rear", label="Rear Shelf", rows=1, columns=1, slot_count=1, slot_layout=[[0]]),
    ]
    snapshot.summary.enclosure_count = 2
    return snapshot


def build_rear_snapshot() -> InventorySnapshot:
    return InventorySnapshot(
        slots=[
            SlotView(
                slot=0,
                slot_label="00",
                row_index=0,
                column_index=0,
                enclosure_id="rear",
                enclosure_label="Rear Shelf",
                present=True,
                state=SlotState.healthy,
                device_name="da24",
                serial="REAR123456",
                model="Rear Disk Model",
                size_human="2 TB",
                pool_name="rear-tank",
                vdev_name="mirror-1",
                health="ONLINE",
            )
        ],
        layout_rows=[[0]],
        layout_slot_count=1,
        layout_columns=1,
        refresh_interval_seconds=30,
        selected_system_id="archive-core",
        selected_system_label="Archive CORE",
        selected_enclosure_id="rear",
        selected_enclosure_label="Rear Shelf",
        systems=[SystemOption(id="archive-core", label="Archive CORE", platform="core")],
        enclosures=[
            EnclosureOption(id="front", label="Front Shelf", rows=1, columns=1, slot_count=1, slot_layout=[[0]]),
            EnclosureOption(id="rear", label="Rear Shelf", rows=1, columns=1, slot_count=1, slot_layout=[[0]]),
        ],
        sources={
            "api": SourceStatus(enabled=True, ok=True, message="API healthy on Archive CORE"),
            "ssh": SourceStatus(enabled=False, ok=True, message="SSH disabled for 192.168.1.175"),
        },
        summary=InventorySummary(
            disk_count=1,
            pool_count=1,
            enclosure_count=2,
            mapped_slot_count=1,
            manual_mapping_count=0,
            ssh_slot_hint_count=0,
        ),
        warnings=["SSH timed out for 192.168.1.175 on Archive CORE rear shelf."],
    )


def build_rear_smart_summary_cache() -> dict[str, dict[str, object]]:
    return {
        "0": {
            "available": True,
            "temperature_c": 34,
            "power_on_hours": 21000,
            "logical_unit_id": "5000c500rear1224",
            "sas_address": "5000c500rear1225",
            "bytes_read": 4_000_000_000_000,
            "bytes_written": 1_000_000_000_000,
            "annualized_bytes_read": 300_000_000_000,
            "annualized_bytes_written": 90_000_000_000,
        }
    }


def build_request() -> Request:
    request = Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 80),
            "root_path": "",
            "app": None,
        }
    )
    request.scope["app"] = type(
        "FakeApp",
        (),
        {"url_path_for": lambda _, name, **params: URLPath(f"/static/{params['path']}")},
    )()
    return request


class SnapshotExportServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        EXPORT_HISTORY_CACHE.clear()
        EXPORT_RENDER_CACHE.clear()
        EXPORT_ZIP_CACHE.clear()

    @staticmethod
    def cache_settings(*, max_bytes: int, max_entries: int = 8, ttl_seconds: int = 60) -> Settings:
        settings = Settings()
        object.__setattr__(settings.app, "export_cache_max_bytes", max_bytes)
        settings.app.export_cache_max_entries = max_entries
        settings.app.export_cache_ttl_seconds = ttl_seconds
        return settings

    def test_export_cache_default_has_a_shared_byte_budget(self) -> None:
        self.assertEqual(Settings().app.export_cache_max_bytes, 32 * 1024 * 1024)

    def test_filtered_runtime_drops_excluded_view_order_and_default_ids(self) -> None:
        runtime = StorageViewRuntimePayload(
            system_id="synthetic",
            view_order=["view:private-view", "enclosure:front", "view:exported-view"],
            default_selection="view:private-view",
            views=[
                StorageViewRuntimeView(
                    id=view_id,
                    label=view_id,
                    kind="manual",
                    template_id="manual-4",
                )
                for view_id in ("private-view", "exported-view")
            ],
        )

        filtered = _filter_storage_view_runtime(runtime, ["exported-view"])

        self.assertEqual([view.id for view in filtered.views], ["exported-view"])
        self.assertEqual(filtered.view_order, ["enclosure:front", "view:exported-view"])
        self.assertIsNone(filtered.default_selection)

    def test_export_cache_shared_byte_budget_accepts_environment_override(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(
            "os.environ",
            {
                "APP_CONFIG_PATH": str(Path(temp_dir) / "config.yaml"),
                "APP_EXPORT_CACHE_MAX_BYTES": "12345",
            },
            clear=False,
        ):
            get_settings.cache_clear()
            try:
                settings = get_settings()
            finally:
                get_settings.cache_clear()

        self.assertEqual(settings.app.export_cache_max_bytes, 12345)

    def test_export_cache_global_lru_evicts_the_oldest_accessed_payload(self) -> None:
        exporter = SnapshotExportService(
            self.cache_settings(max_bytes=10),
            FakeHistoryBackend(),
            templates,
        )

        self.assertTrue(exporter._store_cached_value(EXPORT_HISTORY_CACHE, "history", b"1111"))
        self.assertTrue(exporter._store_cached_value(EXPORT_RENDER_CACHE, "render", b"2222"))
        self.assertEqual(exporter._get_cached_value(EXPORT_HISTORY_CACHE, "history"), b"1111")
        self.assertTrue(exporter._store_cached_value(EXPORT_ZIP_CACHE, "zip", b"3333"))

        self.assertIn("history", EXPORT_HISTORY_CACHE)
        self.assertNotIn("render", EXPORT_RENDER_CACHE)
        self.assertIn("zip", EXPORT_ZIP_CACHE)
        self.assertEqual(exporter._cache_total_size_bytes(), 8)
        self.assertEqual(EXPORT_HISTORY_CACHE["history"].size_bytes, 4)
        self.assertEqual(EXPORT_ZIP_CACHE["zip"].size_bytes, 4)

    def test_export_cache_entry_limit_remains_per_cache(self) -> None:
        exporter = SnapshotExportService(
            self.cache_settings(max_bytes=100, max_entries=2),
            FakeHistoryBackend(),
            templates,
        )

        exporter._store_cached_value(EXPORT_HISTORY_CACHE, "one", b"1")
        exporter._store_cached_value(EXPORT_HISTORY_CACHE, "two", b"22")
        exporter._store_cached_value(EXPORT_HISTORY_CACHE, "three", b"333")

        self.assertEqual(list(EXPORT_HISTORY_CACHE), ["two", "three"])
        self.assertEqual(exporter._cache_total_size_bytes(), 5)

    def test_export_cache_ttl_eviction_releases_accounted_bytes(self) -> None:
        exporter = SnapshotExportService(
            self.cache_settings(max_bytes=100, ttl_seconds=5),
            FakeHistoryBackend(),
            templates,
        )
        with patch("app.services.snapshot_export.time.monotonic", return_value=100.0):
            exporter._store_cached_value(EXPORT_HISTORY_CACHE, "history", b"12345")

        with patch("app.services.snapshot_export.time.monotonic", return_value=106.0):
            self.assertIsNone(exporter._get_cached_value(EXPORT_HISTORY_CACHE, "history"))

        self.assertEqual(exporter._cache_total_size_bytes(), 0)

    def test_oversized_export_cache_entry_is_returned_but_not_retained(self) -> None:
        exporter = SnapshotExportService(
            self.cache_settings(max_bytes=5),
            FakeHistoryBackend(),
            templates,
        )
        self.assertTrue(exporter._store_cached_value(EXPORT_HISTORY_CACHE, "existing", b"12"))

        self.assertFalse(exporter._store_cached_value(EXPORT_ZIP_CACHE, "oversized", b"123456"))

        self.assertEqual(EXPORT_HISTORY_CACHE["existing"].value, b"12")
        self.assertNotIn("oversized", EXPORT_ZIP_CACHE)
        self.assertEqual(exporter._cache_total_size_bytes(), 2)

    async def test_non_identify_state_survives_plain_and_redacted_offline_export(self) -> None:
        for base in ("unknown", "unmapped", "empty", "fault", "healthy"):
            for redact in (False, True):
                with self.subTest(base=base, redact=redact):
                    snapshot = build_snapshot()
                    snapshot.slots[0].state = SlotState.identify
                    snapshot.slots[0].identify_active = True
                    snapshot.slots[0].non_identify_state = base
                    exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)
                    rendered = await exporter.build_enclosure_snapshot_html(
                        request=build_request(), snapshot=snapshot, smart_summary_cache={},
                        selected_slot=0, history_window_hours=24, io_chart_mode="total",
                        redact_sensitive=redact,
                    )
                    self.assertIn(f'"non_identify_state": "{base}"', rendered.html)
                    self.assertEqual(snapshot.slots[0].non_identify_state, base)

    async def test_service_builds_self_contained_html_snapshot(self) -> None:
        snapshot = build_snapshot()
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)
        request = build_request()

        rendered = await exporter.build_enclosure_snapshot_html(
            request=request,
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
        )

        self.assertGreater(rendered.size_bytes, 0)
        self.assertTrue(rendered.filename.endswith(".html"))
        self.assertIn("<style>", rendered.html)
        self.assertIn("<script>", rendered.html)
        self.assertIn("Offline copy", rendered.html)
        self.assertIn("This is a saved copy, not live data.", rendered.html)
        self.assertIn("About this copy", rendered.html)
        self.assertIn("snapshotMode: true", rendered.html)
        self.assertIn("preloadedHistoryBySlot", rendered.html)
        self.assertIn("preloadedSmartSummariesBySlot", rendered.html)
        self.assertIn("33105", rendered.html)
        self.assertNotIn("Frozen Offline Artifact", rendered.html)
        self.assertNotIn("Explorable Enclosure Snapshot", rendered.html)
        self.assertNotIn("Artifact app v", rendered.html)
        self.assertIn('id="snapshot-app-version">v', rendered.html)
        self.assertIn("SMART summaries", rendered.html)
        self.assertIn("events", rendered.html)
        self.assertIn("History coverage is unverified", rendered.html)
        self.assertIn('class="summary-disclosure hidden" id="inventory-evidence-disclosure"', rendered.html)
        self.assertIn('id="refresh-button" class="button hidden"', rendered.html)
        self.assertEqual(rendered.export_meta["redaction_label"], "Serials shown")
        self.assertEqual(rendered.export_meta["redaction"], "none")
        self.assertEqual(rendered.export_meta["event_count"], 0)
        self.assertNotIn('src="/static/app.js"', rendered.html)
        self.assertNotIn('href="/static/style.css"', rendered.html)
        self.assertIn('const trustedBase = new URL("/", window.location.origin);', rendered.html)
        self.assertIn("new URLSearchParams(target.search)", rendered.html)
        self.assertIn("buildScopedUrl(url, queryParams)", rendered.html)
        self.assertNotIn("`${url}?${params.toString()}`", rendered.html)
        self.assertNotIn("data:image/", rendered.html)
        self.assertNotIn("Save offline copy", rendered.html)
        self.assertNotIn('id="sas-fabric-view-link"', rendered.html)

    @staticmethod
    def _card_photo_data_url(relative_path: str) -> str:
        encoded = base64.b64encode((snapshot_export.STATIC_DIR / relative_path).read_bytes()).decode("ascii")
        return f"data:{snapshot_export.OFFLINE_IMAGE_ASSETS[relative_path]};base64,{encoded}"

    @staticmethod
    def _runtime_with_view(view: StorageViewRuntimeView) -> StorageViewRuntimePayload:
        runtime = build_storage_view_runtime()
        return runtime.model_copy(update={"views": [*runtime.views, view]})

    async def test_demo_image_mode_does_not_share_selective_render_work_or_cache(self) -> None:
        selective = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)  # type: ignore[arg-type]
        demo = SnapshotExportService(
            Settings(), FakeHistoryBackend(), templates, embed_all_images=True,  # type: ignore[arg-type]
        )
        # Exercise the mode against an already populated shared render cache.
        kwargs: dict[str, Any] = dict(
            request=build_request(),
            snapshot=build_snapshot(),
            selected_slot=None,
            history_window_hours=24,
            io_chart_mode="total",
        )
        plain = await selective.build_enclosure_snapshot_html(**kwargs)
        complete = await demo.build_enclosure_snapshot_html(**kwargs)
        again = await selective.build_enclosure_snapshot_html(**kwargs)

        self.assertNotEqual(plain.cache_key, complete.cache_key)
        self.assertNotIn("data:image/", plain.html)
        self.assertIs(again, plain)
        for path in snapshot_export.OFFLINE_IMAGE_ASSETS:
            self.assertTrue(self._card_photo_data_url(path) in complete.html, path)
        self.assertEqual(complete.size_bytes, len(complete.html.encode("utf-8")))

    async def test_export_inlines_only_the_card_photos_its_views_can_draw(self) -> None:
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)  # type: ignore[arg-type]
        photos = {path: self._card_photo_data_url(path) for path in snapshot_export.OFFLINE_IMAGE_ASSETS}
        carrier_profile = EnclosureProfileView(
            id=snapshot_export.AOC_SLG4_2H8M2_PROFILE_ID,
            label="AOC-SLG4-2H8M2",
            face_style="nvme-carrier",
            rows=1,
            columns=2,
        )
        cases = {
            "generic M.2 carrier view": (
                build_snapshot(),
                self._runtime_with_view(
                    StorageViewRuntimeView(id="m2-carrier", label="M.2 carrier", kind="nvme_carrier", template_id="nvme-carrier-4")
                ),
                {snapshot_export.NVME_CARRIER_CARD_IMAGE},
            ),
            "AOC-SLG4-2H8M2 carrier view": (
                build_snapshot(),
                self._runtime_with_view(
                    StorageViewRuntimeView(id="add-in-card", label="Add-in card", kind="nvme_carrier", template_id="aoc-slg4-2h8m2-2")
                ),
                {snapshot_export.AOC_SLG4_2H8M2_CARD_IMAGE},
            ),
            "SATADOM boot view": (
                build_snapshot(),
                self._runtime_with_view(
                    StorageViewRuntimeView(id="doms", label="Boot DOMs", kind="boot_devices", template_id="satadom-pair-2")
                ),
                {snapshot_export.SATADOM_CARD_IMAGE},
            ),
            "NVMe-carrier enclosure profile": (
                build_snapshot().model_copy(update={"selected_profile": carrier_profile}),
                None,
                {snapshot_export.AOC_SLG4_2H8M2_CARD_IMAGE},
            ),
        }
        for label, (snapshot, runtime, expected) in cases.items():
            with self.subTest(case=label):
                rendered = await exporter.build_enclosure_snapshot_html(
                    request=build_request(),
                    snapshot=snapshot,
                    smart_summary_cache=build_smart_summary_cache(),
                    storage_view_runtime=runtime,
                    selected_slot=0,
                    history_window_hours=24,
                    io_chart_mode="total",
                )
                inlined = {path for path, data_url in photos.items() if data_url in rendered.html}
                self.assertEqual(inlined, expected)

    async def test_offline_copy_carries_the_unifi_face_variant_and_chassis_numbers(self) -> None:
        # #1068: an offline copy of a UNVR Pro draws the same model face as the
        # live page. The face variant travels in the exported snapshot, the
        # bays keep their slot indices and the chassis label base, and the
        # decoration never becomes a slot in the exported data.
        from app.services.profile_registry import UNIFI_UNVR_PRO_FRONT_7_PROFILE_ID, ProfileRegistry

        profile = ProfileRegistry(Settings()).get(UNIFI_UNVR_PRO_FRONT_7_PROFILE_ID)
        self.assertIsNotNone(profile)
        positions = [
            (slot, row_index, column_index)
            for row_index, row in enumerate(profile.slot_layout)
            for column_index, slot in enumerate(row)
            if slot is not None
        ]
        snapshot = build_snapshot().model_copy(
            update={
                "selected_profile": profile,
                "layout_rows": profile.slot_layout,
                "layout_slot_count": len(positions),
                "layout_columns": profile.columns,
                "slots": [
                    build_snapshot().slots[0].model_copy(
                        update={"slot": slot, "slot_label": f"{slot + 1:02d}", "row_index": row, "column_index": column}
                    )
                    for slot, row, column in positions
                ],
            }
        )
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)  # type: ignore[arg-type]
        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
        )
        html = rendered.html
        self.assertIsNotNone(re.search(r'"face_variant"\s*:\s*"unvr-pro"', html), "face variant missing from the offline copy")
        self.assertIsNotNone(
            re.search(
                r'"slot_layout"\s*:\s*\[\s*\[\s*0\s*,\s*1\s*,\s*2\s*,\s*null\s*\]\s*,\s*\[\s*3\s*,\s*4\s*,\s*5\s*,\s*6\s*\]\s*\]',
                html,
            ),
            "slot layout changed in the offline copy",
        )
        slot_labels = re.findall(r'"slot_label"\s*:\s*"(\d+)"', html)
        self.assertEqual(sorted(set(slot_labels)), ["01", "02", "03", "04", "05", "06", "07"])

    async def test_export_inlines_the_smart_formatters_before_the_page_script(self) -> None:
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)  # type: ignore[arg-type]
        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(), snapshot=build_snapshot(), smart_summary_cache={},
            selected_slot=0, history_window_hours=24, io_chart_mode="total",
        )
        formatters = (snapshot_export.STATIC_DIR / "app_smart_formatters.js").read_text(encoding="utf-8")
        page_script = (snapshot_export.STATIC_DIR / "app.js").read_text(encoding="utf-8")
        formatter_block = f'<script data-inline-source="app_smart_formatters.js">\n{formatters}\n</script>'
        tiles = (snapshot_export.STATIC_DIR / "app_storage_view_tiles.js").read_text(encoding="utf-8")
        tile_block = f'<script data-inline-source="app_storage_view_tiles.js">\n{tiles}\n</script>'
        page_start = f"<script>\n{page_script[:400]}"

        self.assertEqual(rendered.html.count(tile_block), 1)
        self.assertLess(rendered.html.index(tile_block), rendered.html.index(page_start))
        self.assertNotIn('src="/static/app_storage_view_tiles.js', rendered.html)
        self.assertEqual(rendered.html.count(formatter_block), 1)
        self.assertEqual(rendered.html.count(page_start), 1)
        self.assertLess(rendered.html.index(formatter_block), rendered.html.index(page_start))
        self.assertNotIn("app_smart_formatters.js?v=", rendered.html)
        self.assertNotIn('src="/static/app_smart_formatters.js', rendered.html)

    async def test_static_assets_are_read_once_per_service(self) -> None:
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)  # type: ignore[arg-type]
        runtime = self._runtime_with_view(
            StorageViewRuntimeView(id="m2-carrier", label="M.2 carrier", kind="nvme_carrier", template_id="nvme-carrier-4")
        )
        reads: Counter[str] = Counter()
        original_read_text = Path.read_text
        original_read_bytes = Path.read_bytes

        def counting_read_text(path: Path, *args: Any, **kwargs: Any) -> str:
            if path.parent == snapshot_export.STATIC_DIR:
                reads[path.name] += 1
            return original_read_text(path, *args, **kwargs)

        def counting_read_bytes(path: Path) -> bytes:
            if path.parent == snapshot_export.STATIC_DIR / "images":
                reads[path.name] += 1
            return original_read_bytes(path)

        with patch.object(Path, "read_text", counting_read_text), patch.object(Path, "read_bytes", counting_read_bytes):
            for history_window_hours in (24, 48):
                await exporter.build_enclosure_snapshot_html(
                    request=build_request(),
                    snapshot=build_snapshot(),
                    smart_summary_cache=build_smart_summary_cache(),
                    storage_view_runtime=runtime,
                    selected_slot=0,
                    history_window_hours=history_window_hours,
                    io_chart_mode="total",
                )

        self.assertEqual(reads, {"style.css": 1, "app.js": 1, "app_smart_formatters.js": 1,
                                 "app_storage_view_tiles.js": 1, "hyper-m2-gen3-card.png": 1})

    async def test_oversize_export_redacts_the_snapshot_once_across_passes(self) -> None:
        exporter = SnapshotExportService(
            Settings(),
            DenseHistoryBackend(),  # type: ignore[arg-type]
            templates,
            size_limit_bytes=1,
        )
        render_calls = 0
        original_render = exporter._render_template_with_assets

        def counting_render(*args: Any, **kwargs: Any) -> str:
            nonlocal render_calls
            render_calls += 1
            return original_render(*args, **kwargs)

        exporter._render_template_with_assets = counting_render  # type: ignore[method-assign]

        with patch.object(
            SnapshotRedactor, "redact_snapshot", autospec=True, side_effect=SnapshotRedactor.redact_snapshot
        ) as redact_snapshot:
            rendered = await exporter.build_enclosure_snapshot_html(
                request=build_request(),
                snapshot=build_snapshot(),
                smart_summary_cache=build_smart_summary_cache(),
                selected_slot=0,
                history_window_hours=24,
                io_chart_mode="total",
                redact_sensitive=True,
            )

        self.assertEqual(render_calls, len(SnapshotExportService._build_downsampling_strategies()))
        self.assertEqual(redact_snapshot.call_count, 1)
        self.assertEqual(rendered.export_meta["redaction"], "partial")
        self.assertNotIn("Archive CORE", rendered.html)

    async def test_service_redacts_sensitive_values_with_stable_aliases(self) -> None:
        snapshot = build_snapshot()
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)

        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
            redact_sensitive=True,
        )

        self.assertIn("host-01", rendered.html)
        self.assertIn("enc-01", rendered.html)
        self.assertIn("...3456", rendered.html)
        self.assertIn("x.x.x.174", rendered.html)
        self.assertNotIn("host-02", rendered.html)
        self.assertNotIn("enc-02", rendered.html)
        self.assertNotIn("Archive CORE", rendered.html)
        self.assertNotIn("Front Shelf", rendered.html)
        self.assertNotIn("ABC123456", rendered.html)
        self.assertNotIn("192.168.1.174", rendered.html)
        self.assertNotIn("5000c500c2a7f220", rendered.html)
        self.assertEqual(rendered.export_meta["redaction"], "partial")
        self.assertEqual(rendered.export_meta["redaction_label"], "Serials hidden")
        redacted_cache_key = exporter._build_history_cache_key(
            rendered.snapshot.selected_system_id,
            rendered.snapshot.selected_enclosure_id,
            0,
        )
        self.assertIn(redacted_cache_key, rendered.history_cache)
        self.assertTrue(rendered.history_cache[redacted_cache_key]["available"])
        self.assertEqual(rendered.history_cache[redacted_cache_key]["sample_counts"]["temperature_c"], 2)

    async def test_endpoint_text_is_consistent_across_rendered_export_payloads(self) -> None:
        # Invented documentation addresses, not captured appliance output.
        endpoints = {
            "192.0.2.173": "x.x.x.173",
            "192.0.2.173.": "x.x.x.173.",
            "Request to 192.0.2.173... retrying": "Request to x.x.x.173... retrying",
            "192.0.2.10-192.0.2.20": "x.x.x.10-x.x.x.20",
            "192.0.2.10-192.0.2.20.": "x.x.x.10-x.x.x.20.",
            "2001:DB8::A7.": "x:x:DB8:A7.",
            "192.0.2.173:9443": "x.x.x.173:9443",
            "https://192.0.2.173:9443/api": "https://x.x.x.173:9443/api",
            "2001:db8:42:53:64:75:86:97": "x:x:86:97",
            "2001:db8:42::97": "x:x:42:97",
            "[2001:db8:42::97]:9443": "[x:x:42:97]:9443",
            "https://[2001:db8:42::97]:9443/api": "https://[x:x:42:97]:9443/api",
            "[2001:db8::97%eth7]:9443": "[x:x:db8:97%eth7]:9443",
            "[2001:db8::97%25eth7]:9443": "[x:x:db8:97%25eth7]:9443",
            "::ffff:192.0.2.173": "x:x:ffff:192.0.2.173",
            "::97": "x:x:97",
            "2001:db8::": "x:x:2001:db8",
        }
        text = " | ".join(f"endpoint=({value})" for value in endpoints)
        expected = " | ".join(f"endpoint=({value})" for value in endpoints.values())
        await self._assert_rendered_endpoint_text(text, expected)

    async def test_endpoint_redaction_preserves_nonaddresses_and_zero_sentinels(self) -> None:
        text = (
            "2026-04-17T12:34:56+00:00 | 12:34:56 | 01:23:45:67:89:ab | "
            "abcdef12-3456-7890-abcd-1234567890ab | SANITIZED-DRIVE-740Q | "
            "999.0.2.173 | v192.0.2.173suffix | 1.2.3.4.5 | "
            "0 | 0x0 | 0.0.0.0 | :: | 0:0:0:0:0:0:0:0 | "
            "http://0.0.0.0:9443/ | [::]:9443"
        )
        await self._assert_rendered_endpoint_text(text, text)

    async def test_colon_adjacent_endpoints_across_rendered_export_payloads(self) -> None:
        endpoints = {
            "peer:198.51.100.219": "peer:x.x.x.219",
            "face:198.51.100.219": "face:x.x.x.219",
            "bad:198.51.100.219": "bad:x.x.x.219",
            "peer:2001:db8:91::ab:cd": "peer:x:x:ab:cd",
            "2001:db8:91::ab:cd: unavailable": "x:x:ab:cd: unavailable",
            "2001:db8::1: 404": "x:x:db8:1: 404",
            "2001:db8::1: 2 failures": "x:x:db8:1: 2 failures",
            "2001:db8::1:/dev/sda: failed": "x:x:db8:1:/dev/sda: failed",
            "peer:198.51.100.219:8443": "peer:x.x.x.219:8443",
            "peer:2001:db8:91::ab:cd: unavailable": "peer:x:x:ab:cd: unavailable",
            "peer:::ab:cd": "peer:x:x:ab:cd",
            "peer:2001:db8::": "peer:x:x:2001:db8",
            "peer:::ffff:198.51.100.219": "peer:x:x:ffff:198.51.100.219",
            "peer:2001:db8::ab:cd%eth9.2": "peer:x:x:ab:cd%eth9.2",
            "face:2001:db8::ab:cd": "x:x:ab:cd",
        }
        await self._assert_rendered_endpoint_text(
            " | ".join(endpoints), " | ".join(endpoints.values()),
        )

    async def test_colon_context_preserves_invalid_whole_tokens(self) -> None:
        text = " | ".join((
            "peer:198.51.100.999", "peer:v198.51.100.219tag",
            "peer:2001:db8:::91", "2001:db8:::198.51.100.219",
            "12345:2001:db8::ab:cd", "abcd:2001:db8:::ab:cd",
            "peer:2001:db8::ab:cdZ", "peer:2001:db8::ab:cd::",
            "x2001:db8::ab:cd", "2001:db8::ab:cdZ",
            "peer:2001:db8::ab:cd:", "peer:15:32:41",
            "peer:02:11:22:33:44:55", "2026-09-28T15:32:41Z",
            "abcdef01-2345-6789-abcd-0123456789ab", "SANITIZED-DRIVE-219Q",
            "peer:0.0.0.0", "peer:::", "peer:0:0:0:0:0:0:0:0",
        ))
        await self._assert_rendered_endpoint_text(text, text)

    async def test_history_json_whitespace_matches_raw_rendered_text(self) -> None:
        endpoints = {
            f'"2001:db8:72::be:ef:{space}Unavailable"':
            f'"x:x:be:ef:{space}Unavailable"'
            for space in ("\t", "\n", "\r", " ")
        }
        # A literal backslash plus t is not whitespace, even inside JSON.
        literal = r"2001:db8:72::be:ef:\tUnavailable"
        endpoints[literal] = literal
        await self._assert_rendered_endpoint_text(
            " | ".join(endpoints), " | ".join(endpoints.values()),
        )

    async def test_history_json_representation_preserves_types_and_text_key_policy(self) -> None:
        text = "2001:db8:72::be:ef:\tUnavailable"
        wanted = "x:x:be:ef:\tUnavailable"
        redactor = SnapshotRedactor(build_snapshot(), {}, {})
        details = {
            "message": text,
            "serial": "tiny",
            "system_id": "unregistered",
            "enclosure_id": "unregistered",
            text: {"previous": [text, 42, 1.25, True, False, None], "current": '"quoted"'},
            "literal": r"2001:db8:72::be:ef:\tUnavailable",
        }
        expected = {
            "message": wanted,
            "serial": "tiny",
            "system_id": "unregistered",
            "enclosure_id": "unregistered",
            wanted: {"previous": [wanted, 42, 1.25, True, False, None], "current": '"quoted"'},
            "literal": r"2001:db8:72::be:ef:\tUnavailable",
        }
        # Details used general text replacement, not path-based alias minting.
        # A parsed serial/system_id key must not introduce stronger masking.
        aliases = (dict(redactor.system_aliases), dict(redactor.enclosure_aliases))
        for raw in (
            json.dumps(details), json.dumps(details, ensure_ascii=False, indent=2),
            json.dumps(details).replace(r":\t", r":\u0009"),
        ):
            with self.subTest(representation=raw):
                result = redactor.redact_object({"details_json": raw})["details_json"]
                decoded = json.loads(result)
                self.assertEqual(decoded, expected)
                self.assertEqual(
                    [type(value) for value in decoded[wanted]["previous"]],
                    [str, int, float, bool, bool, type(None)],
                )
        self.assertEqual((redactor.system_aliases, redactor.enclosure_aliases), aliases)
        # The declared JSON field may contain a scalar/list, but arbitrary text
        # fields must not be parsed or have their literal escapes interpreted.
        for value in (text, [text, None, False, 7], None, True, 42, 1.25):
            raw = json.dumps(value)
            expected_value = wanted if isinstance(value, str) else (
                [wanted, None, False, 7] if isinstance(value, list) else value
            )
            self.assertEqual(json.loads(redactor.redact_object({"details_json": raw})["details_json"]), expected_value)
        raw = json.dumps({"message": text})
        self.assertEqual(redactor.redact_object({"note": raw})["note"], redactor._redact_string(raw, ("note",)))

    async def test_history_json_malformed_fallback_and_known_aliases_are_unchanged(self) -> None:
        details = {"system_id": "retired.example.test", "serial": "SANITIZED-HISTORY-740Q"}
        history = {"scope": {"events": [{"details_json": json.dumps(details)}]}}
        redactor = SnapshotRedactor(build_snapshot(), history, {})
        raw = json.dumps(details)
        legacy = redactor._redact_string(raw, ("details_json",))
        self.assertEqual(
            json.loads(redactor.redact_history_cache(history)["scope"]["events"][0]["details_json"]),
            json.loads(legacy),
        )
        for raw in ('{"message": "192.0.2.173",', '{"message": "2001:db8:72::be:ef:\tUnavailable"}'):
            self.assertEqual(
                redactor.redact_object({"details_json": raw})["details_json"],
                redactor._redact_string(raw, ("details_json",)),
            )

    async def _assert_rendered_endpoint_text(self, text: str, expected: str) -> None:
        snapshot = build_snapshot_with_rear_option()
        snapshot.warnings = [text]
        rear = build_rear_snapshot()
        rear.warnings = [text]
        smart = build_smart_summary_cache()
        smart["0"]["detail"] = text
        rear_smart = build_rear_smart_summary_cache()
        rear_smart["0"]["detail"] = text
        runtime = build_storage_view_runtime()
        runtime.views[0].notes = [text]
        view_smart = build_storage_view_smart_summary_cache()
        view_smart["boot-doms"]["0"]["detail"] = text

        class EndpointHistory(FakeHistoryBackend):
            async def get_scope_history(self, **kwargs: Any) -> dict[int, dict[str, object]]:
                histories = await super().get_scope_history(**kwargs)
                for history in histories.values():
                    history["detail"] = text
                    history["events"] = [{
                        "observed_at": datetime.now(timezone.utc).isoformat(),
                        "event_type": "note", "details_json": json.dumps({
                            "message": text,
                            "change": {"previous": text, "current": [text, 0, True, None]},
                        }),
                    }]
                return histories

        exporter = SnapshotExportService(Settings(), EndpointHistory(), templates)
        kwargs: dict[str, Any] = dict(
            request=build_request(), snapshot=snapshot, smart_summary_cache=smart,
            live_enclosure_snapshots={"front": snapshot, "rear": rear},
            live_enclosure_smart_summary_cache={"front": smart, "rear": rear_smart},
            storage_view_runtime=runtime, storage_view_smart_summary_cache=view_smart,
            selected_slot=0, history_window_hours=None, io_chart_mode="total",
        )
        original_snapshot = snapshot.model_dump(mode="json")
        for redact in (True, False):
            with self.subTest(redact=redact):
                # Estimate and download receive the same inputs and masking flag.
                estimate = await exporter.estimate_enclosure_snapshot_export(
                    **kwargs, redact_sensitive=redact, packaging="html",
                )
                rendered = await exporter.build_enclosure_snapshot_html(
                    **kwargs, redact_sensitive=redact,
                )
                self.assertTrue(estimate["ok"])
                wanted = expected if redact else text
                if redact:
                    for original, masked in zip(text.split(" | "), expected.split(" | "), strict=True):
                        if original != masked:
                            self.assertFalse(original in rendered.html, "Unmasked contextual endpoint in HTML")

                def embedded(name: str) -> Any:
                    marker = f"    {name}: "
                    offset = rendered.html.index(marker) + len(marker)
                    return json.JSONDecoder().raw_decode(rendered.html[offset:])[0]

                self.assertEqual(embedded("snapshot")["warnings"], [wanted])
                self.assertEqual(rendered.snapshot.warnings, [wanted])
                self.assertEqual(embedded("preloadedSmartSummariesBySlot")["0"]["detail"], wanted)
                for item in embedded("preloadedSnapshotsByEnclosure").values():
                    self.assertEqual(item["warnings"], [wanted])
                for name in ("preloadedSnapshotSmartSummaries", "preloadedStorageViewSmartSummaries"):
                    for cache in embedded(name).values():
                        self.assertEqual(cache["0"]["detail"], wanted)
                self.assertEqual(embedded("storageViewsRuntime")["views"][0]["notes"], [wanted])
                histories = embedded("preloadedHistoryBySlot")
                self.assertEqual(histories, rendered.history_cache)
                for history in histories.values():
                    self.assertEqual(history["detail"], wanted)
                    details_raw = history["events"][0]["details_json"]
                    self.assertEqual(json.loads(details_raw), {
                        "message": wanted,
                        "change": {"previous": wanted, "current": [wanted, 0, True, None]},
                    })
                    if not redact:
                        self.assertEqual(details_raw, json.dumps({
                            "message": text,
                            "change": {"previous": text, "current": [text, 0, True, None]},
                        }))
                self.assertEqual(rendered.export_meta["redaction"], "partial" if redact else "none")
                self.assertEqual(rendered.export_meta["downsampling_label"], "None")
        self.assertEqual(snapshot.model_dump(mode="json"), original_snapshot)
        self.assertEqual(smart["0"]["detail"], text)

    async def test_partial_export_redacts_configured_hostnames_from_all_embedded_payloads(self) -> None:
        hostnames = {
            "api": "api206.redact.invalid",
            "ssh": "ssh206.redact.invalid",
            "extra": "extra206.redact.invalid",
            "bmc": "bmc206.redact.invalid",
            "ha": "ha206.redact.invalid",
            "short": "ha1",
        }
        synthetic_credentials = {
            "api": "fixture-api-credential-206",
            "ssh": "fixture-ssh-credential-206",
            "bmc": "fixture-bmc-credential-206",
        }
        source_system = SystemConfig(
            id="archive-core",
            label="Archive CORE",
            truenas=TrueNASConfig(
                host=f"https://{hostnames['api']}:8443/api/v2",
                api_key=synthetic_credentials["api"],
            ),
            ssh=SSHConfig(
                enabled=True,
                host=hostnames["ssh"],
                extra_hosts=[hostnames["extra"], "0", ""],
                ha_enabled=True,
                ha_nodes=[
                    HANodeConfig(host=hostnames["ha"]),
                    HANodeConfig(host=hostnames["short"]),
                    HANodeConfig(host=None),
                ],
                password=synthetic_credentials["ssh"],
            ),
            bmc=BMCConfig(
                enabled=True,
                host=f"https://{hostnames['bmc']}:443/redfish/v1",
                password=synthetic_credentials["bmc"],
            ),
        )
        snapshot = build_snapshot()
        snapshot.warnings = [
            f"API request to https://{hostnames['api']}:8443/api/v2 failed at 2026-09-02T00:01:00Z; "
            f"unrelated {hostnames['api']}.example collapses too; "
            f"prefix{hostnames['api']} stays literal.",
            f"SSH warning from {hostnames['ssh']}.",
        ]
        snapshot.slots[0].raw_status = {
            "quantastor_ssh_hosts_by_system_id": {"archive-core": hostnames["ssh"]},
            "sas_address_hint": "0",
        }
        smart_summary_cache = build_smart_summary_cache()
        smart_summary_cache["0"]["detail"] = (
            f"HA detail from {hostnames['ha']} and short host {hostnames['short']}; "
            f"unrelated x{hostnames['short']} stays literal"
        )
        storage_view_runtime = build_storage_view_runtime()
        storage_view_runtime.views[0].notes = [f"Storage view collected through {hostnames['extra']}"]
        storage_view_smart_summary_cache = build_storage_view_smart_summary_cache()
        storage_view_smart_summary_cache["boot-doms"]["0"]["detail"] = (
            f"BMC detail from {hostnames['bmc']}"
        )

        class ConfiguredHostnameHistoryBackend(FakeHistoryBackend):
            async def get_scope_history(self, **kwargs: Any) -> dict[int, dict[str, object]]:
                histories = await super().get_scope_history(**kwargs)
                for history in histories.values():
                    history["detail"] = f"History cache fetched through {hostnames['extra']}"
                return histories

        exporter = SnapshotExportService(Settings(), ConfiguredHostnameHistoryBackend(), templates)
        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=smart_summary_cache,
            storage_view_runtime=storage_view_runtime,
            storage_view_smart_summary_cache=storage_view_smart_summary_cache,
            selected_slot=0,
            history_window_hours=None,
            history_panel_open=True,
            io_chart_mode="total",
            redact_sensitive=True,
            configured_hostnames=collect_configured_hostnames(source_system.model_dump(mode="json")),
        )

        serialized_surfaces = [
            rendered.snapshot.model_dump_json(),
            json.dumps(rendered.history_cache),
            json.dumps(rendered.smart_summary_cache),
            rendered.html,
        ]
        for hostname in hostnames.values():
            with self.subTest(hostname=hostname):
                hostname_pattern = re.compile(
                    rf"(?<![A-Za-z0-9_.-]){re.escape(hostname)}(?![A-Za-z0-9_.-])"
                )
                self.assertFalse(any(hostname_pattern.search(surface) for surface in serialized_surfaces))
        for credential in synthetic_credentials.values():
            self.assertFalse(any(credential in surface for surface in serialized_surfaces))
        self.assertIn("https://host-01:8443/api/v2", rendered.html)
        self.assertIn("SSH warning from host-01.", rendered.html)
        self.assertIn("2026-09-02T00:01:00Z", rendered.html)
        self.assertNotIn(f"{hostnames['api']}.example", rendered.html)
        self.assertIn("unrelated host-01 collapses too;", rendered.html)
        self.assertIn(f"prefix{hostnames['api']} stays literal.", rendered.html)
        self.assertIn(f"x{hostnames['short']}", rendered.html)
        self.assertEqual(rendered.snapshot.slots[0].raw_status["sas_address_hint"], "0")
        self.assertIn("host-01", rendered.html)
        self.assertIn("enc-01", rendered.html)

    def test_configured_hostname_collection_normalizes_a_dns_root_dot(self) -> None:
        configured_hostnames = collect_configured_hostnames(
            {
                "truenas": {
                    "host": "https://NAS206.EXAMPLE.INVALID.:8443/api",
                    "tls_server_name": "TLS206.EXAMPLE.INVALID.",
                }
            }
        )
        redactor = SnapshotRedactor(
            build_snapshot(),
            {},
            {},
            configured_hostnames=configured_hostnames,
        )

        self.assertEqual(
            configured_hostnames,
            ["nas206.example.invalid", "tls206.example.invalid"],
        )
        self.assertEqual(
            redactor.redact_object(
                "collector failed on nas206.example.invalid for tls206.example.invalid"
            ),
            "collector failed on host-01 for host-01",
        )

    def test_redactor_scrubs_enclosure_raw_label_and_operator_alias(self) -> None:
        snapshot = build_snapshot()
        snapshot.enclosures[0].raw_label = "Private Rack Three East"
        snapshot.enclosures[0].alias = "Private Archive Cold"
        redactor = SnapshotRedactor(snapshot, {}, {})

        redacted = redactor.redact_snapshot(snapshot)

        self.assertEqual(redacted.enclosures[0].raw_label, "enc-01")
        self.assertEqual(redacted.enclosures[0].alias, "enc-01")

    async def test_none_export_preserves_configured_hostname_fidelity(self) -> None:
        api_hostname = "api206.none.invalid"
        source_system = SystemConfig(
            id="archive-core",
            label="Archive CORE",
            truenas=TrueNASConfig(host=f"https://{api_hostname}:8443/api/v2"),
        )
        snapshot = build_snapshot()
        original_warning = f"API request to https://{api_hostname}:8443/api/v2 returned full identifiers"
        snapshot.warnings = [original_warning]
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)

        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
            redact_sensitive=False,
            configured_hostnames=collect_configured_hostnames(source_system.model_dump(mode="json")),
        )

        self.assertEqual(rendered.snapshot.warnings, [original_warning])
        self.assertIn(original_warning, rendered.html)
        self.assertEqual(rendered.export_meta["redaction"], "none")
        self.assertEqual(rendered.export_meta["redaction_label"], "Serials shown")

    async def test_partial_export_cache_varies_with_serialized_source_hostnames(self) -> None:
        hostname = "cache206.redact.invalid"
        snapshot = build_snapshot()
        snapshot.warnings = [f"Collector failed on {hostname}"]
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)
        common_args = {
            "request": build_request(),
            "snapshot": snapshot,
            "smart_summary_cache": build_smart_summary_cache(),
            "selected_slot": 0,
            "history_window_hours": 24,
            "io_chart_mode": "total",
            "redact_sensitive": True,
        }

        unrecognized = await exporter.build_enclosure_snapshot_html(
            **common_args,
            configured_hostnames=collect_configured_hostnames(
                SystemConfig(
                    id="archive-core",
                    label="Archive CORE",
                    truenas=TrueNASConfig(host="https://other206.redact.invalid"),
                ).model_dump(mode="json")
            ),
        )
        recognized = await exporter.build_enclosure_snapshot_html(
            **common_args,
            configured_hostnames=collect_configured_hostnames(
                SystemConfig(
                    id="archive-core",
                    label="Archive CORE",
                    truenas=TrueNASConfig(host=f"https://{hostname}"),
                ).model_dump(mode="json")
            ),
        )

        self.assertIn(hostname, unrecognized.html)
        self.assertNotIn(hostname, recognized.html)
        self.assertIn("Collector failed on host-01", recognized.html)

    async def test_auto_packaging_falls_back_to_zip_when_html_exceeds_limit(self) -> None:
        snapshot = build_snapshot()
        reference_exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)
        request = build_request()

        html_artifact = await reference_exporter.build_enclosure_snapshot_export(
            request=request,
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
            packaging="html",
            allow_oversize=True,
        )
        zip_artifact = await reference_exporter.build_enclosure_snapshot_export(
            request=request,
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
            packaging="zip",
            allow_oversize=True,
        )

        self.assertGreater(html_artifact.size_bytes, zip_artifact.size_bytes)
        size_limit_bytes = zip_artifact.size_bytes + ((html_artifact.size_bytes - zip_artifact.size_bytes) // 2)
        exporter = SnapshotExportService(
            Settings(),
            FakeHistoryBackend(),
            templates,
            size_limit_bytes=size_limit_bytes,
        )

        auto_artifact = await exporter.build_enclosure_snapshot_export(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
            packaging="auto",
        )

        self.assertEqual(auto_artifact.packaging, "zip")
        self.assertTrue(auto_artifact.filename.endswith(".zip"))

    async def test_html_and_fitting_auto_exports_do_not_build_unused_zip(self) -> None:
        snapshot = build_snapshot()
        request = build_request()

        for packaging in ("html", "auto"):
            with self.subTest(packaging=packaging):
                EXPORT_RENDER_CACHE.clear()
                EXPORT_ZIP_CACHE.clear()
                exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)  # type: ignore[arg-type]
                zip_builder = MagicMock(
                    side_effect=AssertionError("ZIP must stay lazy for HTML output")
                )
                exporter._build_zip_archive = zip_builder  # type: ignore[method-assign]

                artifact = await exporter.build_enclosure_snapshot_export(
                    request=request,
                    snapshot=snapshot,
                    smart_summary_cache=build_smart_summary_cache(),
                    selected_slot=0,
                    history_window_hours=24,
                    io_chart_mode="total",
                    packaging=packaging,
                    allow_oversize=True,
                )

                self.assertEqual(artifact.packaging, "html")
                zip_builder.assert_not_called()

    async def test_zip_compression_does_not_block_the_event_loop(self) -> None:
        snapshot = build_snapshot()
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)  # type: ignore[arg-type]
        original_builder = exporter._build_zip_archive
        loop = asyncio.get_running_loop()
        event_loop_released = threading.Event()

        def blocking_builder(html_filename: str, html_content: bytes) -> bytes:
            loop.call_soon_threadsafe(event_loop_released.set)
            if not event_loop_released.wait(timeout=0.5):
                raise AssertionError("ZIP compression blocked the event loop")
            return original_builder(html_filename, html_content)

        exporter._build_zip_archive = blocking_builder  # type: ignore[method-assign]

        artifact = await exporter.build_enclosure_snapshot_export(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
            packaging="zip",
            allow_oversize=True,
        )

        self.assertEqual(artifact.packaging, "zip")
        self.assertTrue(event_loop_released.is_set())

    async def test_zip_estimation_does_not_block_the_event_loop(self) -> None:
        snapshot = build_snapshot()
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)  # type: ignore[arg-type]
        original_builder = exporter._build_zip_archive
        loop = asyncio.get_running_loop()
        event_loop_released = threading.Event()

        def blocking_builder(html_filename: str, html_content: bytes) -> bytes:
            loop.call_soon_threadsafe(event_loop_released.set)
            if not event_loop_released.wait(timeout=0.5):
                raise AssertionError("ZIP estimation blocked the event loop")
            return original_builder(html_filename, html_content)

        exporter._build_zip_archive = blocking_builder  # type: ignore[method-assign]

        estimate = await exporter.estimate_enclosure_snapshot_export(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
            packaging="auto",
        )

        self.assertTrue(estimate["ok"])
        self.assertTrue(event_loop_released.is_set())

    async def test_asset_inlining_does_not_block_the_event_loop(self) -> None:
        snapshot = build_snapshot()
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)  # type: ignore[arg-type]
        original_inliner = exporter._inline_static_assets
        loop = asyncio.get_running_loop()
        event_loop_released = threading.Event()

        def blocking_inliner(request, html: str, *args: Any, **kwargs: Any) -> str:
            loop.call_soon_threadsafe(event_loop_released.set)
            if not event_loop_released.wait(timeout=0.5):
                raise AssertionError("Template rendering blocked the event loop")
            return original_inliner(request, html, *args, **kwargs)

        exporter._inline_static_assets = blocking_inliner  # type: ignore[method-assign]

        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
        )

        self.assertGreater(rendered.size_bytes, 0)
        self.assertTrue(event_loop_released.is_set())

    async def test_template_rendering_does_not_block_the_event_loop(self) -> None:
        snapshot = build_snapshot()
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)  # type: ignore[arg-type]
        original_get_template = exporter.templates.env.get_template
        real_template = original_get_template("index.html")
        loop = asyncio.get_running_loop()
        event_loop_released = threading.Event()

        class BlockingTemplate:
            def render(self, context) -> str:
                loop.call_soon_threadsafe(event_loop_released.set)
                if not event_loop_released.wait(timeout=0.5):
                    raise AssertionError("Jinja template rendering blocked the event loop")
                return real_template.render(context)

        with patch.object(
            exporter.templates.env,
            "get_template",
            side_effect=lambda name, *args, **kwargs: (
                BlockingTemplate()
                if name == "index.html"
                else original_get_template(name, *args, **kwargs)
            ),
        ):
            rendered = await exporter.build_enclosure_snapshot_html(
                request=build_request(),
                snapshot=snapshot,
                smart_summary_cache=build_smart_summary_cache(),
                selected_slot=0,
                history_window_hours=24,
                io_chart_mode="total",
            )

        self.assertGreater(rendered.size_bytes, 0)
        self.assertTrue(event_loop_released.is_set())

    async def test_concurrent_zip_requests_share_one_event_loop_owned_cache_build(self) -> None:
        snapshot = build_snapshot()
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)  # type: ignore[arg-type]
        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
        )
        html_bytes = rendered.html.encode("utf-8")
        original_builder = exporter._build_zip_archive
        started = threading.Event()
        release = threading.Event()
        build_calls = 0

        def controlled_builder(html_filename: str, html_content: bytes) -> bytes:
            nonlocal build_calls
            build_calls += 1
            started.set()
            if not release.wait(timeout=wait_bounds.HANG_TIMEOUT_SECONDS):
                raise AssertionError("Concurrent ZIP test did not release compression")
            return original_builder(html_filename, html_content)

        exporter._build_zip_archive = controlled_builder  # type: ignore[method-assign]
        first = asyncio.create_task(exporter._build_zip_archive_cached(rendered, html_bytes))
        self.assertTrue(await asyncio.to_thread(started.wait, wait_bounds.HANG_TIMEOUT_SECONDS))
        second = asyncio.create_task(exporter._build_zip_archive_cached(rendered, html_bytes))
        await asyncio.sleep(0)
        release.set()
        first_result, second_result = await asyncio.gather(first, second)

        self.assertEqual(build_calls, 1)
        self.assertIs(first_result, second_result)
        self.assertEqual(len(exporter._zip_cache), 1)
        self.assertEqual(exporter._work_coordinator.pending_key_count, 0)

    async def test_concurrent_oversized_zip_requests_share_build_without_retaining_bytes(self) -> None:
        settings = self.cache_settings(max_bytes=1)
        exporter = SnapshotExportService(settings, FakeHistoryBackend(), templates)  # type: ignore[arg-type]
        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=build_snapshot(),
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
        )
        html_bytes = rendered.html.encode("utf-8")
        started = threading.Event()
        release = threading.Event()
        build_calls = 0

        def controlled_builder(_html_filename: str, _html_content: bytes) -> bytes:
            nonlocal build_calls
            build_calls += 1
            started.set()
            if not release.wait(timeout=wait_bounds.HANG_TIMEOUT_SECONDS):
                raise AssertionError("Concurrent oversized ZIP test did not release compression")
            return b"oversized-zip"

        exporter._build_zip_archive = controlled_builder  # type: ignore[method-assign]
        first = asyncio.create_task(exporter._build_zip_archive_cached(rendered, html_bytes))
        self.assertTrue(await asyncio.to_thread(started.wait, wait_bounds.HANG_TIMEOUT_SECONDS))
        second = asyncio.create_task(exporter._build_zip_archive_cached(rendered, html_bytes))
        await asyncio.sleep(0)
        release.set()

        first_result, second_result = await asyncio.gather(first, second)

        self.assertEqual(first_result, b"oversized-zip")
        self.assertIs(first_result, second_result)
        self.assertEqual(build_calls, 1)
        self.assertEqual(len(exporter._zip_cache), 0)
        self.assertEqual(exporter._work_coordinator.pending_key_count, 0)

    async def test_estimate_allows_snapshot_to_keep_smart_details_and_oversize_override(self) -> None:
        snapshot = build_snapshot()
        smart_summary_cache = build_smart_summary_cache()
        reference_exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)

        html_artifact = await reference_exporter.build_enclosure_snapshot_export(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=smart_summary_cache,
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
            packaging="html",
            allow_oversize=True,
        )
        zip_artifact = await reference_exporter.build_enclosure_snapshot_export(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=smart_summary_cache,
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
            packaging="zip",
            allow_oversize=True,
        )
        size_limit_bytes = max(1, min(html_artifact.size_bytes, zip_artifact.size_bytes) // 2)
        exporter = SnapshotExportService(
            Settings(),
            FakeHistoryBackend(),
            templates,
            size_limit_bytes=size_limit_bytes,
        )

        without_override = await exporter.estimate_enclosure_snapshot_export(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=smart_summary_cache,
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
            packaging="auto",
            allow_oversize=False,
        )
        with_override = await exporter.estimate_enclosure_snapshot_export(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=smart_summary_cache,
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
            packaging="auto",
            allow_oversize=True,
        )

        self.assertGreater(html_artifact.size_bytes, 0)
        self.assertEqual(without_override["auto_packaging"], "oversize")
        self.assertIsNone(without_override["effective_packaging"])
        self.assertFalse(without_override["selected_allowed"])
        self.assertEqual(with_override["effective_packaging"], "zip")
        self.assertEqual(with_override["selected_size_bytes"], with_override["zip_size_bytes"])
        self.assertFalse(with_override["selected_within_limit"])
        self.assertTrue(with_override["selected_allowed"])

    async def test_service_downsamples_dense_history_when_target_is_tight(self) -> None:
        snapshot = build_snapshot()
        exporter = SnapshotExportService(
            Settings(),
            DenseHistoryBackend(),
            templates,
            size_limit_bytes=1024,
        )

        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
        )

        self.assertNotEqual(rendered.export_meta["downsampling_label"], "None")
        self.assertIn("averaged", rendered.export_meta["downsampling_note"])
        self.assertLess(rendered.export_meta["metric_sample_count"], 288 * 5)
        self.assertLessEqual(rendered.export_meta["event_count"], 10)

    async def test_redacted_oversized_export_builds_one_redactor_for_all_strategies(self) -> None:
        snapshot = build_snapshot()
        exporter = SnapshotExportService(
            Settings(),
            DenseHistoryBackend(),
            templates,
            size_limit_bytes=1,
        )  # type: ignore[arg-type]
        redactor_init_count = 0

        class CountingSnapshotRedactor(SnapshotRedactor):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                nonlocal redactor_init_count
                redactor_init_count += 1
                super().__init__(*args, **kwargs)

        with patch("app.services.snapshot_export.SnapshotRedactor", CountingSnapshotRedactor):
            rendered = await exporter.build_enclosure_snapshot_html(
                request=build_request(),
                snapshot=snapshot,
                smart_summary_cache=build_smart_summary_cache(),
                selected_slot=0,
                history_window_hours=24,
                io_chart_mode="total",
                redact_sensitive=True,
            )

        self.assertGreater(rendered.size_bytes, exporter.size_limit_bytes)
        self.assertEqual(redactor_init_count, 1)
        self.assertIn("...3456", rendered.html)
        self.assertNotIn("ABC123456", rendered.html)
        self.assertNotIn("192.168.1.174", rendered.html)

    async def test_history_drawer_only_opens_when_exported_open(self) -> None:
        snapshot = build_snapshot()
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)

        closed_render = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            history_panel_open=False,
            io_chart_mode="total",
        )
        open_render = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            history_panel_open=True,
            io_chart_mode="total",
        )

        self.assertIn("initialHistoryPanelOpen: false", closed_render.html)
        self.assertIn("initialHistoryPanelOpen: true", open_render.html)

    async def test_estimate_and_export_reuse_cached_render_and_zip_artifacts(self) -> None:
        snapshot = build_snapshot()
        history_backend = CountingHistoryBackend()
        exporter = SnapshotExportService(Settings(), history_backend, templates)
        zip_build_calls = 0
        original_build_zip_archive = exporter._build_zip_archive

        def counting_build_zip_archive(html_filename: str, html_content: bytes) -> bytes:
            nonlocal zip_build_calls
            zip_build_calls += 1
            return original_build_zip_archive(html_filename, html_content)

        exporter._build_zip_archive = counting_build_zip_archive  # type: ignore[method-assign]

        estimate = await exporter.estimate_enclosure_snapshot_export(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
            packaging="auto",
        )
        artifact = await exporter.build_enclosure_snapshot_export(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
            packaging="auto",
        )

        self.assertTrue(estimate["ok"])
        self.assertGreater(artifact.size_bytes, 0)
        self.assertEqual(history_backend.scope_history_calls, 1)
        self.assertEqual(history_backend.last_window_hours, 24)
        self.assertEqual(zip_build_calls, 1)

    async def test_render_option_changes_reuse_cached_scope_history(self) -> None:
        snapshot = build_snapshot()
        history_backend = CountingHistoryBackend()
        exporter = SnapshotExportService(Settings(), history_backend, templates)

        narrow_window = await exporter.estimate_enclosure_snapshot_export(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
            packaging="auto",
        )
        average_chart = await exporter.estimate_enclosure_snapshot_export(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="average",
            packaging="auto",
        )

        self.assertTrue(narrow_window["ok"])
        self.assertTrue(average_chart["ok"])
        self.assertEqual(history_backend.scope_history_calls, 1)

    async def test_snapshot_export_omits_history_when_backend_is_unavailable(self) -> None:
        snapshot = build_snapshot()
        exporter = SnapshotExportService(Settings(), UnavailableHistoryBackend(), templates)

        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            history_panel_open=True,
            io_chart_mode="total",
        )

        self.assertFalse(rendered.history_available)
        self.assertEqual(rendered.export_meta["tracked_slots"], 0)
        self.assertEqual(rendered.export_meta["metric_sample_count"], 0)
        self.assertEqual(rendered.export_meta["event_count"], 0)
        self.assertIn("initialHistoryPanelOpen: false", rendered.html)

    async def test_snapshot_export_short_circuits_when_status_reports_history_unavailable(self) -> None:
        snapshot = build_snapshot()
        exporter = SnapshotExportService(Settings(), StatusUnavailableHistoryBackend(), templates)

        estimate = await exporter.estimate_enclosure_snapshot_export(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            history_panel_open=True,
            io_chart_mode="total",
            packaging="auto",
        )

        self.assertTrue(estimate["ok"])
        self.assertEqual(estimate["metric_sample_count"], 0)
        self.assertEqual(estimate["event_count"], 0)

    async def test_service_embeds_storage_view_runtime_smart_and_history(self) -> None:
        snapshot = build_snapshot()
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)

        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            storage_view_runtime=build_storage_view_runtime(),
            storage_view_smart_summary_cache=build_storage_view_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            history_panel_open=True,
            io_chart_mode="total",
        )

        self.assertIn("Boot SATADOMs", rendered.html)
        self.assertIn("preloadedStorageViewSmartSummaries", rendered.html)
        self.assertIn("SATADOM123456", rendered.html)
        self.assertIn("5000c500boot1234", rendered.html)
        self.assertEqual(rendered.export_meta["storage_view_count"], 1)
        self.assertEqual(rendered.export_meta["smart_summary_count"], 2)
        self.assertGreaterEqual(rendered.export_meta["metric_sample_count"], 4)
        self.assertIn("archive-core|storage-view:boot-doms|0", rendered.history_cache)
        self.assertTrue(rendered.history_cache["archive-core|storage-view:boot-doms|0"]["available"])

    async def test_storage_view_history_keys_a_bay_only_in_its_own_enclosure(self) -> None:
        # Front and rear enclosures both have a bay 3 holding different disks.
        runtime = build_storage_view_runtime()
        view = runtime.views[0]
        view.slots = [
            view.slots[0].model_copy(
                update={"snapshot_slot": 3, "snapshot_enclosure_id": "rear", "serial": "SANITIZED-REAR-3"}
            ),
            view.slots[0].model_copy(
                update={
                    "slot_index": 1,
                    "slot_label": "Boot B",
                    "snapshot_slot": 3,
                    "snapshot_enclosure_id": "front",
                    "serial": "SANITIZED-FRONT-3",
                }
            ),
        ]
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)

        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=build_snapshot(),
            smart_summary_cache=build_smart_summary_cache(),
            storage_view_runtime=runtime,
            storage_view_smart_summary_cache={},
            selected_slot=0,
            history_window_hours=24,
            history_panel_open=True,
            io_chart_mode="total",
        )

        rear_history = rendered.history_cache["archive-core|storage-view:boot-doms|0"]
        self.assertEqual((rear_history["enclosure_id"], rear_history["slot"]), ("storage-view:boot-doms", 0))
        front_history = rendered.history_cache["archive-core|front|3"]
        self.assertEqual((front_history["enclosure_id"], front_history["slot"]), ("front", 3))
        self.assertNotIn("archive-core|storage-view:boot-doms|1", rendered.history_cache)

    async def test_offline_export_of_a_layout_only_view_carries_no_automatic_identity(self) -> None:
        # Codex security P2 on #1070: the export embeds the same runtime the
        # page draws. A view pinned to a layout-only profile over a live
        # enclosure using another profile carries no device, serial or bay
        # link copied from the live slot at the same index.
        from app.config import StorageViewConfig
        from app.services.inventory import InventoryService
        from app.services.mapping_store import MappingStore
        from app.services.profile_registry import ProfileRegistry, UNIFI_LAYOUT_ONLY_PROFILE_IDS
        from app.services.slot_detail_store import SlotDetailStore

        for profile_id in sorted(UNIFI_LAYOUT_ONLY_PROFILE_IDS):
            with self.subTest(profile_id=profile_id), tempfile.TemporaryDirectory() as temp_dir:
                system = SystemConfig(id="archive-core", label="Archive CORE", truenas=TrueNASConfig(platform="core"))
                settings = Settings(systems=[system])
                service = InventoryService(
                    settings, system, AsyncMock(), AsyncMock(), None,
                    MappingStore(str(Path(temp_dir) / "slot_mappings.json")),
                    ProfileRegistry(settings),
                    SlotDetailStore(str(Path(temp_dir) / "slot_detail_cache.json")),
                )
                snapshot = build_snapshot()
                view = StorageViewConfig(
                    id="pinned-nvr", label="Pinned NVR", kind="ses_enclosure",
                    template_id="ses-auto", profile_id=profile_id,
                )
                runtime = StorageViewRuntimePayload(
                    system_id=system.id,
                    views=[service._build_ses_storage_view_runtime(view, snapshot)],
                )
                exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)
                rendered = await exporter.build_enclosure_snapshot_html(
                    request=build_request(),
                    snapshot=snapshot,
                    smart_summary_cache=build_smart_summary_cache(),
                    storage_view_runtime=runtime,
                    storage_view_smart_summary_cache={},
                    selected_slot=None,
                    selected_storage_view_id="pinned-nvr",
                    history_window_hours=24,
                    history_panel_open=False,
                    io_chart_mode="total",
                )
                marker = "storageViewsRuntime: "
                offset = rendered.html.index(marker) + len(marker)
                embedded = json.JSONDecoder().raw_decode(rendered.html[offset:])[0]
                exported = next(item for item in embedded["views"] if item["label"] == "Pinned NVR")
                for slot in exported["slots"]:
                    self.assertEqual(
                        (slot["occupied"], slot["device_name"], slot["serial"], slot["snapshot_slot"]),
                        (False, None, None, None),
                    )
                    self.assertTrue(slot["manual_mapping_only"])
                self.assertEqual(exported["matched_count"], 0)
                self.assertNotIn("ABC123456", json.dumps(exported))

    def test_request_sanitizes_selected_storage_view_id(self) -> None:
        payload = SnapshotExportRequest(selected_storage_view_id="  boot-doms  ")

        self.assertEqual(payload.selected_storage_view_id, "boot-doms")

    async def test_storage_view_selection_is_restored_in_snapshot_bootstrap(self) -> None:
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)

        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=build_snapshot(),
            smart_summary_cache=build_smart_summary_cache(),
            storage_view_runtime=build_storage_view_runtime(),
            storage_view_smart_summary_cache=build_storage_view_smart_summary_cache(),
            selected_slot=1,
            selected_storage_view_id="boot-doms",
            history_window_hours=24,
            history_panel_open=True,
            io_chart_mode="total",
        )

        self.assertIn('initialSelectedStorageViewId: "boot-doms"', rendered.html)
        self.assertIn("initialSelectedSlot: 1", rendered.html)
        self.assertEqual(rendered.export_meta["selected_storage_view_id"], "boot-doms")
        self.assertEqual(rendered.export_meta["selected_slot"], 1)

    async def test_missing_selected_storage_view_clears_live_slot_selection(self) -> None:
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)

        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=build_snapshot(),
            smart_summary_cache=build_smart_summary_cache(),
            storage_view_runtime=None,
            selected_slot=0,
            selected_storage_view_id="boot-doms",
            history_window_hours=24,
            history_panel_open=True,
            io_chart_mode="total",
        )

        self.assertIn("initialSelectedStorageViewId: null", rendered.html)
        self.assertIn("initialSelectedSlot: null", rendered.html)
        self.assertIn("initialHistoryPanelOpen: false", rendered.html)
        self.assertIsNone(rendered.export_meta["selected_storage_view_id"])
        self.assertIsNone(rendered.export_meta["selected_slot"])

    async def test_live_slot_selection_remains_unchanged_without_storage_view(self) -> None:
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)

        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=build_snapshot(),
            smart_summary_cache=build_smart_summary_cache(),
            selected_slot=0,
            selected_storage_view_id=None,
            history_window_hours=24,
            history_panel_open=True,
            io_chart_mode="total",
        )

        self.assertIn("initialSelectedStorageViewId: null", rendered.html)
        self.assertIn("initialSelectedSlot: 0", rendered.html)
        self.assertEqual(rendered.export_meta["selected_slot"], 0)

    async def test_render_cache_separates_live_and_storage_view_selection(self) -> None:
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)
        common = {
            "request": build_request(),
            "snapshot": build_snapshot(),
            "smart_summary_cache": build_smart_summary_cache(),
            "storage_view_runtime": build_storage_view_runtime(),
            "selected_slot": 0,
            "history_window_hours": 24,
            "history_panel_open": True,
            "io_chart_mode": "total",
        }

        live = await exporter.build_enclosure_snapshot_html(
            **common,
            selected_storage_view_id=None,
        )
        storage_view = await exporter.build_enclosure_snapshot_html(
            **common,
            selected_storage_view_id="boot-doms",
        )

        self.assertNotEqual(live.cache_key, storage_view.cache_key)
        self.assertIn("initialSelectedStorageViewId: null", live.html)
        self.assertIn('initialSelectedStorageViewId: "boot-doms"', storage_view.html)

    async def test_service_embeds_live_enclosure_snapshots_smart_and_history(self) -> None:
        snapshot = build_snapshot_with_rear_option()
        rear_snapshot = build_rear_snapshot()
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)

        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            live_enclosure_snapshots={
                "front": snapshot,
                "rear": rear_snapshot,
            },
            live_enclosure_smart_summary_cache={
                "front": build_smart_summary_cache(),
                "rear": build_rear_smart_summary_cache(),
            },
            storage_view_runtime=build_storage_view_runtime(),
            storage_view_smart_summary_cache=build_storage_view_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            history_panel_open=True,
            io_chart_mode="total",
        )

        self.assertIn("preloadedSnapshotsByEnclosure", rendered.html)
        self.assertIn("preloadedSnapshotSmartSummaries", rendered.html)
        self.assertIn("Rear Shelf", rendered.html)
        self.assertIn("REAR123456", rendered.html)
        self.assertEqual(rendered.export_meta["scope_kind"], "system")
        self.assertEqual(rendered.export_meta["enclosure_count"], 2)
        self.assertEqual(rendered.export_meta["storage_view_count"], 1)
        self.assertEqual(rendered.export_meta["visible_bay_count"], 2)
        self.assertEqual(rendered.export_meta["smart_summary_count"], 3)
        self.assertGreaterEqual(rendered.export_meta["metric_sample_count"], 6)
        self.assertIn("archive-core|front|0", rendered.history_cache)
        self.assertIn("archive-core|rear|0", rendered.history_cache)
        self.assertIn("archive-core|storage-view:boot-doms|0", rendered.history_cache)

    async def test_six_sixty_slot_enclosures_batch_history_for_estimate_and_export(self) -> None:
        class ControlledDateTime(datetime):
            current = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

            @classmethod
            def now(cls, tz=None):
                if tz is None:
                    return cls.current.replace(tzinfo=None)
                return cls.current.astimezone(tz)

        enclosure_options = [
            EnclosureOption(
                id=f"enc-{enclosure_index}",
                label=f"Enclosure {enclosure_index}",
                rows=5,
                columns=12,
                slot_count=60,
                slot_layout=[list(range(row * 12, (row + 1) * 12)) for row in range(5)],
            )
            for enclosure_index in range(6)
        ]
        snapshots: dict[str, InventorySnapshot] = {}
        for enclosure_index, enclosure in enumerate(enclosure_options):
            candidate = build_snapshot().model_copy(deep=True)
            candidate.selected_enclosure_id = enclosure.id
            candidate.selected_enclosure_label = enclosure.label
            candidate.enclosures = enclosure_options
            candidate.slots = [
                candidate.slots[0].model_copy(
                    update={
                        "slot": slot_number,
                        "slot_label": f"{slot_number:02d}",
                        "row_index": slot_number // 12,
                        "column_index": slot_number % 12,
                        "enclosure_id": enclosure.id,
                        "enclosure_label": enclosure.label,
                        "device_name": f"disk-{enclosure_index}-{slot_number}",
                        "serial": f"SYNTHETIC{enclosure_index:02d}{slot_number:04d}",
                    }
                )
                for slot_number in range(60)
            ]
            candidate.layout_rows = [list(range(row * 12, (row + 1) * 12)) for row in range(5)]
            candidate.layout_slot_count = 60
            candidate.layout_columns = 12
            candidate.summary.disk_count = 60
            candidate.summary.mapped_slot_count = 60
            candidate.summary.enclosure_count = 6
            snapshots[enclosure.id] = candidate

        sent_documents: list[dict[str, Any]] = []
        dispatch_times: list[datetime] = []
        history_backend = HistoryBackendClient(
            HistoryConfig(service_url="http://synthetic-history.invalid", timeout_seconds=10)
        )

        async def send_json(path: str, document: dict[str, Any]) -> dict[str, Any]:
            self.assertEqual(path, "/api/history/scopes/bundle")
            plan = build_history_read_plan(
                scopes=document["scopes"],
                metrics=document["metrics"],
                since=document["since"],
                event_limit=document["event_limit"],
                metric_limit=document["metric_limit"],
            )
            self.assertLessEqual(plan.scope_count, MAX_SCOPES)
            self.assertLessEqual(plan.target_count, MAX_TARGETS)
            self.assertLessEqual(plan.projected_event_rows, MAX_EVENT_ROWS)
            self.assertLessEqual(plan.projected_rows, MAX_RETURNED_ROWS)
            self.assertLessEqual(
                len(json.dumps(document, separators=(",", ":"), ensure_ascii=False).encode("utf-8")),
                MAX_REQUEST_BYTES,
            )
            sent_documents.append(document)
            dispatch_times.append(ControlledDateTime.current)
            if len(sent_documents) == 1:
                ControlledDateTime.current += timedelta(seconds=2)
            return {
                "configured": True,
                "available": True,
                "detail": None,
                "scopes": [
                    {
                        "system_id": scope["system_id"],
                        "enclosure_id": scope["enclosure_id"],
                        "histories": {
                            str(slot): {
                                "configured": True,
                                "available": True,
                                "detail": None,
                                "slot": slot,
                                "system_id": scope["system_id"],
                                "enclosure_id": scope["enclosure_id"],
                                "metrics": {},
                                "events": [],
                                "sample_counts": {},
                                "latest_values": {},
                            }
                            for slot in scope["slots"]
                        },
                    }
                    for scope in document["scopes"]
                ],
            }

        async def get_status() -> dict[str, Any]:
            return {"configured": True, "available": True, "detail": None}

        history_backend._send_json = send_json  # type: ignore[method-assign]
        history_backend.get_status = get_status  # type: ignore[method-assign]
        exporter = SnapshotExportService(Settings(), history_backend, templates)
        common_args = {
            "request": build_request(),
            "snapshot": snapshots["enc-0"],
            "live_enclosure_snapshots": snapshots,
            "selected_slot": 0,
            "history_window_hours": 8760,
            "history_panel_open": True,
            "io_chart_mode": "total",
            "packaging": "auto",
        }

        with patch("app.services.snapshot_export.datetime", ControlledDateTime), patch(
            "history_service.operation_bounds.datetime",
            ControlledDateTime,
        ):
            estimate = await exporter.estimate_enclosure_snapshot_export(**common_args)
            artifact = await exporter.build_enclosure_snapshot_export(**common_args)
        rendered = next(iter(EXPORT_RENDER_CACHE.values())).value

        self.assertTrue(estimate["ok"])
        self.assertGreater(artifact.size_bytes, 0)
        self.assertGreater(len(sent_documents), 1)
        self.assertEqual(
            sum(len(scope["slots"]) for document in sent_documents for scope in document["scopes"]),
            360,
        )
        self.assertEqual(
            [
                dispatch_time - datetime.fromisoformat(document["since"])
                for dispatch_time, document in zip(dispatch_times, sent_documents, strict=True)
            ],
            [timedelta(hours=8760)] * len(sent_documents),
        )
        self.assertEqual(len(rendered.history_cache), 360)

        sent_documents.clear()
        dispatch_times.clear()
        ControlledDateTime.current = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        with patch("app.services.snapshot_export.datetime", ControlledDateTime), patch(
            "history_service.operation_bounds.datetime",
            ControlledDateTime,
        ):
            await exporter._get_batched_scopes_history(
                scopes=[
                    {
                        "system_id": snapshot.selected_system_id or "",
                        "enclosure_id": snapshot.selected_enclosure_id,
                        "slots": [slot.slot for slot in snapshot.slots],
                    }
                    for snapshot in snapshots.values()
                ],
                window_hours=24,
                metrics=[
                    "temperature_c",
                    "bytes_read",
                    "bytes_written",
                    "annualized_bytes_read",
                    "annualized_bytes_written",
                    "power_on_hours",
                ],
                event_limit=11,
                metric_limit=15,
            )
        self.assertGreater(len(sent_documents), 1)
        self.assertEqual(
            [
                dispatch_time - datetime.fromisoformat(document["since"])
                for dispatch_time, document in zip(dispatch_times, sent_documents, strict=True)
            ],
            [timedelta(hours=24)] * len(sent_documents),
        )

    async def test_storage_view_export_redaction_covers_view_payloads(self) -> None:
        snapshot = build_snapshot()
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)

        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            storage_view_runtime=build_storage_view_runtime(),
            storage_view_smart_summary_cache=build_storage_view_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            history_panel_open=True,
            io_chart_mode="total",
            redact_sensitive=True,
        )

        self.assertEqual(rendered.export_meta["redaction"], "partial")
        self.assertIn("Boot SATADOMs", rendered.html)
        self.assertIn("...3456", rendered.html)
        self.assertNotIn("SATADOM123456", rendered.html)
        self.assertNotIn("5000c500boot1234", rendered.html)
        self.assertNotIn("Archive CORE", rendered.html)
        self.assertIn("host-01", rendered.html)
        self.assertEqual(rendered.export_meta["storage_view_count"], 1)

    async def test_live_enclosure_export_redaction_covers_extra_snapshots(self) -> None:
        snapshot = build_snapshot_with_rear_option()
        rear_snapshot = build_rear_snapshot()
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)

        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            live_enclosure_snapshots={
                "front": snapshot,
                "rear": rear_snapshot,
            },
            live_enclosure_smart_summary_cache={
                "front": build_smart_summary_cache(),
                "rear": build_rear_smart_summary_cache(),
            },
            selected_slot=0,
            history_window_hours=24,
            history_panel_open=True,
            io_chart_mode="total",
            redact_sensitive=True,
        )

        self.assertEqual(rendered.export_meta["redaction"], "partial")
        self.assertEqual(rendered.export_meta["enclosure_count"], 2)
        self.assertIn("enc-02", rendered.html)
        self.assertNotIn("Rear Shelf", rendered.html)
        self.assertNotIn("REAR123456", rendered.html)
        self.assertNotIn("5000c500rear1224", rendered.html)
        self.assertIn("host-01|enc-02|0", rendered.history_cache)

    async def test_dense_storage_view_history_is_downsampled_with_live_history(self) -> None:
        snapshot = build_snapshot()
        exporter = SnapshotExportService(
            Settings(),
            DenseHistoryBackend(),
            templates,
            size_limit_bytes=1024,
        )

        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            storage_view_runtime=build_storage_view_runtime(),
            storage_view_smart_summary_cache=build_storage_view_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            history_panel_open=True,
            io_chart_mode="average",
        )

        self.assertEqual(rendered.export_meta["storage_view_count"], 1)
        self.assertNotEqual(rendered.export_meta["downsampling_label"], "None")
        self.assertIn("averaged", rendered.export_meta["downsampling_note"])
        self.assertLess(rendered.export_meta["metric_sample_count"], 288 * 5 * 2)
        self.assertLess(rendered.export_meta["event_count"], 80 * 2)
        self.assertIn("archive-core|storage-view:boot-doms|0", rendered.history_cache)

    async def test_dense_live_enclosure_history_is_downsampled_with_storage_views(self) -> None:
        snapshot = build_snapshot_with_rear_option()
        rear_snapshot = build_rear_snapshot()
        exporter = SnapshotExportService(
            Settings(),
            DenseHistoryBackend(),
            templates,
            size_limit_bytes=1024,
        )

        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request(),
            snapshot=snapshot,
            smart_summary_cache=build_smart_summary_cache(),
            live_enclosure_snapshots={
                "front": snapshot,
                "rear": rear_snapshot,
            },
            live_enclosure_smart_summary_cache={
                "front": build_smart_summary_cache(),
                "rear": build_rear_smart_summary_cache(),
            },
            storage_view_runtime=build_storage_view_runtime(),
            storage_view_smart_summary_cache=build_storage_view_smart_summary_cache(),
            selected_slot=0,
            history_window_hours=24,
            history_panel_open=True,
            io_chart_mode="average",
        )

        self.assertEqual(rendered.export_meta["enclosure_count"], 2)
        self.assertEqual(rendered.export_meta["storage_view_count"], 1)
        self.assertNotEqual(rendered.export_meta["downsampling_label"], "None")
        self.assertIn("averaged", rendered.export_meta["downsampling_note"])
        self.assertLess(rendered.export_meta["metric_sample_count"], 288 * 5 * 3)
        self.assertLess(rendered.export_meta["event_count"], 80 * 3)
        self.assertIn("archive-core|rear|0", rendered.history_cache)
        self.assertIn("archive-core|storage-view:boot-doms|0", rendered.history_cache)


class SnapshotExportPendingWorkTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        EXPORT_HISTORY_CACHE.clear()
        EXPORT_RENDER_CACHE.clear()
        EXPORT_ZIP_CACHE.clear()

    @staticmethod
    def coordinator(
        *,
        concurrency: int = 1,
        pending: int = 2,
        retained_bytes: int = 8 * 1024 * 1024,
    ) -> Any:
        return snapshot_export.SnapshotExportWorkCoordinator(
            max_concurrency=concurrency,
            max_pending_keys=pending,
            max_retained_bytes=retained_bytes,
        )

    async def test_deferred_admission_charges_measured_bytes_above_reservation(self) -> None:
        coordinator = self.coordinator(pending=8, retained_bytes=32)
        retained_during_work: list[int] = []

        async def work() -> str:
            retained_during_work.append(coordinator.retained_bytes)
            return "done"

        result = await coordinator.run_deferred(
            key_factory=lambda: "large-render",
            reservation_bytes=4,
            retained_bytes=24,
            work=work,
        )

        self.assertEqual(result, "done")
        self.assertEqual(retained_during_work, [24])
        self.assertEqual(coordinator.pending_key_count, 0)
        self.assertEqual(coordinator.retained_bytes, 0)

    async def test_deferred_admission_releases_reservation_when_measured_bytes_exceed_cap(self) -> None:
        coordinator = self.coordinator(pending=8, retained_bytes=10)

        with self.assertRaises(snapshot_export.SnapshotExportBusyError):
            await coordinator.run_deferred(
                key_factory=lambda: "oversized-render",
                reservation_bytes=4,
                retained_bytes=11,
                work=lambda: asyncio.sleep(0),
            )

        self.assertEqual(coordinator.pending_key_count, 0)
        self.assertEqual(coordinator.retained_bytes, 0)

    async def test_saturated_request_rejects_before_hostname_or_cache_key_traversal(self) -> None:
        coordinator = self.coordinator(pending=1, retained_bytes=1024)
        occupied = asyncio.Event()
        release = asyncio.Event()

        async def hold() -> None:
            occupied.set()
            await release.wait()

        holder = asyncio.create_task(
            coordinator.run(key="occupied", retained_bytes=1, work=hold)
        )
        await occupied.wait()
        exporter = SnapshotExportService(
            Settings(), FakeHistoryBackend(), templates, work_coordinator=coordinator
        )  # type: ignore[arg-type]
        hosts = [f"node-{index}.example.test" for index in range(256)]
        try:
            with (
                patch.object(exporter, "_build_render_work_key") as work_key,
                patch.object(exporter, "_render_work_retained_bytes") as retained,
                self.assertRaises(snapshot_export.SnapshotExportBusyError),
            ):
                await exporter.build_enclosure_snapshot_html(
                    request=build_request(),
                    snapshot=build_snapshot(),
                    smart_summary_cache=build_smart_summary_cache(),
                    selected_slot=0,
                    history_window_hours=24,
                    io_chart_mode="average",
                    configured_hostnames=hosts,
                )
            work_key.assert_not_called()
            retained.assert_not_called()
            self.assertEqual(coordinator.pending_key_count, 1)
        finally:
            release.set()
            await holder

    async def test_byte_saturated_request_rejects_before_hostname_or_cache_key_traversal(self) -> None:
        coordinator = self.coordinator(
            concurrency=1,
            pending=8,
            retained_bytes=32 * 1024 * 1024,
        )
        occupied = asyncio.Event()
        release = asyncio.Event()

        async def hold() -> None:
            occupied.set()
            await release.wait()

        holder = asyncio.create_task(
            coordinator.run(
                key="occupied",
                retained_bytes=29 * 1024 * 1024,
                work=hold,
            )
        )
        await occupied.wait()
        exporter = SnapshotExportService(
            Settings(), FakeHistoryBackend(), templates, work_coordinator=coordinator
        )  # type: ignore[arg-type]
        hosts = [f"node-{index}.example.test" for index in range(256)]
        try:
            with (
                patch.object(exporter, "_build_render_work_key") as work_key,
                patch.object(exporter, "_render_work_retained_bytes") as retained,
                self.assertRaises(snapshot_export.SnapshotExportBusyError),
            ):
                await asyncio.wait_for(
                    exporter.build_enclosure_snapshot_html(
                        request=build_request(),
                        snapshot=build_snapshot(),
                        smart_summary_cache=build_smart_summary_cache(),
                        selected_slot=0,
                        history_window_hours=24,
                        io_chart_mode="average",
                        configured_hostnames=hosts,
                    ),
                    timeout=0.1,
                )
            work_key.assert_not_called()
            retained.assert_not_called()
            self.assertEqual(coordinator.pending_key_count, 1)
        finally:
            release.set()
            await holder

    async def test_process_wide_active_and_queued_ceiling_spans_service_instances(self) -> None:
        coordinator = self.coordinator(concurrency=1, pending=2)
        first_started = threading.Event()
        second_started = threading.Event()
        release_first = threading.Event()
        release_second = threading.Event()
        render_calls = 0

        def controlled_render(*_args: Any, **_kwargs: Any) -> str:
            nonlocal render_calls
            render_calls += 1
            if render_calls == 1:
                first_started.set()
                release_first.wait(timeout=wait_bounds.HANG_TIMEOUT_SECONDS)
            else:
                second_started.set()
                release_second.wait(timeout=wait_bounds.HANG_TIMEOUT_SECONDS)
            return f"<html>render {render_calls}</html>"

        with patch.object(snapshot_export, "EXPORT_WORK_COORDINATOR", coordinator):
            first_exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)  # type: ignore[arg-type]
            second_exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)  # type: ignore[arg-type]
        self.assertIs(first_exporter._work_coordinator, second_exporter._work_coordinator)
        first_exporter._render_template_with_assets = controlled_render  # type: ignore[method-assign]
        second_exporter._render_template_with_assets = controlled_render  # type: ignore[method-assign]
        common = {
            "request": build_request(),
            "snapshot": build_snapshot(),
            "smart_summary_cache": build_smart_summary_cache(),
            "selected_slot": 0,
            "history_window_hours": 24,
            "io_chart_mode": "total",
        }
        first = asyncio.create_task(
            first_exporter.build_enclosure_snapshot_html(**common, history_panel_open=False)
        )
        self.assertTrue(await asyncio.to_thread(first_started.wait, wait_bounds.HANG_TIMEOUT_SECONDS))
        second = asyncio.create_task(
            second_exporter.build_enclosure_snapshot_html(**common, history_panel_open=True)
        )
        await asyncio.sleep(0)
        self.assertEqual(coordinator.active_count, 1)
        self.assertEqual(coordinator.queued_count, 1)
        self.assertEqual(coordinator.pending_key_count, 2)
        third_args = {**common, "io_chart_mode": "average"}
        with self.assertRaises(snapshot_export.SnapshotExportBusyError):
            await second_exporter.build_enclosure_snapshot_html(
                **third_args,
                history_panel_open=False,
            )
        self.assertEqual(render_calls, 1)
        release_first.set()
        self.assertTrue(await asyncio.to_thread(second_started.wait, wait_bounds.HANG_TIMEOUT_SECONDS))
        release_second.set()
        await asyncio.gather(first, second)
        self.assertEqual(coordinator.pending_key_count, 0)

    async def test_equal_nonidentical_requests_single_flight_without_second_slot(self) -> None:
        coordinator = self.coordinator(concurrency=1, pending=2)
        exporter = SnapshotExportService(
            Settings(), FakeHistoryBackend(), templates, work_coordinator=coordinator
        )  # type: ignore[arg-type]
        started = threading.Event()
        release = threading.Event()
        render_calls = 0

        def controlled_render(*_args: Any, **_kwargs: Any) -> str:
            nonlocal render_calls
            render_calls += 1
            started.set()
            release.wait(timeout=wait_bounds.HANG_TIMEOUT_SECONDS)
            return "<html>one semantic render</html>"

        exporter._render_template_with_assets = controlled_render  # type: ignore[method-assign]
        first_snapshot = build_snapshot()
        second_snapshot = first_snapshot.model_copy(deep=True)
        first_cache = build_smart_summary_cache()
        second_cache = json.loads(json.dumps(first_cache))
        first = asyncio.create_task(
            exporter.build_enclosure_snapshot_html(
                request=build_request(),
                snapshot=first_snapshot,
                smart_summary_cache=first_cache,
                selected_slot=0,
                selected_storage_view_id="".join(("boot", "-", "doms")),
                history_window_hours=24,
                io_chart_mode="total",
                configured_hostnames=["node-a.example.test"],
            )
        )
        self.assertTrue(await asyncio.to_thread(started.wait, wait_bounds.HANG_TIMEOUT_SECONDS))
        second = asyncio.create_task(
            exporter.build_enclosure_snapshot_html(
                request=build_request(),
                snapshot=second_snapshot,
                smart_summary_cache=second_cache,
                selected_slot=0,
                selected_storage_view_id="boot-doms".encode().decode(),
                history_window_hours=24,
                io_chart_mode="to" + "tal",
                configured_hostnames=list(["node-a.example.test"]),
            )
        )
        await asyncio.sleep(0)
        self.assertEqual(coordinator.pending_key_count, 1)
        self.assertGreater(coordinator.retained_bytes, 0)
        self.assertEqual(render_calls, 1)
        release.set()
        first_result, second_result = await asyncio.gather(first, second)
        self.assertIs(first_result, second_result)
        self.assertEqual(render_calls, 1)
        self.assertEqual(coordinator.pending_key_count, 0)
        self.assertEqual(coordinator.retained_bytes, 0)

    async def test_pending_tasks_and_retained_intermediate_bytes_are_bounded(self) -> None:
        coordinator = self.coordinator(concurrency=1, pending=3, retained_bytes=10)
        release = asyncio.Event()

        async def hold() -> bytes:
            await release.wait()
            return b"done"

        first = asyncio.create_task(
            coordinator.run(key="first", retained_bytes=6, work=hold)
        )
        await asyncio.sleep(0)
        with self.assertRaises(snapshot_export.SnapshotExportBusyError):
            await coordinator.run(key="second", retained_bytes=5, work=hold)
        self.assertEqual(coordinator.pending_key_count, 1)
        self.assertEqual(coordinator.retained_bytes, 6)
        release.set()
        await first
        self.assertEqual(coordinator.pending_key_count, 0)
        self.assertEqual(coordinator.retained_bytes, 0)

    async def test_queued_cancellation_removes_work_before_it_runs(self) -> None:
        coordinator = self.coordinator(concurrency=1, pending=2, retained_bytes=10)
        active_started = asyncio.Event()
        release = asyncio.Event()
        queued_ran = False

        async def active_work() -> None:
            active_started.set()
            await release.wait()

        async def queued_work() -> None:
            nonlocal queued_ran
            queued_ran = True

        active = asyncio.create_task(
            coordinator.run(key="active", retained_bytes=3, work=active_work)
        )
        await active_started.wait()
        queued = asyncio.create_task(
            coordinator.run(key="queued", retained_bytes=4, work=queued_work)
        )
        await asyncio.sleep(0)
        self.assertEqual(coordinator.queued_count, 1)
        queued.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await queued
        await asyncio.sleep(0)
        self.assertFalse(queued_ran)
        self.assertEqual(coordinator.pending_key_count, 1)
        self.assertEqual(coordinator.retained_bytes, 3)
        release.set()
        await active

    async def test_repeated_running_cancellation_retains_admission_until_executor_finishes(self) -> None:
        coordinator = self.coordinator(concurrency=1, pending=1, retained_bytes=10)
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def worker() -> str:
            entered.set()
            release.wait(timeout=wait_bounds.HANG_TIMEOUT_SECONDS)
            finished.set()
            return "done"

        async def work() -> str:
            return await asyncio.to_thread(worker)

        caller = asyncio.create_task(
            coordinator.run(key="running", retained_bytes=7, work=work)
        )
        self.assertTrue(await asyncio.to_thread(entered.wait, wait_bounds.HANG_TIMEOUT_SECONDS))
        caller.cancel()
        await asyncio.sleep(0)
        caller.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await caller
        self.assertEqual(coordinator.pending_key_count, 1)
        self.assertEqual(coordinator.active_count, 1)
        self.assertEqual(coordinator.retained_bytes, 7)
        with self.assertRaises(snapshot_export.SnapshotExportBusyError):
            await coordinator.run(key="replacement", retained_bytes=1, work=work)
        release.set()
        self.assertTrue(await asyncio.to_thread(finished.wait, wait_bounds.HANG_TIMEOUT_SECONDS))
        # The executor reports the finished worker to the loop from its own
        # thread, so wait for the release rather than a fixed loop count (#1177).
        await wait_bounds.wait_until(lambda: coordinator.pending_key_count == 0)
        self.assertEqual(coordinator.pending_key_count, 0)
        self.assertEqual(coordinator.active_count, 0)

    async def test_cancelled_caller_consumes_late_executor_exception(self) -> None:
        coordinator = self.coordinator(concurrency=1, pending=1, retained_bytes=10)
        entered = threading.Event()
        release = threading.Event()
        loop_errors: list[dict[str, Any]] = []

        def worker() -> None:
            entered.set()
            release.wait(timeout=wait_bounds.HANG_TIMEOUT_SECONDS)
            raise RuntimeError("synthetic late export failure")

        async def work() -> None:
            await asyncio.to_thread(worker)

        loop = asyncio.get_running_loop()
        prior_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))
        try:
            caller = asyncio.create_task(
                coordinator.run(key="late-failure", retained_bytes=1, work=work)
            )
            self.assertTrue(await asyncio.to_thread(entered.wait, wait_bounds.HANG_TIMEOUT_SECONDS))
            operation = next(iter(coordinator._pending.values())).task
            self.assertIsNotNone(operation)
            caller.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await caller
            release.set()
            # The executor reports the worker's exception to the loop from its
            # own thread, so wait for the release rather than a fixed loop count.
            await wait_bounds.wait_until(lambda: coordinator.pending_key_count == 0)
            await asyncio.sleep(0)
        finally:
            release.set()
            loop.set_exception_handler(prior_handler)
        self.assertEqual(coordinator.pending_key_count, 0)
        self.assertEqual(loop_errors, [])
        assert operation is not None
        self.assertFalse(operation._log_traceback)

    def test_request_caps_every_field_used_by_export_identity(self) -> None:
        payload = SnapshotExportRequest(
            selected_slot=65535,
            selected_storage_view_id="v" * 256,
            history_window_hours=None,
            io_chart_mode="average",
            enclosure_ids=[f"enclosure-{index}" for index in range(128)],
            storage_view_ids=[f"view-{index}" for index in range(128)],
        )
        self.assertEqual(payload.history_window_hours, 24 * 365)
        self.assertEqual(len(payload.enclosure_ids), 128)
        self.assertEqual(len(payload.storage_view_ids), 128)
        self.assertEqual(
            SnapshotExportRequest(enclosure_ids=["x" * 300]).enclosure_ids,
            ["x" * 256],
        )
        invalid_payloads = (
            {"selected_slot": -1},
            {"selected_slot": 65536},
            {"selected_storage_view_id": "v" * 257},
            {"history_window_hours": 0},
            {"history_window_hours": 8761},
            {"io_chart_mode": "unbounded"},
            {"enclosure_ids": [str(index) for index in range(129)]},
            {"storage_view_ids": [str(index) for index in range(129)]},
        )
        for invalid in invalid_payloads:
            with self.subTest(field=next(iter(invalid))):
                with self.assertRaises(ValidationError):
                    SnapshotExportRequest(**invalid)

    def test_service_defensively_caps_history_window_used_by_cache_keys(self) -> None:
        self.assertEqual(
            SnapshotExportService._normalize_history_window_hours(None),
            24 * 365,
        )
        self.assertEqual(
            SnapshotExportService._normalize_history_window_hours(10**12),
            24 * 365,
        )


class SnapshotRedactorIdentifierKeyTests(unittest.TestCase):
    def test_partial_redaction_never_reuses_alias_shaped_system_or_enclosure_ids(self) -> None:
        snapshot = build_snapshot()
        snapshot.selected_system_id = "host-01"
        snapshot.selected_system_label = "host-01"
        snapshot.systems = [
            SystemOption(id="host-01", label="host-01"),
            SystemOption(id="host-02", label="host-02"),
        ]
        snapshot.selected_enclosure_id = "enc-01"
        snapshot.selected_enclosure_label = "enc-01"
        snapshot.enclosures = [
            EnclosureOption(id="enc-01", label="enc-01"),
            EnclosureOption(id="enc-02", label="enc-02"),
        ]
        snapshot.slots[0].enclosure_id = "enc-01"
        snapshot.slots[0].enclosure_label = "enc-01"

        redacted = SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot)

        system_aliases = {system.id for system in redacted.systems}
        enclosure_aliases = {enclosure.id for enclosure in redacted.enclosures}
        self.assertTrue(system_aliases.isdisjoint({"host-01", "host-02"}))
        self.assertTrue(enclosure_aliases.isdisjoint({"enc-01", "enc-02"}))
        self.assertEqual(len(system_aliases), 2)
        self.assertEqual(len(enclosure_aliases), 2)

    def test_partial_redaction_reserves_alias_shaped_ids_from_extra_payloads(self) -> None:
        snapshot = build_snapshot()
        extra_payload = {
            "system_id": "host-01",
            "enclosure_id": "enc-01",
            "detail": "moved from host-01 through enc-01",
        }

        redactor = SnapshotRedactor(snapshot, {}, {}, extra_payloads=[extra_payload])
        redacted_snapshot = redactor.redact_snapshot(snapshot)
        redacted_extra = redactor.redact_object(extra_payload)

        self.assertNotEqual(redacted_snapshot.selected_system_id, "host-01")
        self.assertNotEqual(redacted_snapshot.selected_enclosure_id, "enc-01")
        self.assertNotEqual(redacted_extra["system_id"], "host-01")
        self.assertNotEqual(redacted_extra["enclosure_id"], "enc-01")
        self.assertNotIn("host-01", redacted_extra["detail"])
        self.assertNotIn("enc-01", redacted_extra["detail"])

    def test_partial_redaction_reserves_raw_ids_across_alias_namespaces(self) -> None:
        snapshot = build_snapshot()
        snapshot.selected_system_id = "enc-01"
        snapshot.selected_system_label = "System One"
        snapshot.systems = [SystemOption(id="enc-01", label="System One")]
        snapshot.selected_enclosure_id = "host-01"
        snapshot.selected_enclosure_label = "Enclosure One"
        snapshot.enclosures = [EnclosureOption(id="host-01", label="Enclosure One")]
        snapshot.slots[0].enclosure_id = "host-01"
        snapshot.slots[0].enclosure_label = "Enclosure One"

        redacted = SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot)

        self.assertEqual(redacted.selected_system_id, "host-02")
        self.assertEqual(redacted.selected_enclosure_id, "enc-02")

    def test_partial_redaction_reserves_cross_namespace_ids_case_insensitively(self) -> None:
        snapshot = build_snapshot()
        snapshot.selected_system_id = "ENC-01"
        snapshot.selected_system_label = "System One"
        snapshot.systems = [SystemOption(id="ENC-01", label="System One")]
        snapshot.selected_enclosure_id = "HOST-01"
        snapshot.selected_enclosure_label = "Enclosure One"
        snapshot.enclosures = [EnclosureOption(id="HOST-01", label="Enclosure One")]
        snapshot.slots[0].enclosure_id = "HOST-01"
        snapshot.slots[0].enclosure_label = "Enclosure One"

        redacted = SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot)

        self.assertEqual(redacted.selected_system_id, "host-02")
        self.assertEqual(redacted.selected_enclosure_id, "enc-02")

    def test_partial_redaction_dynamic_aliases_share_raw_id_reservations(self) -> None:
        enclosure_first = SnapshotRedactor(build_snapshot(), {}, {})
        enclosure_first.redact_object({"enclosure_id": "HOST-02"})
        redacted_system = enclosure_first.redact_object({"system_id": "late-system"})

        system_first = SnapshotRedactor(build_snapshot(), {}, {})
        system_first.redact_object({"system_id": "ENC-02"})
        redacted_enclosure = system_first.redact_object({"enclosure_id": "late-enclosure"})

        self.assertEqual(redacted_system["system_id"], "host-03")
        self.assertEqual(redacted_enclosure["enclosure_id"], "enc-03")

    def test_alias_shaped_zero_suffix_ids_are_redacted_in_fields_and_free_text(self) -> None:
        history_cache = {
            "0": {
                "system_id": "host-00",
                "enclosure_id": "enc-00",
                "detail": "moved from host-00 through enc-00",
            }
        }
        redactor = SnapshotRedactor(build_snapshot(), history_cache, {})

        redacted = redactor.redact_history_cache(history_cache)
        system_alias = redacted["0"]["system_id"]
        enclosure_alias = redacted["0"]["enclosure_id"]

        self.assertNotEqual(system_alias, "host-00")
        self.assertNotEqual(enclosure_alias, "enc-00")
        self.assertEqual(
            redacted["0"]["detail"],
            f"moved from {system_alias} through {enclosure_alias}",
        )

    def test_actual_numeric_and_address_zero_sentinels_are_preserved(self) -> None:
        zero_forms = (
            "0",
            "0000",
            "0x0000000000000000",
            "00:00:00:00:00:00",
            "00-00-00-00-00-00",
            "0.0.0.0",
            "::",
        )
        redactor = SnapshotRedactor(build_snapshot(), {}, {})

        for zero_form in zero_forms:
            with self.subTest(zero_form=zero_form):
                payload = {
                    "system_id": zero_form,
                    "enclosure_id": zero_form,
                    "serial": zero_form,
                    "sas_address": zero_form,
                }
                self.assertEqual(redactor.redact_object(payload), payload)

    def test_partial_redaction_does_not_replace_identifier_substrings(self) -> None:
        snapshot = build_snapshot()
        matching_timestamp = datetime(2026, 9, 2, 0, 1, tzinfo=timezone.utc)
        snapshot.last_updated = matching_timestamp
        snapshot.generated_at = matching_timestamp
        snapshot.slots[0].raw_status = {
            "sas_address_hint": "00:01",
            "message": "observed 2026-09-02T00:01:00Z",
        }

        redacted = SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot)

        self.assertNotEqual(redacted.slots[0].raw_status["sas_address_hint"], "00:01")
        self.assertEqual(
            redacted.slots[0].raw_status["message"],
            "observed 2026-09-02T00:01:00Z",
        )

    def test_partial_redaction_does_not_collect_low_entropy_sentinel_tokens(self) -> None:
        snapshot = build_snapshot()
        snapshot.slots[0].raw_status = {
            "sas_address_hint": "0",
            "message": "slot 10 observed at 2026-09-02T00:00:00Z",
        }

        redacted = SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot)

        self.assertEqual(redacted.slots[0].raw_status["sas_address_hint"], "0")
        self.assertEqual(
            redacted.slots[0].raw_status["message"],
            "slot 10 observed at 2026-09-02T00:00:00Z",
        )

    def test_partial_redaction_masks_hint_and_linux_blockdevice_identifier_keys(self) -> None:
        snapshot = build_snapshot()
        slot = snapshot.slots[0]
        slot.serial = "MAINSERIAL0001"
        slot.sas_address = "0x5000c500a1b2c3d4"
        slot.raw_status = {
            # BMC / Quantastor correlation hints carry their own identifiers.
            "serial_hint": "BMCSERIAL9999",
            "sas_address_hint": "5000c500a1b2c3e0",
            # Linux SCALE/generic slots embed the lsblk summary and sysfs transport address.
            "transport_address": "0x5000c500a1b2c3f1",
            "linux_blockdevice": {
                "wwn": "0x5000c500a1b2c3d5",
                "partuuid": "3f2504e0-4f89-11d3-9a0c-0305e82c3301",
                "serial": "MAINSERIAL0001",
            },
        }

        redacted = SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot)
        raw_status = redacted.slots[0].raw_status

        self.assertEqual(raw_status["serial_hint"], "...9999")
        self.assertEqual(raw_status["sas_address_hint"], "5000...c3e0")
        self.assertEqual(raw_status["transport_address"], "0x50...c3f1")
        self.assertEqual(raw_status["linux_blockdevice"]["wwn"], "0x50...c3d5")
        self.assertEqual(raw_status["linux_blockdevice"]["partuuid"], "3f25...3301")
        # Mirrored copies of one serial must not widen the disclosed prefix.
        self.assertEqual(raw_status["linux_blockdevice"]["serial"], "...0001")
        self.assertEqual(redacted.slots[0].serial, "...0001")
        for original in (
            "BMCSERIAL9999",
            "5000c500a1b2c3e0",
            "0x5000c500a1b2c3f1",
            "0x5000c500a1b2c3d5",
            "3f2504e0-4f89-11d3-9a0c-0305e82c3301",
        ):
            self.assertNotIn(original, redacted.model_dump_json())

    def test_partial_redaction_disambiguates_distinct_serials_with_the_same_suffix(self) -> None:
        snapshot = build_snapshot()
        snapshot.slots[0].serial = "FIRSTSERIAL0001"
        snapshot.slots[0].raw_status = {"serial_hint": "SECONDSERIAL0001"}

        redacted = SnapshotRedactor(snapshot, {}, {}).redact_snapshot(snapshot)

        self.assertEqual(redacted.slots[0].serial, "FI...0001")
        self.assertEqual(redacted.slots[0].raw_status["serial_hint"], "SE...0001")

    def test_short_unknown_system_and_enclosure_ids_are_removed_from_free_text(self) -> None:
        history_cache = {
            "0": {
                "system_id": "unvr",
                "enclosure_id": "252",
                "detail": "moved from unvr enclosure 252",
            }
        }
        redactor = SnapshotRedactor(build_snapshot(), history_cache, {})

        redacted = redactor.redact_history_cache(history_cache)
        system_alias = redacted["0"]["system_id"]
        enclosure_alias = redacted["0"]["enclosure_id"]

        self.assertRegex(system_alias, r"^host-\d{2}$")
        self.assertRegex(enclosure_alias, r"^enc-\d{2}$")
        self.assertEqual(
            redacted["0"]["detail"],
            f"moved from {system_alias} enclosure {enclosure_alias}",
        )
        self.assertNotIn("unvr", json.dumps(redacted))
        self.assertNotIn('"252"', json.dumps(redacted))

    def test_storage_view_runtime_identifiers_and_binding_lists_are_redacted(self) -> None:
        snapshot = build_snapshot()
        runtime = StorageViewRuntimePayload(
            system_id="secondary-node-01",
            system_label="Secondary Storage Node",
            views=[
                StorageViewRuntimeView(
                    id="secondary-view",
                    label="Secondary View",
                    kind="nvme_carrier",
                    template_id="nvme-4",
                    slot_layout=[[0]],
                    source="inventory_binding",
                    backing_enclosure_id="offline-shelf-02",
                    backing_enclosure_label="Offline Expansion Shelf",
                    binding=StorageViewBindingRequest(
                        mode="serial",
                        target_system_id="peer-node-03",
                        enclosure_ids=["offline-shelf-02", "secondary-shelf-03"],
                        serials=["ABSENTBOUND9001", "ACTIVEBOUND9002"],
                    ),
                    notes=[
                        "Bound to ABSENTBOUND9001 on offline-shelf-02 / Offline Expansion Shelf for peer-node-03",
                    ],
                    matched_count=1,
                    slot_count=1,
                    slots=[
                        StorageViewRuntimeSlot(
                            slot_index=0,
                            slot_label="Bay 1",
                            target_system_id="peer-node-03",
                            target_system_label="Peer Storage Node",
                            occupied=True,
                            state="matched",
                            source="snapshot_slot",
                            snapshot_slot=0,
                            snapshot_enclosure_id="offline-shelf-02",
                            serial="ACTIVEBOUND9002",
                        ),
                    ],
                ),
            ],
        )
        runtime_payload = runtime.model_dump(mode="json")
        redactor = SnapshotRedactor(snapshot, {}, {}, extra_payloads=[runtime_payload])
        redacted = redactor.redact_object(runtime_payload)
        serialized = json.dumps(redacted)

        for raw_identifier in (
            "secondary-node-01",
            "Secondary Storage Node",
            "offline-shelf-02",
            "Offline Expansion Shelf",
            "secondary-shelf-03",
            "peer-node-03",
            "Peer Storage Node",
            "ABSENTBOUND9001",
            "ACTIVEBOUND9002",
        ):
            self.assertNotIn(raw_identifier, serialized)

        view = redacted["views"][0]
        slot = view["slots"][0]
        self.assertRegex(redacted["system_id"], r"^host-\d{2}$")
        self.assertRegex(redacted["system_label"], r"^host-\d{2}$")
        self.assertRegex(view["backing_enclosure_id"], r"^enc-\d{2}$")
        self.assertRegex(view["backing_enclosure_label"], r"^enc-\d{2}$")
        self.assertEqual(view["binding"]["enclosure_ids"][0], view["backing_enclosure_id"])
        self.assertEqual(slot["snapshot_enclosure_id"], view["backing_enclosure_id"])
        self.assertRegex(view["binding"]["enclosure_ids"][1], r"^enc-\d{2}$")
        self.assertNotEqual(view["binding"]["enclosure_ids"][1], view["backing_enclosure_id"])
        self.assertRegex(view["binding"]["target_system_id"], r"^host-\d{2}$")
        self.assertEqual(slot["target_system_id"], view["binding"]["target_system_id"])
        self.assertRegex(slot["target_system_label"], r"^host-\d{2}$")
        self.assertEqual(view["binding"]["serials"], ["...9001", "...9002"])
        self.assertEqual(slot["serial"], "...9002")
        self.assertEqual(
            view["notes"][0],
            f"Bound to ...9001 on {view['backing_enclosure_id']} / "
            f"{view['backing_enclosure_label']} for {view['binding']['target_system_id']}",
        )

    def test_storage_view_runtime_export_redacts_identifiers_end_to_end(self) -> None:
        snapshot = build_snapshot()
        runtime = StorageViewRuntimePayload(
            system_id="host-01",
            system_label="Offline System Label",
            views=[
                StorageViewRuntimeView(
                    id="offline-view",
                    label="Offline View",
                    kind="nvme_carrier",
                    template_id="nvme-4",
                    slot_layout=[[0]],
                    source="inventory_binding",
                    backing_enclosure_id="enc-01",
                    backing_enclosure_label="Offline Enclosure Label",
                    binding=StorageViewBindingRequest(
                        mode="serial",
                        target_system_id="target-host-99",
                        enclosure_ids=["enc-01", "offline-enc-99"],
                        serials=["ABSENTSERIAL7777", "BOUNDSERIAL8888"],
                    ),
                    matched_count=1,
                    slot_count=1,
                    slots=[
                        StorageViewRuntimeSlot(
                            slot_index=0,
                            slot_label="Bay 1",
                            target_system_id="target-host-99",
                            target_system_label="Target Host Label",
                            occupied=True,
                            state="matched",
                            source="snapshot_slot",
                            snapshot_slot=0,
                            snapshot_enclosure_id="enc-01",
                            serial="BOUNDSERIAL8888",
                        ),
                    ],
                ),
            ],
        )
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)  # type: ignore[arg-type]
        rendered = asyncio.run(
            exporter.build_enclosure_snapshot_html(
                request=build_request(),
                snapshot=snapshot,
                storage_view_runtime=runtime,
                selected_slot=None,
                history_window_hours=None,
                io_chart_mode="total",
                redact_sensitive=True,
            )
        )
        marker = "    storageViewsRuntime: "
        offset = rendered.html.index(marker) + len(marker)
        embedded_runtime = json.JSONDecoder().raw_decode(rendered.html[offset:])[0]

        for raw_identifier in (
            "Offline System Label",
            "Offline Enclosure Label",
            "target-host-99",
            "Target Host Label",
            "offline-enc-99",
            "ABSENTSERIAL7777",
            "BOUNDSERIAL8888",
        ):
            self.assertNotIn(raw_identifier, rendered.html)

        view = embedded_runtime["views"][0]
        slot = view["slots"][0]
        self.assertNotEqual(embedded_runtime["system_id"], "host-01")
        self.assertNotEqual(view["backing_enclosure_id"], "enc-01")
        self.assertEqual(view["binding"]["enclosure_ids"][0], view["backing_enclosure_id"])
        self.assertEqual(slot["snapshot_enclosure_id"], view["backing_enclosure_id"])
        self.assertEqual(slot["target_system_id"], view["binding"]["target_system_id"])
        self.assertEqual(view["binding"]["serials"], ["...7777", "...8888"])
        self.assertEqual(slot["serial"], "...8888")


class SnapshotRedactorHostnameFormTests(unittest.TestCase):
    @staticmethod
    def _redactor_for(config_host: str) -> SnapshotRedactor:
        return SnapshotRedactor(
            build_snapshot(),
            {},
            {},
            configured_hostnames=collect_configured_hostnames(
                SystemConfig(
                    id="archive-core",
                    label="Archive CORE",
                    truenas=TrueNASConfig(host=config_host),
                ).model_dump(mode="json")
            ),
        )

    def test_short_configured_hostname_also_redacts_its_fqdn(self) -> None:
        redactor = self._redactor_for("https://nas206:8443")

        self.assertEqual(
            redactor.redact_object("SSH timed out for nas206.lab.invalid"),
            "SSH timed out for host-01",
        )
        self.assertEqual(
            redactor.redact_object("nas206-mgmt and xnas206 stay literal"),
            "nas206-mgmt and xnas206 stay literal",
        )

    def test_fqdn_configured_hostname_also_redacts_its_short_name(self) -> None:
        redactor = self._redactor_for("https://nas207.lab.invalid:8443/api/v2")

        self.assertEqual(
            redactor.redact_object("collector on nas207 failed"),
            "collector on host-01 failed",
        )
        self.assertEqual(
            redactor.redact_object("collector on nas207.lab.invalid failed"),
            "collector on host-01 failed",
        )

    def test_configured_hostname_redaction_keeps_the_url_port_and_path(self) -> None:
        redactor = self._redactor_for("https://nas208.lab.invalid")

        self.assertEqual(
            redactor.redact_object("see https://nas208.lab.invalid:8443/ui and nas208:22"),
            "see https://host-01:8443/ui and host-01:22",
        )

    def test_unknown_system_id_in_history_rows_gets_a_freshly_minted_alias(self) -> None:
        history_cache = {
            "0": {"system_id": "other-box", "detail": "slot moved from other-box shelf"}
        }
        redactor = SnapshotRedactor(build_snapshot(), history_cache, {})

        redacted = redactor.redact_history_cache(history_cache)
        again = redactor.redact_history_cache(history_cache)
        minted = redacted["0"]["system_id"]

        self.assertNotIn("other-box", json.dumps(redacted))
        self.assertRegex(minted, r"^host-\d{2}$")
        self.assertNotEqual(minted, "host-01")
        self.assertEqual(redacted["0"]["detail"], f"slot moved from {minted} shelf")
        self.assertEqual(again["0"]["system_id"], minted)

    def test_dotted_system_label_is_redacted_with_its_domain_suffix(self) -> None:
        snapshot = build_snapshot()
        snapshot.systems[0].label = "nas209.lab"
        snapshot.selected_system_label = "nas209.lab"
        snapshot.warnings = ["collector on nas209.lab.invalid failed"]
        redactor = SnapshotRedactor(snapshot, {}, {})

        redacted = redactor.redact_snapshot(snapshot)

        self.assertEqual(redacted.warnings, ["collector on host-01 failed"])


async def build_bounded_history_fixture(*, metric_count=16, event_count=12,
                                        scope_kind="virtual", redact=False, selected_view="boot",
                                        bound_view_id="bound"):
    """Real disposable store -> route -> client -> HTML, with only transport replaced."""
    from contextlib import closing

    for cache in (EXPORT_HISTORY_CACHE, EXPORT_RENDER_CACHE, EXPORT_ZIP_CACHE):
        cache.clear()
    snapshot = build_snapshot()
    snapshot.selected_system_id = "host.example.test"
    snapshot.selected_system_label = "Synthetic host"
    snapshot.systems = [SystemOption(id="host.example.test", label="Synthetic host", platform="linux")]
    snapshot.sources = {}
    snapshot.warnings = []
    snapshot.slots[0].serial = "SANITIZED-EXPORT-PHYSICAL"
    snapshot.last_updated = datetime.now(timezone.utc)
    rear = snapshot.model_copy(deep=True)
    rear.selected_enclosure_id = "rear"
    rear.selected_enclosure_label = "Synthetic rear"
    rear.slots[0].enclosure_id = "rear"
    runtime = StorageViewRuntimePayload(
        system_id=snapshot.selected_system_id,
        view_order=["view:boot", "enclosure:front", "view:nvme", f"view:{bound_view_id}"],
        default_selection=f"view:{bound_view_id}",
        views=[StorageViewRuntimeView(
            id=view_id, label=f"Synthetic {view_id}", kind=kind, template_id=template,
            slot_layout=[[0]], slot_count=1, matched_count=1,
            backing_enclosure_id="front",
            slots=[StorageViewRuntimeSlot(
                slot_index=0, slot_label="00", occupied=True, state="matched",
                source="snapshot_slot" if bound else "inventory_candidate",
                snapshot_slot=0 if bound else None,
                snapshot_enclosure_id="front" if bound else None,
                device_name="disk0",
                serial=f"SANITIZED-EXPORT-{view_id.upper()}", temperature_c=temperature,
            )],
        ) for view_id, kind, template, bound, temperature in (
            ("boot", "boot_devices", "boot-devices-2", False, 41),
            ("nvme", "nvme_carrier", "nvme-4", False, 42),
            (bound_view_id, "boot_devices", "boot-devices-2", True, 37),
        )],
    )
    enclosures = ["front"]
    if scope_kind == "multiple":
        enclosures.append("rear")
    if scope_kind == "virtual":
        enclosures.extend(["storage-view:boot", "storage-view:nvme"])
    client = HistoryBackendClient(HistoryConfig(service_url="http://history.example.test"))
    wire = []
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as directory:
        store = HistoryStore(str(Path(directory) / "history.db"))
        with closing(store._connect()) as connection:
            for enclosure in enclosures:
                for metric in ("temperature_c", "bytes_read", "bytes_written", "annualized_bytes_read",
                               "annualized_bytes_written", "power_on_hours"):
                    for index in range(metric_count):
                        value = {"storage-view:boot": 41, "storage-view:nvme": 42, "rear": 38}.get(enclosure, 37)
                        connection.execute(
                            "INSERT INTO metric_samples (observed_at, system_id, enclosure_key, "
                            "enclosure_id, slot, slot_label, metric_name, value_real) VALUES (?,?,?,?,?,?,?,?)",
                            ((now - timedelta(minutes=index + 1)).isoformat(), snapshot.selected_system_id,
                             enclosure, enclosure, 0, "00", metric, value),
                        )
                for index in range(event_count):
                    connection.execute(
                        "INSERT INTO slot_events (observed_at, system_id, enclosure_key, enclosure_id, "
                        "slot, slot_label, event_type, details_json) VALUES (?,?,?,?,?,?,?,?)",
                        ((now - timedelta(minutes=index + 1)).isoformat(), snapshot.selected_system_id,
                         enclosure, enclosure, 0, "00", "slot_state_changed", "{}"),
                    )
            connection.commit()

        async def send(path, document):
            assert path == "/api/history/scopes/bundle"
            response = await history_main.scopes_history_bundle(
                test_history_bulk_bounds.HistoryBulkRouteBoundsTests._request(json.dumps(document).encode())
            )
            assert response.status_code == 200, response.body
            payload = json.loads(bytes(response.body))
            wire.append((document, payload))
            return payload

        async def fetch(path, **kwargs):
            assert path == "/healthz"
            return {"available": True}

        exporter = SnapshotExportService(Settings(), client, templates)
        arguments: dict[str, Any] = dict(request=build_request(), snapshot=snapshot, selected_slot=0,
                         history_window_hours=24, history_panel_open=True, io_chart_mode="total",
                         redact_sensitive=redact)
        if scope_kind == "multiple":
            arguments["live_enclosure_snapshots"] = {"front": snapshot, "rear": rear}
        if scope_kind == "virtual":
            arguments.update(storage_view_runtime=runtime, selected_storage_view_id=selected_view)
        with patch.object(history_main, "store", store), patch.object(client, "_send_json", side_effect=send), \
                patch.object(client, "_fetch_json", side_effect=fetch):
            rendered = await exporter.build_enclosure_snapshot_html(**arguments)
            packaged = await exporter.build_enclosure_snapshot_export(**arguments)
            assert packaged.content == rendered.html.encode("utf-8")
            estimate = await exporter.estimate_enclosure_snapshot_export(**arguments)
        with closing(store._connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM metric_samples").fetchone()[0] == len(enclosures) * 6 * metric_count
            assert connection.execute("SELECT COUNT(*) FROM slot_events").fetchone()[0] == len(enclosures) * event_count
        return rendered, estimate, wire


class HistoryResponseContractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.client = HistoryBackendClient(HistoryConfig(service_url="http://synthetic-history.invalid"))
        self.since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        self.clear_caches()
        self.addCleanup(self.clear_caches)

    @staticmethod
    def clear_caches() -> None:
        for cache in (EXPORT_HISTORY_CACHE, EXPORT_RENDER_CACHE, EXPORT_ZIP_CACHE):
            cache.clear()

    async def export(self, snapshot, *, redact_sensitive=False, multiple=False):
        exporter = SnapshotExportService(Settings(), self.client, templates)
        return await exporter.build_enclosure_snapshot_html(
            request=build_request(), snapshot=snapshot,
            live_enclosure_snapshots=({"front": snapshot, "rear": build_rear_snapshot()} if multiple else {"front": snapshot}),
            selected_slot=0,
            history_window_hours=24, history_panel_open=True, io_chart_mode="total",
            redact_sensitive=redact_sensitive,
        )

    async def test_missing_or_malformed_coverage_is_unverified_not_complete(self) -> None:
        for coverage in (None, {}, {"events": True, "metrics": {"temperature_c": "yes"}}):
            with self.subTest(coverage=coverage):
                raw = {"scopes": [{"system_id": "synthetic", "enclosure_id": "front", "histories": {
                    "0": {"metrics": {"temperature_c": []}, "coverage": coverage},
                }}]}
                with patch.object(self.client, "_send_json", AsyncMock(return_value=raw)):
                    histories = await self.client.get_scope_history(
                        system_id="synthetic", enclosure_id="front", slots=[0], window_hours=24,
                        metrics=["temperature_c"], event_limit=11, metric_limit=15,
                    )
                self.assertEqual(histories[0].get("coverage"),
                                 {"events": "unknown", "metrics": {"temperature_c": "unknown"}})
                exporter = SnapshotExportService(Settings(), self.client, templates)
                _, meta = exporter._prepare_history_cache_for_export(
                    {"synthetic|front|0": histories[0]}, history_window_hours=24,
                    reference_time=datetime.now(timezone.utc), target_points_per_series=None, max_events_per_slot=None,
                )
                self.assertEqual(meta["coverage"], "unknown")
                self.assertNotIn("Every recorded sample", meta["note"])

        reference_time = datetime(2026, 1, 1, 0, 4, tzinfo=timezone.utc)
        samples = [
            {"observed_at": reference_time.replace(minute=minute).isoformat(), "value": minute}
            for minute in (1, 2, 3)
        ]
        exporter = SnapshotExportService(Settings(), self.client, templates)
        _, meta = exporter._prepare_history_cache_for_export(
            {"synthetic|front|0": {"available": True, "metrics": {"temperature_c": samples}}},
            history_window_hours=24,
            reference_time=reference_time,
            target_points_per_series=1,
            max_events_per_slot=None,
        )
        self.assertEqual(meta["coverage"], "unknown")
        self.assertIn("averaged", meta["coverage_note"])

    async def test_bounded_history_coverage_real_export_and_estimate(self) -> None:
        for scope_kind in ("single", "multiple", "virtual"):
            for metric_count, event_count in ((14, 10), (15, 11), (16, 11), (15, 12), (16, 12), (0, 0)):
                with self.subTest(scope=scope_kind, metrics=metric_count, events=event_count):
                    rendered, estimate, wire = await build_bounded_history_fixture(
                        metric_count=metric_count, event_count=event_count, scope_kind=scope_kind,
                    )
                    expected = "truncated" if metric_count > 15 or event_count > 11 else "complete"
                    self.assertEqual(rendered.export_meta.get("history_coverage"), expected)
                    self.assertEqual(estimate.get("history_coverage"), expected)
                    self.assertEqual(estimate.get("history_coverage_note"), rendered.export_meta["history_coverage_note"])
                    self.assertIn(rendered.export_meta["history_coverage_note"], rendered.html)
                    if expected == "truncated":
                        self.assertNotIn("Every recorded sample is included", rendered.export_meta["downsampling_note"])
                        self.assertNotIn("full history detail", rendered.html)
                    for history in rendered.history_cache.values():
                        self.assertEqual(history["system_id"], "host.example.test")
                        self.assertEqual(len(history["events"]), min(event_count, 11))
                        for samples in history["metrics"].values():
                            self.assertEqual(len(samples), min(metric_count, 15))
                        self.assertEqual(history["coverage"]["events"],
                                         "truncated" if event_count > 11 else "complete")
                        self.assertEqual(set(history["coverage"]["metrics"].values()),
                                         {"truncated" if metric_count > 15 else "complete"})
                    self.assertEqual(len(wire), 2 if scope_kind == "virtual" else 1)
                    for document, response in wire:
                        self.assertEqual((document["metric_limit"], document["event_limit"]), (15, 11))
                        plan = build_history_read_plan(**document)
                        self.assertLessEqual(response["budget"]["returned_row_count"], plan.projected_rows)
                        self.assertLessEqual(plan.projected_rows, MAX_RETURNED_ROWS)
                        self.assertLessEqual(len(json.dumps(document).encode()), MAX_REQUEST_BYTES)

    async def test_virtual_history_redaction_matches_runtime_targets(self) -> None:
        for redact in (False, True):
            for selected in ("boot", "nvme", "bound"):
                with self.subTest(redact=redact, selected=selected):
                    rendered, _, _ = await build_bounded_history_fixture(redact=redact, selected_view=selected)
                    runtime = json.loads(re.search(r"storageViewsRuntime: (.*),\n", rendered.html)[1])
                    self.assertEqual(len({view["id"] for view in runtime["views"]}), 3)
                    runtime_view_ids = {view["id"] for view in runtime["views"]}
                    ordered_view_ids = {
                        item.removeprefix("view:")
                        for item in runtime["view_order"]
                        if item.startswith("view:")
                    }
                    self.assertEqual(ordered_view_ids, runtime_view_ids)
                    self.assertIn(runtime["default_selection"].removeprefix("view:"), runtime_view_ids)
                    targets = []
                    for view in runtime["views"]:
                        slot = view["slots"][0]
                        enclosure = view["backing_enclosure_id"] if slot["snapshot_slot"] is not None else f"storage-view:{view['id']}"
                        key = f"{rendered.snapshot.selected_system_id}|{enclosure}|0"
                        self.assertIn(key, rendered.history_cache)
                        targets.append(key)
                    self.assertEqual(len(set(targets)), 3)
                    self.assertEqual(rendered.export_meta["selected_storage_view_id"],
                                     runtime["views"][("boot", "nvme", "bound").index(selected)]["id"])
                    if redact:
                        self.assertTrue({"boot", "nvme", "bound"}.isdisjoint(runtime_view_ids))
                        self.assertNotIn("host.example.test", rendered.html)
                        self.assertNotIn('"enclosure_id": "front"', rendered.html)

    async def test_redacted_view_order_survives_view_id_equal_to_enclosure_id(self) -> None:
        # A saved view may share its id with a physical enclosure. Token
        # redaction must not rewrite that view's order entry to the enclosure
        # alias before the storage-view alias lookup.
        rendered, _, _ = await build_bounded_history_fixture(redact=True, bound_view_id="front")
        runtime = json.loads(re.search(r"storageViewsRuntime: (.*),\n", rendered.html)[1])
        exported_ids = [view["id"] for view in runtime["views"]]
        self.assertEqual(len(set(exported_ids)), 3)
        self.assertNotIn("front", exported_ids)
        self.assertEqual(
            runtime["view_order"],
            [f"view:{exported_ids[0]}", runtime["view_order"][1], f"view:{exported_ids[1]}", f"view:{exported_ids[2]}"],
        )
        self.assertTrue(runtime["view_order"][1].startswith("enclosure:"))
        self.assertNotEqual(runtime["view_order"][1].removeprefix("enclosure:"), exported_ids[2])
        self.assertEqual(runtime["default_selection"], f"view:{exported_ids[2]}")

    async def test_real_bulk_handler_store_client_export_keeps_available_history_and_identity(self) -> None:
        snapshot = build_snapshot()
        with tempfile.TemporaryDirectory() as directory:
            store = HistoryStore(str(Path(directory) / "history.db"))
            with store._connect() as connection:
                connection.execute(
                    "INSERT INTO metric_samples (observed_at, system_id, enclosure_key, "
                    "enclosure_id, slot, slot_label, metric_name, value_real) VALUES (?,?,?,?,?,?,?,?)",
                    ((datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
                     snapshot.selected_system_id, "front", "front", 0, "00", "temperature_c", 37.0),
                )
                connection.execute(
                    "INSERT INTO metric_samples (observed_at, system_id, enclosure_key, "
                    "enclosure_id, slot, slot_label, metric_name, value_real) VALUES (?,?,?,?,?,?,?,?)",
                    ((datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
                     snapshot.selected_system_id, "rear", "rear", 0, "00", "temperature_c", 42.0),
                )
                connection.commit()

            async def send(path, document):
                self.assertEqual(path, "/api/history/scopes/bundle")
                response = await history_main.scopes_history_bundle(
                    test_history_bulk_bounds.HistoryBulkRouteBoundsTests._request(json.dumps(document).encode())
                )
                self.assertEqual(response.status_code, 200, response.body)
                return json.loads(bytes(response.body))

            with patch.object(history_main, "store", store), patch.object(self.client, "_send_json", side_effect=send) as sent:
                for multiple, redact in ((False, False), (False, True), (True, False), (True, True)):
                    with self.subTest(multiple=multiple, redact=redact):
                        self.clear_caches()
                        rendered = await self.export(
                            build_snapshot_with_rear_option() if multiple else snapshot,
                            redact_sensitive=redact, multiple=multiple,
                        )
                        self.assertTrue(rendered.history_available)
                        self.assertIn("initialHistoryPanelOpen: true", rendered.html)
                        system_id = rendered.snapshot.selected_system_id
                        enclosure_id = rendered.snapshot.selected_enclosure_id
                        key = SnapshotExportService._build_history_cache_key(system_id, enclosure_id, 0)
                        history = rendered.history_cache[key]
                        self.assertTrue(history["available"])
                        self.assertTrue(history["configured"])
                        self.assertEqual((history["system_id"], history["enclosure_id"], history["slot"]),
                                         (system_id, enclosure_id, 0))
                        self.assertEqual(history["metrics"]["temperature_c"][0]["value"], 37.0)
                        self.assertEqual(history["sample_counts"]["temperature_c"], 1)
                        sampled = [item for item in rendered.history_cache.values()
                                   if item.get("sample_counts", {}).get("temperature_c")]
                        self.assertEqual(sorted(item["latest_values"]["temperature_c"] for item in sampled),
                                         [37.0, 42.0] if multiple else [37.0])
                        self.assertEqual(len({item["enclosure_id"] for item in sampled}), 2 if multiple else 1)
                        for item in sampled:
                            self.assertTrue(item["available"])
                            self.assertEqual(item["system_id"], system_id)
                            cache_key = SnapshotExportService._build_history_cache_key(
                                item["system_id"], item["enclosure_id"], item["slot"],
                            )
                            self.assertEqual(rendered.history_cache[cache_key], item)
                self.assertEqual(sent.await_count, 4)

    async def test_transport_outage_survives_single_scope_adapter_without_fanout(self) -> None:
        with (
            patch.object(self.client, "_send_json", side_effect=HistoryBackendUnavailableError("synthetic secret")) as sent,
            patch.object(self.client, "_fetch_json", AsyncMock()) as fetched,
        ):
            result = await self.client.get_scope_history(
                system_id="synthetic", enclosure_id="front", slots=[0, 1, 0],
                window_hours=24, metrics=["temperature_c"], event_limit=0, metric_limit=1,
            )
        self.assertEqual(set(result), {0, 1})
        for slot, history in result.items():
            self.assertFalse(history["available"])
            self.assertEqual(history["detail"], HISTORY_BACKEND_FAILURE_DETAIL)
            self.assertEqual((history["system_id"], history["enclosure_id"], history["slot"]),
                             ("synthetic", "front", slot))
        sent.assert_awaited_once()
        fetched.assert_not_awaited()
        self.assertNotIn("synthetic secret", str(result))

    async def test_transport_outage_export_stays_unavailable(self) -> None:
        with patch.object(self.client, "_send_json", side_effect=HistoryBackendUnavailableError("offline")):
            rendered = await self.export(build_snapshot())
        self.assertFalse(rendered.history_available)
        self.assertTrue(rendered.history_cache)
        self.assertTrue(all(not history["available"] for history in rendered.history_cache.values()))

    async def test_malformed_inner_slot_collections_fail_before_export(self) -> None:
        snapshot = build_snapshot()
        valid = {
            "metrics": {},
            "events": [],
            "sample_counts": {},
            "latest_values": {},
            "disk_history": {},
        }
        for replacement in (
            {"metrics": "malformed-nonempty"},
            {"metrics": {"temperature_c": ["not-a-sample"]}},
            {"events": {"bad": "shape"}},
            {"events": ["not-an-event"]},
        ):
            response = {
                "scopes": [
                    {
                        "system_id": snapshot.selected_system_id,
                        "enclosure_id": snapshot.selected_enclosure_id,
                        "histories": {"0": {**valid, **replacement}},
                    }
                ]
            }
            with self.subTest(replacement=replacement), patch.object(
                self.client,
                "_send_json",
                AsyncMock(return_value=response),
            ):
                self.clear_caches()
                with self.assertRaisesRegex(HistoryBackendResponseError, "malformed slot history"):
                    await self.export(snapshot)

    async def test_partial_response_matches_scope_identity_and_marks_missing_slots_unavailable(self) -> None:
        scopes = [
            {"system_id": "synthetic", "enclosure_id": "front", "slots": [0, 1]},
            {"system_id": "synthetic", "enclosure_id": "rear", "slots": [0]},
            {"system_id": "other", "enclosure_id": None, "slots": [0]},
        ]
        raw = {"budget": {"target_count": 4}, "scopes": [
            {"system_id": "synthetic", "enclosure_id": "rear", "histories": {
                "0": {"available": False, "detail": "History unavailable.", "metrics": {}}}},
            {"system_id": "synthetic", "enclosure_id": "front", "histories": {
                "0": {"metrics": {"temperature_c": []}, "disk_history": {"followed": True}},
                "999": {"metrics": {}}}},
        ]}
        with patch.object(self.client, "_send_json", AsyncMock(return_value=raw)) as sent:
            result = await self.client.get_scopes_history(
                scopes=scopes, since=self.since, metrics=["temperature_c"], event_limit=0, metric_limit=1,
            )
        self.assertEqual(result["budget"], raw["budget"])
        self.assertEqual(len(result["scopes"]), 3)
        for expected, actual in zip(scopes, result["scopes"], strict=True):
            self.assertEqual((actual["system_id"], actual["enclosure_id"]),
                             (expected["system_id"], expected["enclosure_id"]))
            self.assertEqual(set(actual["histories"]), {str(slot) for slot in expected["slots"]})
            for slot, history in actual["histories"].items():
                self.assertEqual((history["system_id"], history["enclosure_id"], history["slot"]),
                                 (expected["system_id"], expected["enclosure_id"], int(slot)))
        front, rear, missing = result["scopes"]
        self.assertTrue(front["histories"]["0"]["available"])
        self.assertTrue(front["histories"]["0"]["disk_history"]["followed"])
        self.assertFalse(front["histories"]["1"]["available"])
        self.assertFalse(rear["histories"]["0"]["available"])
        self.assertEqual(rear["histories"]["0"]["detail"], "History unavailable.")
        self.assertFalse(missing["histories"]["0"]["available"])
        sent.assert_awaited_once()

    async def test_explicit_unavailability_at_each_layer_is_not_promoted_to_success(self) -> None:
        for layer in ("response", "scope", "slot"):
            with self.subTest(layer=layer):
                history = {"metrics": {}}
                scope = {"system_id": "synthetic", "enclosure_id": "front", "histories": {"0": history}}
                raw = {"scopes": [scope]}
                {"response": raw, "scope": scope, "slot": history}[layer].update(
                    available=False, detail="History unavailable."
                )
                with patch.object(self.client, "_send_json", AsyncMock(return_value=raw)):
                    result = await self.client.get_scope_history(
                        system_id="synthetic", enclosure_id="front", slots=[0],
                        window_hours=24, metrics=["temperature_c"], event_limit=0, metric_limit=1,
                    )
                self.assertFalse(result[0]["available"])
                self.assertEqual(result[0]["detail"], "History unavailable.")


class SnapshotExportPerformanceAndParityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        for cache in (EXPORT_HISTORY_CACHE, EXPORT_RENDER_CACHE, EXPORT_ZIP_CACHE):
            cache.clear()
        self.addCleanup(self._clear_caches)

    @staticmethod
    def _clear_caches() -> None:
        for cache in (EXPORT_HISTORY_CACHE, EXPORT_RENDER_CACHE, EXPORT_ZIP_CACHE):
            cache.clear()

    @staticmethod
    def _reference_redact_string(redactor: SnapshotRedactor, value: str) -> str:
        """Sequential per-token regex baseline for exact byte-for-byte parity checks."""
        redacted = value
        for original, replacement in redactor.token_replacements:
            if original.casefold() in redactor.configured_hostname_keys:
                pattern = re.compile(
                    rf"(?<![A-Za-z0-9_.-]){re.escape(original)}{snapshot_export.FQDN_CONTINUATION_PATTERN}(?![A-Za-z0-9_-])",
                    re.IGNORECASE,
                )
                redacted = pattern.sub(lambda _match: replacement, redacted)
            elif original and original in redacted:
                continuation = (
                    snapshot_export.FQDN_CONTINUATION_PATTERN
                    if "." in original and original in redactor.system_aliases
                    else ""
                )
                pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(original)}{continuation}(?![A-Za-z0-9])")
                redacted = pattern.sub(lambda _match: replacement, redacted)
        redacted = snapshot_export.IPV4_RANGE_PATTERN.sub(redactor._redact_ipv4_range_match, redacted)
        return snapshot_export.IP_ADDRESS_PATTERN.sub(redactor._redact_address_match, redacted)

    def test_precompiled_redactor_matches_reference_loop_for_overlapping_special_chars_and_case(self) -> None:
        snapshot = build_snapshot()
        snapshot.systems = [
            SystemOption(id="box.dept", label="box.dept", platform="linux"),
            SystemOption(id="tn.lab", label="tn.lab", platform="linux"),
        ]
        snapshot.selected_system_id = "box.dept"
        snapshot.selected_system_label = "box.dept"
        snapshot.enclosures = [
            EnclosureOption(id="nas01.mgmt", label="Front Shelf", raw_label="shelf+[01](a.b)$^?"),
            EnclosureOption(id="nas01.shelf", label="box.dept.enc", raw_label="rack\\1*test"),
        ]
        snapshot.slots[0].serial = "SANITIZED-ALPHA-123456"
        snapshot.slots[0].raw_status = {"serial_hint": "SANITIZED-ALPHA"}
        redactor = SnapshotRedactor(
            snapshot,
            {"0": {"serial": "SER 654321"}},
            {},
            configured_hostnames=["nas01.mgmt.example.com", "nas01.lab.invalid", "nas01"],
        )

        samples = [
            "nas01.mgmt.example.com",  # Case A: FQDN host vs shorter non-host prefix
            "nas01.Front Shelf",  # Case B: host prefix + space-bearing token
            "tn.lab.SER 654321",  # Case C: dotted system alias + serial with space
            "polled NAS01.LAB.INVALID and nas01.extra.invalid at 192.0.2.10",
            "polled nas01.lab.\u0131nvalid non-ascii casefold edge",
            "nas01-mgmt and xnas01 stay literal while nas01:22 redacts",
            "enclosure nas01.shelf on box.dept.enc and box.dept.other and box.dept",
            "special chars shelf+[01](a.b)$^? and rack\\1*test in message",
            "overlapping SANITIZED-ALPHA-123456 beside SANITIZED-ALPHA",
            "timestamp 2026-09-02T12:34:56+00:00 mac aa:bb:cc:dd:ee:ff range 192.0.2.1-192.0.2.9",
            "clean prose without sensitive tokens",
        ]
        for text in samples:
            with self.subTest(text=text):
                self.assertEqual(redactor.redact_object(text), self._reference_redact_string(redactor, text))
        self.assertEqual(redactor.redact_object("nas01.mgmt.example.com"), redactor.system_aliases["nas01"])
        self.assertEqual(redactor.redact_object("nas01.Front Shelf"), redactor.system_aliases["nas01"])
        self.assertEqual(redactor.redact_object("tn.lab.SER 654321"), f"{redactor.system_aliases['tn.lab']}....4321")

        # After warm-up, redacting additional strings must not recompile regexes.
        with patch.object(snapshot_export.re, "compile", wraps=re.compile) as compile_spy:
            for index in range(25):
                self.assertEqual(
                    redactor.redact_object(f"event {index} on NAS01.lab.invalid"),
                    f"event {index} on {redactor.system_aliases['nas01']}",
                )
        compile_spy.assert_not_called()

        # Deterministic 5,000-case differential fuzz against the exact sequential reference.
        import random

        rng = random.Random(1719)
        atoms = [
            "nas01", "NAS01", "nas01.mgmt", "nas01.mgmt.example.com", "NAS01.LAB.INVALID",
            "Front Shelf", "tn.lab", "tn.lab.extra", "box.dept", "box.dept.enc",
            "SER 654321", "SANITIZED-ALPHA", "SANITIZED-ALPHA-123456",
            "shelf+[01](a.b)$^?", "rack\\1*test", "nas01-mgmt", "xnas01", "192.0.2.10", "clean", "foo",
        ]
        seps = ["", ".", "-", "_", " ", ":", "/", ".extra."]
        for _ in range(5000):
            parts = [rng.choice(atoms) for _ in range(rng.randint(1, 4))]
            text = "".join(p + (rng.choice(seps) if i + 1 < len(parts) else "") for i, p in enumerate(parts))
            self.assertEqual(redactor.redact_object(text), self._reference_redact_string(redactor, text), msg=text)

    def test_long_serial_is_redacted_without_building_a_prefilter(self) -> None:
        serial = "SANITIZED-" + "x" * 512 + "1234"
        redactor = SnapshotRedactor(build_snapshot(), {"0": {"serial": serial}}, {})
        with patch.object(redactor, "_build_trie_pattern", side_effect=AssertionError("oversized token entered trie")):
            self.assertEqual(redactor.redact_object(f"replaced {serial}"), "replaced ...1234")

    def test_precompiled_redactor_invalidates_cache_on_dynamic_token_registration(self) -> None:
        redactor = SnapshotRedactor(build_snapshot(), {}, {})
        self.assertEqual(redactor.redact_object("baseline prose"), "baseline prose")
        before_tokens = list(redactor.token_replacements)

        with patch.object(snapshot_export.re, "compile", wraps=re.compile) as compile_spy:
            minted = redactor.redact_object({"enclosure_id": "2"})["enclosure_id"]
            again = redactor.redact_object({"enclosure_id": "2"})["enclosure_id"]
            prose = redactor.redact_object("bay 2 ok")
        compile_spy.assert_not_called()
        self.assertRegex(minted, r"^enc-\d{2}$")
        self.assertEqual(again, minted)
        self.assertEqual(redactor.token_replacements, before_tokens)
        self.assertEqual(prose, "bay 2 ok")

        redactor.enclosure_aliases["late-shelf-99"] = "enc-99"
        redactor.token_replacements = redactor._build_token_replacements()
        self.assertEqual(redactor.redact_object("moved disk into late-shelf-99"), "moved disk into enc-99")

    def test_dump_model_cached_rejects_stale_id_collision(self) -> None:
        snap_a, snap_b = build_snapshot(), build_snapshot()
        snap_b.selected_system_label = "Different Host"
        cache: dict[int, tuple[Any, dict[str, Any]]] = {id(snap_b): (snap_a, {"stale": True})}
        dumped = SnapshotExportService._dump_model_cached(snap_b, cache)
        self.assertEqual(dumped["selected_system_label"], "Different Host")
        redactor = SnapshotRedactor(snap_a, {}, {}, _precomputed_snapshot_dumps={id(snap_b): (snap_a, {"stale": True})})
        self.assertEqual(redactor._dump_snapshot(snap_b)["selected_system_label"], "Different Host")

    async def test_oversize_redacted_export_redacts_history_once_and_deduplicates_model_dumps(self) -> None:
        snapshot = build_snapshot()
        exporter = SnapshotExportService(
            Settings(),
            DenseHistoryBackend(),  # type: ignore[arg-type]
            templates,
            size_limit_bytes=1,
        )
        original_dump = InventorySnapshot.model_dump
        dump_count = 0

        def counting_dump(model: InventorySnapshot, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal dump_count
            dump_count += 1
            return original_dump(model, *args, **kwargs)

        with (
            patch.object(
                SnapshotRedactor, "redact_history_cache", autospec=True, side_effect=SnapshotRedactor.redact_history_cache
            ) as redact_history,
            patch.object(InventorySnapshot, "model_dump", counting_dump),
        ):
            rendered = await exporter.build_enclosure_snapshot_html(
                request=build_request(),
                snapshot=snapshot,
                smart_summary_cache=build_smart_summary_cache(),
                selected_slot=0,
                history_window_hours=24,
                io_chart_mode="total",
                redact_sensitive=True,
                configured_hostnames=["storage-host.example.test"],
            )

        self.assertEqual(redact_history.call_count, 1)
        # 1 raw dump + 1 redacted dump across cache key, retained bytes, redactor, context, and cache sizing.
        self.assertLessEqual(dump_count, 2)
        self.assertNotEqual(rendered.export_meta["downsampling_label"], "None")
        self.assertNotIn("Archive CORE", rendered.html)
        self.assertNotIn("ABC123456", rendered.html)

    async def test_redacted_export_offloads_redaction_and_serialization_without_blocking_event_loop(self) -> None:
        snapshot = build_snapshot()
        exporter = SnapshotExportService(
            Settings(),
            DenseHistoryBackend(),  # type: ignore[arg-type]
            templates,
        )
        loop = asyncio.get_running_loop()
        loop_released = threading.Event()
        original_redact_object = SnapshotRedactor.redact_object
        first_call = True

        def blocking_redact_object(redactor: SnapshotRedactor, value: Any, path: tuple[Any, ...] = ()) -> Any:
            nonlocal first_call
            if first_call:
                first_call = False
                loop.call_soon_threadsafe(loop_released.set)
                if not loop_released.wait(timeout=wait_bounds.HANG_TIMEOUT_SECONDS):
                    raise AssertionError("SnapshotRedactor execution blocked the event loop")
            return original_redact_object(redactor, value, path)

        ticks = 0
        stop = False

        async def concurrent_ticker() -> None:
            nonlocal ticks
            while not stop:
                ticks += 1
                await asyncio.sleep(0)

        ticker_task = asyncio.create_task(concurrent_ticker())
        try:
            with patch.object(SnapshotRedactor, "redact_object", blocking_redact_object):
                rendered = await exporter.build_enclosure_snapshot_html(
                    request=build_request(),
                    snapshot=snapshot,
                    smart_summary_cache=build_smart_summary_cache(),
                    selected_slot=0,
                    history_window_hours=24,
                    io_chart_mode="total",
                    redact_sensitive=True,
                )
        finally:
            stop = True
            await ticker_task

        self.assertTrue(loop_released.is_set())
        self.assertGreater(ticks, 1)
        self.assertEqual(rendered.export_meta["redaction"], "partial")
        self.assertNotIn("Archive CORE", rendered.html)

    async def test_redacted_export_offload_preserves_coordinator_cancellation_semantics(self) -> None:
        coordinator = snapshot_export.SnapshotExportWorkCoordinator(
            max_concurrency=1, max_pending_keys=1, max_retained_bytes=32 * 1024 * 1024,
        )
        exporter = SnapshotExportService(
            Settings(), FakeHistoryBackend(), templates, work_coordinator=coordinator,  # type: ignore[arg-type]
        )
        entered = threading.Event()
        release = threading.Event()
        original_redact = SnapshotRedactor.redact_snapshot

        def blocked_redact(redactor: SnapshotRedactor, snap: InventorySnapshot) -> InventorySnapshot:
            entered.set()
            release.wait(timeout=wait_bounds.HANG_TIMEOUT_SECONDS)
            return original_redact(redactor, snap)

        with patch.object(SnapshotRedactor, "redact_snapshot", blocked_redact):
            task = asyncio.create_task(
                exporter.build_enclosure_snapshot_html(
                    request=build_request(), snapshot=build_snapshot(),
                    smart_summary_cache=build_smart_summary_cache(), selected_slot=0,
                    history_window_hours=24, io_chart_mode="total", redact_sensitive=True,
                )
            )
            self.assertTrue(await asyncio.to_thread(entered.wait, wait_bounds.HANG_TIMEOUT_SECONDS))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(coordinator.pending_key_count, 1)
            self.assertEqual(coordinator.active_count, 1)
            release.set()
            await wait_bounds.wait_until(lambda: coordinator.pending_key_count == 0)
        self.assertEqual(coordinator.active_count, 0)
        self.assertEqual(coordinator.retained_bytes, 0)


if __name__ == "__main__":
    unittest.main()
