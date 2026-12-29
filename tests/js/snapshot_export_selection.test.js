"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const APP_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/app.js"), "utf8");

function functionSource(name) {
  let start = APP_SOURCE.indexOf(`function ${name}(`);
  assert.notEqual(start, -1, `function ${name} must exist`);
  if (APP_SOURCE.slice(Math.max(0, start - 6), start) === "async ") {
    start -= 6;
  }
  const parametersEnd = APP_SOURCE.indexOf(")", start);
  const bodyStart = APP_SOURCE.indexOf("{", parametersEnd);
  let depth = 0;
  let quote = null;
  let lineComment = false;
  for (let index = bodyStart; index < APP_SOURCE.length; index += 1) {
    const character = APP_SOURCE[index];
    if (lineComment) {
      if (character === "\n") lineComment = false;
      continue;
    }
    if (quote) {
      if (character === "\\") index += 1;
      else if (character === quote) quote = null;
      continue;
    }
    if (character === "/" && APP_SOURCE[index + 1] === "/") {
      lineComment = true;
      index += 1;
      continue;
    }
    if (character === "'" || character === '"' || character === "`") {
      quote = character;
      continue;
    }
    if (character === "{") depth += 1;
    else if (character === "}") {
      depth -= 1;
      if (depth === 0) return APP_SOURCE.slice(start, index + 1);
    }
  }
  assert.fail(`function ${name} must have a complete body`);
}

function loadFunctions(names, context = {}) {
  const sandbox = require("./helpers/page_request")(vm.createContext({ ...context }));
  vm.runInContext(
    `${names.map(functionSource).join("\n")}\nthis.__loaded = { ${names.join(", ")} };`,
    sandbox,
  );
  return sandbox.__loaded;
}

test("snapshot export payload identifies the active storage view", () => {
  const state = {
    selectedSlot: 1,
    selectedStorageViewRuntimeId: "boot-doms",
    history: { panelOpen: true, ioChartMode: "total" },
    export: {
      redactSensitive: false,
      packaging: "auto",
      allowOversize: false,
      includeLiveEnclosures: false,
      includeStorageViews: true,
    },
  };
  const { snapshotExportRequestPayload } = loadFunctions(
    ["snapshotExportRequestPayload"],
    {
      Boolean,
      currentHistoryWindowHours: () => 24,
      isHistoryAvailable: () => true,
      selectedExportEnclosureIds: () => [],
      selectedExportStorageViewIds: () => ["boot-doms"],
      state,
    },
  );

  const payload = snapshotExportRequestPayload();

  assert.equal(payload.selected_slot, 1);
  assert.equal(payload.selected_storage_view_id, "boot-doms");
});

test("snapshot bootstrap preserves a valid view and clears an unresolved view slot", () => {
  const { resolveInitialSnapshotSelection } = loadFunctions(
    ["resolveInitialSnapshotSelection", "isMainUiStorageViewRuntimeOption"],
    { Boolean, Number, Set, URLSearchParams },
  );
  const validBootstrap = {
    initialSelectedSlot: 1,
    initialSelectedStorageViewId: "boot-doms",
    storageViewsRuntime: { views: [{ id: "boot-doms" }] },
  };

  assert.deepEqual(
    { ...resolveInitialSnapshotSelection(validBootstrap, true) },
    { selectedSlot: 1, storageViewId: "boot-doms" },
  );
  assert.deepEqual(
    {
      ...resolveInitialSnapshotSelection(
        { ...validBootstrap, storageViewsRuntime: { views: [] } },
        true,
      ),
    },
    { selectedSlot: null, storageViewId: "" },
  );
  assert.deepEqual(
    {
      ...resolveInitialSnapshotSelection(
        { initialSelectedSlot: 0, storageViewsRuntime: { views: [] } },
        true,
      ),
    },
    { selectedSlot: 0, storageViewId: "" },
  );
});

test("snapshot bootstrap drops a hidden or disabled view together with its slot", () => {
  const { resolveInitialSnapshotSelection } = loadFunctions(
    ["resolveInitialSnapshotSelection", "isMainUiStorageViewRuntimeOption"],
    { Boolean, Number, Set, URLSearchParams },
  );

  assert.deepEqual(
    {
      ...resolveInitialSnapshotSelection(
        {
          initialSelectedSlot: 41,
          initialSelectedStorageViewId: "maint-view",
          storageViewsRuntime: {
            views: [{ id: "maint-view", render: { show_in_main_ui: false } }],
          },
        },
        true,
      ),
    },
    { selectedSlot: null, storageViewId: "" },
  );
  assert.deepEqual(
    {
      ...resolveInitialSnapshotSelection(
        {
          initialSelectedSlot: 41,
          initialSelectedStorageViewId: "off-view",
          storageViewsRuntime: { views: [{ id: "off-view", enabled: false }] },
        },
        true,
      ),
    },
    { selectedSlot: null, storageViewId: "" },
  );
});

test("live bootstrap opens the server default unless the URL selects a view or enclosure", () => {
  const { resolveInitialSnapshotSelection } = loadFunctions(
    ["resolveInitialSnapshotSelection", "isMainUiStorageViewRuntimeOption"],
    { Boolean, Number, Set, URLSearchParams },
  );
  const bootstrap = {
    storageViewsRuntime: {
      default_selection: "view:primary-chassis",
      views: [{ id: "primary-chassis" }, { id: "boot-doms" }],
    },
  };

  assert.deepEqual(
    { ...resolveInitialSnapshotSelection(bootstrap, false, "") },
    { selectedSlot: null, storageViewId: "primary-chassis" },
  );
  assert.deepEqual(
    { ...resolveInitialSnapshotSelection(bootstrap, false, "?storage_view_id=boot-doms") },
    { selectedSlot: null, storageViewId: "boot-doms" },
  );
  assert.deepEqual(
    { ...resolveInitialSnapshotSelection(bootstrap, false, "?enclosure_id=enc-a") },
    { selectedSlot: null, storageViewId: "" },
  );
});

test("main selector entries follow the server effective order as one flat list", () => {
  const { orderedMainSelectorEntries } = loadFunctions(["orderedMainSelectorEntries"], { Array, Map, Set });
  const enclosures = [{ id: "enc-a" }, { id: "enc-b" }];
  const views = [{ id: "primary-chassis" }, { id: "boot-doms" }];

  const entries = orderedMainSelectorEntries(
    enclosures,
    views,
    ["view:primary-chassis", "enclosure:enc-b", "view:retired", "enclosure:enc-a"],
  );

  assert.deepEqual(
    JSON.parse(JSON.stringify(entries.map((entry) => entry.key))),
    ["view:primary-chassis", "enclosure:enc-b", "enclosure:enc-a", "view:boot-doms"],
  );
});

test("dropping a storage view runtime selection clears its slot index", () => {
  const state = {
    selectedSlot: 41,
    selectedStorageViewRuntimeId: "maint-view",
    storageViewsRuntime: {
      views: [{ id: "maint-view", enabled: false }, { id: "boot-doms" }],
    },
  };
  const { ensureStorageViewRuntimeSelection } = loadFunctions(
    [
      "storageViewRuntimeViews",
      "isMainUiStorageViewRuntimeOption",
      "getMainUiStorageViewRuntimeOptions",
      "getStorageViewRuntimeById",
      "dropStorageViewRuntimeSelection",
      "ensureStorageViewRuntimeSelection",
    ],
    { Array, Boolean, Number, state },
  );

  assert.equal(ensureStorageViewRuntimeSelection(false), null);
  assert.equal(state.selectedStorageViewRuntimeId, "");
  assert.equal(state.selectedSlot, null);
});

test("keeping a visible storage view runtime selection preserves its slot index", () => {
  const state = {
    selectedSlot: 3,
    selectedStorageViewRuntimeId: "boot-doms",
    storageViewsRuntime: { views: [{ id: "boot-doms" }] },
  };
  const { ensureStorageViewRuntimeSelection } = loadFunctions(
    [
      "storageViewRuntimeViews",
      "isMainUiStorageViewRuntimeOption",
      "getMainUiStorageViewRuntimeOptions",
      "getStorageViewRuntimeById",
      "dropStorageViewRuntimeSelection",
      "ensureStorageViewRuntimeSelection",
    ],
    { Array, Boolean, Number, state },
  );

  assert.equal(ensureStorageViewRuntimeSelection(false)?.id, "boot-doms");
  assert.equal(state.selectedStorageViewRuntimeId, "boot-doms");
  assert.equal(state.selectedSlot, 3);
});

test("a live enclosure bay selection survives an empty storage view runtime", () => {
  const state = {
    selectedSlot: 12,
    selectedStorageViewRuntimeId: "",
    storageViewsRuntime: { views: [] },
  };
  const { ensureStorageViewRuntimeSelection } = loadFunctions(
    [
      "storageViewRuntimeViews",
      "isMainUiStorageViewRuntimeOption",
      "getMainUiStorageViewRuntimeOptions",
      "getStorageViewRuntimeById",
      "dropStorageViewRuntimeSelection",
      "ensureStorageViewRuntimeSelection",
    ],
    { Array, Boolean, Number, state },
  );

  assert.equal(ensureStorageViewRuntimeSelection(false), null);
  assert.equal(state.selectedSlot, 12);
});

function exportEstimateState() {
  return {
    selectedSystemId: "system-a",
    selectedEnclosureId: "enclosure-a",
    selectedSlot: 1,
    selectedStorageViewRuntimeId: "",
    snapshotExportSourceGeneration: 0,
    snapshot: { slots: [], selected_system_id: "system-a", selected_enclosure_id: "enclosure-a" },
    layoutRows: [],
    smartSummaries: {},
    smartPrefetchToken: 0,
    smartSummaryGeneration: 0,
    export: {
      redactSensitive: false,
      packaging: "auto",
      allowOversize: false,
      includeLiveEnclosures: false,
      selectedEnclosureIds: [],
      includeStorageViews: false,
      selectedStorageViewIds: [],
      estimate: {
        loading: false,
        error: null,
        data: null,
        requestToken: 0,
      },
    },
    history: { panelOpen: false, ioChartMode: "total" },
  };
}

function exportEstimateContext(state, overrides = {}) {
  return {
    Boolean,
    Number,
    Math,
    BUSY_READ_RETRY_LIMIT: 3,
    BUSY_READ_RETRY_MAX_DELAY_MS: 10000,
    waitMs: async () => {},
    buildScopedUrl: (url) => url,
    currentHistoryWindowHours: () => 24,
    exportSnapshotDialog: null,
    resetSasFabricData() {},
    noteServerAppVersion: () => {},
    syncWritePolicyFromSnapshot: () => {},
    getSelectedStorageViewRuntime: () => null,
    getSelectedStorageViewRuntimeSlot: () => null,
    getSlotById: () => null,
    isHistoryAvailable: () => false,
    normalizePersistedPackaging: (value) => value,
    pruneSmartSummaryCache: () => {},
    rememberReusableSnapshot: () => {},
    selectedExportEnclosureIds: () => [],
    selectedExportStorageViewIds: () => [],
    state,
    syncSnapshotExportDialog: () => {},
    ...overrides,
  };
}

function loadExportEstimateFunctions(state, overrides = {}) {
  return loadFunctions(
    [
      "snapshotExportRequestPayload",
      "snapshotExportEstimateBasisKey",
      "estimatePackagingSizeDetails",
      "estimateEffectivePackagingForSelection",
      "updateSnapshotExportEstimateSelectionFromCache",
      "invalidateSnapshotExportEstimate",
      "invalidateSnapshotExportEstimateIfBasisChanged",
      "advanceSnapshotExportSourceGeneration",
      "applySnapshot",
      "dropMissingSelection",
      "getSmartCacheKey",
      "smartDiskIdentity",
      "smartSnapshotMatchesSelection",
      "currentSmartPrefetchScopeKey",
      "invalidateSmartRequests",
      "retryAfterSecondsFrom",
      "busyReadRetryDelayMs",
      "busyReadRetryMessage",
      "snapshotExportRetryDelayMs",
      "retryBusyRead",
      "refreshSnapshotExportEstimate",
    ],
    exportEstimateContext(state, overrides),
  );
}

test("snapshot export estimate basis includes selected source identity and generation but not packaging", () => {
  const state = exportEstimateState();
  const { snapshotExportRequestPayload, snapshotExportEstimateBasisKey } = loadFunctions(
    ["snapshotExportRequestPayload", "snapshotExportEstimateBasisKey"],
    exportEstimateContext(state),
  );

  const initialKey = snapshotExportEstimateBasisKey();
  state.export.packaging = "zip";
  state.export.allowOversize = true;
  assert.equal(snapshotExportEstimateBasisKey(), initialKey);

  state.selectedSystemId = "system-b";
  assert.notEqual(snapshotExportEstimateBasisKey(), initialKey);
  state.selectedSystemId = "system-a";
  state.selectedEnclosureId = "enclosure-b";
  assert.notEqual(snapshotExportEstimateBasisKey(), initialKey);
  state.selectedEnclosureId = "enclosure-a";
  state.snapshotExportSourceGeneration += 1;
  assert.notEqual(snapshotExportEstimateBasisKey(), initialKey);
});

test("closing before a snapshot refresh requires a new estimate when the dialog reopens", async () => {
  const state = exportEstimateState();
  state.selectedSlot = null;
  const exportSnapshotDialog = { open: false };
  let estimateRequests = 0;
  const loaded = loadExportEstimateFunctions(state, {
    exportSnapshotDialog,
    fetch: async () => {
      estimateRequests += 1;
      return {
        ok: true,
        json: async () => ({ html_size_label: "7.0 MiB", selected_packaging: "auto" }),
      };
    },
  });
  state.export.estimate.data = {
    _estimate_basis_key: loaded.snapshotExportEstimateBasisKey(),
    auto_packaging: "html",
    html_size_label: "6.0 MiB",
    html_within_limit: true,
  };

  loaded.applySnapshot({
    slots: [],
    selected_system_id: "system-a",
    selected_enclosure_id: "enclosure-a",
  });
  await loaded.refreshSnapshotExportEstimate();
  assert.equal(estimateRequests, 0);

  exportSnapshotDialog.open = true;
  await loaded.refreshSnapshotExportEstimate();

  assert.equal(estimateRequests, 1);
  assert.equal(state.export.estimate.data.html_size_label, "7.0 MiB");
});

test("reopening a partial estimate checks whether the remaining inputs are cached", async () => {
  const state = exportEstimateState();
  const loaded = loadExportEstimateFunctions(state, { exportSnapshotDialog: { open: true },
    fetch: async () => ({ ok: true, json: async () => ({ partial: false, html_size_label: "7 MiB" }) }),
  });
  state.export.estimate.data = { partial: true, _estimate_basis_key: loaded.snapshotExportEstimateBasisKey() };
  await loaded.refreshSnapshotExportEstimate();
  assert.equal(state.export.estimate.data.partial, false);
});

test("closing before a scope switch requires a new estimate when the dialog reopens", async () => {
  const state = exportEstimateState();
  const exportSnapshotDialog = { open: false };
  let estimateRequests = 0;
  const loaded = loadExportEstimateFunctions(state, {
    exportSnapshotDialog,
    fetch: async () => {
      estimateRequests += 1;
      return {
        ok: true,
        json: async () => ({ html_size_label: "8.0 MiB", selected_packaging: "auto" }),
      };
    },
  });
  const previousBasisKey = loaded.snapshotExportEstimateBasisKey();
  state.export.estimate.data = {
    _estimate_basis_key: previousBasisKey,
    auto_packaging: "html",
    html_size_label: "6.0 MiB",
    html_within_limit: true,
  };

  state.selectedSystemId = "system-b";
  state.selectedEnclosureId = "enclosure-b";
  loaded.invalidateSnapshotExportEstimateIfBasisChanged(previousBasisKey);
  await loaded.refreshSnapshotExportEstimate();
  assert.equal(estimateRequests, 0);

  exportSnapshotDialog.open = true;
  await loaded.refreshSnapshotExportEstimate();

  assert.equal(estimateRequests, 1);
  assert.equal(state.export.estimate.data.html_size_label, "8.0 MiB");
});

test("a late estimate response from a replaced snapshot is ignored before reading its payload", async () => {
  const state = exportEstimateState();
  const exportSnapshotDialog = { open: true };
  let resolveResponse;
  let payloadReads = 0;
  const responsePromise = new Promise((resolve) => {
    resolveResponse = resolve;
  });
  const loaded = loadExportEstimateFunctions(state, {
    exportSnapshotDialog,
    fetch: () => responsePromise,
  });

  const pendingEstimate = loaded.refreshSnapshotExportEstimate();
  const requestToken = state.export.estimate.requestToken;
  loaded.applySnapshot({
    slots: [],
    selected_system_id: "system-b",
    selected_enclosure_id: "enclosure-b",
  });
  resolveResponse({
    ok: true,
    json: async () => {
      payloadReads += 1;
      return { html_size_label: "stale" };
    },
  });
  await pendingEstimate;

  assert.ok(state.export.estimate.requestToken > requestToken);
  assert.equal(payloadReads, 0);
  assert.equal(state.export.estimate.data, null);
  assert.equal(state.export.estimate.loading, false);
});

test("neutral ready export estimate does not render with error tone (#2019)", () => {
  const exportSnapshotEstimate = { innerHTML: "" };
  const state = {
    export: {
      estimate: {
        loading: false,
        error: null,
        retryAtMs: 0,
        retryNote: "",
        data: {
          html_size_label: "1.2 MB",
          html_within_limit: true,
          zip_size_label: "420 KB",
          zip_within_limit: true,
          metric_sample_count: 10,
          event_count: 2,
        },
      },
    },
  };
  const { renderSnapshotExportEstimate } = loadFunctions(
    [
      "escapeHtml",
      "estimatePackagingLabel",
      "estimateCurrentPackagingLabel",
      "estimateCurrentPackagingMeta",
      "buildEstimateAdvice",
      "renderSnapshotExportEstimate",
    ],
    {
      Date,
      Number,
      exportSnapshotEstimate,
      formatTimestamp: String,
      state,
    },
  );

  renderSnapshotExportEstimate();
  assert.match(exportSnapshotEstimate.innerHTML, /Estimate ready\./);
  assert.doesNotMatch(exportSnapshotEstimate.innerHTML, /snapshot-export-estimate-message error/);
  assert.doesNotMatch(exportSnapshotEstimate.innerHTML, /snapshot-export-estimate-card error/);

  state.export.estimate.data = {
    ...state.export.estimate.data,
    selected_packaging: "html",
    selected_within_limit: false,
    selected_allowed: false,
    selected_size_label: "30 MB",
  };
  renderSnapshotExportEstimate();
  assert.match(exportSnapshotEstimate.innerHTML, /snapshot-export-estimate-message error/);
  delete state.export.estimate.data.selected_within_limit; // "Too large" is never neutral.
  renderSnapshotExportEstimate();
  assert.match(exportSnapshotEstimate.innerHTML, /snapshot-export-estimate-message error/);
});

test("initially selected bay scrolls into view once on open, never after user selection (#2019)", () => {
  const calls = [];
  const selectedTile = {
    scrollIntoView(options) {
      calls.push(["scrollIntoView", options]);
    },
  };
  const state = {
    selectedSlot: 59,
    pendingInitialScroll: true,
    selectedStorageViewRuntimeId: "",
    storageViewsRuntimeLoading: false,
    storageViewsRuntimeError: null,
    history: { panelError: null },
  };
  const { scrollInitiallySelectedBayIntoView, selectSlot } = loadFunctions(
    ["scrollInitiallySelectedBayIntoView", "selectSlot"],
    {
      Boolean,
      Number,
      state,
      chassisShell: { id: "chassis-shell" },
      grid: { querySelector: (selector) => (selector === ".slot-tile.selected[data-slot]" ? selectedTile : null) },
      scrollTileIntoShell(shell, tile) { calls.push(["scrollTileIntoShell", shell.id, tile === selectedTile]); },
      inventoryScopeMatchesSelection: () => true,
      confirmMappingDraftDiscard: () => true,
      sasFabricBayForViewSlot: (slot) => slot,
      syncSasFabricTraceToSlot() {},
      refreshGridSelectionState(opts) { calls.push(["refreshGridSelectionState", opts]); },
      renderSasFabric() {},
      renderDetail() {},
    },
  );

  assert.equal(scrollInitiallySelectedBayIntoView(), true);
  assert.deepEqual(JSON.parse(JSON.stringify(calls)), [
    ["scrollTileIntoShell", "chassis-shell", true],
    ["scrollIntoView", { block: "center", inline: "nearest" }],
  ]);
  assert.equal(state.pendingInitialScroll, false);

  // Calling again (e.g. on refresh) does not scroll again.
  calls.length = 0;
  assert.equal(scrollInitiallySelectedBayIntoView(), false);
  assert.deepEqual(calls, []);

  // A user click cancels any pending initial scroll and never calls page scrollIntoView.
  state.pendingInitialScroll = true;
  assert.equal(selectSlot(12), true);
  assert.equal(state.pendingInitialScroll, false);
  assert.equal(calls.some(([name]) => name === "scrollIntoView"), false);
});
