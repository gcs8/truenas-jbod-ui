"use strict";

// #914: every node and bay in the Connections panel is reachable. Complete
// production assets and templates; only HTTP is synthetic.
const { test, expect } = require("@playwright/test");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

const root = path.resolve(__dirname, "..");
const CONTROLLER = "controller:synthetic-hba";
const TRACE_NODES = 15;
const ENCLOSURES = 9;
const PATH_BAYS = 24;

function syntheticFabric() {
  const bays = Array.from({ length: PATH_BAYS }, (_, bay) => bay);
  const traceNodes = Array.from({ length: TRACE_NODES }, (_, index) => ({
    id: `node:trace-${index}`,
    kind: "expander",
    label: `Synthetic trace node ${String(index).padStart(2, "0")}`,
    controller_id: index < 3 ? CONTROLLER : "controller:elsewhere",
    related_slots: [0],
    metrics: {},
    raw: {},
  }));
  const enclosures = Array.from({ length: ENCLOSURES }, (_, index) => ({
    id: `node:enclosure-${index}`,
    kind: "storage-enclosure",
    label: `Synthetic view ${String(index).padStart(2, "0")}`,
    controller_id: CONTROLLER,
    related_slots: [index],
    metrics: {},
    raw: {},
  }));
  return {
    available: true,
    platform: "linux",
    system_id: "synthetic-system",
    selected_enclosure_id: "enc-a",
    raw: { fabric_domain: "storage_fabric", fabric_kind: "linux_ses" },
    nodes: [
      { id: CONTROLLER, kind: "controller", label: "synthetic-hba", related_slots: bays, metrics: {}, raw: {} },
      ...traceNodes,
      ...enclosures,
    ],
    controllers: [{ id: CONTROLLER, name: "synthetic-hba", related_slots: bays }],
    paths: [{ id: "path:synthetic-hba:mapped", controller: "synthetic-hba", state: "mapped", slots: bays, count: PATH_BAYS }],
    traces: [
      { id: "bay:0", kind: "bay", label: "Disk 0", slots: [0], node_ids: traceNodes.map((node) => node.id), metrics: {} },
      { id: "path:synthetic-hba:mapped", kind: "path", label: "mapped", slots: bays, node_ids: [CONTROLLER], metrics: {} },
    ],
    links: [],
    aliases: [],
    warnings: [],
    sources: {},
  };
}

let fixture;
test.beforeAll(() => {
  fixture = JSON.parse(execFileSync(process.env.PYTHON || "python3", ["-c", `
import json
from scripts.build_current_source_browser_fixture import build_live_fixture_html, build_synthetic_live_snapshot
from app.models.domain import StorageViewRuntimePayload
runtime = StorageViewRuntimePayload(system_id="synthetic-system", views=[])
print(json.dumps(dict(html=build_live_fixture_html(runtime), snapshot=build_synthetic_live_snapshot().model_dump(mode="json"))))
`], { cwd: root, encoding: "utf8", maxBuffer: 8 * 1024 * 1024 }));
});

test.use({ viewport: { width: 1600, height: 1000 }, serviceWorkers: "block" });

async function openConnections(page) {
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  const fabric = syntheticFabric();
  await page.route("**/*", async (route) => {
    const url = new URL(route.request().url());
    if (url.origin !== "https://synthetic.invalid") throw new Error(`Unexpected external request ${url.origin}`);
    if (url.pathname === "/") return route.fulfill({ contentType: "text/html", body: fixture.html });
    if (url.pathname.startsWith("/static/")) {
      const file = path.join(root, "app", url.pathname);
      return fs.existsSync(file) ? route.fulfill({ path: file }) : route.fulfill({ status: 404, body: "" });
    }
    let data = { ok: true, available: false };
    if (url.pathname === "/api/inventory") data = fixture.snapshot;
    if (url.pathname === "/api/storage-views") data = { system_id: "synthetic-system", views: [] };
    if (url.pathname === "/api/sas-fabric") data = fabric;
    return route.fulfill({ contentType: "application/json", body: JSON.stringify(data) });
  });
  await page.goto("https://synthetic.invalid/");
  await page.locator("#auto-refresh-toggle").uncheck();
  await page.locator("#sas-fabric-toggle-button").click();
  await expect(page.locator("#sas-fabric-lanes .sas-fabric-lane")).toHaveCount(1);
  return errors;
}

async function nestedInteractiveCount(page) {
  return page.evaluate(() => document.querySelectorAll(
    "#sas-fabric-panel button button, #sas-fabric-panel button a, #sas-fabric-panel button input, #sas-fabric-panel a button"
  ).length);
}

test("a storage path card lists every bay inside the card", async ({ page }) => {
  const errors = await openConnections(page);
  const card = page.locator("#sas-fabric-lanes .sas-fabric-path-card");
  await expect(card).toHaveCount(1);
  const expected = Array.from({ length: PATH_BAYS }, (_, bay) => String(bay).padStart(2, "0")).join(", ");
  await expect(card.locator(".sas-fabric-item-slots")).toHaveText(expected);
  // Nothing escapes the card into the path list.
  await expect(page.locator("#sas-fabric-lanes .sas-fabric-path-list > :not(.sas-fabric-path-card)")).toHaveCount(0);
  expect(await nestedInteractiveCount(page)).toBe(0);
  expect(errors).toEqual([]);
});

test("Enclosures / Views expands to every node and collapses again", async ({ page }) => {
  const errors = await openConnections(page);
  const stage = page.locator("#sas-fabric-lanes .sas-fabric-stage").filter({ hasText: "Enclosures / Views" });
  const nodes = stage.locator("[data-sas-fabric-node]");
  await expect(nodes).toHaveCount(6);
  const toggle = stage.locator("button[data-sas-fabric-expand-slots]");
  await expect(toggle).toHaveText(`+${ENCLOSURES - 6}`);
  await expect(toggle).toHaveAttribute("aria-expanded", "false");

  await toggle.focus();
  await page.keyboard.press("Enter");
  await expect(nodes).toHaveCount(ENCLOSURES);
  await expect(toggle).toHaveText("Show fewer");
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  await expect(toggle).toBeFocused();
  for (let index = 0; index < ENCLOSURES; index += 1) {
    await expect(stage.locator(`[data-sas-fabric-node="node:enclosure-${index}"]`)).toBeVisible();
  }

  await toggle.click();
  await expect(nodes).toHaveCount(6);
  await expect(toggle).toHaveText(`+${ENCLOSURES - 6}`);
  expect(await nestedInteractiveCount(page)).toBe(0);
  expect(errors).toEqual([]);
});

test("Selected Bay trace nodes are all reachable", async ({ page }) => {
  const errors = await openConnections(page);
  await expect(page.locator('[data-sas-fabric-slot="0"]').first()).toHaveClass(/is-selected/);
  const inspector = page.locator("#sas-fabric-inspector-body");
  await expect(inspector.locator("h4", { hasText: "Trace Nodes" })).toBeVisible();
  const nodes = inspector.locator("[data-sas-fabric-node]");
  await expect(nodes).toHaveCount(12);
  const toggle = inspector.locator("button[data-sas-fabric-expand-slots]");
  await expect(toggle).toHaveText(`+${TRACE_NODES - 12}`);

  await toggle.click();
  await expect(nodes).toHaveCount(TRACE_NODES);
  for (let index = 0; index < TRACE_NODES; index += 1) {
    await expect(inspector.locator(`[data-sas-fabric-node="node:trace-${index}"]`)).toBeVisible();
  }
  await expect(toggle).toHaveText("Show fewer");
  await toggle.click();
  await expect(nodes).toHaveCount(12);
  expect(await nestedInteractiveCount(page)).toBe(0);
  expect(errors).toEqual([]);
});

// Refs #1785: wide Connections bay maps keep every chip label inside its chip,
// keep 24 px tap targets, preserve the inspector floor on desktop, and scroll
// locally inside .sas-fabric-bay-layout at 390 px.
const WIDE_PROFILES = [
  "supermicro-cse-946-top-60",
  "dell-md1280-drawer-84",
  "generic-front-106-8x14",
  "generic-front-24-1x24",
];

function buildWideFixture(profileId) {
  return JSON.parse(execFileSync(process.env.PYTHON || "python3", ["-c", `
import json
import sys

import scripts.build_current_source_browser_fixture as builder
from app.models.domain import InventorySnapshot, StorageViewRuntimePayload
from app.services.profile_registry import _built_in_profiles, _profile_to_view

profile_id = sys.argv[1]
profile_cfg = next(p for p in _built_in_profiles() if p.id == profile_id)
profile_view = _profile_to_view(profile_cfg)
layout = profile_view.slot_layout
slot_numbers = sorted(s for row in layout for s in row if s is not None)
base = profile_view.slot_number_base or 0

# Leave the second-lowest slot empty and the third-lowest populated outside the
# controller lanes so both .is-empty and .is-outside span chips are measured.
empty_slot = slot_numbers[1]
outside_slot = slot_numbers[2]
lit_slots = [s for s in slot_numbers if s not in (empty_slot, outside_slot)]

data = builder.build_synthetic_live_snapshot().model_dump(mode="json")
template = data["slots"][0]
coords = {
    s: (r_idx, c_idx)
    for r_idx, row in enumerate(layout)
    for c_idx, s in enumerate(row)
    if s is not None
}
data["slots"] = [
    {
        **template,
        "slot": s,
        "slot_label": f"{s + base:02d}",
        "row_index": coords[s][0],
        "column_index": coords[s][1],
        "present": s != empty_slot,
        "state": "empty" if s == empty_slot else "healthy",
        "device_name": None if s == empty_slot else f"sd{s}",
        "serial": None if s == empty_slot else f"SANITIZED-WIDE-{s:03d}",
        "gptid": None if s == empty_slot else f"synthetic-gptid-{s}",
        "notes": None,
    }
    for s in slot_numbers
]
data["layout_rows"] = layout
data["layout_slot_count"] = len(slot_numbers)
data["layout_columns"] = profile_view.columns
data["selected_profile"] = profile_view.model_dump(mode="json")
data["enclosures"][0].update(
    profile_id=profile_view.id,
    rows=profile_view.rows,
    columns=profile_view.columns,
    slot_count=len(slot_numbers),
    slot_layout=layout,
)
data["summary"].update(
    disk_count=len(slot_numbers) - 1,
    mapped_slot_count=len(slot_numbers) - 1,
    manual_mapping_count=0,
)
snapshot = InventorySnapshot.model_validate(data)
builder.build_synthetic_live_snapshot = lambda: snapshot
runtime = StorageViewRuntimePayload(system_id="synthetic-system", views=[])

controllers = [
    {"id": f"controller:hba-{i}", "name": f"hba-{i}", "related_slots": lit_slots}
    for i in range(3)
]
nodes = [
    {
        "id": f"controller:hba-{i}",
        "kind": "controller",
        "label": f"hba-{i}",
        "related_slots": lit_slots,
        "metrics": {},
        "raw": {},
    }
    for i in range(3)
]
paths = [
    {
        "id": f"path:hba-{i}:active",
        "controller": f"hba-{i}",
        "state": "active",
        "slots": lit_slots,
        "count": len(lit_slots),
    }
    for i in range(3)
]
fabric = {
    "available": True,
    "platform": "linux",
    "system_id": "synthetic-system",
    "selected_enclosure_id": "enc-a",
    "raw": {"fabric_domain": "storage_fabric", "fabric_kind": "linux_ses"},
    "nodes": nodes,
    "controllers": controllers,
    "paths": paths,
    "traces": [
        {
            "id": f"bay:{slot_numbers[0]}",
            "kind": "bay",
            "label": f"Disk {slot_numbers[0]}",
            "slots": [slot_numbers[0]],
            "node_ids": [c["id"] for c in controllers],
            "metrics": {},
        }
    ],
    "links": [],
    "aliases": [],
    "warnings": [],
    "sources": {},
}
print(json.dumps({
    "html": builder.build_live_fixture_html(runtime),
    "snapshot": snapshot.model_dump(mode="json"),
    "fabric": fabric,
    "slotCount": len(slot_numbers),
}))
`, profileId], { cwd: root, encoding: "utf8", maxBuffer: 16 * 1024 * 1024 }));
}

const wideFixtures = {};
test.beforeAll(() => {
  for (const profileId of WIDE_PROFILES) wideFixtures[profileId] = buildWideFixture(profileId);
});

async function openWideConnections(page, profileId, viewport) {
  await page.setViewportSize(viewport);
  const wideFixture = wideFixtures[profileId];
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("**/*", async (route) => {
    const url = new URL(route.request().url());
    if (url.origin !== "https://synthetic.invalid") throw new Error(`Unexpected external request ${url.origin}`);
    if (url.pathname === "/") return route.fulfill({ contentType: "text/html", body: wideFixture.html });
    if (url.pathname.startsWith("/static/")) {
      const file = path.join(root, "app", url.pathname);
      return fs.existsSync(file) ? route.fulfill({ path: file }) : route.fulfill({ status: 404, body: "" });
    }
    let data = { ok: true, available: false };
    if (url.pathname === "/api/inventory") data = wideFixture.snapshot;
    if (url.pathname === "/api/storage-views") data = { system_id: "synthetic-system", views: [] };
    if (url.pathname === "/api/sas-fabric") data = wideFixture.fabric;
    return route.fulfill({ contentType: "application/json", body: JSON.stringify(data) });
  });
  await page.goto("https://synthetic.invalid/");
  await page.locator("#auto-refresh-toggle").uncheck();
  await page.locator("#sas-fabric-toggle-button").click();
  await expect(page.locator("#sas-fabric-lanes .sas-fabric-lane")).toHaveCount(3);
  await expect(page.locator("#sas-fabric-lanes .sas-fabric-bay-layout")).toHaveCount(3);
  return errors;
}

async function expectBayMapReadable(page, { expectLocalScroll = false, checkInspectorFloor = false } = {}) {
  const report = await page.evaluate(({ expectLocalScroll, checkInspectorFloor }) => {
    const issues = [];
    const docOverflow = document.documentElement.scrollWidth - window.innerWidth;
    if (docOverflow > 1) {
      issues.push(`page horizontal overflow: ${document.documentElement.scrollWidth} > ${window.innerWidth}`);
    }
    const layouts = Array.from(document.querySelectorAll("#sas-fabric-lanes .sas-fabric-bay-layout"));
    let outsideCount = 0;
    let emptyCount = 0;
    let buttonCount = 0;
    for (const [layoutIndex, layout] of layouts.entries()) {
      const chips = Array.from(layout.querySelectorAll(".sas-fabric-bay-chip"));
      for (const chip of chips) {
        if (chip.tagName === "BUTTON") buttonCount += 1;
        if (chip.classList.contains("is-outside")) outsideCount += 1;
        if (chip.classList.contains("is-empty")) emptyCount += 1;
        const label = (chip.textContent || "").trim();
        if (chip.scrollWidth > chip.clientWidth + 1) {
          issues.push(`lane ${layoutIndex} chip "${label}" scrollWidth ${chip.scrollWidth} > clientWidth ${chip.clientWidth}`);
        }
        const rect = chip.getBoundingClientRect();
        if (rect.width < 23.5 || rect.height < 24) {
          issues.push(`lane ${layoutIndex} chip "${label}" size ${rect.width.toFixed(1)}x${rect.height.toFixed(1)} below 24x24 floor`);
        }
        const range = document.createRange();
        range.selectNodeContents(chip);
        const textRect = range.getBoundingClientRect();
        const innerLeft = rect.left + chip.clientLeft;
        const innerRight = innerLeft + chip.clientWidth;
        if (textRect.left < innerLeft - 0.5 || textRect.right > innerRight + 0.5) {
          issues.push(
            `lane ${layoutIndex} chip "${label}" text [${textRect.left.toFixed(1)}, ${textRect.right.toFixed(1)}] ` +
            `overflows inner box [${innerLeft.toFixed(1)}, ${innerRight.toFixed(1)}]`,
          );
        }
      }
      if (expectLocalScroll) {
        const overflowX = getComputedStyle(layout).overflowX;
        if (overflowX !== "auto") {
          issues.push(`lane ${layoutIndex} bay layout overflowX is "${overflowX}", expected "auto"`);
        }
        if (layout.scrollWidth <= layout.clientWidth) {
          issues.push(`lane ${layoutIndex} bay layout did not scroll locally (${layout.scrollWidth} <= ${layout.clientWidth})`);
        } else {
          const firstRowChips = Array.from(layout.querySelectorAll(".sas-fabric-bay-row")[0].querySelectorAll(".sas-fabric-bay-chip"));
          const layoutRect = layout.getBoundingClientRect();
          const boxLeft = layoutRect.left + layout.clientLeft;
          const boxRight = boxLeft + layout.clientWidth;

          layout.scrollLeft = 0;
          const firstRect = firstRowChips[0].getBoundingClientRect();
          if (firstRect.left < boxLeft - 0.5 || firstRect.right > boxRight + 0.5) {
            issues.push(`lane ${layoutIndex} first chip [${firstRect.left.toFixed(1)}, ${firstRect.right.toFixed(1)}] outside [${boxLeft.toFixed(1)}, ${boxRight.toFixed(1)}] at scrollLeft=0`);
          }

          layout.scrollLeft = layout.scrollWidth;
          const lastRect = firstRowChips[firstRowChips.length - 1].getBoundingClientRect();
          if (lastRect.left < boxLeft - 0.5 || lastRect.right > boxRight + 0.5) {
            issues.push(`lane ${layoutIndex} last chip [${lastRect.left.toFixed(1)}, ${lastRect.right.toFixed(1)}] outside [${boxLeft.toFixed(1)}, ${boxRight.toFixed(1)}] at max scroll`);
          }
          layout.scrollLeft = 0;
        }
      }
    }
    if (checkInspectorFloor) {
      const inspector = document.querySelector(".sas-fabric-inspector");
      const width = inspector ? inspector.getBoundingClientRect().width : 0;
      if (width < 299) {
        issues.push(`inspector width ${width.toFixed(1)} below 300px floor`);
      }
    }
    if (buttonCount === 0 || outsideCount === 0 || emptyCount === 0) {
      issues.push(`expected button/outside/empty chips, got ${buttonCount}/${outsideCount}/${emptyCount}`);
    }
    const laneTops = Array.from(document.querySelectorAll("#sas-fabric-lanes .sas-fabric-lane"))
      .map((lane) => Math.round(lane.getBoundingClientRect().top));
    return { issues, laneTops };
  }, { expectLocalScroll, checkInspectorFloor });

  expect(report.issues).toEqual([]);
  return report.laneTops;
}

test("60-bay top-loader keeps chip labels readable at 1920, 1600, and 390 px", async ({ page }) => {
  const errors1920 = await openWideConnections(page, "supermicro-cse-946-top-60", { width: 1920, height: 1080 });
  const laneTops = await expectBayMapReadable(page);
  expect(laneTops[0], "two 60-bay lanes stay side-by-side at 1920 px").toBe(laneTops[1]);
  expect(laneTops[2], "third 60-bay lane wraps to the next row at 1920 px").toBeGreaterThan(laneTops[0]);
  expect(errors1920).toEqual([]);

  const errors1600 = await openWideConnections(page, "supermicro-cse-946-top-60", { width: 1600, height: 1000 });
  await expectBayMapReadable(page);
  expect(errors1600).toEqual([]);

  const errors390 = await openWideConnections(page, "supermicro-cse-946-top-60", { width: 390, height: 900 });
  await expectBayMapReadable(page, { expectLocalScroll: true });
  expect(errors390).toEqual([]);
});

test("dell-md1280-drawer-84 (14 cols, 2-digit) keeps chip labels readable at 1920 and 1600 px", async ({ page }) => {
  for (const viewport of [{ width: 1920, height: 1080 }, { width: 1600, height: 1000 }]) {
    const errors = await openWideConnections(page, "dell-md1280-drawer-84", viewport);
    await expectBayMapReadable(page);
    expect(errors).toEqual([]);
  }
});

test("generic-front-106-8x14 (14 cols, 3-digit) keeps chip labels readable across widths", async ({ page }) => {
  for (const [viewport, opts] of [
    [{ width: 1920, height: 1080 }, {}],
    [{ width: 1600, height: 1000 }, {}],
    [{ width: 1280, height: 800 }, { checkInspectorFloor: true }],
    [{ width: 390, height: 900 }, { expectLocalScroll: true }],
  ]) {
    const errors = await openWideConnections(page, "generic-front-106-8x14", viewport);
    await expectBayMapReadable(page, opts);
    expect(errors).toEqual([]);
  }
});

test("generic-front-24-1x24 (24 cols) keeps chip labels readable across widths", async ({ page }) => {
  for (const [viewport, opts] of [
    [{ width: 1920, height: 1080 }, {}],
    [{ width: 1600, height: 1000 }, {}],
    [{ width: 1280, height: 800 }, { checkInspectorFloor: true }],
    [{ width: 390, height: 900 }, { expectLocalScroll: true }],
  ]) {
    const errors = await openWideConnections(page, "generic-front-24-1x24", viewport);
    await expectBayMapReadable(page, opts);
    expect(errors).toEqual([]);
  }
});
