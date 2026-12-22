"use strict";

// #1993: after saving, clearing or restoring a bay assignment on a live-backed
// saved chassis, every surface that names the disk (tile, accessible name,
// hover/focus tooltip, counts, History context, SMART, and an open Connections
// panel) must show the new disk or be withheld until reloaded. Manual-only and
// foreign-enclosure slots must never borrow a live bay.

const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const APP_SOURCE = process.env.APP_SOURCE_REV
  ? execFileSync("git", ["show", `${process.env.APP_SOURCE_REV}:app/static/app.js`], {
      cwd: ROOT,
      encoding: "utf8",
    })
  : fs.readFileSync(path.join(ROOT, "app/static/app.js"), "utf8");

const helperText = fs.readFileSync(path.join(__dirname, "refresh_races.test.js"), "utf8");
const helpers = vm.createContext({ assert });
vm.runInContext(
  helperText.slice(helperText.indexOf("function functionSource("), helperText.indexOf("function loadFunction(")),
  helpers,
);

function load(names, context) {
  const present = names.filter((name) => APP_SOURCE.includes(`function ${name}(`));
  vm.createContext(context);
  vm.runInContext(present.map((name) => helpers.functionSource(APP_SOURCE, name)).join("\n"), context, {
    filename: "mapping-change-bay-views.behavior.js",
  });
  return context;
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function fakeClassList(initial = []) {
  const classes = new Set(initial);
  return {
    add: (...names) => names.forEach((n) => classes.add(n)),
    remove: (...names) => names.forEach((n) => classes.delete(n)),
    toggle(name, force) {
      const next = force === undefined ? !classes.has(name) : Boolean(force);
      if (next) classes.add(name);
      else classes.delete(name);
      return next;
    },
    contains: (name) => classes.has(name),
  };
}

function fakeElement(tagName = "div") {
  const attrs = new Map();
  const el = {
    tagName: tagName.toUpperCase(),
    className: "",
    innerHTML: "",
    textContent: "",
    dataset: {},
    style: {},
    children: [],
    classList: fakeClassList(),
    setAttribute(name, value) { attrs.set(name, String(value)); },
    getAttribute(name) { return attrs.has(name) ? attrs.get(name) : null; },
    removeAttribute(name) { attrs.delete(name); },
    appendChild(child) { el.children.push(child); return child; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
  return el;
}

const NAMES = [
  "getSlotById",
  "isLiveStyledStorageView",
  "storageViewSlotBayInEnclosure",
  "storageViewSlotIsManualOnly",
  "getLiveBackedStorageViewSlot",
  "smartDiskIdentity",
  "smartSnapshotMatchesSelection",
  "savedSmartIdentityMatchesLive",
  "getSmartCacheKey",
  "getStorageViewSmartCacheKey",
  "getSmartSummaryEntry",
  "getStorageViewSmartSummaryEntry",
  "currentSmartPrefetchScopeKey",
  "storageViewHistoryParams",
  "buildStorageViewHistoryContextSlot",
  "getSelectedHistoryTarget",
  "slotOccupancy",
  "buildTooltipLines",
  "buildStorageViewTooltipLines",
  "buildStorageViewRuntimeTooltip",
  "refreshHoveredTooltip",
  "requestDelegatedSlotSmartSummary",
  "renderStorageViewGrid",
  "renderDetail",
  "mappingHealthScope",
  "summarizeMappingHealth",
  "renderSummary",
  "applySnapshot",
  "pruneSmartSummaryCache",
  "invalidateSmartRequests",
  "resetSasFabricData",
  "captureMutationContext",
  "mutationContextIsCurrent",
  "finishMutationContext",
  "currentUiScopeKey",
  "inventoryScopeMatchesSelection",
  "mappingFormScopeKey",
  "applyMappingChangeSnapshot",
  "saveMapping",
  "clearMapping",
  "importMappingsFromFile",
  "ensureSmartSummary",
  "ensureStorageViewSmartSummary",
];

function makeFixture({
  fabricOpen = true,
  viewSlotOverrides = {},
  nextLiveSlot = null,
  viewKind = "ses_enclosure",
  viewSlotIndex = 2,
  snapshotSlot = 0,
} = {}) {
  const slotA = {
    slot: snapshotSlot,
    slot_label: "00",
    enclosure_id: "enc-a",
    serial: "DISK-A",
    device_name: "da0",
    state: "healthy",
    health: "ONLINE",
    present: true,
    mapping_supported: true,
    mapping_revision: "a".repeat(64),
    mapping_clear_revision: "b".repeat(64),
    mapping_source: "manual",
  };
  const slotB = nextLiveSlot || {
    slot: snapshotSlot,
    slot_label: "00",
    enclosure_id: "enc-a",
    serial: "DISK-B",
    device_name: "da1",
    state: "unmapped",
    health: "ONLINE",
    present: true,
    mapping_supported: true,
    mapping_revision: "c".repeat(64),
    mapping_clear_revision: "d".repeat(64),
    mapping_source: "unmapped",
  };
  const viewSlotA = {
    slot_index: viewSlotIndex,
    slot_label: "B0",
    snapshot_slot: snapshotSlot,
    snapshot_enclosure_id: "enc-a",
    serial: "DISK-A",
    device_name: "da0",
    state: "matched",
    occupied: true,
    manual_mapping_only: false,
    source: "manual",
    ...viewSlotOverrides,
  };
  const view = {
    id: "saved-chassis",
    label: "Saved Shelf",
    kind: viewKind,
    backing_enclosure_id: "enc-a",
    backing_enclosure_label: "Shelf A",
    slot_count: 1,
    slot_layout: [[viewSlotIndex]],
    slots: [viewSlotA],
  };
  const snapA = {
    selected_system_id: "sys-a",
    selected_enclosure_id: "enc-a",
    selected_enclosure_label: "Shelf A",
    slots: [slotA],
    layout_rows: [[snapshotSlot]],
    summary: { disk_count: 1 },
  };
  const snapB = {
    selected_system_id: "sys-a",
    selected_enclosure_id: "enc-a",
    selected_enclosure_label: "Shelf A",
    slots: [slotB],
    layout_rows: [[snapshotSlot]],
    summary: { disk_count: slotB.present ? 1 : 0 },
  };
  const state = {
    snapshotMode: false,
    selectedSystemId: "sys-a",
    selectedEnclosureId: "enc-a",
    selectedStorageViewRuntimeId: "saved-chassis",
    selectedSlot: viewSlotIndex,
    hoveredSlot: viewSlotIndex,
    search: "",
    snapshot: snapA,
    storageViewsRuntime: { system_id: "sys-a", views: [view] },
    storageViewsRuntimeLoading: false,
    storageViewsRuntimeError: null,
    storageViewsRuntimeRequestToken: 1,
    latestRefreshToken: 1,
    selectionEpoch: 0,
    mappingDraftRevision: 0,
    mappingFormScopeKey: "sys-a|enc-a|saved-chassis|0",
    mappingFormBaseRevision: "a".repeat(64),
    smartSummaries: {},
    smartPrefetchToken: 0,
    smartSummaryGeneration: 0,
    snapshotReuseCache: {},
    heatmap: { enabled: false, histories: {} },
    sasFabric: {
      open: fabricOpen,
      data: { system_id: "sys-a", traces: [{ id: `bay:${snapshotSlot}`, label: "da0" }] },
      scopeKey: "sys-a|enc-a",
      loading: false,
      error: null,
      requestToken: 1,
      selectedTraceId: `bay:${snapshotSlot}`,
      selectedNodeId: null,
      selectionCleared: false,
      expandedSlotLists: {},
    },
  };

  const tooltip = fakeElement("div");
  const mappingHealthSummary = fakeElement("p");
  const mappingHealthEvidence = fakeElement("p");
  const events = {
    fetchedViews: 0,
    fetchedFabric: 0,
    ensuredLiveSmart: [],
    ensuredViewSmart: [],
    renderedDetail: [],
    smartRequests: [],
    bayLabels: [],
    gridTarget: fakeElement("div"),
  };
  const smartPayloads = new Map();

  const ctx = load(NAMES, {
    state,
    Number,
    Boolean,
    String,
    Array,
    Map,
    Set,
    Object,
    JSON,
    URL,
    URLSearchParams,
    Date,
    Promise,
    SMART_SUMMARY_CACHE_TTL_MS: 300000,
    document: { createElement: fakeElement },
    grid: events.gridTarget,
    slotTooltipEl: tooltip,
    summaryDiskCount: fakeElement("span"),
    summaryPoolCount: fakeElement("span"),
    summaryEnclosureCount: fakeElement("span"),
    summaryEnclosureSource: null,
    summaryMappedSlotCount: fakeElement("span"),
    summaryManualMappingCount: fakeElement("span"),
    summarySshSlotHintCount: fakeElement("span"),
    mappingHealthSummary,
    mappingHealthEvidence,
    detailEmpty: fakeElement("div"),
    detailContent: fakeElement("div"),
    detailSecondary: fakeElement("div"),
    detailLedControls: fakeElement("div"),
    detailSlotTitle: fakeElement("h2"),
    detailStatePill: fakeElement("span"),
    detailKvGrid: fakeElement("div"),
    ledButtons: [],
    FormData: class { get() { return "DISK-B"; } },
    mappingForm: {},
    mappingImportFile: { value: "f.json", files: [{ name: "f.json" }] },
    window: { confirm: () => true, clearTimeout() {}, location: { origin: "https://example.invalid" } },
    getSelectedStorageViewRuntime: () => state.storageViewsRuntime.views[0] || null,
    getSelectedStorageViewRuntimeSlot: (idx) => (state.storageViewsRuntime.views[0]?.slots || []).find((s) => s.slot_index === idx) || null,
    currentLiveEnclosureId: () => state.selectedEnclosureId,
    currentPlatform: () => "core",
    rememberReusableSnapshot() {},
    syncWritePolicyFromSnapshot() {},
    noteServerAppVersion() {},
    advanceSnapshotExportSourceGeneration() {},
    smartSummaryAgeMs: () => 0,
    isSmartEntryInFlight: (entry) => Boolean(entry?.loading || entry?.refreshing),
    isSmartEntryCurrent: (entry) => Boolean(entry?.data && !entry?.transient),
    smartSummaryRequestSignal: () => undefined,
    smartSummaryFailureMessage: (err) => String(err?.message || err),
    isSmartSummaryTimeout: () => false,
    getPreloadedSmartSummariesForEnclosureId: () => ({}),
    persistentIdLabel: () => "GPTID",
    slotLocationLabel: (s) => `Slot ${s.slot_label}`,
    slotPrimaryLabel: (s) => s.serial || s.device_name || "Empty",
    stateLabel: (s) => s.state || "unknown",
    formatSlotHealth: (v) => String(v || "unknown"),
    appendSmartTooltipMetrics(lines, _s, smartEntry) {
      if (smartEntry?.data?.serial) lines.push(`SMART S/N: ${smartEntry.data.serial}`);
    },
    formatSesHostValue: () => "n/a",
    formatSesStateValue: () => "n/a",
    formatLogicalUnitIdValue: () => "n/a",
    appendHeatmapTooltipLines: (l) => l,
    escapeHtml: (v) => String(v ?? ""),
    hideSlotTooltip() { tooltip.innerHTML = ""; tooltip.classList.add("hidden"); },
    positionSlotTooltipFromElement() {},
    writeBlockedByPolicy: () => false,
    handleWriteRejection() {},
    reportStorageViewActionMismatch() {},
    mappingImportUnavailableReason: () => null,
    mappingImportPreviewMessage: () => "preview",
    setStatus() {},
    invalidateHistoryCaches() {},
    scheduleSmartPrefetch() {},
    setTextIfChanged(el, text) { el.textContent = text; },
    mappingHealthSourceNote: () => "",
    renderCapabilities() {},
    buildViewProfile: () => ({}),
    buildHeatmapContext: () => ({ enabled: false }),
    renderHeatmapControls() {},
    buildChassisGeometry: () => ({}),
    renderChassisRows(_layout, _geo, appendTile, target) { appendTile(target, viewSlotIndex, 0, []); },
    getSelectedPeerContext: () => ({ active: false, peerSlots: new Set() }),
    passesFilter: (s) => !state.search || String(s.serial || "").toLowerCase().includes(state.search),
    storageViewRuntimeMatchesFilter: (s) => !state.search || String(s.serial || "").toLowerCase().includes(state.search),
    sharedMountPoolName: () => null,
    buildLiveSlotTileMarkup: (s) => `<span>${s.serial || s.state}</span>`,
    isSatadomBootTemplate: () => false,
    buildSatadomRuntimeTileMarkup: (s) => `<span>${s.serial || s.state}</span>`,
    buildEmbeddedBootMediaRuntimeTileMarkup: (s) => `<span>${s.serial || s.state}</span>`,
    nvmeCarrierBoardLayout: () => ({ className: "board", imageSrc: "b.svg", edgeNote: "Edge" }),
    nvmeCarrierSlotMetrics: () => ({ left: "0%", top: "0%", width: "10%", minHeight: "10%" }),
    buildNvmeRuntimeTileMarkup: (s) => `<span>${s.serial || s.state}</span>`,
    storageViewRuntimeShortLabel: (s) => s.serial || s.state,
    storageViewRuntimeSecondaryLabel: () => "",
    storageViewRuntimeTertiaryLabel: () => "",
    applyHeatmapToTile() {},
    bayName(tile, detail, lead) { events.bayLabels.push({ slot: tile.dataset.slot, detail, lead, html: tile.innerHTML }); },
    slotAccessibleName: (s) => `${s.serial || s.state}`,
    slotNameLead: () => "Slot ",
    renderLiveSlotDetail(slot, opts) { events.renderedDetail.push({ kind: "live", serial: slot.serial, state: slot.state, opts }); },
    renderEmptyDetailState(message) { events.renderedDetail.push({ kind: "empty", message }); },
    buildSelectionParams: () => new URLSearchParams({ system_id: "sys-a", enclosure_id: "enc-a" }),
    buildScopedUrl: (p) => `${p}?system_id=sys-a&enclosure_id=enc-a`,
    currentHistoryWindowHours: () => 24,
    ensureSmartSummaryOnInteraction(slot) {
      events.ensuredLiveSmart.push(slot.serial || slot.state);
      return Promise.resolve();
    },
    refreshHeatmapTileOverlays() {},
    fetchStorageViewRuntime() { events.fetchedViews += 1; },
    fetchSasFabric() { events.fetchedFabric += 1; },
    renderAll() {
      events.gridTarget = fakeElement("div");
      events.bayLabels = [];
      events.renderedDetail = [];
      ctx.renderStorageViewGrid(state.storageViewsRuntime.views[0], events.gridTarget);
      ctx.refreshHoveredTooltip();
      ctx.renderDetail();
      ctx.renderSummary();
    },
    async sendScopedRequest(url) {
      if (url.endsWith("/smart")) {
        events.smartRequests.push(url);
        if (smartPayloads.has(url)) return smartPayloads.get(url);
        return { available: true, serial: slotB.serial };
      }
      if (url.endsWith("/preview")) {
        return { revision: "r".repeat(64), import_digest: "d".repeat(64), additions: [], updates: [], removals: [], unchanged: [] };
      }
      return { ok: true, snapshot: snapB, imported: 1 };
    },
  });

  state.mappingFormScopeKey = ctx.mappingFormScopeKey(slotA);
  // Seed a stale saved-view SMART entry for Disk A so we prove it is never shown.
  const oldKey = ctx.getStorageViewSmartCacheKey(view, viewSlotA);
  if (oldKey) {
    state.smartSummaries[oldKey] = { loading: false, refreshing: false, data: { available: true, serial: "DISK-A" }, requestedAt: Date.now() };
  }

  return { ctx, state, view, viewSlotA, slotA, slotB, tooltip, mappingHealthSummary, events, smartPayloads };
}

for (const [label, runMutation] of [
  ["saveMapping", (h) => h.ctx.saveMapping({ preventDefault() {} })],
  ["clearMapping", (h) => h.ctx.clearMapping()],
  ["importMappingsFromFile", (h) => h.ctx.importMappingsFromFile({ name: "f.json", async text() { return "{}"; } })],
]) {
  test(`${label} updates every live-backed saved-chassis surface and reloads views and open Connections`, async () => {
    const h = makeFixture({ fabricOpen: true, viewSlotIndex: 2, snapshotSlot: 0 });
    const oldViewToken = h.state.storageViewsRuntimeRequestToken;
    const oldFabricToken = h.state.sasFabric.requestToken;

    await runMutation(h);

    assert.ok(h.state.storageViewsRuntimeRequestToken > oldViewToken, "prior storage-view read must be invalidated");
    assert.ok(h.state.sasFabric.requestToken > oldFabricToken, "prior Connections read must be invalidated");
    assert.equal(h.state.storageViewsRuntimeLoading, true, "storage views must reload after mutation");
    assert.equal(h.state.sasFabric.data, null, "stale Connections map must be cleared");
    assert.equal(h.events.fetchedViews, 1, "storage views reload starts");
    assert.equal(h.events.fetchedFabric, 1, "open Connections reload starts");

    // Live-backed tile, accessible name, tooltip (hover and focus), counts, History, detail and SMART.
    const tile = h.events.bayLabels[0];
    assert.match(tile.html, /DISK-B/);
    assert.doesNotMatch(tile.html, /DISK-A/);
    assert.equal(tile.detail, "DISK-B");
    assert.match(h.tooltip.innerHTML, /DISK-B/);
    assert.doesNotMatch(h.tooltip.innerHTML, /DISK-A/);
    assert.equal(h.events.renderedDetail[0].kind, "live");
    assert.equal(h.events.renderedDetail[0].serial, "DISK-B");
    assert.match(h.mappingHealthSummary.textContent, /1 disk is not matched to a bay/);
    const historySlot = h.ctx.buildStorageViewHistoryContextSlot(h.view, h.viewSlotA);
    assert.equal(historySlot.serial, "DISK-B");
    assert.equal(historySlot.device_name, "da1");

    // Hover/focus SMART request routes to live bay instead of refused saved-view key.
    await h.ctx.requestDelegatedSlotSmartSummary({ view: h.view, viewSlot: h.viewSlotA });
    assert.deepEqual(h.events.ensuredLiveSmart, ["DISK-B"]);

    // Detail SMART action routes to live bay instead of being refused.
    await h.events.renderedDetail[0].opts.ensureSmart();
    assert.ok(h.events.smartRequests.includes("/api/slots/0/smart?system_id=sys-a&enclosure_id=enc-a"));

    // Live SMART completion redraws tooltip and detail even when view slot_index (2) !== snapshot_slot (0).
    h.events.renderedDetail = [];
    await h.ctx.ensureSmartSummary(h.slotB);
    assert.equal(h.events.renderedDetail.length, 1);
    assert.match(h.tooltip.innerHTML, /SMART S\/N: DISK-B/);
    assert.doesNotMatch(h.tooltip.innerHTML, /DISK-A/);
  });

  test(`${label} clears closed Connections without fetching it`, async () => {
    const h = makeFixture({ fabricOpen: false });
    await runMutation(h);
    assert.equal(h.state.sasFabric.data, null);
    assert.equal(h.events.fetchedFabric, 0);
  });
}

test("clearing to an empty bay updates live-backed surfaces to empty without keeping Disk A", async () => {
  const h = makeFixture({
    nextLiveSlot: {
      slot: 0, slot_label: "00", enclosure_id: "enc-a", serial: null, device_name: null,
      state: "empty", present: false, presence_known: true, mapping_source: "ses",
    },
  });
  await h.ctx.clearMapping();
  assert.doesNotMatch(h.events.bayLabels[0].html, /DISK-A/);
  assert.doesNotMatch(h.tooltip.innerHTML, /DISK-A/);
  assert.equal(h.ctx.buildStorageViewHistoryContextSlot(h.view, h.viewSlotA).serial, null);
  assert.match(h.mappingHealthSummary.textContent, /No disks are reported in this view/);
});

test("manual-only and foreign-enclosure slots never borrow live bays and stay withheld until reloaded", async () => {
  for (const [caseName, overrides] of [
    ["manual-only", { manual_mapping_only: true }],
    ["foreign-enclosure", { snapshot_enclosure_id: "enc-other" }],
  ]) {
    const h = makeFixture({ viewSlotOverrides: overrides });
    await h.ctx.saveMapping({ preventDefault() {} });
    assert.equal(h.events.fetchedViews, 0, `${caseName}: saveMapping refuses non-live slot without mutating`);

    await h.ctx.importMappingsFromFile({ name: "f.json", async text() { return "{}"; } });
    assert.equal(h.events.fetchedViews, 1, `${caseName}: restore triggers storage-view reload`);

    assert.equal(h.ctx.getLiveBackedStorageViewSlot(h.view, h.viewSlotA), null, `${caseName}: must not borrow live bay`);
    assert.doesNotMatch(h.events.bayLabels[0].html, /DISK-A|DISK-B/, `${caseName}: tile withheld while loading`);
    assert.equal(h.tooltip.innerHTML, "", `${caseName}: tooltip withheld while loading`);
    assert.equal(h.ctx.getSelectedHistoryTarget(), null, `${caseName}: history target withheld while loading`);
    assert.equal(h.events.renderedDetail[0].kind, "empty", `${caseName}: detail withheld while loading`);
    assert.match(h.mappingHealthSummary.textContent, /Refreshing storage view counts/, `${caseName}: counts withheld`);

    // Simulate failed storage-view reload: surfaces remain withheld, never fall back to Disk A.
    h.state.storageViewsRuntimeLoading = false;
    h.state.storageViewsRuntimeError = "reload failed";
    h.events.gridTarget = fakeElement("div");
    h.events.bayLabels = [];
    h.events.renderedDetail = [];
    h.ctx.renderStorageViewGrid(h.view, h.events.gridTarget);
    h.ctx.refreshHoveredTooltip();
    h.ctx.renderDetail();
    h.ctx.renderSummary();

    assert.doesNotMatch(h.events.bayLabels[0].html, /DISK-A|DISK-B/, `${caseName}: tile withheld on error`);
    assert.equal(h.tooltip.innerHTML, "", `${caseName}: tooltip withheld on error`);
    assert.equal(h.ctx.getSelectedHistoryTarget(), null, `${caseName}: history target withheld on error`);
    assert.equal(h.events.renderedDetail[0].kind, "empty", `${caseName}: detail withheld on error`);
    assert.match(h.mappingHealthSummary.textContent, /Counts unavailable/, `${caseName}: counts withheld on error`);
    assert.equal(h.ctx.getStorageViewSmartSummaryEntry(h.view, h.viewSlotA), null, `${caseName}: SMART withheld on error`);
  }
});

test("nvme_carrier tiles withhold stale disk identity while reloading or after reload failure", async () => {
  const h = makeFixture({ viewKind: "nvme_carrier" });
  h.state.storageViewsRuntimeLoading = true;
  h.ctx.renderStorageViewGrid(h.view, h.events.gridTarget);
  assert.doesNotMatch(h.events.bayLabels[0].html, /DISK-A/);
  assert.match(h.events.bayLabels[0].detail, /Refreshing storage view/);
  h.events.bayLabels = [];
  h.state.storageViewsRuntimeLoading = false;
  h.state.storageViewsRuntimeError = "failed";
  h.ctx.renderStorageViewGrid(h.view, h.events.gridTarget);
  assert.doesNotMatch(h.events.bayLabels[0].html, /DISK-A/);
  assert.match(h.events.bayLabels[0].detail, /unavailable/i);
});

test("older in-flight storage-view and Connections replies are ignored after mutation", async () => {
  const oldViews = deferred();
  const oldFabric = deferred();
  const state = {
    snapshotMode: false,
    selectedSystemId: "sys-a",
    selectedEnclosureId: "enc-a",
    storageViewsRuntimeRequestToken: 0,
    storageViewsRuntimeLoading: false,
    storageViewsRuntimeError: null,
    sasFabric: { open: true, data: null, scopeKey: null, pendingScopeKey: null, loading: false, error: null, requestToken: 0 },
  };
  let appliedViews = 0;
  let statuses = 0;
  const c = load(["currentUiScopeKey", "sasFabricScopeKey", "fetchStorageViewRuntime", "fetchSasFabric", "resetSasFabricData"], {
    state,
    sasFabricPanel: {},
    URLSearchParams,
    buildSelectionParams: () => new URLSearchParams({ system_id: "sys-a", enclosure_id: "enc-a" }),
    retryBusyRead: (read) => read(),
    fetchJson: (url) => (url.startsWith("/api/storage-views") ? oldViews.promise : oldFabric.promise),
    applyStorageViewRuntime() { appliedViews += 1; },
    renderSelectors() {},
    renderStorageViewRuntimeStatus() {},
    renderAll() {},
    renderSasFabric() {},
    setStatus() { statuses += 1; },
  });
  const pv = c.fetchStorageViewRuntime(false, true);
  const pf = c.fetchSasFabric(false, true);
  // Mutation bumps view token and resets fabric data/token.
  state.storageViewsRuntimeRequestToken += 1;
  c.resetSasFabricData();
  oldViews.resolve({ system_id: "sys-a", views: [{ id: "stale" }] });
  oldFabric.reject(new Error("old failure"));
  await pv;
  await pf;
  assert.equal(appliedViews, 0);
  assert.equal(state.sasFabric.error, null);
  assert.equal(statuses, 0);
});
