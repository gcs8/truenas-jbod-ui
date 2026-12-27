"use strict";

// Shared registration for the standalone spec and the existing CI entry point.
module.exports = function registerFixtureSuite({ test, expect }) {
// Complete production assets and templates, synthetic HTTP only. The test export
// exposes closure state/entry points without replacing production orchestration.
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const root = path.resolve(__dirname, "../..");
const revision = process.env.SMART_SOURCE_REVISION;
function source(file) {
  return revision ? execFileSync("git", ["show", `${revision}:${file}`], { cwd: root, encoding: "utf8" }) : fs.readFileSync(path.join(root, file), "utf8");
}
function exposed(file, names) {
  return source(file).replace(/\}\)\(\);\s*$/, `window.smartTest = { ${names} };\n})();`);
}
let fixture;
test.beforeAll(() => {
  fixture = JSON.parse(execFileSync(process.env.PYTHON || "python3", ["-c", `
import json
from scripts.build_current_source_browser_fixture import build_synthetic_live_snapshot, build_live_fixture_html, build_fixture_request, TEMPLATES
from app.config import Settings, SystemConfig
from app.models.domain import StorageViewRuntimePayload
from app.services import proxmox_inventory
from app.services.proxmox_api import Cluster, Member
snapshot = build_synthetic_live_snapshot().model_dump(mode="json")
snapshot["slots"][0]["serial"] = "SANITIZED-OWNER-A"
snapshot["systems"].append(dict(id="synthetic-second", label="Second System", platform="linux"))
runtime = dict(system_id="synthetic-system", views=[dict(id="saved-chassis", label="Saved Chassis", kind="manual", template_id="synthetic-profile", slot_count=1, slot_layout=[[0]], slots=[dict(slot_index=0, slot_label="00", occupied=True, state="matched", source="inventory_candidate", device_name="sdx", serial="SANITIZED-OWNER-A")])])
fabric = dict(available=True, platform="linux", system_id="synthetic-system", selected_enclosure_id="enc-a", nodes=[dict(id="bay:0", kind="bay", label="Disk 1", related_slots=[0], metrics={}, raw={})], traces=[dict(id="bay:0", kind="bay", label="Disk 1", slots=[0], node_ids=["bay:0"], link_ids=[], metrics={}, evidence=[])], links=[], controllers=[], paths=[], expanders=[], enclosures=[], warnings=[], sources={}, raw={})
html = build_live_fixture_html(StorageViewRuntimePayload.model_validate(runtime))
fabric_html = TEMPLATES.env.get_template("sas_fabric.html").render(request=build_fixture_request(), snapshot=snapshot, fabric=fabric, app_version="synthetic", bootstrap_json=json.dumps(dict(snapshot=snapshot, fabric=fabric)))
def node(census):
    return proxmox_inventory.build_snapshot(Settings(), SystemConfig(id="synthetic-system"),
        Cluster(members=[Member("node-a", "online", disk_census=census)]), {}, [f"node-a: disk census {census}."], None).model_dump(mode="json")
print(json.dumps(dict(html=html, fabricHtml=fabric_html, snapshot=snapshot, runtime=runtime, fabric=fabric, nodes=dict(read=node("observed"), unread=node("timed out")))))
`], { cwd: root, encoding: "utf8", maxBuffer: 8 * 1024 * 1024 }));
});

test.use({ viewport: { width: 1280, height: 900 }, serviceWorkers: "block" });
async function open(page, { fabric = false, strategy = "single", delay = 600000, snapshot = fixture.snapshot, runtime = fixture.runtime } = {}) {
  const http = { pending: [], calls: [], errors: [], snapshot: structuredClone(snapshot), runtime: structuredClone(runtime) };
  page.on("pageerror", error => http.errors.push(error.message));
  await page.addInitScript(({ snapshot, runtime, strategy, delay }) => {
    Object.defineProperty(window, "APP_BOOTSTRAP", { configurable: true, set(value) {
      value.snapshot = snapshot;
      value.layoutRows = snapshot.layout_rows;
      value.storageViewsRuntime = runtime;
      value.initialSelectedSlot = null;
      value.smartPrefetchStrategy = strategy;
      value.smartPrefetchDelayMs = delay;
      value.smartPrefetchChunkSize = 1;
      value.smartPrefetchSingleThreshold = 1; // "auto" reads three bays in chunks
      Object.defineProperty(window, "APP_BOOTSTRAP", { value, writable: true });
    } });
    const raf = window.requestAnimationFrame.bind(window);
    window.paintQueue = [];
    window.requestAnimationFrame = callback => window.holdPaint ? (window.paintQueue.push(callback), 1) : raf(callback);
    window.releasePaint = () => { window.holdPaint = false; window.paintQueue.splice(0).forEach(callback => raf(callback)); };
  }, { snapshot: http.snapshot, runtime: http.runtime, strategy, delay });
  await page.route("**/*", async route => {
    const url = new URL(route.request().url());
    if (url.origin !== "https://synthetic.invalid") throw new Error(`Unexpected external request ${url.origin}`);
    if (url.pathname === "/") return route.fulfill({ contentType: "text/html", body: fabric ? fixture.fabricHtml : fixture.html });
    if (url.pathname === "/static/app.js") return route.fulfill({ contentType: "text/javascript", body: exposed("app/static/app.js", "state, ensureSmartSummary, ensureStorageViewSmartSummary, ensureSmartSummaryOnInteraction, runSmartPrefetch, scheduleSmartPrefetch, refreshSnapshot, applySnapshot, applyStorageViewRuntime, getSmartCacheKey, getStorageViewSmartCacheKey, getSmartSummaryEntry, getStorageViewSmartSummaryEntry, getSelectedHistoryTarget, renderAll") });
    if (url.pathname === "/static/sas_fabric_view.js") return route.fulfill({ contentType: "text/javascript", body: exposed("app/static/sas_fabric_view.js", "state, render, applySnapshot, refreshFabric, ensureSelectedSmartSummary, smartSummaryForSlot") });
    if (url.pathname.startsWith("/static/")) {
      const file = path.join(root, "app", url.pathname);
      return fs.existsSync(file) ? route.fulfill({ path: file }) : route.fulfill({ status: 404, body: "" });
    }
    if (url.pathname.endsWith("/smart") || url.pathname.endsWith("/smart-batch")) {
      http.calls.push(url.pathname);
      http.pending.push(route);
      return;
    }
    let data = { available: false, ok: true };
    if (url.pathname === "/api/inventory") data = { ...http.snapshot, selected_system_id: url.searchParams.get("system_id") || http.snapshot.selected_system_id };
    if (url.pathname === "/api/storage-views") data = { ...http.runtime, system_id: url.searchParams.get("system_id") || http.runtime.system_id };
    if (url.pathname === "/api/sas-fabric") data = fixture.fabric;
    return route.fulfill({ contentType: "application/json", body: JSON.stringify(data) });
  });
  await page.goto(`https://synthetic.invalid/${fabric ? "?mode=disk" : ""}`);
  await expect.poll(() => page.evaluate(() => Boolean(window.smartTest))).toBe(true);
  return http;
}
async function settle(route, temperature = 71, available = true) {
  const summary = { available, temperature_c: temperature, serial: "SANITIZED-OWNER-A", message: available ? "" : "Temporarily unavailable" };
  const data = route.request().url().includes("smart-batch")
    ? { summaries: route.request().postDataJSON().slots.map(slot => ({ slot, summary })) } : summary;
  await route.fulfill({ contentType: "application/json", body: JSON.stringify(data) });
}
async function startBatch(page) {
  await page.evaluate(() => { const t = smartTest; t.scheduleSmartPrefetch(); void t.runSmartPrefetch(t.state.smartPrefetchToken, t.state.smartPrefetchScopeKey); });
}
async function startSlot(page, saved = false) {
  await page.evaluate(saved => { const t = smartTest; const view = t.state.storageViewsRuntime.views[0]; void (saved ? t.ensureStorageViewSmartSummary(view, view.slots[0]) : t.ensureSmartSummary(t.state.snapshot.slots[0])); }, saved);
}
async function cachedTemperatures(page) {
  return page.evaluate(() => Object.values(smartTest.state.smartSummaries).map(entry => entry.data?.temperature_c).filter(value => value != null));
}

// Saved candidates and live slots are produced independently. Exercise their
// compatibility through the real selector and tile, not just an exported key.
async function setSnapshotBackedIdentity(page, live, saved) {
  await page.evaluate(({ live, saved }) => {
    const t = smartTest;
    const snapshot = structuredClone(t.state.snapshot);
    Object.assign(snapshot.slots[0], { serial: null, logical_unit_id: null, gptid: null }, live);
    t.applySnapshot(snapshot);
    const runtime = structuredClone(t.state.storageViewsRuntime);
    runtime.views[0].backing_enclosure_id = "enc-a";
    Object.assign(runtime.views[0].slots[0], {
      snapshot_slot: 0, source: "inventory_candidate",
      serial: null, logical_unit_id: null, gptid: null,
    }, saved);
    t.applyStorageViewRuntime(runtime);
    t.renderAll();
  }, { live, saved });
}
async function selectSavedTile(page) {
  await page.locator("#enclosure-select").selectOption("view:saved-chassis");
  await page.locator('.slot-tile[data-slot="0"]').click();
  expect(await page.evaluate(() => smartTest.state.selectedStorageViewRuntimeId)).toBe("saved-chassis");
  expect(await page.evaluate(() => smartTest.state.selectedSlot)).toBe(0);
}

// Exercise the real mapping handlers, renderers and read owners together. Only
// HTTP is simulated. The two disks deliberately reuse a physical bay.
async function openBay(page, kind = "live") {
  const http = await open(page);
  await page.waitForFunction(() => !smartTest.state.storageViewsRuntimeLoading);
  const view = http.runtime.views[0];
  if (kind === "live" || kind === "manual") {
    Object.assign(view, { kind: "ses_enclosure", backing_enclosure_id: "enc-a" });
  } else {
    view.kind = kind;
    view.template_id = kind === "boot_devices" ? "satadom-pair-2" : "aoc-slg4-2h8m2-2";
  }
  if (kind === "live") {
    Object.assign(view.slots[0], { snapshot_slot: 0, snapshot_enclosure_id: "enc-a" });
  } else {
    Object.assign(view.slots[0], { manual_mapping_only: kind === "manual", serial: "SANITIZED-VIEW" });
  }
  Object.assign(http.snapshot.slots[0], { mapping_revision: "one", mapping_clear_revision: "one" });
  await page.evaluate(({ snapshot, runtime }) => {
    smartTest.state.writePolicy = { enabled: true, mode: "network" };
    smartTest.applySnapshot(snapshot);
    smartTest.applyStorageViewRuntime(runtime);
    smartTest.renderAll();
  }, { snapshot: http.snapshot, runtime: http.runtime });
  await selectSavedTile(page);
  await expect.poll(() => http.pending.length).toBe(1);
  await page.locator("#sas-fabric-toggle-button").click();
  await page.waitForFunction(() => smartTest.state.sasFabric.data && !smartTest.state.sasFabric.loading);
  for (const slot of [http.snapshot.slots[0], view.slots[0]]) {
    Object.assign(slot, { serial: "SANITIZED-OWNER-B", device_name: "sdy" });
  }
  http.maps = 0;
  await page.route("**/api/sas-fabric?**", route => {
    http.maps++;
    return route.fulfill({ json: fixture.fabric });
  });
  return http;
}

const saveButton = '#mapping-form button[type="submit"]';
const bayHistory = page => page.evaluate(() => smartTest.getSelectedHistoryTarget()?.slot.serial ?? null);
async function restoreBays(page, http) {
  await page.route("**/api/mappings/import/**", route => route.fulfill({ json: { revision: "one", import_digest: "test" } }));
  await page.route("**/api/mappings/import?**", route => route.fulfill({ json: { snapshot: http.snapshot, imported: 1 } }));
  await page.locator("#mapping-import-file").setInputFiles({ name: "test.json", mimeType: "application/json", buffer: Buffer.from("{}") });
  await expect(page.locator("#confirm-action-dialog")).toBeVisible();
  await expect(page.locator("#confirm-action-cancel")).toBeFocused();
  await page.locator("#confirm-action-confirm").click();
}

test("bay save retires older inventory and keeps one SMART owner and keyboard focus", async ({ page }) => {
  const http = await openBay(page);
  let previous, reload;
  await page.route("**/api/inventory?**", route => { previous = route; });
  await page.route("**/api/storage-views?**", route => { reload = route; });
  await page.route("**/api/slots/0/mapping?**", route => route.fulfill({ json: { snapshot: http.snapshot } }));
  await page.evaluate(() => { window.previousRefresh = smartTest.refreshSnapshot(false); });
  await expect.poll(() => Boolean(previous)).toBe(true);
  const save = page.locator(saveButton);
  await save.focus();
  await page.keyboard.press("Enter");
  await expect.poll(() => Boolean(reload)).toBe(true);
  await expect(page.locator("#detail-kv-grid")).toContainText("SANITIZED-OWNER-B");
  await expect.poll(() => http.pending.length).toBe(2);
  await reload.fulfill({ json: http.runtime });
  await previous.fulfill({ json: fixture.snapshot });
  await page.evaluate(() => window.previousRefresh);
  await expect(save).toBeFocused();
  await settle(http.pending[0], 71);
  await settle(http.pending[1], 38);
  await expect.poll(() => cachedTemperatures(page)).toEqual([38]);
  await page.locator('.slot-tile[data-slot="0"]').focus();
  await expect(page.locator("#slot-tooltip")).toContainText("SANITIZED-OWNER-B");
  expect(await bayHistory(page)).toBe("SANITIZED-OWNER-B");
  expect(http.maps).toBe(1);
  expect(http.calls).toHaveLength(2);
  expect(http.errors).toEqual([]);
});

test("bay save refused for a disk change replaces Connections even if the view read fails", async ({ page }) => {
  const http = await openBay(page);
  await page.route("**/api/slots/0/mapping?**", route => route.fulfill({
    status: 409, json: { error: "mapping_disk_changed", detail: "The disk changed." },
  }));
  await page.route("**/api/storage-views?**", route => route.fulfill({ status: 500, json: { detail: "Unavailable" } }));
  await page.locator(saveButton).click();
  await expect(page.locator("#storage-view-runtime-retry")).toBeVisible();
  await expect.poll(() => http.maps).toBe(1);
  await expect(page.locator("#detail-kv-grid")).toContainText("SANITIZED-OWNER-B");
  expect(await bayHistory(page)).toBe("SANITIZED-OWNER-B");
  expect(http.errors).toEqual([]);
});

for (const [kind, unread] of [["nvme_carrier"], ["boot_devices"], ["manual"], ["boot_devices", true]]) {
  test(`${kind} keeps its reading during an ordinary refresh and after a failed read${unread ? " with an unread bay" : ""}`, async ({ page }) => {
    const http = await openBay(page, kind);
    const tile = page.locator('.slot-tile[data-slot="0"]');
    const label = await tile.textContent();
    const counts = await page.locator("#mapping-health-summary").textContent();
    let pending;
    const snapshot = structuredClone(fixture.snapshot);
    if (unread) {
      Object.assign(snapshot.slots[0], { present: false, presence_known: false, state: "unknown",
        device_name: null, serial: null, gptid: null, logical_unit_id: null });
    }
    await page.route("**/api/storage-views?**", route => { pending = route; });
    await page.route("**/api/inventory?**", route => route.fulfill({ json: snapshot }));
    await page.evaluate(() => smartTest.refreshSnapshot(true));
    await expect.poll(() => Boolean(pending)).toBe(true);
    await page.waitForFunction(() => !smartTest.state.sasFabric.loading);
    const checkReading = async () => {
      await expect(tile).toBeVisible();
      await expect(tile).toHaveText(label);
      await expect(page.locator("#mapping-health-summary")).toHaveText(counts);
      await expect(page.locator("#detail-kv-grid")).toBeVisible();
      await expect(page.locator("#detail-kv-grid")).toContainText("SANITIZED-VIEW");
      expect(await bayHistory(page)).toBe("SANITIZED-VIEW");
    };
    await checkReading();
    await pending.fulfill({ status: 500, json: { detail: "Unavailable" } });
    await expect(page.locator("#storage-view-runtime-retry")).toBeVisible();
    await checkReading();
    expect(http.errors).toEqual([]);
  });
}

test("manual-only bay withholds the old reading after restore and failed reload", async ({ page }) => {
  const http = await openBay(page, "manual");
  await page.route("**/api/storage-views?**", route => route.fulfill({ status: 500, json: { detail: "Unavailable" } }));
  await restoreBays(page, http);
  await expect(page.locator("#storage-view-runtime-retry")).toBeVisible();
  await page.waitForFunction(() => !smartTest.state.sasFabric.loading);
  await settle(http.pending[0]);
  await expect(page.locator("#sas-fabric-inspector-body")).not.toContainText("sdx");
  await expect(page.locator('.slot-tile[data-slot="0"]')).not.toContainText(/sdx|sdy|SANITIZED/);
  await expect(page.locator("#detail-content")).toBeHidden();
  expect(await bayHistory(page)).toBeNull();
  expect(http.errors).toEqual([]);
});

test("a refused bay save keeps the refresh that was already running", async ({ page }) => {
  const http = await openBay(page);
  let refresh;
  await page.route("**/api/inventory?**", route => { refresh = route; });
  await page.route("**/api/slots/0/mapping?**", route => route.fulfill({ status: 403, json: { detail: "Refused." } }));
  await page.evaluate(() => { void smartTest.refreshSnapshot(true); });
  await expect.poll(() => Boolean(refresh)).toBe(true);
  await page.locator(saveButton).click();
  await expect(page.locator("#status-text")).toContainText("Refused.");
  await refresh.fulfill({ json: http.snapshot });
  await expect(page.locator("#detail-kv-grid")).toContainText("SANITIZED-OWNER-B");
  expect(await bayHistory(page)).toBe("SANITIZED-OWNER-B");
  expect(http.errors).toEqual([]);
});

test("Connections names no disk for a card slot whose old bay holds another disk", async ({ page }) => {
  const http = await openBay(page, "boot_devices");
  await page.evaluate(() => {
    Object.assign(smartTest.state.storageViewsRuntime.views[0].slots[0], { snapshot_slot: 0, snapshot_enclosure_id: "enc-a" });
  });
  await page.route("**/api/storage-views?**", route => route.fulfill({ status: 500, json: { detail: "Unavailable" } }));
  await page.evaluate(() => { void smartTest.refreshSnapshot(true); });
  await expect(page.locator("#storage-view-runtime-retry")).toBeVisible();
  await expect.poll(() => http.maps).toBeGreaterThan(0);
  await expect(page.locator("#sas-fabric-inspector-body")).toHaveText("Storage view not yet verified.");
  await expect(page.locator('.slot-tile[data-slot="0"]')).not.toContainText(/sdx|sdy|SANITIZED/);
  expect(http.errors).toEqual([]);
});

for (const failed of [false, true]) {
test(`a before-change answer is read again until the server is done and ${failed ? "an old reading is not called up to date" : "keeps the light warning"}`, async ({ page }) => {
  const http = await openBay(page);
  const stale = "Saved. The bays shown are from before this change.";
  // inventory_reply puts the notice of a failed host before the other warnings.
  const notice = failed ? "The host could not be read." : null;
  Object.assign(http.snapshot, { stale_notice: notice, warnings: notice ? [notice] : [] });
  let reads = 0;
  await page.route("**/api/inventory?**", route => (++reads > 4 ? route.fulfill({ json: http.snapshot })
    : route.fulfill({ status: 503, headers: { "Retry-After": "1" }, json: { detail: "Still refreshing." } })));
  await page.route("**/api/slots/0/mapping?**", route => route.fulfill({ json: {
    snapshot: { ...fixture.snapshot, stale_notice: notice, warnings: [...http.snapshot.warnings, stale] },
    warning: failed ? stale : `The light is still on. ${stale}`,
  } }));
  // A later redraw clears "Up to date.", so keep every text.
  await page.locator("#status-text").evaluate(node => {
    window.statusTexts = [];
    new MutationObserver(() => window.statusTexts.push(node.textContent)).observe(node, { childList: true, characterData: true, subtree: true });
  });
  await page.locator(saveButton).click();
  await expect(page.locator("#inventory-scope-note")).toContainText(stale);
  await expect(page.locator("main.content-grid")).toBeHidden();
  await expect(page.locator("#detail-kv-grid")).toContainText("SANITIZED-OWNER-B", { timeout: 15000 });
  await expect(page.locator("#status-text")).toHaveText(failed ? "" : "The light is still on.");
  if (failed) {
    await expect(page.locator("#inventory-stale-notice")).toContainText("These bays were read at");
    expect(await page.evaluate(() => window.statusTexts)).not.toContain("Up to date.");
  }
  expect(http.errors).toEqual([]);
});
}

test("a bay save finishing on another shelf reads the system's saved views again", async ({ page }) => {
  const http = await openBay(page, "manual");
  const shelf = { ...http.snapshot.enclosures[0], id: "enc-b", label: "Shelf B" };
  http.snapshot.enclosures.push(shelf);
  await page.evaluate(added => { smartTest.state.snapshot.enclosures.push(added); smartTest.renderAll(); }, shelf);
  await page.locator("#enclosure-select").selectOption("enclosure:enc-a");
  await page.route("**/api/inventory?**", route => route.fulfill({ json: { ...http.snapshot,
    selected_enclosure_id: new URL(route.request().url()).searchParams.get("enclosure_id") } }));
  await page.route("**/api/storage-views?**", route => route.fulfill({ json: http.runtime }));
  const views = () => page.waitForFunction(() => !smartTest.state.storageViewsRuntimeLoading);
  await page.evaluate(() => smartTest.refreshSnapshot(true));
  await views();
  let save, reload;
  await page.route("**/api/slots/0/mapping?**", route => { save = route; });
  await page.locator('.slot-tile[data-slot="0"]').click();
  await page.locator(saveButton).click();
  await expect.poll(() => Boolean(save)).toBe(true);
  await page.locator("#enclosure-select").selectOption("enclosure:enc-b");
  await page.waitForFunction(() => smartTest.state.snapshot.selected_enclosure_id === "enc-b");
  await views();
  await page.route("**/api/storage-views?**", route => { reload = route; });
  await save.fulfill({ json: { snapshot: http.snapshot } });
  await expect.poll(() => Boolean(reload)).toBe(true);
  const saved = page.locator('#enclosure-select option[value="view:saved-chassis"]');
  await expect(saved).toBeDisabled();
  await reload.fulfill({ json: http.runtime });
  await expect(saved).toBeEnabled();
  expect(http.errors).toEqual([]);
});

const knownLiveIdentity = {
  serial: "SANITIZED-OWNER-A", logical_unit_id: "SANITIZED-LUID", gptid: "synthetic-gptid-0",
};
const savedIdentityCases = [
  ["missing secondary LUID", knownLiveIdentity, { serial: "SANITIZED-OWNER-A", gptid: "synthetic-gptid-0" }],
  ["case normalization", knownLiveIdentity, { serial: "sanitized-owner-a", logical_unit_id: "sanitized-luid", gptid: "SYNTHETIC-GPTID-0" }],
  ["whitespace normalization", knownLiveIdentity, { serial: "  SANITIZED-OWNER-A\t", logical_unit_id: " SANITIZED-LUID " }],
  ["serial without secondaries", knownLiveIdentity, { serial: "SANITIZED-OWNER-A" }],
  ["LUID without secondary GPTID", { logical_unit_id: "SANITIZED-LUID", gptid: "synthetic-gptid-0" }, { logical_unit_id: "SANITIZED-LUID" }],
  ["LUID normalization", { logical_unit_id: "SANITIZED-LUID" }, { serial: " ", logical_unit_id: " sanitized-luid " }],
  ["GPTID normalization", { gptid: "synthetic-gptid-0" }, { gptid: " SYNTHETIC-GPTID-0 " }],
];
for (const [name, live, saved] of savedIdentityCases) {
  test(`saved/live compatibility admits public selection: ${name}`, async ({ page }) => {
    const http = await open(page);
    await setSnapshotBackedIdentity(page, live, saved);
    await selectSavedTile(page);
    expect(http.errors).toEqual([]);
    await expect.poll(() => http.pending.length, { timeout: 3000 }).toBe(1);
    expect(http.calls).toEqual(["/api/storage-views/saved-chassis/slots/0/smart"]);
    await settle(http.pending[0], 46);
    await expect.poll(() => cachedTemperatures(page)).toContain(46);
    await startSlot(page, true);
    expect(http.calls.length).toBe(1);
    expect(http.errors).toEqual([]);
  });
}
const refusedIdentityCases = [
  ["conflicting serial despite equal secondaries", knownLiveIdentity, { ...knownLiveIdentity, serial: "SANITIZED-OWNER-B" }],
  ["conflicting LUID despite equal serial", knownLiveIdentity, { ...knownLiveIdentity, logical_unit_id: "SANITIZED-OTHER" }],
  ["conflicting GPTID despite equal serial", knownLiveIdentity, { ...knownLiveIdentity, gptid: "synthetic-other" }],
  ["unknown live", {}, { serial: "SANITIZED-OWNER-A" }],
  ["unknown saved", knownLiveIdentity, {}],
  ["explicit unknown live", { ...knownLiveIdentity, identity_state: "unknown" }, knownLiveIdentity],
  ["cross-field collision", { serial: "SANITIZED-SAME" }, { logical_unit_id: "SANITIZED-SAME" }],
  ["LUID-only replacement", { logical_unit_id: "SANITIZED-LUID" }, { logical_unit_id: "SANITIZED-OTHER" }],
  ["GPTID-only replacement", { gptid: "synthetic-gptid-0" }, { gptid: "synthetic-other" }],
  ["different strongest field despite shared secondary", knownLiveIdentity, { logical_unit_id: "SANITIZED-LUID", gptid: "synthetic-gptid-0" }],
];
for (const [name, live, saved] of refusedIdentityCases) {
  test(`saved/live compatibility refuses public selection: ${name}`, async ({ page }) => {
    const http = await open(page);
    await setSnapshotBackedIdentity(page, live, saved);
    await selectSavedTile(page);
    await startSlot(page, true);
    await page.waitForTimeout(60);
    expect(http.calls).toEqual([]);
    expect(await cachedTemperatures(page)).toEqual([]);
    expect(http.errors).toEqual([]);
  });
}
for (const change of ["replacement", "unknown", "return"]) {
  test(`saved/live compatibility retains stale-owner fence: ${change}`, async ({ page }) => {
    const http = await open(page);
    await setSnapshotBackedIdentity(page, knownLiveIdentity, { serial: "sanitized-owner-a" });
    await selectSavedTile(page);
    expect(http.errors).toEqual([]);
    await expect.poll(() => http.pending.length, { timeout: 3000 }).toBe(1);
    await page.evaluate(change => {
      const t = smartTest;
      const original = structuredClone(t.state.snapshot);
      const next = structuredClone(original);
      Object.assign(next.slots[0], {
        serial: change === "unknown" ? null : "SANITIZED-OWNER-B",
        logical_unit_id: null, gptid: null,
      });
      t.applySnapshot(next);
      if (change === "return") t.applySnapshot(original);
    }, change);
    await settle(http.pending[0], 77);
    await page.waitForTimeout(60);
    expect(await cachedTemperatures(page)).not.toContain(77);
    // Recovery gets a fresh owner, including A-to-B-to-A, never the old result.
    await setSnapshotBackedIdentity(page, knownLiveIdentity, { serial: "sanitized-owner-a" });
    await startSlot(page, true);
    await expect.poll(() => http.pending.length).toBe(2);
    await settle(http.pending[1], 47);
    await expect.poll(() => cachedTemperatures(page)).toContain(47);
    expect(http.errors).toEqual([]);
  });
}

for (const strategy of ["single", "chunked"]) {
  for (const change of ["system", "replacement", "return"]) {
    test(`${strategy} batch rejects old completion during refresh paint: ${change}`, async ({ page }) => {
      const http = await open(page, { strategy });
      await startBatch(page);
      await expect.poll(() => http.pending.length).toBe(1);
      if (change === "replacement") http.snapshot.slots[0].serial = "SANITIZED-OWNER-B";
      await page.evaluate(() => { window.holdPaint = true; });
      if (change === "replacement") await page.evaluate(() => { void smartTest.refreshSnapshot(false); });
      else {
        await page.locator("#system-select").selectOption("synthetic-second");
        await expect.poll(() => page.evaluate(() => smartTest.state.snapshot.selected_system_id)).toBe("synthetic-second");
        if (change === "return") await page.locator("#system-select").selectOption("synthetic-system");
      }
      await expect.poll(() => page.evaluate(() => window.paintQueue.length)).toBeGreaterThan(0);
      await settle(http.pending[0]);
      await page.waitForTimeout(60);
      expect(await cachedTemperatures(page)).not.toContain(71);
      await page.evaluate(() => window.releasePaint());
      await startSlot(page);
      await expect.poll(() => http.pending.length).toBe(2);
      await settle(http.pending[1], 32);
      await expect.poll(() => cachedTemperatures(page)).toContain(32);
      expect(http.errors).toEqual([]);
    });
  }
}
for (const saved of [false, true]) {
  test(`${saved ? "saved" : "live"} cold repeated interactions coalesce and recover`, async ({ page }) => {
    const http = await open(page);
    if (saved) await page.locator("#enclosure-select").selectOption("view:saved-chassis");
    await startSlot(page, saved);
    await expect.poll(() => http.pending.length).toBe(1);
    for (let i = 0; i < 3; i += 1) await startSlot(page, saved);
    // The delegated handlers are exercised as well as detail's ensure entry point.
    await page.locator(".slot-tile[data-slot='0']").dispatchEvent("mouseover");
    await page.locator(".slot-tile[data-slot='0']").dispatchEvent("focusin");
    await page.waitForTimeout(50);
    expect(http.calls.length).toBe(1);
    await http.pending[0].abort();
    await page.waitForTimeout(50);
    // Use the existing freshness interval, not a new visual-expiry contract.
    await page.evaluate(() => { Object.values(smartTest.state.smartSummaries).forEach(entry => { entry.requestedAt = 1; }); });
    await startSlot(page, saved);
    await expect.poll(() => http.pending.length).toBe(2);
    await settle(http.pending[1], 32);
    await expect.poll(() => cachedTemperatures(page)).toContain(32);
    expect(http.errors).toEqual([]);
  });
  test(`${saved ? "saved" : "live"} replacement and unknown identity withhold cached data`, async ({ page }) => {
    const http = await open(page);
    await startSlot(page, saved);
    await expect.poll(() => http.pending.length).toBe(1);
    await settle(http.pending[0]);
    await expect.poll(() => cachedTemperatures(page)).toContain(71);
    const lookup = () => page.evaluate(saved => {
      const t = smartTest; const view = t.state.storageViewsRuntime.views[0];
      return (saved ? t.getStorageViewSmartSummaryEntry(view, view.slots[0]) : t.getSmartSummaryEntry(t.state.snapshot.slots[0]))?.data?.temperature_c ?? null;
    }, saved);
    expect(await lookup()).toBe(71);
    for (const serial of ["SANITIZED-OWNER-B", null, "SANITIZED-OWNER-A"]) {
      await page.evaluate(({ saved, serial }) => {
        const t = smartTest;
        if (saved) { const runtime = structuredClone(t.state.storageViewsRuntime); runtime.views[0].slots[0].serial = serial; runtime.views[0].slots[0].gptid = null; t.applyStorageViewRuntime(runtime); }
        else { const snapshot = structuredClone(t.state.snapshot); Object.assign(snapshot.slots[0], { serial, gptid: null, logical_unit_id: null }); t.applySnapshot(snapshot); }
      }, { saved, serial });
      expect(await lookup()).toBeNull();
    }
    expect(http.errors).toEqual([]);
  });
}
test("active batch suppresses slot calls but unowned queued entry can dispatch", async ({ page }) => {
  const http = await open(page);
  await startBatch(page);
  await expect.poll(() => http.pending.length).toBe(1);
  await page.evaluate(() => { for (let i = 0; i < 4; i += 1) void smartTest.ensureSmartSummaryOnInteraction(smartTest.state.snapshot.slots[0]); });
  await page.waitForTimeout(50);
  expect(http.calls).toEqual(["/api/slots/smart-batch"]);
  await settle(http.pending[0], 32);
  await expect.poll(() => cachedTemperatures(page)).toContain(32);
  await page.evaluate(() => { const t = smartTest; const key = t.getSmartCacheKey(t.state.snapshot.slots[0]); t.state.smartSummaries[key] = { queued: true, loading: true, requestedAt: Date.now() }; });
  await startSlot(page);
  await expect.poll(() => http.pending.length).toBe(2);
  expect(http.calls[1]).toBe("/api/slots/0/smart");
});
for (const change of ["replacement", "unknown", "return"]) {
  test(`Fabric rejects in-flight ${change} and unchanged cache remains warm`, async ({ page }) => {
    const http = await open(page, { fabric: true });
    await expect.poll(() => http.pending.length).toBe(1);
    await page.evaluate(change => {
      const t = smartTest; const original = structuredClone(t.state.snapshot);
      const next = structuredClone(original);
      Object.assign(next.slots[0], { serial: change === "unknown" ? null : "SANITIZED-OWNER-B", gptid: null, logical_unit_id: null });
      t.applySnapshot(next);
      if (change === "return") t.applySnapshot(original);
    }, change);
    await settle(http.pending[0]);
    await page.waitForTimeout(50);
    expect(await page.evaluate(() => smartTest.smartSummaryForSlot(0)?.temperature_c ?? null)).toBeNull();
    await page.evaluate(() => { smartTest.applySnapshot(window.SAS_FABRIC_BOOTSTRAP.snapshot); smartTest.render(); });
    await expect.poll(() => http.pending.length).toBe(2);
    await settle(http.pending[1], 32);
    await expect.poll(() => page.evaluate(() => smartTest.smartSummaryForSlot(0)?.temperature_c)).toBe(32);
    await page.evaluate(() => smartTest.render());
    expect(http.calls.length).toBe(2);
    expect(http.errors).toEqual([]);
  });
}
for (const failure of ["unavailable", "fetch-failure"]) {
test(`Fabric ${failure} retries on refresh and success revalidates after bounded age`, async ({ page }) => {
  const http = await open(page, { fabric: true });
  await expect.poll(() => http.pending.length).toBe(1);
  if (failure === "unavailable") await settle(http.pending[0], null, false);
  else await http.pending[0].abort();
  await expect.poll(() => page.evaluate(() => smartTest.smartSummaryForSlot(0)?.available)).toBe(false);
  await page.locator("#fabric-refresh-button").click();
  await expect.poll(() => http.pending.length).toBe(2);
  await settle(http.pending[1], 32);
  await expect.poll(() => page.evaluate(() => smartTest.smartSummaryForSlot(0)?.temperature_c)).toBe(32);
  await page.clock.install();
  await page.clock.fastForward(301000);
  await page.evaluate(() => smartTest.render());
  await expect.poll(() => http.pending.length).toBe(3);
  await settle(http.pending[2], 33);
  await expect.poll(() => page.evaluate(() => smartTest.smartSummaryForSlot(0)?.temperature_c)).toBe(33);
  expect(http.errors).toEqual([]);
});
}

for (const saved of [false, true]) {
  test(`${saved ? "saved" : "live"} single completion cannot survive replacement and return`, async ({ page }) => {
    const http = await open(page);
    await startSlot(page, saved);
    await expect.poll(() => http.pending.length).toBe(1);
    await page.evaluate(saved => {
      const t = smartTest;
      if (saved) {
        const original = structuredClone(t.state.storageViewsRuntime);
        const next = structuredClone(original); next.views[0].slots[0].serial = "SANITIZED-OWNER-B";
        t.applyStorageViewRuntime(next); t.applyStorageViewRuntime(original);
      } else {
        const original = structuredClone(t.state.snapshot);
        const next = structuredClone(original); next.slots[0].serial = "SANITIZED-OWNER-B";
        t.applySnapshot(next); t.applySnapshot(original);
      }
    }, saved);
    await settle(http.pending[0]);
    await page.waitForTimeout(60);
    expect(await cachedTemperatures(page)).not.toContain(71);
    await startSlot(page, saved);
    await expect.poll(() => http.pending.length).toBe(2);
    await settle(http.pending[1], 32);
    await expect.poll(() => cachedTemperatures(page)).toContain(32);
  });
}
test("a saved snapshot-backed disk with unknown live identity cannot reuse cached SMART", async ({ page }) => {
  const http = await open(page);
  await page.evaluate(() => {
    const t = smartTest; const runtime = structuredClone(t.state.storageViewsRuntime);
    runtime.views[0].backing_enclosure_id = "enc-a";
    Object.assign(runtime.views[0].slots[0], { snapshot_slot: 0, source: "snapshot_slot", gptid: "synthetic-gptid-0" });
    t.applyStorageViewRuntime(runtime);
  });
  await startSlot(page, true);
  await expect.poll(() => http.pending.length).toBe(1);
  await settle(http.pending[0]);
  await expect.poll(() => cachedTemperatures(page)).toContain(71);
  await page.evaluate(() => {
    const t = smartTest; const snapshot = structuredClone(t.state.snapshot);
    snapshot.slots[0].identity_state = "unknown";
    t.applySnapshot(snapshot);
  });
  expect(await page.evaluate(() => {
    const t = smartTest; const view = t.state.storageViewsRuntime.views[0];
    return t.getStorageViewSmartSummaryEntry(view, view.slots[0])?.data?.temperature_c ?? null;
  })).toBeNull();
  await startSlot(page, true);
  expect(http.calls.length).toBe(1);
});
test("selection invalidation precedes inventory response and forbids mismatched dispatch", async ({ page }) => {
  const http = await open(page);
  await startSlot(page);
  await expect.poll(() => http.pending.length).toBe(1);
  let inventory;
  await page.route("**/api/inventory?**", route => { inventory = route; });
  await page.locator("#system-select").selectOption("synthetic-second");
  await expect.poll(() => Boolean(inventory)).toBe(true);
  await settle(http.pending[0]);
  await page.waitForTimeout(50);
  expect(await cachedTemperatures(page)).not.toContain(71);
  await startSlot(page);
  await page.waitForTimeout(50);
  expect(http.calls.length).toBe(1);
});
for (const kind of ["live", "saved", "batch", "fabric"]) {
  test(`${kind} pending timeout releases ownership for a later request`, async ({ page }) => {
    test.setTimeout(25000);
    const http = await open(page, { fabric: kind === "fabric" });
    if (kind === "batch") {
      // Expire each request only after it reaches the route. The unit test
      // checks the production deadline without adding two minutes to CI.
      await page.evaluate(() => {
        const timeout = AbortSignal.timeout.bind(AbortSignal);
        AbortSignal.timeout = ms => {
          if (ms !== 60000) return timeout(ms);
          const controller = new AbortController();
          window.expireBatch = () => controller.abort(new DOMException("batch deadline", "TimeoutError"));
          return controller.signal;
        };
      });
      await startBatch(page);
      for (const attempt of [1, 2]) {
        await expect.poll(() => http.pending.length).toBe(attempt);
        await page.evaluate(() => window.expireBatch());
      }
    } else {
      if (kind !== "fabric") await startSlot(page, kind === "saved");
      await expect.poll(() => http.pending.length).toBe(1);
    }
    await expect.poll(() => page.evaluate(fabric => fabric
      ? Object.keys(smartTest.state.smartRequests).length === 0
      : Object.values(smartTest.state.smartSummaries).every(entry => !entry.loading && !entry.refreshing), kind === "fabric"), { timeout: 19000 }).toBe(true);
    await page.clock.install();
    await page.clock.fastForward(301000);
    if (kind === "fabric") await page.evaluate(() => smartTest.render());
    else if (kind === "batch") await startBatch(page);
    else await startSlot(page, kind === "saved");
    const laterRequest = kind === "batch" ? 2 : 1;
    await expect.poll(() => http.pending.length).toBe(laterRequest + 1);
    await settle(http.pending[laterRequest], 32);
    if (kind === "fabric") await expect.poll(() => page.evaluate(() => smartTest.smartSummaryForSlot(0)?.temperature_c)).toBe(32);
    else await expect.poll(() => cachedTemperatures(page)).toContain(32);
    expect(http.errors).toEqual([]);
  });
}

for (const kind of ["live", "saved", "chunked"]) {
  test(`${kind} pending ownership is not a wall-clock freshness decision`, async ({ page }) => {
    const http = await open(page, { strategy: "chunked" });
    if (kind === "chunked") {
      await page.evaluate(() => {
        const t = smartTest; const snapshot = structuredClone(t.state.snapshot);
        snapshot.slots = [0, 1, 2].map(slot => ({ ...snapshot.slots[0], slot, serial: `SANITIZED-CHUNK-${slot}` }));
        t.applySnapshot(snapshot);
      });
      await startBatch(page);
      await expect.poll(() => http.pending.length).toBe(2);
    } else {
      await startSlot(page, kind === "saved");
      await expect.poll(() => http.pending.length).toBe(1);
    }
    // Native AbortSignal owns the real timeout. A wall-clock step must not
    // abandon it, including a later chunk reserved by the active batch.
    await page.clock.install();
    await page.clock.setSystemTime(new Date(Date.now() + 20000));
    if (kind === "chunked") await page.evaluate(() => { void smartTest.ensureSmartSummaryOnInteraction(smartTest.state.snapshot.slots[2]); });
    else await startSlot(page, kind === "saved");
    await page.waitForTimeout(50);
    expect(http.calls.length).toBe(kind === "chunked" ? 2 : 1);
    if (kind === "chunked") {
      await settle(http.pending[0], 31);
      await expect.poll(() => http.pending.length).toBe(3);
      expect(http.pending[2].request().postDataJSON().slots).toEqual([2]);
      await settle(http.pending[1], 32);
      await settle(http.pending[2], 33);
      await expect.poll(() => cachedTemperatures(page)).toContain(33);
    } else {
      await settle(http.pending[0], 32);
      await expect.poll(() => cachedTemperatures(page)).toContain(32);
    }
    expect(http.errors).toEqual([]);
  });
}

// #1161: a bay whose SMART read missed its deadline shows unavailable with a
// Retry button (no endless Loading), and Retry asks again at once.
const TIMEOUT_SCREENSHOT_DIR = process.env.SMART_TIMEOUT_SCREENSHOT_DIR || "";
for (const saved of [false, true]) {
  test(`${saved ? "saved" : "live"} timed-out bay shows unavailable with Retry`, async ({ page }) => {
    test.setTimeout(40000);
    const http = await open(page);
    if (saved) await selectSavedTile(page);
    else await page.locator('.slot-tile[data-slot="0"]').click();
    await expect.poll(() => http.pending.length).toBe(1);
    const note = page.locator("#detail-smart-note");
    const retry = page.locator("#detail-smart-retry-button");
    await expect(retry).toBeVisible({ timeout: 19000 });
    await expect(note).toContainText("SMART did not answer within 15 s, so its details are unavailable.");
    await expect(retry).toHaveText("Retry SMART");
    if (TIMEOUT_SCREENSHOT_DIR) {
      fs.mkdirSync(TIMEOUT_SCREENSHOT_DIR, { recursive: true });
      for (const width of [1920, 3840]) {
        await page.setViewportSize({ width, height: width === 3840 ? 2160 : 1080 });
        await page.mouse.move(0, 0);
        await page.screenshot({ path: path.join(TIMEOUT_SCREENSHOT_DIR, `${saved ? "saved" : "live"}-smart-timeout-retry-${width}.png`) });
        await page.locator("#detail-smart-note").screenshot({ path: path.join(TIMEOUT_SCREENSHOT_DIR, `${saved ? "saved" : "live"}-smart-timeout-retry-${width}-note.png`) });
      }
    }
    await retry.click();
    await expect.poll(() => http.pending.length).toBe(2);
    await expect(retry).toHaveCount(0);
    await settle(http.pending[1], 32);
    await expect.poll(() => cachedTemperatures(page)).toContain(32);
    await expect(note).not.toContainText("did not answer");
    expect(http.errors).toEqual([]);
  });
}

// Three live bays and one saved view of them. A view slot is no bay number.
function shelf(viewSlots, view = {}) {
  const live = [0, 1, 2].map(slot => ({ ...fixture.snapshot.slots[0], slot, slot_label: `0${slot}`, column_index: slot,
    device_name: `sd${slot}`, serial: `SANITIZED-LIVE-${slot}`, gptid: null, mapping_revision: "one", mapping_clear_revision: "one" }));
  const snapshot = { ...fixture.snapshot, slots: live, layout_rows: [[0, 1, 2]], layout_slot_count: 3, layout_columns: 3 };
  const runtime = { system_id: "synthetic-system", views: [{ id: "saved-view", label: "Saved View", kind: "ses_enclosure", template_id: "ses-auto",
    source: "selected_enclosure_snapshot", backing_enclosure_id: "enc-a", slot_layout: [viewSlots.map(slot => slot.slot_index)], slot_count: viewSlots.length, ...view,
    slots: viewSlots }] };
  return { snapshot, runtime };
}
const viewSlot = (slot_index, serial, extra = {}) => ({ slot_index, slot_label: `0${slot_index}`, occupied: true, state: "matched",
  device_name: `view${slot_index}`, serial, ...extra });
const liveSlot = (slot_index, bay = slot_index) => viewSlot(slot_index, `SANITIZED-LIVE-${bay}`,
  { device_name: `sd${bay}`, snapshot_slot: bay, snapshot_enclosure_id: "enc-a", source: "snapshot_slot" });
const cardSlot = slot_index => viewSlot(slot_index, `SANITIZED-CARD-${slot_index}`, { source: "inventory_candidate" });
const CARD = { kind: "nvme_carrier", template_id: "nvme-carrier-4", source: "inventory_binding" };
const openView = page => page.locator("#enclosure-select").selectOption("view:saved-view");
const busy = route => route.fulfill({ status: 503, headers: { "Retry-After": "1" }, json: { detail: "The inventory is still refreshing. Try again in a moment." } });
const quiet = page => page.waitForTimeout(400);

// #2036: the view loses slot 2 while the shelf still has a bay 2.
for (const [kind, slot, view] of [["chassis", liveSlot, {}], ["card", cardSlot, CARD]]) {
  for (const order of ["bays first", "view first"]) {
    for (const kept of [false, true]) {
      test(`${kind} view, ${order}: slot 2 ${kept ? "stays selected" : "is gone and bay 2 does not take its place"}`, async ({ page }) => {
        const http = await open(page, shelf([slot(0), slot(2)], view));
        const history = [];
        await page.route("**/history?**", route => { history.push(route); });
        await page.route("**/api/history/status", route => route.fulfill({ json: { available: true, configured: true } }));
        await page.evaluate(() => { smartTest.state.history.configured = true; return smartTest.refreshSnapshot(false); });
        await openView(page);
        await page.locator('.slot-tile[data-slot="2"]').click();
        await page.locator("#history-toggle-button").click();
        await expect.poll(() => history.length).toBe(1);

        if (!kept) http.runtime.views[0].slots.pop();
        const readBays = () => page.evaluate(() => smartTest.refreshSnapshot(false));
        const readView = async () => {
          await page.evaluate(() => document.getElementById("storage-view-runtime-retry").click());
          await page.waitForFunction(() => !smartTest.state.storageViewsRuntimeLoading);
        };
        for (const read of order === "bays first" ? [readBays, readView] : [readView, readBays]) await read();
        await page.waitForFunction(() => !smartTest.state.storageViewsRuntimeLoading);
        await history[0].fulfill({ json: { available: true, metrics: {}, events: [], sample_counts: {} } });
        await quiet(page);

        const paths = history.map(route => new URL(route.request().url()).pathname);
        expect(paths.filter(path => path !== "/api/storage-views/saved-view/slots/2/history")).toEqual([]);
        expect(http.calls.filter(path => path.startsWith("/api/slots/2/"))).toEqual([]);
        const selected = await page.evaluate(() => smartTest.state.selectedSlot);
        if (kept) {
          expect(selected).toBe(2);
          await expect(page.locator("#detail-kv-grid")).toContainText(kind === "card" ? "SANITIZED-CARD-2" : "SANITIZED-LIVE-2");
          await expect(page.locator("#detail-history-panel")).toBeVisible();
        } else {
          expect(selected).toBeNull();
          await expect(page.locator("#detail-history-panel")).toBeHidden();
          await expect(page.locator("#history-toggle-button")).toBeHidden();
          await expect(page.locator("#detail-content")).toBeHidden();
          expect(await bayHistory(page)).toBeNull();
        }
        expect(http.errors).toEqual([]);
      });
    }
  }
}

test("the assignment form of a view slot is filled from its own bay, not from the bay with the same number", async ({ page }) => {
  await open(page, shelf([liveSlot(0, 2)]));
  await page.evaluate(() => { smartTest.state.writePolicy = { enabled: true, mode: "network" }; smartTest.renderAll(); });
  await openView(page);
  await page.locator('.slot-tile[data-slot="0"]').click();
  await page.locator("#prefill-mapping-button").click();
  await expect(page.locator('#mapping-form [name="serial"]')).toHaveValue("SANITIZED-LIVE-2");
});

// #1999: "still refreshing" is no reading.
for (const kind of ["live", "card"]) {
  test(`${kind} SMART that is still refreshing is asked a limited number of times and again later`, async ({ page }) => {
    const http = await open(page, shelf([cardSlot(0)], CARD));
    let done = false, reads = 0;
    await page.route("**/smart?**", route => { reads++; return done ? settle(route, 44) : busy(route); });
    if (kind === "card") await openView(page);
    const tile = page.locator('.slot-tile[data-slot="0"]');
    await tile.click();
    await expect(page.locator("#detail-smart-note")).toContainText("Trying again in 1 s (retry 1 of 3)");
    await expect.poll(() => reads, { timeout: 8000 }).toBe(4);
    await page.waitForTimeout(1500);
    expect(reads).toBe(4);
    done = true;
    await tile.click();
    await tile.click();
    await expect.poll(() => cachedTemperatures(page)).toEqual([44]);
    expect(reads).toBe(5);
    expect(http.errors).toEqual([]);
  });
}

// Answers every SMART read, also those that follow an answer, until `count` readings are shown.
async function settleAll(page, http, temperature, count) {
  let next = 0;
  await expect.poll(async () => {
    while (next < http.pending.length) await settle(http.pending[next++], temperature);
    return (await cachedTemperatures(page)).length;
  }).toBe(count);
}

// The way the page reads its three bays: one request, or one for each bay with two at a time.
for (const [strategy, batches, busyRequests] of [["single", 1, 4], ["chunked", 3, 8], ["auto", 3, 8]]) {
  const BATCHES = Array(batches).fill("/api/slots/smart-batch");

  test(`${strategy}: a batch that stays busy keeps the last reading with its time and reads again at the next refresh`, async ({ page }) => {
    const http = await open(page, { ...shelf([liveSlot(0)]), strategy, delay: 1 });
    await settleAll(page, http, 41, 3);
    await page.locator('.slot-tile[data-slot="0"]').click();
    let done = false, reads = 0;
    const answered = [];
    await page.route("**/smart-batch?**", route => {
      reads++;
      if (!done) return busy(route);
      answered.push(...route.request().postDataJSON().slots);
      return settle(route, 47);
    });
    await page.evaluate(() => { Object.values(smartTest.state.smartSummaries).forEach(entry => { entry.requestedAt = 1; }); smartTest.scheduleSmartPrefetch(); });
    await expect(page.locator("#detail-smart-note")).toContainText(/SMART was not read again: The inventory is still refreshing.*Showing the reading from \d/, { timeout: 8000 });
    await page.waitForTimeout(6000);
    expect(reads).toBe(busyRequests);
    expect(await cachedTemperatures(page)).toEqual([41, 41, 41]);
    done = true;
    // The open bay and the one below the mouse ask for themselves, the batch for the others.
    await page.route("**/slots/*/smart?**", route => { answered.push(Number(route.request().url().match(/slots\/(\d+)/)[1])); return settle(route, 47); });
    await page.evaluate(() => smartTest.refreshSnapshot(false));
    await expect.poll(() => cachedTemperatures(page)).toEqual([47, 47, 47]);
    expect(answered.sort()).toEqual([0, 1, 2]);
    await expect(page.locator("#detail-smart-note")).not.toContainText("not read again");
    expect(http.errors).toEqual([]);
  });

  test(`${strategy}: opening a view keeps the SMART batch that is already running`, async ({ page }) => {
    const http = await open(page, { ...shelf([liveSlot(0)]), strategy, delay: 1 });
    await expect.poll(() => http.pending.length).toBe(Math.min(2, batches));
    await openView(page);
    await page.evaluate(() => smartTest.refreshSnapshot(false));
    await quiet(page);
    await settleAll(page, http, 41, 3);
    expect(http.calls).toEqual(BATCHES);
  });

  for (const order of ["heat map first", "view first"]) {
    test(`${strategy}: heat map reads every kind of slot of a chassis view once without auto-refresh, ${order}`, async ({ page }) => {
      const manual = viewSlot(1, "SANITIZED-MANUAL", { manual_mapping_only: true });
      const foreign = viewSlot(2, "SANITIZED-OTHER-SHELF", { snapshot_slot: 2, snapshot_enclosure_id: "enc-b" });
      const http = await open(page, { ...shelf([liveSlot(0), manual, foreign], { backing_enclosure_id: "enc-b" }), strategy });
      await page.evaluate(() => { smartTest.state.autoRefresh = false; });
      const heatMap = () => page.locator("#heatmap-toggle-button").click();
      // The first prefetch never ran, so every bay is still unread.
      await page.evaluate(() => { window.realTimeout = window.setTimeout; window.setTimeout = (run, ms, ...rest) => window.realTimeout(run, ms === 600000 ? 1 : ms, ...rest); });
      if (order === "heat map first") { await heatMap(); await expect.poll(() => http.pending.length).toBeGreaterThan(0); await openView(page); }
      else { await openView(page); await heatMap(); }
      await settleAll(page, http, 40, 5);
      await quiet(page);
      expect([...http.calls].sort()).toEqual([...BATCHES, "/api/storage-views/saved-view/slots/1/smart", "/api/storage-views/saved-view/slots/2/smart"]);

      // A late reply with the same disks asks for nothing, one with another disk only for that one.
      const late = async () => {
        await page.evaluate(() => document.getElementById("storage-view-runtime-retry").click());
        await page.waitForFunction(() => !smartTest.state.storageViewsRuntimeLoading);
        await quiet(page);
      };
      const before = http.calls.length;
      await late();
      expect(http.calls).toHaveLength(before);
      http.runtime.views[0].slots[1].serial = "SANITIZED-MANUAL-NEW";
      await late();
      expect(http.calls.slice(before)).toEqual(["/api/storage-views/saved-view/slots/1/smart"]);
      expect(http.errors).toEqual([]);
    });
  }
}

test("a busy card view is not asked for any more after another view was opened", async ({ page }) => {
  const data = shelf([0, 1, 2, 3].map(cardSlot), CARD);
  data.runtime.views.push({ ...data.runtime.views[0], id: "other-view", label: "Other View", slots: [] });
  const http = await open(page, data);
  const reads = [];
  await page.route("**/saved-view/slots/*/smart?**", route => { reads.push(route.request().url()); return busy(route); });
  await openView(page);
  await page.locator("#heatmap-toggle-button").click();
  await expect.poll(() => reads.length).toBe(1);
  await page.locator("#enclosure-select").selectOption("view:other-view");
  await page.waitForTimeout(2500);
  expect(reads).toHaveLength(1);
  expect(http.errors).toEqual([]);
});

// #2070: a view without bays is only empty when its disks were read.
const NOT_READ = name => `The disks of this ${name} couldn't be read. Warnings below say why.`;
for (const [name, change, headline, tone, disks] of [
  ["a node that was read", () => fixture.nodes.read, "No disks are reported in this view.", "ok", "0"],
  ["a node that was not read", () => fixture.nodes.unread, NOT_READ("node"), "unknown", "not read"],
  ["a BMC that was not read", () => ({ ...fixture.nodes.read, selected_system_platform: "ipmi", platform_context: {},
    sources: { bmc: { enabled: true, ok: false } } }), NOT_READ("system"), "unknown", "not read"],
  ["QuantaStor without a storage system", () => ({ ...fixture.nodes.read, selected_system_platform: "quantastor",
    platform_context: { topology_complete: false } }), NOT_READ("system"), "unknown", "not read"],
]) {
  test(`${name} and has no bays says so`, async ({ page }) => {
    const http = await open(page, { snapshot: change(), runtime: { system_id: "synthetic-system", views: [] } });
    const summary = page.locator("#mapping-health-summary");
    await expect(summary).toContainText(headline);
    await expect(summary).toHaveAttribute("data-tone", tone);
    await expect(page.locator("#summary-disk-count")).toHaveText(disks);
    if (process.env.UNREAD_NODE_SCREENSHOT_DIR) {
      for (const width of [390, 1366]) {
        await page.setViewportSize({ width, height: 900 });
        await page.screenshot({ path: path.join(process.env.UNREAD_NODE_SCREENSHOT_DIR, `${name.replaceAll(" ", "-")}-${width}.png`), fullPage: true });
      }
    }
    expect(http.errors).toEqual([]);
  });
}

test("Fabric keeps a known FAILED SMART reading across refused, partial, and timed-out re-reads until a healthy reading clears it (#1950)", async ({ page }) => {
  const http = await open(page, { fabric: true });
  await expect.poll(() => http.pending.length).toBe(1);
  await http.pending[0].fulfill({
    contentType: "application/json",
    body: JSON.stringify({ available: true, smart_health_status: "FAILED", smart_health_words: "Pre-Fail", temperature_c: 61 }),
  });
  await expect(page.locator("#fabric-inspector-body")).toContainText("FAILED (Pre-Fail)");
  await expect(page.locator("#fabric-map-panel")).toContainText("FAILED (Pre-Fail)");

  // Refused (available: false) and partial (unread smart_health_status) re-reads keep FAILED with its timestamp.
  for (const body of [
    { available: false, message: "SMART refused by host." },
    { available: true, smart_health_status: null, temperature_c: 40, unread_fields: ["smart_health_status"] },
  ]) {
    const nextIndex = http.pending.length;
    await page.evaluate(() => {
      Object.values(smartTest.state.smartSummaries).forEach((entry) => { entry.requestedAt = 1; });
      smartTest.render();
    });
    await expect.poll(() => http.pending.length).toBe(nextIndex + 1);
    await http.pending[nextIndex].fulfill({ contentType: "application/json", body: JSON.stringify(body) });
    await expect(page.locator("#fabric-inspector-body")).toContainText("FAILED (Pre-Fail)");
    await expect(page.locator("#fabric-inspector-body")).toContainText("Showing the reading from");
    await expect(page.locator("#fabric-map-panel")).toContainText("FAILED (Pre-Fail)");
    await expect(page.locator(".fabric-selected-bay-state")).toHaveText("FAILED");
  }

  // A fresh healthy reading clears FAILED and drops the older-reading note.
  const clearIndex = http.pending.length;
  await page.evaluate(() => {
    Object.values(smartTest.state.smartSummaries).forEach((entry) => { entry.requestedAt = 1; });
    smartTest.render();
  });
  await expect.poll(() => http.pending.length).toBe(clearIndex + 1);
  await http.pending[clearIndex].fulfill({
    contentType: "application/json",
    body: JSON.stringify({ available: true, smart_health_status: "PASSED", temperature_c: 34 }),
  });
  await expect(page.locator("#fabric-inspector-body")).toContainText("PASSED");
  await expect(page.locator("#fabric-inspector-body")).not.toContainText("Showing the reading from");
  expect(http.errors).toEqual([]);
});
};
