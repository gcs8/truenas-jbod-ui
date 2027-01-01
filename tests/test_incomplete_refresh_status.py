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
from app.models.domain import EnclosureOption, InventorySnapshot, LedAction, SlotView, SourceStatus
from app.route_support import build_health_payload
from app.services.inventory import InventoryService, UnknownEnclosureError
from app.services.inventory_snapshot_reads import InventoryDiscoveryUnavailable, health_snapshot, inventory_reply
from app.services.inventory_sources import InventorySourceBundle, ParsedSSHData, TrueNASRawData
from app.services.mapping_store import MappingStore
from app.services.profile_registry import ProfileRegistry
from app.services.slot_detail_store import SlotDetailStore
from app.services.truenas_ws import TrueNASAPIError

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
    async def test_a_light_never_goes_to_another_shelf(self) -> None:
        def shelf(service: InventoryService, name: str, **update: object) -> InventorySnapshot:
            snapshot = trusted_snapshot(service).model_copy(deep=True, update={"selected_enclosure_id": name, **update})
            snapshot.enclosures = [EnclosureOption(id=item, label=item, slot_count=1) for item in ("shelf-a", "shelf-b")]
            bay = snapshot.slots[0]
            bay.enclosure_id, bay.led_supported, bay.led_backend = name, True, "api"
            return snapshot

        with tempfile.TemporaryDirectory() as temp_dir:
            # The default shelf left the cache, another one is still there. A request names no shelf.
            service = build_service(temp_dir, "core")
            service._canonical_default_enclosure_id = "shelf-a"
            service._cache["shelf-b"] = shelf(service, "shelf-b")
            service._build_snapshot = AsyncMock(return_value=shelf(service, "shelf-a"))
            self.assertIsNone(service._resolve_led_slot(0, None))
            service.truenas_client = AsyncMock()
            await service.set_slot_led(0, LedAction.identify, None, invalidate_snapshot=False)
            self.assertEqual(service.truenas_client.set_slot_status.await_args.args[0], "shelf-a")

        with tempfile.TemporaryDirectory() as temp_dir:
            # An incomplete read of one shelf comes back with the other one.
            service = build_service(temp_dir, "quantastor")
            service._build_snapshot = AsyncMock(
                return_value=shelf(service, "shelf-b", platform_context={"topology_complete": False}))
            await service.get_snapshot(selected_enclosure_id="shelf-a")
            self.assertIsNone(service._resolve_led_slot(0, "shelf-a"))
            self.assertEqual(service._resolve_led_slot(0, "shelf-b").enclosure_id, "shelf-b")

            # The same read during a press: this shelf's light needs a new read first, and the other shelf comes back.
            unchecked = shelf(service, "shelf-a")
            unchecked.slots[0].led_backend = "quantastor_sg_ses"
            service._remember_led_snapshot("shelf-a", unchecked)
            service._set_slot_led_over_ssh = AsyncMock()
            service.truenas_client = AsyncMock()
            for asked in ("shelf-a", None):
                service._canonical_default_enclosure_id = "shelf-a"
                with self.subTest(asked=asked), self.assertRaisesRegex(TrueNASAPIError, "couldn't be read"):
                    await service.set_slot_led(0, LedAction.identify, asked, invalidate_snapshot=False)
            service._set_slot_led_over_ssh.assert_not_awaited()
            service.truenas_client.set_slot_status.assert_not_awaited()

            # The default moves to the other shelf. A request without a shelf goes there.
            service._canonical_default_enclosure_id = "shelf-b"
            self.assertEqual(service._resolve_led_slot(0, None).enclosure_id, "shelf-b")

    async def test_an_old_bmc_disk_list_lights_no_bay_but_still_clears_one(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = build_service(temp_dir, "ipmi")
            good, failed = (SourceStatus(enabled=True, ok=ok, message="Synthetic BMC read.") for ok in (True, False))
            trusted = trusted_snapshot(service)
            trusted.sources = {"bmc": good}
            bay = trusted.slots[0]
            bay.led_supported, bay.led_backend = True, "supermicro_bmc"
            bay.raw_status = {"bmc_controller_id": 0, "bmc_physical_index": 4}
            seed_expired(service, trusted)
            service._remember_led_snapshot(SHELF, trusted)
            service.bmc_service = AsyncMock()
            service._run_bmc_drive_identify = AsyncMock()
            service._build_snapshot = AsyncMock(
                return_value=incomplete_snapshot(service).model_copy(update={"sources": {"bmc": failed}}))
            with self.assertRaisesRegex(TrueNASAPIError, "could light another bay"):
                await service.set_slot_led(0, LedAction.identify, SHELF, invalidate_snapshot=False)
            service._run_bmc_drive_identify.assert_not_awaited()
            await service.set_slot_led(0, LedAction.clear, SHELF, invalidate_snapshot=False)
            service._run_bmc_drive_identify.assert_awaited_once_with(0, 4, False)

            service._cache_until[SHELF] = READ_AT
            service._build_snapshot.return_value = trusted
            await service.set_slot_led(0, LedAction.identify, SHELF, invalidate_snapshot=False)
            service._run_bmc_drive_identify.assert_awaited_with(0, 4, True)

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

    async def test_health_reports_a_failed_first_read_and_the_page_keeps_the_read_time(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = build_service(temp_dir, "scale")
            service.truenas_client = AsyncMock()
            service.truenas_client.fetch_all.side_effect = OSError("synthetic")
            with self.assertRaises(InventoryDiscoveryUnavailable):
                await service.get_snapshot(require_discovery=True)
            health = build_health_payload(health_snapshot(service))
            self.assertEqual((health["status"], health["last_updated"]), ("degraded", None))

            shelf = {"id": SHELF, "name": "Synthetic", "elements": {"Array Device Slot": {1: {"status": "Not Installed"}}}}
            service.truenas_client.fetch_all.side_effect = None
            service.truenas_client.fetch_all.return_value = TrueNASRawData([shelf], [], [], {}, [])
            first = await service.get_snapshot(force_refresh=True)
            self.assertEqual(build_health_payload(health_snapshot(service))["status"], "ok")
            # A page built again from the same host read is not a newer read.
            service._cache_until[SHELF] = READ_AT
            again = await service.get_snapshot(force_refresh=True, force_source_refresh=False)
            self.assertGreater(again.generated_at, first.generated_at)
            self.assertEqual(again.last_updated, first.last_updated)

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
