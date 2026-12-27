"""An incomplete refresh keeps trusted facts but discloses the failure (#1208).

When a refresh returns incomplete topology and a trusted snapshot is cached,
the cached slots stay, with the time they were read. The answer must also say
that the latest attempt failed and that the view is retained: the attempt's
source status and warnings travel with it, and the strict reader used by the
snapshot export returns that warning. The canonical cached snapshot itself is
never changed.

All inputs are synthetic; no appliance or SSH call is made.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.config import Settings, StorageViewConfig, SystemConfig, TrueNASConfig
from app.models.domain import EnclosureOption, InventorySnapshot, SlotView, SourceStatus
from app.route_support import build_health_payload
from app.services.inventory import InventoryService, UnknownEnclosureError
from app.services.inventory_snapshot_reads import InventoryDiscoveryUnavailable, health_snapshot, inventory_reply
from app.services.inventory_sources import InventorySourceBundle, ParsedSSHData, TrueNASRawData
from app.services.mapping_store import MappingStore
from app.services.profile_registry import ProfileRegistry
from app.services.slot_detail_store import SlotDetailStore

SHELF = "synthetic-shelf"
READ_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
RETAINED_PHRASE = "latest inventory refresh was incomplete"
ATTEMPT_WARNING = "Synthetic enclosure query failed."


def build_service(temp_dir: str, platform: str) -> InventoryService:
    settings = Settings()
    system = SystemConfig(id="synthetic-system", truenas=TrueNASConfig(platform=platform))
    unexpected = AsyncMock(side_effect=AssertionError("unexpected appliance call"))
    return InventoryService(
        settings,
        system,
        unexpected,
        AsyncMock(side_effect=AssertionError("unexpected SSH call")),
        None,
        MappingStore(str(Path(temp_dir) / "slot_mappings.json")),
        ProfileRegistry(settings),
        SlotDetailStore(str(Path(temp_dir) / "slot_detail_cache.json")),
    )


def slot(vdev_name: str) -> SlotView:
    return SlotView(
        slot=0,
        slot_label="00",
        row_index=0,
        column_index=0,
        device_name="disk0",
        pool_name="synthetic-pool",
        vdev_name=vdev_name,
        vdev_class="data",
    )


def trusted_snapshot(service: InventoryService) -> InventorySnapshot:
    platform = service.system.truenas.platform
    return InventorySnapshot(
        slots=[slot("mirror-0")],
        refresh_interval_seconds=30,
        last_updated=READ_AT,
        generated_at=READ_AT,
        selected_system_id=service.system.id,
        selected_system_platform=platform,
        selected_enclosure_id=SHELF,
        enclosures=[EnclosureOption(id=SHELF, label="Synthetic shelf", slot_count=1)],
        platform_context={"topology_complete": True} if platform == "quantastor" else {},
        sources={"api": SourceStatus(enabled=True, ok=True, message="Synthetic read succeeded.")},
    )


def incomplete_snapshot(service: InventoryService) -> InventorySnapshot:
    platform = service.system.truenas.platform
    return InventorySnapshot(
        slots=[slot("disk")] if platform == "quantastor" else [],
        refresh_interval_seconds=30,
        selected_system_id=service.system.id,
        selected_system_platform=platform,
        selected_enclosure_id=SHELF,
        enclosures=[],
        platform_context={"topology_complete": False} if platform == "quantastor" else {},
        sources={"api": SourceStatus(enabled=True, ok=False, message="Synthetic read failed.")},
        warnings=[ATTEMPT_WARNING],
    )


def seed_expired(service: InventoryService, snapshot: InventorySnapshot) -> None:
    service._cache[SHELF] = snapshot
    service._cache_until[SHELF] = datetime.now(timezone.utc) - timedelta(seconds=1)


class IncompleteRefreshStatusTests(unittest.IsolatedAsyncioTestCase):
    def assert_retained_with_failure(self, returned: InventorySnapshot, trusted: InventorySnapshot) -> None:
        # The trusted facts and their read time are kept.
        self.assertEqual(returned.slots[0].vdev_name, "mirror-0")
        self.assertEqual(returned.last_updated, READ_AT)
        self.assertEqual([option.id for option in returned.enclosures], [SHELF])
        # The latest attempt's failure is disclosed, not the old "ok".
        self.assertFalse(returned.sources["api"].ok)
        self.assertEqual(returned.sources["api"].message, "Synthetic read failed.")
        self.assertTrue(returned.warnings, "a retained view must carry a warning")
        self.assertIn(RETAINED_PHRASE, returned.warnings[0])
        self.assertIn("2026-01-02 03:04:05 UTC", returned.warnings[0])
        self.assertIn(ATTEMPT_WARNING, returned.warnings)
        # The canonical last-good snapshot is unchanged.
        self.assertIs(self.service._cache[SHELF], trusted)
        self.assertTrue(trusted.sources["api"].ok)
        self.assertEqual(trusted.warnings, [])
        self.assertIsNot(returned, trusted)

    async def test_forced_refresh_discloses_failed_attempt_on_core(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            self.service = build_service(temp_dir, "core")
            trusted = trusted_snapshot(self.service)
            seed_expired(self.service, trusted)
            self.service._build_snapshot = AsyncMock(return_value=incomplete_snapshot(self.service))

            result = await self.service._get_snapshot_result(force_refresh=True, selected_enclosure_id=SHELF)

            self.assertEqual(result.cache_state, "trusted-fallback")
            self.assertIs(result.value, trusted)
            returned = await self.service.get_snapshot(force_refresh=True, selected_enclosure_id=SHELF)
            self.assertIs(returned, trusted)
            self.assert_retained_with_failure(inventory_reply(self.service, returned), trusted)

    async def test_expired_read_discloses_failed_attempt_on_quantastor(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            self.service = build_service(temp_dir, "quantastor")
            trusted = trusted_snapshot(self.service)
            seed_expired(self.service, trusted)
            self.service._build_snapshot = AsyncMock(return_value=incomplete_snapshot(self.service))

            returned = await self.service.get_snapshot(selected_enclosure_id=SHELF)

            self.assertIs(returned, trusted)
            self.assert_retained_with_failure(inventory_reply(self.service, returned), trusted)

    async def test_strict_reader_returns_retained_warning(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            self.service = build_service(temp_dir, "core")
            trusted = trusted_snapshot(self.service)
            seed_expired(self.service, trusted)
            self.service._build_snapshot = AsyncMock(return_value=incomplete_snapshot(self.service))

            returned, warning = await self.service.get_current_or_cached_snapshot(SHELF)

            self.assertIsNotNone(warning, "the export must be told the view is retained")
            self.assertIn(RETAINED_PHRASE, warning)
            self.assertIs(returned, trusted)
            self.assert_retained_with_failure(inventory_reply(self.service, returned, warning), trusted)

    async def test_complete_refresh_publishes_without_retained_warning(self) -> None:
        # Control: a complete refresh replaces the cache and carries no
        # retained-data warning, so the guard above is what adds it.
        with tempfile.TemporaryDirectory() as temp_dir:
            self.service = build_service(temp_dir, "core")
            seed_expired(self.service, trusted_snapshot(self.service))
            fresh = trusted_snapshot(self.service).model_copy(
                update={"last_updated": READ_AT + timedelta(hours=1), "slots": [slot("mirror-1")]}
            )
            self.service._build_snapshot = AsyncMock(return_value=fresh)

            returned, warning = await self.service.get_current_or_cached_snapshot(SHELF)

            self.assertIsNone(warning)
            self.assertEqual(returned.slots[0].vdev_name, "mirror-1")
            self.assertTrue(returned.sources["api"].ok)
            self.assertFalse(any(RETAINED_PHRASE in item for item in returned.warnings))
            self.assertIs(self.service._cache[SHELF], fresh)

    async def test_incomplete_refresh_without_trusted_cache_is_returned_as_is(self) -> None:
        # Control: with nothing trusted to keep, the failed attempt itself is
        # the answer, with no retained-data claim.
        with tempfile.TemporaryDirectory() as temp_dir:
            self.service = build_service(temp_dir, "core")
            attempt = incomplete_snapshot(self.service)
            self.service._build_snapshot = AsyncMock(return_value=attempt)

            returned = await self.service.get_snapshot(force_refresh=True, selected_enclosure_id=SHELF)

            self.assertFalse(returned.sources["api"].ok)
            self.assertEqual(returned.warnings, [ATTEMPT_WARNING])

    async def test_failed_sibling_never_redirects_locate_or_overrides_a_newer_host_read(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = build_service(temp_dir, "core")
            other = "second-shelf"
            first = trusted_snapshot(service)
            first.enclosures.append(EnclosureOption(id=other, label=other, slot_count=1))
            for shelf in (SHELF, other):
                snapshot = first.model_copy(deep=True)
                snapshot.selected_enclosure_id = snapshot.slots[0].enclosure_id = shelf
                snapshot.slots[0].led_backend = "api"
                service._cache[shelf] = snapshot
                service._cache_until[shelf] = datetime.now(timezone.utc) + timedelta(minutes=1)
            service._canonical_default_enclosure_id = SHELF
            failed = incomplete_snapshot(service).model_copy(update={"selected_enclosure_id": other})
            service._build_snapshot = AsyncMock(return_value=failed)
            await service.get_snapshot(force_refresh=True, selected_enclosure_id=other)
            self.assertEqual(build_health_payload(health_snapshot(service))["status"], "degraded")
            service._cache_until[SHELF] = READ_AT
            target = service._resolve_led_slot(0, None)
            assert target is not None
            self.assertEqual(target.enclosure_id, SHELF)

            service._build_snapshot.return_value = first
            await service.get_snapshot(force_refresh=True, selected_enclosure_id=SHELF)
            service._cache_until[SHELF] = READ_AT
            self.assertEqual(build_health_payload(health_snapshot(service))["status"], "ok")
            self.assertIsNotNone(inventory_reply(service, service._cache[other]).stale_notice)
            self.assertIsNone(inventory_reply(service, first).stale_notice)

    async def test_half_a_read_for_an_unknown_shelf_keeps_the_known_ones(self) -> None:
        for platform in ("core", "quantastor"):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as temp_dir:
                service = build_service(temp_dir, platform)
                shelves, complete = ["shelf-a", "shelf-b"], True

                async def build(*, selected_enclosure_id=None, **_options):
                    snapshot = trusted_snapshot(service)
                    snapshot.enclosures = [EnclosureOption(id=name, label=name, slot_count=1) for name in shelves]
                    snapshot.selected_enclosure_id = selected_enclosure_id if selected_enclosure_id in shelves else shelves[0]
                    snapshot.sources["ssh"] = SourceStatus(enabled=True, ok=complete, message="Synthetic SSH read.")
                    if platform == "quantastor":
                        snapshot.platform_context = {"topology_complete": complete}
                    return snapshot

                service._build_snapshot = build
                for name in ("shelf-a", "shelf-b"):
                    await service.get_snapshot(selected_enclosure_id=name)

                def cooled_down() -> None:
                    service._enclosure_rediscovery_until = READ_AT

                shelves, complete = ["shelf-a"], False
                cooled_down()
                with self.assertRaises(InventoryDiscoveryUnavailable):
                    await service.get_snapshot(selected_enclosure_id="shelf-c")
                known = await service.get_snapshot(selected_enclosure_id="shelf-b")
                self.assertEqual(known.selected_enclosure_id, "shelf-b")
                # A shelf that such a read does find is there at once.
                shelves = ["shelf-a", "shelf-c"]
                cooled_down()
                found = await service.get_snapshot(selected_enclosure_id="shelf-c")
                self.assertEqual(found.selected_enclosure_id, "shelf-c")
                self.assertEqual(list(service._canonical_enclosure_options), ["shelf-a", "shelf-b", "shelf-c"])
                self.assertEqual((await service.get_snapshot(selected_enclosure_id="shelf-b")).selected_enclosure_id, "shelf-b")
                # A complete read may remove shelves.
                shelves, complete = ["shelf-a"], True
                cooled_down()
                with self.assertRaises(UnknownEnclosureError):
                    await service.get_snapshot(selected_enclosure_id="shelf-d")
                self.assertEqual(list(service._canonical_enclosure_options), ["shelf-a"])

    async def test_unexpected_background_failure_is_not_a_healthy_read(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = build_service(temp_dir, "core")
            trusted = trusted_snapshot(service)
            seed_expired(service, trusted)
            service._get_inventory_source_bundle = AsyncMock(return_value=InventorySourceBundle(
                TrueNASRawData([], [], [], {}, []), {}, False, [], {}, ParsedSSHData(), ParsedSSHData(),
            ))
            service._build_snapshot = AsyncMock(side_effect=RuntimeError("synthetic detail"))
            await service._background_snapshot_refresh(SHELF)
            service._build_snapshot.assert_awaited_once()
            self.assertEqual(build_health_payload(health_snapshot(service))["status"], "degraded")
            reply = inventory_reply(service, trusted)
            self.assertTrue(reply.stale_notice)
            self.assertNotIn("synthetic detail", reply.model_dump_json())

    async def test_good_build_clears_a_failed_build_but_not_a_failed_source_read(self) -> None:
        def bundle():
            return InventorySourceBundle(TrueNASRawData([], [], [], {}, []), {}, False, [], {}, ParsedSSHData(), ParsedSSHData())

        for name, collect, build, recovers in (
            ("build", AsyncMock(side_effect=lambda: bundle()), [RuntimeError("synthetic detail")], True),
            ("source", AsyncMock(side_effect=[bundle(), OSError("synthetic detail")]), [], False),
        ):
            with self.subTest(failed=name), tempfile.TemporaryDirectory() as temp_dir:
                service = build_service(temp_dir, "core")
                trusted = trusted_snapshot(service)
                seed_expired(service, trusted)
                service._collect_inventory_source_bundle = collect
                if not recovers:
                    await service._get_inventory_source_bundle()  # A bundle from before the failed read.
                service._build_snapshot = AsyncMock(side_effect=[*build, trusted.model_copy()])
                await service._background_snapshot_refresh(SHELF)
                self.assertEqual(build_health_payload(health_snapshot(service))["status"], "degraded")

                reads = collect.await_count
                good = await service.get_snapshot(force_refresh=True, selected_enclosure_id=SHELF, force_source_refresh=False)
                self.assertEqual(collect.await_count, reads, "the same source read is used")
                self.assertEqual(build_health_payload(health_snapshot(service))["status"], "ok" if recovers else "degraded")
                self.assertEqual(inventory_reply(service, good).stale_notice is None, recovers)

    async def test_slow_refresh_warns_without_marking_the_host_stale(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = build_service(temp_dir, "core")
            trusted = trusted_snapshot(service)
            seed_expired(service, trusted)
            with patch.object(service, "_background_refresh_overdue", return_value=True):
                reply = inventory_reply(service, trusted)
            self.assertTrue(reply.warnings)
            self.assertIsNone(reply.stale_notice)
            self.assertTrue(reply.sources["api"].ok)

    async def test_outage_keeps_the_occupied_saved_bay_and_its_estimate_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = build_service(temp_dir, "scale")
            service.system.storage_views = [StorageViewConfig(
                id="nvme", label="NVMe", kind="nvme_carrier", template_id="nvme-carrier-4",
                binding={"mode": "serial", "serials": ["SANITIZED-N0"]},
            )]

            def bundle(ok):
                shelf = {"id": SHELF, "name": "Synthetic", "elements": {"Array Device Slot": {1: {"status": "Not Installed"}}}}
                disk = {"name": "nvme0n1", "serial": "SANITIZED-N0", "bus": "NVME", "type": "SSD"}
                return InventorySourceBundle(
                    TrueNASRawData([shelf] if ok else [], [disk] if ok else [], [], {}, []), {}, False, [],
                    {key: SourceStatus(enabled=True, ok=ok) for key in ("api", "ssh")}, ParsedSSHData(), ParsedSSHData(),
                )

            service._collect_inventory_source_bundle = AsyncMock(side_effect=[bundle(True), bundle(False)])
            original = await service.get_snapshot(force_refresh=True)
            service._cache_until[SHELF] = service._source_bundle_until = READ_AT
            await service._background_snapshot_refresh(SHELF)
            snapshot, note = await service.cached_export_inventory(SHELF, view_inputs=True)
            self.assertIs(snapshot, original)
            self.assertTrue(note)
            runtime = await service.get_storage_view_runtime(snapshot=snapshot, cache_only=True)
            bay = next(view for view in runtime.views if view.id == "nvme").slots[0]
            # Unpooled NVMe bay without a health reading stays occupied with unknown health (#1960).
            self.assertEqual((bay.occupied, bay.state, bay.serial), (True, "unknown", "SANITIZED-N0"))
            reply = inventory_reply(service, original)
            self.assertFalse(reply.sources["api"].ok)
            self.assertTrue(reply.stale_notice)

            reloaded = build_service(temp_dir, "scale")
            reloaded.system.storage_views = service.system.storage_views
            reloaded.settings.app.refresh_interval_seconds = 300
            reloaded.adopt_caches_from(service, keep_snapshots=True)
            adopted, retained_note = await reloaded.cached_export_inventory(SHELF, view_inputs=True)
            self.assertIsNot(adopted, original)
            self.assertEqual(retained_note, note)
            runtime = await reloaded.get_storage_view_runtime(snapshot=adopted, cache_only=True)
            bay = next(view for view in runtime.views if view.id == "nvme").slots[0]
            self.assertEqual((bay.occupied, bay.serial), (True, "SANITIZED-N0"))


if __name__ == "__main__":
    unittest.main()
