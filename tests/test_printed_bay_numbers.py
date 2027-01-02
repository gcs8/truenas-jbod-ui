"""A bay prints the number its layout gives it on every platform, and only that changes (#2061)."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.config import EnclosureProfileConfig, LayoutConfig, PathConfig, Settings, StorageViewConfig, SystemConfig, TrueNASConfig
from app.history_routes import _number_history_homes
from app.models.domain import EnclosureOption, MappingBundle
from app.services.inventory_registry import InventoryRegistry
from app.services.platform_pool_members import storcli_printed_bays
from app.services.profile_registry import (
    SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID,
    UNIFI_UNVR_FRONT_4_PROFILE_ID,
    ProfileRegistry,
)
from app.services.sas_fabric import _bay_label
from history_service.domain import SlotStateRecord, build_slot_events
from tests import test_bay_lights as lights
from tests.inventory_fixtures import build_inventory_service

LAYOUT = UNIFI_UNVR_FRONT_4_PROFILE_ID  # Four bays, with the bay hints that Linux needs.
BMC_LAYOUT = SUPERMICRO_FATTWIN_FRONT_6_PROFILE_ID  # Six bays, with the BMC numbers that ESXi lights need.
SHELF, OTHER_SHELF = "shelf-a", "shelf-b"


def settings(first: int | None, site: int = 0, systems=(), layout_id: str = LAYOUT) -> Settings:
    """The built-in layout with this first number of its own, or without one."""
    layout = ProfileRegistry(Settings()).get(layout_id)
    return Settings(
        systems=list(systems),
        layout=LayoutConfig(slot_number_base=site),
        profiles=[EnclosureProfileConfig(**{**layout.model_dump(), "slot_number_base": first})],
    )


class PlatformNumberTests(unittest.IsolatedAsyncioTestCase):
    """The same invented shelf twice: its layout has no first number, then it says 1."""

    bays, commands = lights.BayLightTests.bays, lights.BayLightTests.commands

    async def draw(self, platform: str, first: int | None, setup: dict, site: int = 0) -> dict:
        layout = BMC_LAYOUT if platform in {"esxi", "ipmi"} else LAYOUT
        with (
            patch.dict(lights.PROFILES, {platform: layout}),
            patch.object(lights, "Settings", lambda systems: settings(first, site, systems, layout)),
        ):
            slots = self.bays(platform, {1: "SER-B", 2: "SER-GONE"}, **setup)
        sent = [[str(command) for command in await self.commands(bay)] for bay in (0, 1)]
        page = self.snapshot.model_dump(mode="json")
        return {
            "labels": [slot.slot_label for slot in slots],
            "fabric": [_bay_label(slot) for slot in slots],
            "search": [slot.search_text.split()[0] for slot in slots],
            "warnings": [text for text in self.warnings if text.startswith("Manual mapping") or "shown as empty" in text],
            "sent": sent,
            "bays": [(slot.slot, slot.serial, slot.notes, slot.mapping_source, slot.row_index, slot.column_index) for slot in slots],
            "saved": (await self.service.export_mapping_bundle(self.shelf)).model_dump(mode="json")["mappings"],
            "history": [SlotStateRecord.from_snapshot_slot(page, slot) for slot in page["slots"]],
        }

    async def check(self, platform: str, **setup) -> None:
        plain, own = await self.draw(platform, None, setup), await self.draw(platform, 1, setup)
        self.assertEqual(plain["labels"], [f"{slot:02d}" for slot in range(len(plain["bays"]))])
        self.assertEqual(own["labels"], [f"{slot + 1:02d}" for slot in range(len(plain["bays"]))])
        for result in (plain, own):
            self.assertEqual(result["fabric"], result["labels"])
            self.assertEqual(result["search"], result["labels"])
            self.assertEqual([re.findall(r"(?:slot|Bay) (\d+)", text)[0] for text in result["warnings"]], [result["labels"][2]])
            self.assertTrue(all(result["sent"]), "both bays have a light")

        # Nothing else moves: lights, assignments, notes and disks stay on the bay.
        for name in ("sent", "bays"):
            self.assertEqual(own[name], plain[name])
        timeless = [{key: value for key, value in row.items() if key != "updated_at"} for row in own["saved"]]
        self.assertEqual(timeless, [{key: value for key, value in row.items() if key != "updated_at"} for row in plain["saved"]])
        self.assertEqual([row["slot"] for row in own["saved"]], [1, 2])
        # History sees the same bays and no event.
        for before, after in zip(plain["history"], own["history"], strict=True):
            self.assertEqual(
                (after.enclosure_key, after.slot, after.disk_identity_key),
                (before.enclosure_key, before.slot, before.disk_identity_key),
            )
            self.assertEqual(build_slot_events(before, after, "2026-01-01T00:00:00+00:00"), [])

        # The layout decides before the site-wide setting, and the setting still applies without it.
        self.assertEqual((await self.draw(platform, 0, setup, site=1))["labels"], plain["labels"])
        self.assertEqual((await self.draw(platform, None, setup, site=1))["labels"], own["labels"])

    async def test_core(self) -> None:
        await self.check("core", bmc=False)

    async def test_core_with_only_the_api(self) -> None:
        await self.check("core", ses="", api="AB", bmc=False, listed=True)

    async def test_scale_with_ses(self) -> None:
        await self.check("scale", bmc=False)

    async def test_scale_without_ses(self) -> None:
        await self.check("scale", ses="", api="AB", bmc=False, listed=True)

    async def test_linux_and_unifi(self) -> None:
        await self.check("linux", bmc=False)

    async def test_quantastor(self) -> None:
        await self.check("quantastor", bmc=False)

    async def test_esxi(self) -> None:
        await self.check("esxi")

    async def test_ipmi(self) -> None:
        await self.check("ipmi")

    async def test_an_assignment_file_from_before_or_after_the_update_lands_on_the_same_bay(self) -> None:
        # The file counts bays from 0 and never holds a printed number.
        async def restore(first: int | None, text: str) -> list[tuple[int, str]]:
            await self.draw("core", first, dict(bmc=False))
            service, bundle = self.service, MappingBundle.model_validate_json(text)
            service.mapping_store.clear_mapping(service.system.id, SHELF, 1)
            preview = await service.preview_mapping_bundle(bundle, SHELF)
            await service.import_mapping_bundle(
                bundle, SHELF, expected_revision=preview["revision"], import_digest=preview["import_digest"],
            )
            saved = await service.export_mapping_bundle(SHELF)
            return [(mapping.slot, mapping.serial) for mapping in saved.mappings]

        async def backup(first: int | None) -> str:
            await self.draw("core", first, dict(bmc=False))
            return (await self.service.export_mapping_bundle(SHELF)).model_dump_json()

        before, after = await backup(None), await backup(1)
        self.assertNotIn("slot_label", before + after)
        for text in (before, after):
            for first in (None, 1):
                with self.subTest(made_after=text is after, first=first):
                    self.assertEqual(await restore(first, text), [(1, "SER-B"), (2, "SER-GONE")])

    async def test_a_saved_view_prints_every_number_once(self) -> None:
        # Six bays drawn over a live shelf of four. Bays 4 and 5 have no reading.
        for live, own, site in [(live, own, site) for live in (None, 0, 1) for own in (None, 0, 1) for site in (0, 1)]:
            with self.subTest(live=live, view=own, site=site):
                await self.draw("core", live, dict(bmc=False), site)
                registry = self.service.profile_registry
                registry._profiles["six"] = EnclosureProfileConfig(
                    id="six", label="Six", rows=1, columns=6, slot_layout=[list(range(6))], slot_number_base=own,
                )
                snapshot = self.snapshot.model_copy(update={"selected_profile": registry.get(LAYOUT)})
                view = StorageViewConfig(id="v", label="v", kind="ses_enclosure", template_id="ses-auto", profile_id="six")
                labels = [slot.slot_label for slot in self.service._build_ses_storage_view_runtime(view, snapshot).slots]
                first = site if live is None else live
                self.assertEqual(labels, [f"{first + slot:02d}" for slot in range(6)])
                # With no live bay at all, the view's own layout decides.
                snapshot = snapshot.model_copy(update={"slots": []})
                labels = [slot.slot_label for slot in self.service._build_ses_storage_view_runtime(view, snapshot).slots]
                self.assertEqual(labels[0], f"{site if own is None else own:02d}")

    async def test_a_bay_that_a_saved_view_does_not_have_is_not_given_a_number(self) -> None:
        await self.draw("core", 1, dict(bmc=False))
        view = StorageViewConfig(id="v", label="Front", kind="ses_enclosure", template_id="ses-auto", profile_id=LAYOUT)
        runtime = SimpleNamespace(views=[self.service._build_ses_storage_view_runtime(view, self.snapshot)])
        with patch.object(self.service, "get_storage_view_runtime", AsyncMock(return_value=runtime)):
            for read in (self.service.get_storage_view_slot_smart_summary, self.service.resolve_storage_view_slot_history_target):
                with self.assertRaisesRegex(Exception, r"^This bay is not part of Front\.$"):
                    await read("v", 4)


class OtherPrintedNumberTests(unittest.TestCase):
    """Bays that are named without being drawn."""

    def service(self, platform: str = "core", **system):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config = SystemConfig(id="synthetic", truenas=TrueNASConfig(platform=platform), **system)
        service = build_inventory_service(settings(1, 0, [config]), config, AsyncMock(), MagicMock(), directory.name)
        service._canonical_enclosure_options = {
            shelf: EnclosureOption(id=shelf, label=shelf, rows=1, columns=4, slot_count=4) for shelf in (SHELF, OTHER_SHELF)
        }
        return service

    def registry(self, config: Settings) -> InventoryRegistry:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config.paths = PathConfig(**{name: f"{directory.name}/{name}" for name in PathConfig.model_fields})
        return InventoryRegistry(config)

    def test_history_names_earlier_bays_by_the_number_they_print_now(self) -> None:
        service = self.service(enclosure_profiles={SHELF: LAYOUT, "shelf-retired": LAYOUT})
        registry = self.registry(service.settings)
        registry._services["synthetic"] = service

        def home(shelf, slot=2, label="02", system_id="synthetic"):
            return {"system_id": system_id, "enclosure_id": shelf, "slot": slot, "slot_label": label}

        payload = {"disk_history": {"homes": [
            home(SHELF), home("shelf-retired"), home(OTHER_SHELF), home("shelf-unknown"), home(SHELF, system_id="removed"), home(None),
            home("storage-view:boot", 0, "DOM-A"),
        ], "current_home": home(SHELF, 3, "03")}}
        numbered = _number_history_homes(json.loads(json.dumps(payload)), registry)["disk_history"]
        self.assertEqual([item["slot_label"] for item in numbered["homes"]], ["03", "03", "02", "02", "02", "02", "DOM-A"])
        self.assertEqual([item["slot"] for item in numbered["homes"]], [2, 2, 2, 2, 2, 2, 0])
        self.assertEqual(numbered["current_home"]["slot_label"], "04")
        for empty in ({}, {"disk_history": {}}, {"disk_history": {"homes": []}}):
            self.assertEqual(_number_history_homes(dict(empty), registry), empty)

    def test_a_bay_of_another_system_has_its_number_before_that_system_is_opened(self) -> None:
        core = TrueNASConfig(platform="core")
        config = settings(1, 0, [
            SystemConfig(id="by-shelf", truenas=core, enclosure_profiles={SHELF: LAYOUT}),
            SystemConfig(id="by-default", truenas=TrueNASConfig(platform="linux"), default_profile_id=LAYOUT),
            SystemConfig(id="not-said", truenas=core),
            SystemConfig(id="missing-layout", truenas=core, default_profile_id="deleted"),
        ])
        config.default_system_id = "by-shelf"
        cases = [
            ("by-shelf", SHELF, "03"), ("by-shelf", OTHER_SHELF, "stored"),
            ("by-default", OTHER_SHELF, "stored"), ("by-default", "storage-view:boot", "stored"),
            ("by-default", "virtual-system:by-default", "stored"),
            ("not-said", SHELF, "stored"), ("not-said", f"{SHELF}::dell-md1280-drawer-top-42", "03"),
            ("missing-layout", SHELF, "stored"), ("removed", SHELF, "stored"),
        ]
        registry = self.registry(config)

        def numbers() -> list[str]:
            homes = [{"system_id": system, "enclosure_id": shelf, "slot": 2, "slot_label": "stored"} for system, shelf, _ in cases]
            return [home["slot_label"] for home in _number_history_homes({"disk_history": {"homes": homes}}, registry)["disk_history"]["homes"]]

        self.assertEqual(numbers(), [expected for *_, expected in cases])
        self.assertEqual(registry._services, {}, "no system was started")
        # Opened, and then with its shelf read: the same numbers.
        for system in ("by-shelf", "by-default"):
            registry.get_service(system)
        self.assertEqual(numbers(), [expected for *_, expected in cases])
        for service in registry._services.values():
            service._canonical_enclosure_options = {SHELF: EnclosureOption(id=SHELF, label=SHELF, rows=1, columns=4, slot_count=4)}
        self.assertEqual(numbers(), [expected for *_, expected in cases])

    def test_the_default_layout_never_numbers_a_shelf_that_is_not_loaded(self) -> None:
        # Both layouts are built in: the MD1280 counts from 1, the 24-bay head from 0 (#2073).
        md1280, head = "dell-md1280-drawer-84", "supermicro-ssg-6048r-front-24"
        for name, default, own_setting, detected, stored, not_loaded, loaded in (
            ("default from 0, shelf from 1", head, None, md1280, "01", "01", "01"),
            ("default from 1, shelf from 0", md1280, None, head, "00", "00", "00"),
            ("default from 1, row from before #2067", md1280, None, None, "00", "00", "01"),
            ("shelf set in the configuration", head, md1280, None, "00", "01", "01"),
            ("shelf set, detected as another", md1280, head, md1280, "01", "00", "00"),
        ):
            with self.subTest(name):
                service = self.service(default_profile_id=default, enclosure_profiles={SHELF: own_setting} if own_setting else {})
                registry = self.registry(service.settings)

                def number() -> str:
                    homes = [{"system_id": "synthetic", "enclosure_id": SHELF, "slot": 0, "slot_label": stored}]
                    return _number_history_homes({"disk_history": {"homes": homes}}, registry)["disk_history"]["homes"][0]["slot_label"]

                other = EnclosureOption(id=OTHER_SHELF, label=OTHER_SHELF, rows=1, columns=4, slot_count=4)
                self.assertEqual(number(), not_loaded, "never opened")
                registry._services["synthetic"] = service
                service._canonical_enclosure_options = None
                self.assertEqual(number(), not_loaded, "opened, not read yet")
                service._canonical_enclosure_options = {
                    SHELF: EnclosureOption(id=SHELF, label=SHELF, rows=1, columns=4, slot_count=4, profile_id=detected),
                    OTHER_SHELF: other,
                }
                self.assertEqual(number(), loaded, "read")
                service._canonical_enclosure_options = {OTHER_SHELF: other}
                self.assertEqual(number(), not_loaded, "gone")

    def test_the_combined_shelf_warning_names_the_printed_bays(self) -> None:
        combined = "500cccc00000010+500cccc00000020"
        first, second = combined.split("+")
        service = self.service(enclosure_profiles={second: LAYOUT})
        offered = [EnclosureOption(id=shelf, label=shelf, rows=1, columns=4, slot_count=4) for shelf in (first, second)]
        saved = SimpleNamespace(system_id="synthetic", enclosure_id=combined, slot=6)
        [warning] = service._combined_shelf_scope_warnings(offered, {"row": saved})
        self.assertIn(f"bay 06 -> {second} bay 03", warning)

    def test_a_bay_that_is_not_there_is_named_by_its_printed_number(self) -> None:
        service = self.service(enclosure_profiles={SHELF: LAYOUT})
        self.assertEqual(service.printed_bay(7, SHELF, guess=True), "08")
        self.assertEqual(service.printed_bay(7, OTHER_SHELF, guess=True), "07")
        self.assertEqual(service.printed_bay(7, None, guess=True), "07")
        self.assertIsNone(service.printed_bay(7, "shelf-unknown"))
        # Disks without a bay print "Disk 8".
        self.assertEqual(service.printed_bay(7, "virtual-system:synthetic", guess=True), "08")

    def test_offline_copy_numbers_earlier_bays_like_the_live_page(self) -> None:
        import asyncio
        from datetime import datetime, timezone
        from app.models.domain import InventorySnapshot, SlotView
        from app.route_support import templates
        from app.services.snapshot_export import EXPORT_HISTORY_CACHE, EXPORT_RENDER_CACHE, SnapshotExportService

        service = self.service(enclosure_profiles={SHELF: LAYOUT, "shelf-retired": LAYOUT})
        registry = self.registry(service.settings)
        registry._services["synthetic"] = service
        raw_hist = {
            "configured": True, "available": True, "slot": 3, "system_id": "synthetic", "enclosure_id": SHELF,
            "metrics": {"temperature_c": []}, "events": [], "sample_counts": {}, "latest_values": {},
            "disk_history": {
                "followed": True,
                "homes": [
                    {"system_id": "synthetic", "enclosure_id": SHELF, "slot": 2, "slot_label": "02", "sample_count": 3},
                    {"system_id": "synthetic", "enclosure_id": "shelf-retired", "slot": 2, "slot_label": "02", "sample_count": 1},
                    {"system_id": "synthetic", "enclosure_id": "shelf-unknown", "slot": 2, "slot_label": "02", "sample_count": 2},
                ],
                "current_home": {"system_id": "synthetic", "enclosure_id": SHELF, "slot": 3, "slot_label": "03", "sample_count": 4},
            },
        }
        live = _number_history_homes(json.loads(json.dumps(raw_hist)), registry)["disk_history"]
        self.assertEqual([h["slot_label"] for h in live["homes"]], ["03", "03", "02"])
        self.assertEqual(live["current_home"]["slot_label"], "04")
        self.addCleanup(EXPORT_HISTORY_CACHE.clear)
        self.addCleanup(EXPORT_RENDER_CACHE.clear)

        class Backend:
            configured = True
            async def get_status(self): return {"available": True}
            async def get_scope_history(self, **_kwargs): return {3: json.loads(json.dumps(raw_hist))}

        snap = InventorySnapshot(
            collected_at=datetime.now(timezone.utc), refresh_interval_seconds=60,
            selected_system_id="synthetic", selected_system_label="Synthetic", selected_system_platform="core",
            selected_enclosure_id=SHELF, selected_enclosure_label=SHELF,
            enclosures=[EnclosureOption(id=SHELF, label=SHELF, rows=1, columns=4, slot_count=4, profile_id=LAYOUT)],
            slots=[SlotView(slot=3, slot_label="04", row_index=0, column_index=3, present=True, state="healthy", serial="SANITIZED-A")],
            layout_rows=[[0, 1, 2, 3]],
        )
        req = MagicMock()
        req.url_for = lambda _name, path="": f"/static/{path}"
        for redact, printed_bay in ((False, registry.printed_bay), (True, registry.printed_bay), (False, None)):
            with self.subTest(redact=redact, has_callback=printed_bay is not None):
                EXPORT_HISTORY_CACHE.clear()
                EXPORT_RENDER_CACHE.clear()
                exporter = SnapshotExportService(service.settings, Backend(), templates, printed_bay=printed_bay)
                rendered = asyncio.run(exporter.build_enclosure_snapshot_html(
                    request=req, snapshot=snap, selected_slot=3, history_window_hours=24, io_chart_mode="rate",
                    redact_sensitive=redact,
                ))
                offline = next(iter(rendered.history_cache.values()))["disk_history"]
                self.assertEqual([h["slot_label"] for h in offline["homes"]], [h["slot_label"] for h in live["homes"]])
                self.assertEqual(offline["current_home"]["slot_label"], live["current_home"]["slot_label"])

    def test_esxi_member_titles_follow_the_bay_only_where_the_controller_counts_the_same(self) -> None:
        bays = [SimpleNamespace(slot=slot, slot_label=f"{slot + 1:02d}", raw_status={"storcli_slot": key})
                for slot, key in ((0, "252:0"), (1, "252:7"), (2, None))]
        self.assertEqual(storcli_printed_bays(bays), {"252:0": "01"})


if __name__ == "__main__":
    unittest.main()
