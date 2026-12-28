from __future__ import annotations

import json
import re
import unittest
from typing import Any

from markupsafe import Markup
from starlette.datastructures import URLPath
from starlette.requests import Request

from app import __version__
from app.config import Settings
from app.route_support import build_index_context, templates
from app.models.domain import (
    EnclosureOption,
    InventorySnapshot,
    InventorySummary,
    SasFabricSnapshot,
    SlotState,
    SlotView,
    SourceStatus,
    StorageViewRuntimePayload,
    SystemOption,
)
from app.script_json import (
    SCRIPT_JSON_FILTER_NAME,
    register_script_json_filters,
    script_safe_json,
    script_safe_json_text,
)
from app.services.snapshot_export import (
    EXPORT_HISTORY_CACHE,
    EXPORT_RENDER_CACHE,
    EXPORT_ZIP_CACHE,
    SnapshotExportService,
)

# Every string here is hostile to a raw <script> JSON embed: script-closing text, HTML
# comment openers, ampersands, quotes, and the two JavaScript line separators.
HOSTILE_TEXT = "</script><script>alert(1)</script><!-- & ' \"" + chr(0x2028) + chr(0x2029) + " tail"

SCRIPT_OPEN = "<script>"
SCRIPT_CLOSE = "</script>"


class FakeHistoryBackend:
    configured = False

    async def fetch_slot_history(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"scope": {}, "metrics": [], "events": [], "counts": {}}

    async def fetch_history_summary(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"counts": {}, "collector": {}}


def build_request(path: str = "/", *, root_path: str = "") -> Request:
    request = Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 80),
            "root_path": root_path,
            "app": None,
        }
    )
    class FakeApp:
        @staticmethod
        def url_path_for(name: str, **params: str) -> URLPath:
            if name == "sas_fabric_view":
                return URLPath("/sas-fabric")
            return URLPath(f"/static/{params['path']}")

    request.scope["app"] = FakeApp()
    return request


def build_hostile_snapshot() -> InventorySnapshot:
    return InventorySnapshot(
        slots=[
            SlotView(
                slot=0,
                slot_label="00",
                row_index=0,
                column_index=0,
                enclosure_id="front",
                enclosure_label=HOSTILE_TEXT,
                present=True,
                state=SlotState.healthy,
                device_name="da0",
                serial="SER0001",
                model=HOSTILE_TEXT,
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
        selected_system_id="system-a",
        selected_system_label=HOSTILE_TEXT,
        selected_enclosure_id="front",
        selected_enclosure_label=HOSTILE_TEXT,
        systems=[SystemOption(id="system-a", label=HOSTILE_TEXT, platform="core")],
        enclosures=[
            EnclosureOption(id="front", label=HOSTILE_TEXT, rows=1, columns=1, slot_count=1, slot_layout=[[0]])
        ],
        sources={"api": SourceStatus(enabled=True, ok=True, message=HOSTILE_TEXT)},
        summary=InventorySummary(
            disk_count=1,
            pool_count=1,
            enclosure_count=1,
            mapped_slot_count=1,
            manual_mapping_count=0,
            ssh_slot_hint_count=0,
        ),
        warnings=[HOSTILE_TEXT],
    )


def inline_script_block(html: str, marker: str) -> str:
    """Return the body of the inline <script> element that contains ``marker``.

    Slices from the opening tag that precedes the marker to the *first* closing tag
    after it — exactly what a browser's HTML parser does — so a hostile ``</script>``
    that leaked into the payload truncates the body and the JSON parse below fails.
    """

    marker_index = html.find(marker)
    assert marker_index != -1, f"bootstrap marker {marker!r} not found"
    open_index = html.rfind(SCRIPT_OPEN, 0, marker_index)
    assert open_index != -1, "bootstrap marker must sit inside an inline <script> element"
    close_index = html.find(SCRIPT_CLOSE, marker_index)
    assert close_index != -1, "inline <script> element must be closed"
    return html[open_index + len(SCRIPT_OPEN):close_index]


def extract_bootstrap_object(html: str, marker: str) -> dict[str, Any]:
    """Locate the inline bootstrap script and parse it as JSON.

    The bootstrap blocks are JavaScript object literals; every value is JSON, and the
    keys are unquoted identifiers, so quoting the keys yields a JSON document. That
    parse doubles as the assertion that no `</script>` inside the payload split the
    element early.
    """

    body = inline_script_block(html, marker).strip()
    assert body.startswith(marker), body[:80]
    literal = body[len(marker):].strip().rstrip(";")
    literal = re.sub(r"(?m)^(\s*)([A-Za-z_][A-Za-z0-9_]*):", r'\1"\2":', literal)
    literal = re.sub(r",(\s*[}\]])", r"\1", literal)
    return json.loads(literal)


class ScriptSafeJsonHelperTests(unittest.TestCase):
    def test_hardens_every_script_boundary_character(self) -> None:
        text = script_safe_json({"value": HOSTILE_TEXT})

        for forbidden in ("<", ">", "&", "'", chr(0x2028), chr(0x2029)):
            self.assertNotIn(forbidden, text)
        self.assertNotIn("</script", text.lower())
        self.assertIn("\\u003c/script\\u003e", text)
        self.assertIn("\\u2028", text)
        self.assertIn("\\u2029", text)

    def test_round_trips_to_the_original_value(self) -> None:
        payload = {"value": HOSTILE_TEXT, "nested": [HOSTILE_TEXT, {"k": HOSTILE_TEXT}], "n": 1, "b": False}

        self.assertEqual(json.loads(script_safe_json(payload)), payload)

    def test_hardens_non_ascii_json_text_too(self) -> None:
        raw = json.dumps({"value": HOSTILE_TEXT}, ensure_ascii=False)
        self.assertIn(chr(0x2028), raw)

        hardened = script_safe_json_text(raw)

        self.assertNotIn(chr(0x2028), hardened)
        self.assertNotIn(chr(0x2029), hardened)
        self.assertNotIn("<", hardened)
        self.assertEqual(json.loads(hardened), {"value": HOSTILE_TEXT})

    def test_is_idempotent(self) -> None:
        once = script_safe_json({"value": HOSTILE_TEXT})

        self.assertEqual(script_safe_json_text(once), once)

    def test_leaves_structural_json_untouched(self) -> None:
        payload = {"a": [1, 2.5, None, True], "b": {"c": "plain"}}
        text = json.dumps(payload)

        self.assertEqual(script_safe_json_text(text), text)

    def test_filter_returns_markup_and_treats_none_as_null(self) -> None:
        env = type("Env", (), {"filters": {}})()
        register_script_json_filters(env)
        script_filter = env.filters[SCRIPT_JSON_FILTER_NAME]

        rendered = script_filter(json.dumps({"value": HOSTILE_TEXT}))
        self.assertIsInstance(rendered, Markup)
        self.assertNotIn("<", str(rendered))
        self.assertEqual(json.loads(str(rendered)), {"value": HOSTILE_TEXT})
        self.assertEqual(str(script_filter(None)), "null")

    def test_app_template_environment_registers_the_filter(self) -> None:
        self.assertIn(SCRIPT_JSON_FILTER_NAME, templates.env.filters)

    def test_bootstrap_templates_do_not_pass_json_through_safe(self) -> None:
        for name in ("index.html", "sas_fabric.html"):
            source, _, _ = templates.env.loader.get_source(templates.env, name)
            self.assertNotRegex(source, r"_json\s*\|\s*safe", f"{name} still passes pre-serialized JSON through |safe")


class MainViewBootstrapTests(unittest.TestCase):
    def test_index_bootstrap_exposes_the_read_ui_mutation_auth_mode(self) -> None:
        snapshot = build_hostile_snapshot()
        context = build_index_context(
            request=build_request("/"),
            snapshot=snapshot,
            storage_view_runtime=StorageViewRuntimePayload(system_id="system-a", views=[]),
            settings=Settings(),
            history_configured=False,
            read_ui_mutation_auth_mode="basic",
        )

        html = templates.get_template("index.html").render(context)
        bootstrap = extract_bootstrap_object(html, "window.APP_BOOTSTRAP =")

        self.assertEqual(bootstrap["readUiMutationAuthMode"], "basic")

    def test_index_loads_scripts_and_styles_of_its_own_version(self) -> None:
        html = templates.get_template("index.html").render(build_index_context(
            request=build_request("/"), snapshot=build_hostile_snapshot(), settings=Settings(), history_configured=False,
            storage_view_runtime=StorageViewRuntimePayload(system_id="system-a", views=[]),
        ))
        assets = re.findall(r'(?:<script src|rel="stylesheet" href)="([^"]+)"', html)
        self.assertGreaterEqual(len(assets), 6)
        for address in assets:
            self.assertRegex(address, rf"/static/[\w.]+\?v={re.escape(__version__)}$")

    def test_index_bootstrap_survives_hostile_values(self) -> None:
        snapshot = build_hostile_snapshot()
        runtime = StorageViewRuntimePayload(system_id="system-a", system_label=HOSTILE_TEXT, views=[])
        context = build_index_context(
            request=build_request("/"),
            snapshot=snapshot,
            storage_view_runtime=runtime,
            settings=Settings(),
            history_configured=False,
            snapshot_export_meta_json=json.dumps({"label": HOSTILE_TEXT}),
            preloaded_history_json=json.dumps({"0": {"note": HOSTILE_TEXT}}),
            initial_selected_slot_json=json.dumps(0),
            initial_history_io_chart_mode_json=json.dumps("total"),
        )

        html = templates.get_template("index.html").render(context)

        bootstrap = extract_bootstrap_object(html, "window.APP_BOOTSTRAP =")
        self.assertEqual(bootstrap["snapshot"]["selected_system_label"], HOSTILE_TEXT)
        self.assertEqual(bootstrap["snapshot"]["slots"][0]["model"], HOSTILE_TEXT)
        self.assertEqual(bootstrap["snapshot"]["warnings"], [HOSTILE_TEXT])
        self.assertEqual(bootstrap["storageViewsRuntime"]["system_label"], HOSTILE_TEXT)
        self.assertEqual(bootstrap["snapshotExportMeta"], {"label": HOSTILE_TEXT})
        self.assertEqual(bootstrap["preloadedHistoryBySlot"], {"0": {"note": HOSTILE_TEXT}})
        self.assertEqual(bootstrap["initialSelectedSlot"], 0)
        self.assertEqual(bootstrap["initialHistoryIoChartMode"], "total")
        self.assertEqual(bootstrap["preloadedHistorySummary"], {"counts": {}, "collector": {}})
        self.assertEqual(bootstrap["readUiMutationAuthMode"], "network")

        script_body = inline_script_block(html, "window.APP_BOOTSTRAP =")
        self.assertNotIn("<", script_body)
        self.assertNotIn(chr(0x2028), script_body)
        self.assertNotIn(chr(0x2029), script_body)

    def test_live_storage_fabric_route_preserves_root_path(self) -> None:
        snapshot = build_hostile_snapshot()
        runtime = StorageViewRuntimePayload(system_id="system-a", system_label="System A", views=[])
        context = build_index_context(
            request=build_request("/", root_path="/truenas-jbod-ui"),
            snapshot=snapshot,
            storage_view_runtime=runtime,
            settings=Settings(),
            history_configured=False,
        )

        html = templates.get_template("index.html").render(context)
        bootstrap = extract_bootstrap_object(html, "window.APP_BOOTSTRAP =")

        self.assertEqual(context["sas_fabric_view_url"], "/truenas-jbod-ui/sas-fabric")
        self.assertEqual(bootstrap["sasFabricViewUrl"], "/truenas-jbod-ui/sas-fabric")
        self.assertIn('id="sas-fabric-view-link" href="/truenas-jbod-ui/sas-fabric"', html)


class StorageFabricBootstrapTests(unittest.TestCase):
    def test_fabric_bootstrap_survives_hostile_values(self) -> None:
        snapshot = build_hostile_snapshot()
        fabric = SasFabricSnapshot(available=False, system_id="system-a", system_label=HOSTILE_TEXT)
        bootstrap = {
            "snapshot": snapshot.model_dump(mode="json"),
            "fabric": fabric.model_dump(mode="json"),
            "systemId": "system-a",
            "enclosureId": "front",
            "appVersion": "0.0.0-test",
        }

        html = templates.get_template("sas_fabric.html").render(
            {
                "request": build_request("/sas-fabric"),
                "snapshot": snapshot,
                "fabric": fabric,
                "settings": Settings(),
                "app_version": "0.0.0-test",
                "bootstrap_json": json.dumps(bootstrap),
            }
        )

        parsed = extract_bootstrap_object(html, "window.SAS_FABRIC_BOOTSTRAP =")
        self.assertEqual(parsed["fabric"]["system_label"], HOSTILE_TEXT)
        self.assertEqual(parsed["snapshot"]["selected_enclosure_label"], HOSTILE_TEXT)
        script_body = inline_script_block(html, "window.SAS_FABRIC_BOOTSTRAP =")
        self.assertNotIn("<", script_body)
        self.assertNotIn(chr(0x2028), script_body)


class StorageFabricSummaryCountTests(unittest.TestCase):
    """The server-rendered summary follows the same not-read rule as the page script (#1219)."""

    @staticmethod
    def _render_summary(fabric: SasFabricSnapshot) -> dict[str, str]:
        html = templates.get_template("sas_fabric.html").render(
            {
                "request": build_request("/sas-fabric"),
                "snapshot": InventorySnapshot(slots=[], refresh_interval_seconds=30),
                "fabric": fabric.model_dump(mode="json"),
                "settings": Settings(),
                "app_version": "0.0.0-test",
                "bootstrap_json": "{}",
            }
        )
        return {
            key: re.search(rf'id="fabric-summary-{key}">([^<]*)<', html).group(1)  # type: ignore[union-attr]
            for key in ("controllers", "paths", "expanders", "enclosures", "traces")
        }

    def test_unread_counts_render_as_not_read(self) -> None:
        fabric = SasFabricSnapshot(
            available=True,
            platform="core",
            controllers=[{"id": "controller:mpr0", "name": "mpr0"}],
            raw={"controller_read": {"counts": {
                "controllers": "partial", "paths": "complete", "expanders": "not_read", "enclosures": "partial",
            }}},
        )

        self.assertEqual(
            self._render_summary(fabric),
            {"controllers": "at least 1", "paths": "0", "expanders": "not read", "enclosures": "not read", "traces": "0"},
        )

    def test_whole_counts_render_as_numbers(self) -> None:
        complete = {"controllers": "complete", "paths": "complete", "expanders": "complete", "enclosures": "complete"}
        fabric = SasFabricSnapshot(
            available=True, platform="core", controllers=[{"id": "controller:mpr0"}], raw={"controller_read": {"counts": complete}},
        )
        self.assertEqual(
            self._render_summary(fabric),
            {"controllers": "1", "paths": "0", "expanders": "0", "enclosures": "0", "traces": "0"},
        )

    def test_core_counts_without_reported_completeness_say_not_reported(self) -> None:
        # Same rule as fabricCountText (#1347): a CORE count nobody vouched
        # for is never a plain number, and an omitted or null domain is not
        # "not read" either. Reported states keep their text.
        complete = {"controllers": "complete", "paths": "complete", "expanders": "complete", "enclosures": "complete"}
        unknown = {0: "not reported", 1: "1, completeness not reported"}
        layouts: dict[str, tuple[dict[str, Any], dict[int, str]]] = {
            "absent": ({}, unknown),
            "counts-absent": ({"controller_read": {"units": []}}, unknown),
            "domain-absent": ({"controller_read": {"counts": {"controllers": "complete", "paths": "complete"}}}, unknown),
            "domain-null": ({"controller_read": {"counts": {**complete, "expanders": None, "enclosures": None}}}, unknown),
            "complete": ({"controller_read": {"counts": complete}}, {0: "0", 1: "1"}),
            "partial": (
                {"controller_read": {"counts": {**complete, "expanders": "partial", "enclosures": "partial"}}},
                {0: "not read", 1: "at least 1"},
            ),
            "not-read": (
                {"controller_read": {"counts": {**complete, "expanders": "not_read", "enclosures": "not_read"}}},
                {0: "not read", 1: "not read"},
            ),
        }
        cases = 0
        for name, (raw, expected) in layouts.items():
            for count in (0, 1):
                fabric = SasFabricSnapshot(
                    available=True,
                    platform="core",
                    controllers=[{"id": "controller:mpr0"}],
                    expanders=[{"id": f"expander:{index}"} for index in range(count)],
                    enclosures=[{"id": f"enclosure:{index}"} for index in range(count)],
                    raw=raw,
                )
                summary = self._render_summary(fabric)
                for domain in ("expanders", "enclosures"):
                    cases += 1
                    with self.subTest(completeness=name, count=count, domain=domain):
                        self.assertEqual(summary[domain], expected[count])
        self.assertEqual(cases, 28)

    def test_sibling_counts_and_core_kind_follow_the_same_rule(self) -> None:
        fabric = SasFabricSnapshot(available=True, platform="core", controllers=[{"id": "controller:mpr0"}], raw={})
        self.assertEqual(
            self._render_summary(fabric),
            {
                "controllers": "1, completeness not reported",
                "paths": "not reported",
                "expanders": "not reported",
                "enclosures": "not reported",
                "traces": "0",
            },
        )
        # A CORE controller payload identified by its kind alone.
        by_kind = SasFabricSnapshot(available=True, controllers=[{"id": "controller:mpr0"}], raw={"fabric_kind": "core_mpr"})
        self.assertEqual(self._render_summary(by_kind)["controllers"], "1, completeness not reported")
        self.assertEqual(self._render_summary(by_kind)["expanders"], "not reported")

    def test_payloads_outside_the_core_contract_keep_plain_counts(self) -> None:
        for platform in ("linux", "quantastor", "scale", None):
            with self.subTest(platform=platform):
                fabric = SasFabricSnapshot(
                    available=True, platform=platform, controllers=[{"id": "controller:0"}], expanders=[{"id": "e"}], raw={},
                )
                self.assertEqual(
                    self._render_summary(fabric),
                    {"controllers": "1", "paths": "0", "expanders": "1", "enclosures": "0", "traces": "0"},
                )


class SnapshotExportBootstrapTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        EXPORT_HISTORY_CACHE.clear()
        EXPORT_RENDER_CACHE.clear()
        EXPORT_ZIP_CACHE.clear()

    async def test_offline_export_bootstrap_survives_hostile_values(self) -> None:
        exporter = SnapshotExportService(Settings(), FakeHistoryBackend(), templates)  # type: ignore[arg-type]

        rendered = await exporter.build_enclosure_snapshot_html(
            request=build_request("/"),
            snapshot=build_hostile_snapshot(),
            smart_summary_cache={"0": {"available": True, "model": HOSTILE_TEXT}},
            selected_slot=0,
            history_window_hours=24,
            io_chart_mode="total",
        )

        bootstrap = extract_bootstrap_object(rendered.html, "window.APP_BOOTSTRAP =")
        self.assertTrue(bootstrap["snapshotMode"])
        self.assertEqual(bootstrap["sasFabricViewUrl"], "#sas-fabric-panel")
        self.assertNotIn('id="sas-fabric-view-link"', rendered.html)
        self.assertEqual(bootstrap["snapshot"]["selected_system_label"], HOSTILE_TEXT)
        self.assertEqual(bootstrap["snapshot"]["slots"][0]["model"], HOSTILE_TEXT)
        self.assertEqual(bootstrap["preloadedSmartSummariesBySlot"]["0"]["model"], HOSTILE_TEXT)
        script_body = inline_script_block(rendered.html, "window.APP_BOOTSTRAP =")
        self.assertNotIn("<", script_body)
        self.assertNotIn(chr(0x2028), script_body)


if __name__ == "__main__":
    unittest.main()
