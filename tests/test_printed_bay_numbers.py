"""A bay prints the number its layout gives it on every platform, and only that changes (#2061)."""

from __future__ import annotations

import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.config import EnclosureProfileConfig, LayoutConfig, Settings, StorageViewConfig, SystemConfig, TrueNASConfig
from app.history_routes import _number_history_homes
from app.models.domain import EnclosureOption, MappingBundle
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
            "warnings": [text for text in self.warnings if text.startswith("Manual mapping")],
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
            self.assertEqual([text.split()[4] for text in result["warnings"]], [result["labels"][2]])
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

    def test_history_names_earlier_bays_by_the_number_they_print_now(self) -> None:
        service = self.service(enclosure_profiles={SHELF: LAYOUT, "shelf-retired": LAYOUT})
        registry = SimpleNamespace(peek_service=lambda system_id: service if system_id == "synthetic" else None)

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

    def test_esxi_member_titles_follow_the_bay_only_where_the_controller_counts_the_same(self) -> None:
        bays = [SimpleNamespace(slot=slot, slot_label=f"{slot + 1:02d}", raw_status={"storcli_slot": key})
                for slot, key in ((0, "252:0"), (1, "252:7"), (2, None))]
        self.assertEqual(storcli_printed_bays(bays), {"252:0": "01"})


if __name__ == "__main__":
    unittest.main()
