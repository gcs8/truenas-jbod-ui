"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const APP_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/app.js"), "utf8");
const FABRIC_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/sas_fabric_view.js"), "utf8");

function functionSource(source, name) {
  const patterns = [`async function ${name}(`, `function ${name}(`];
  const start = patterns.reduce((found, pattern) => {
    const index = source.indexOf(pattern);
    return found === -1 || (index !== -1 && index < found) ? index : found;
  }, -1);
  assert.notEqual(start, -1, `function ${name} must exist`);

  const parametersEnd = source.indexOf(")", start);
  const bodyStart = source.indexOf("{", parametersEnd);
  let depth = 0;
  let quote = null;
  let lineComment = false;
  let blockComment = false;
  for (let index = bodyStart; index < source.length; index += 1) {
    const character = source[index];
    const next = source[index + 1];
    if (lineComment) {
      lineComment = character !== "\n";
      continue;
    }
    if (blockComment) {
      if (character === "*" && next === "/") {
        blockComment = false;
        index += 1;
      }
      continue;
    }
    if (quote) {
      if (character === "\\") {
        index += 1;
      } else if (character === quote) {
        quote = null;
      }
      continue;
    }
    if (character === "/" && next === "/") {
      lineComment = true;
      index += 1;
      continue;
    }
    if (character === "/" && next === "*") {
      blockComment = true;
      index += 1;
      continue;
    }
    if (character === "'" || character === '"' || character === "`") {
      quote = character;
      continue;
    }
    if (character === "{") {
      depth += 1;
    } else if (character === "}") {
      depth -= 1;
      if (depth === 0) {
        return source.slice(start, index + 1);
      }
    }
  }
  assert.fail(`function ${name} must have a complete body`);
}

// #1161: SMART summary reads carry a native deadline through these helpers.
const SMART_DEADLINE_HELPERS = ["smartSummaryRequestSignal", "isSmartSummaryTimeout", "smartSummaryFailureMessage", "smartEntryNeedsRead", "startSmartRead", "settleSmartRead"];
function smartDeadlineHelpers(source) {
  return source.includes("function smartSummaryRequestSignal(")
    ? SMART_DEADLINE_HELPERS.map((name) => functionSource(source, name)).join("\n")
    : "";
}

const MAPPING_CHANGE_NAMES = new Set(["saveMapping", "clearMapping", "importMappingsFromFile"]);
function mappingChangeHelpers(source, names) {
  return names.some((name) => MAPPING_CHANGE_NAMES.has(name))
    ? `${functionSource(source, "applyMappingChangeSnapshot")}\n${functionSource(source, "getSelectedLiveSlot")}\n`
    : "";
}

function raceSandbox(context) {
  return require("./helpers/page_request")(vm.createContext({
    inventoryScopeMatchesSelection: () => true, currentUiScopeKey: () => "scope",
    captureMutationContext: () => ({}), mutationContextIsCurrent: () => true, finishMutationContext() {},
    renderStorageViewRuntimeStatus() {}, fetchStorageViewRuntime() {}, fetchSasFabric() {},
    AbortSignal, SMART_SUMMARY_REQUEST_TIMEOUT_MS: 15000, ...context,
  }));
}

function loadFunction(source, name, context = {}) {
  const sandbox = raceSandbox(context);
  vm.runInContext(`${functionSource(APP_SOURCE, "readStatus")}\n${smartDeadlineHelpers(source)}\n${mappingChangeHelpers(source, [name])}${functionSource(source, name)}\nthis.__loaded = ${name};`, sandbox, {
    filename: `${name}.behavior.js`,
  });
  return { fn: sandbox.__loaded, context: sandbox };
}

function loadFunctions(source, names, context = {}) {
  const sandbox = raceSandbox(context);
  const declarations = names.map((name) => functionSource(source, name)).join("\n");
  vm.runInContext(
    `${mappingChangeHelpers(source, names)}${declarations}\n${names.map((name) => `this.${name} = ${name};`).join("\n")}`,
    sandbox,
    { filename: "combined.behavior.js" },
  );
  return sandbox;
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

async function flushPromises() {
  await Promise.resolve();
  await Promise.resolve();
}

test("overlapping manual, selection, and auto refreshes schedule exactly one next refresh", async () => {
  const requests = [deferred(), deferred(), deferred()];
  let requestIndex = 0;
  let scheduled = 0;
  const state = {
    snapshotMode: false,
    latestRefreshToken: 0,
    refreshesInFlight: 0,
    selectedSystemId: "system-a",
    selectedEnclosureId: "enclosure-a",
    storageViewsRuntimeLoading: false,
    sasFabric: { open: false },
    history: { configured: false },
    uiPerf: { currentRun: null },
  };
  const { fn: refreshSnapshot } = loadFunction(APP_SOURCE, "refreshSnapshot", {
    state,
    cancelAutoRefreshTimer() {},
    beginUiPerfRun() { return null; },
    refreshStatusMessage() { return "refreshing"; },
    setStatus() {},
    buildSelectionParams() { return new URLSearchParams(); },
    URLSearchParams,
    fetchJson() { return requests[requestIndex++].promise; },
    applySnapshot() {},
    invalidateHistoryCaches() {},
    renderAll() {},
    fetchStorageViewRuntime() { return Promise.resolve(); },
    fetchSasFabric() { return Promise.resolve(); },
    waitForNextPaint() { return Promise.resolve(); },
    uiPerfNow() { return 0; },
    archiveUiPerfRun() {},
    renderUiPerfPanel() {},
    refreshHistoryStatus() { return Promise.resolve(); },
    completeUiPerfHistory() {},
    setUiPerfSmartPending() {},
    candidateSlotsForSmartPrefetch() { return []; },
    currentSmartPrefetchScopeKey() { return "scope"; },
    scheduleSmartPrefetch() {},
    ensureHeatmapData() {},
    maybeFinalizeUiPerfRun() {},
    markHistoryCachesStale() {},
    renderHistoryPanel() {},
    renderHeatmapControls() {},
    scheduleAutoRefresh() { scheduled += 1; },
  });

  const manual = refreshSnapshot(true, "manual-refresh");
  const selection = refreshSnapshot(false, "system-switch");
  const automatic = refreshSnapshot(false, "auto-refresh");

  requests[1].resolve({ selected_system_id: "system-a" });
  await selection;
  requests[2].resolve({ selected_system_id: "system-a" });
  await automatic;
  requests[0].resolve({ selected_system_id: "system-a" });
  await manual;

  assert.equal(state.refreshesInFlight, 0);
  assert.equal(scheduled, 1);
});

test("successful inventory refresh invalidates history before render and a failed refresh preserves it", async () => {
  const state = {
    snapshotMode: false,
    latestRefreshToken: 0,
    refreshesInFlight: 0,
    selectedSystemId: "system-a",
    selectedEnclosureId: "enclosure-a",
    storageViewsRuntimeLoading: false,
    sasFabric: { open: false },
    history: { configured: false },
    uiPerf: { currentRun: null },
  };
  const events = [];
  let shouldFail = false;
  const { fn: refreshSnapshot } = loadFunction(APP_SOURCE, "refreshSnapshot", {
    state,
    cancelAutoRefreshTimer() {},
    beginUiPerfRun() { return null; },
    refreshStatusMessage() { return "refreshing"; },
    setStatus() {},
    buildSelectionParams() { return new URLSearchParams(); },
    URLSearchParams,
    async fetchJson() {
      if (shouldFail) throw new Error("inventory unavailable");
      return { selected_system_id: "system-a" };
    },
    applySnapshot() { events.push("apply"); },
    invalidateHistoryCaches() { events.push("invalidate"); },
    renderAll() { events.push("render"); },
    fetchStorageViewRuntime() { return Promise.resolve(); },
    fetchSasFabric() { return Promise.resolve(); },
    waitForNextPaint() { return Promise.resolve(); },
    uiPerfNow() { return 0; },
    archiveUiPerfRun() {},
    renderUiPerfPanel() {},
    refreshHistoryStatus() { return Promise.resolve(); },
    completeUiPerfHistory() {},
    setUiPerfSmartPending() {},
    candidateSlotsForSmartPrefetch() { return []; },
    currentSmartPrefetchScopeKey() { return "scope"; },
    scheduleSmartPrefetch() {},
    ensureHeatmapData() {},
    maybeFinalizeUiPerfRun() {},
    markHistoryCachesStale(error) { events.push(`stale:${error.message || error}`); },
    renderHistoryPanel() {},
    renderHeatmapControls() {},
    scheduleAutoRefresh() {},
  });

  await refreshSnapshot(true);
  assert.deepEqual(events.slice(0, 3), ["apply", "invalidate", "render"]);

  events.length = 0;
  shouldFail = true;
  state.storageViewsRuntimeLoading = true;
  await refreshSnapshot(true);
  assert.match(state.storageViewsRuntimeError, /freshness is unverified/);
  assert.equal(events.includes("invalidate"), false);
  assert.deepEqual(events, ["stale:inventory unavailable"]);
});

test("storage-view refresh updates the live selector before the completed main render", async () => {
  const state = {
    snapshotMode: false,
    selectedSystemId: "system-a",
    storageViewsRuntimeRequestToken: 0,
    storageViewsRuntimeLoading: false,
  };
  const events = [];
  const { fn: fetchStorageViewRuntime } = loadFunction(APP_SOURCE, "fetchStorageViewRuntime", {
    state,
    // Busy-read retries (#1144) are covered in refreshing_read_retry.test.js.
    retryBusyRead: (read) => read(),
    renderSelectors() { events.push(state.storageViewsRuntimeLoading ? "loading-selectors" : "complete-selectors"); },
    buildSelectionParams() { return new URLSearchParams(); },
    URLSearchParams,
    async fetchJson() { return { system_id: "system-a", views: [] }; },
    applyStorageViewRuntime() { events.push("apply"); },
    renderAll() { events.push("complete"); },
    setStatus() {},
  });

  await fetchStorageViewRuntime();

  assert.deepEqual(events, ["loading-selectors", "apply", "complete-selectors"]);
  assert.equal(state.storageViewsRuntimeLoading, false);
});

test("mapping draft survives repeated renders for the same selected slot", () => {
  const state = {
    selectedSystemId: "system-a",
    selectedEnclosureId: "enclosure-a",
    selectedStorageViewRuntimeId: "",
    mappingFormScopeKey: null,
    snapshot: {},
  };
  const mappingForm = {
    serial: { value: "" },
    device_name: { value: "" },
    gptid: { value: "" },
    notes: { value: "" },
  };
  const { fn: mappingFormScopeKey } = loadFunction(APP_SOURCE, "mappingFormScopeKey", { state });
  const { fn: syncMappingFormForSlot } = loadFunction(APP_SOURCE, "syncMappingFormForSlot", {
    state,
    mappingForm,
    mappingFormScopeKey,
  });

  syncMappingFormForSlot({ slot: 7, serial: "server-old", device_name: "da7", gptid: "gpt-old", notes: "old" });
  mappingForm.serial.value = "operator draft";
  mappingForm.notes.value = "typed while SMART loaded";
  const { fn: markMappingFormDirty } = loadFunction(APP_SOURCE, "markMappingFormDirty", {
    state, scheduleAutoRefresh() {}, renderTimingSurfaces() {},
  });
  markMappingFormDirty();

  syncMappingFormForSlot({ slot: 7, serial: "server-new", device_name: "da7", gptid: "gpt-new", notes: "new" });

  assert.equal(mappingForm.serial.value, "operator draft");
  assert.equal(mappingForm.notes.value, "typed while SMART loaded");
});

test("mapping form initializes from the newly selected slot scope", () => {
  const state = {
    selectedSystemId: "system-a",
    selectedEnclosureId: "enclosure-a",
    selectedStorageViewRuntimeId: "",
    mappingFormScopeKey: null,
    snapshot: {},
  };
  const mappingForm = {
    serial: { value: "" },
    device_name: { value: "" },
    gptid: { value: "" },
    notes: { value: "" },
  };
  const { fn: mappingFormScopeKey } = loadFunction(APP_SOURCE, "mappingFormScopeKey", { state });
  const { fn: syncMappingFormForSlot } = loadFunction(APP_SOURCE, "syncMappingFormForSlot", {
    state,
    mappingForm,
    mappingFormScopeKey,
  });

  syncMappingFormForSlot({ slot: 7, serial: "slot-seven", device_name: "da7", gptid: "gpt-7", notes: "seven" });
  mappingForm.serial.value = "draft for seven";
  syncMappingFormForSlot({ slot: 8, serial: "slot-eight", device_name: "da8", gptid: "gpt-8", notes: "eight" });

  assert.equal(mappingForm.serial.value, "slot-eight");
  assert.equal(mappingForm.device_name.value, "da8");
  assert.equal(mappingForm.gptid.value, "gpt-8");
  assert.equal(mappingForm.notes.value, "eight");
});

test("successful mapping save renders the authoritative snapshot instead of the old draft", async () => {
  const state = { snapshotMode: false, selectedSystemId: "system", selectedEnclosureId: "enc", selectedSlot: 7, mappingFormScopeKey: "system|enc||7", mappingFormBaseRevision: "a".repeat(64) };
  const { fn: mappingFormScopeKey } = loadFunction(APP_SOURCE, "mappingFormScopeKey", {state});
  let renderedScopeKey = "not-rendered";
  let appliedSnapshot = null;
  const events = [];
  let sentPayload = null;
  class FakeFormData {
    get(name) {
      return name === "serial" ? "operator draft" : null;
    }
  }
  const { fn: saveMapping } = loadFunction(APP_SOURCE, "saveMapping", {
    state,
    FormData: FakeFormData,
    mappingForm: {},
    mappingFormScopeKey,
    getSlotById() { return { slot: 7, slot_label: "07", mapping_revision: "a".repeat(64) }; },
    setStatus() {},
    writeBlockedByPolicy: () => false,
    handleWriteRejection: () => false,
    async sendScopedRequest(_url, options) {
      sentPayload = JSON.parse(options.body);
      return { snapshot: { marker: "server-normalized" } };
    },
    applySnapshot(snapshot) { appliedSnapshot = snapshot; events.push("apply"); },
    invalidateHistoryCaches() { events.push("invalidate"); },
    renderAll() { renderedScopeKey = state.mappingFormScopeKey; events.push("render"); },
    scheduleSmartPrefetch() {},
  });

  await saveMapping({ preventDefault() {} });

  assert.deepEqual(appliedSnapshot, { marker: "server-normalized" });
  assert.equal(sentPayload.expected_revision, "a".repeat(64));
  assert.equal(state.mappingFormScopeKey, null);
  assert.equal(renderedScopeKey, null);
  assert.deepEqual(events, ["apply", "invalidate", "render"]);
});

test("successful mapping clear invalidates history before render", async () => {
  const state = { snapshotMode: false, selectedSlot: 7, mappingFormScopeKey: "system|enc||7" };
  const events = [];
  const { fn: clearMapping } = loadFunction(APP_SOURCE, "clearMapping", {
    state,
    URLSearchParams,
    clearMappingButton: null,
    confirmActionDialog: async () => true,
    getSlotById() {
      return { slot: 7, slot_label: "07", mapping_clear_revision: "a".repeat(64) };
    },
    setStatus() {},
    writeBlockedByPolicy: () => false,
    handleWriteRejection: () => false,
    async sendScopedRequest() { return { snapshot: { marker: "cleared" } }; },
    applySnapshot() { events.push("apply"); },
    invalidateHistoryCaches() { events.push("invalidate"); },
    renderAll() { events.push("render"); },
    scheduleSmartPrefetch() {},
  });

  await clearMapping();

  assert.deepEqual(events, ["apply", "invalidate", "render"]);
});

test("mapping clear sends the selected slot scope revision", async () => {
  const state = { snapshotMode: false, selectedSlot: 7, mappingFormScopeKey: "system|enc||7" };
  let request = null;
  const { fn: clearMapping } = loadFunction(APP_SOURCE, "clearMapping", {
    state,
    URLSearchParams,
    clearMappingButton: null,
    confirmActionDialog: async () => true,
    getSlotById() {
      return {
        slot: 7,
        slot_label: "07",
        mapping_revision: "a".repeat(64),
        mapping_clear_revision: "b".repeat(64),
      };
    },
    setStatus() {},
    writeBlockedByPolicy: () => false,
    handleWriteRejection: () => false,
    async sendScopedRequest(url, options, params) {
      request = { url, options, params };
      return { snapshot: { marker: "cleared" } };
    },
    applySnapshot() {},
    renderAll() {},
    scheduleSmartPrefetch() {},
  });

  await clearMapping();

  assert.equal(request.url, "/api/slots/7/mapping");
  assert.equal(request.options.method, "DELETE");
  assert.equal(request.params.get("expected_revision"), "b".repeat(64));
});

test("mapping clear final fetch URL carries separate revision and selection parameters", async () => {
  const revision = "b".repeat(64);
  const state = {
    snapshotMode: false,
    selectedSlot: 7,
    selectedSystemId: "synthetic-system-a",
    selectedEnclosureId: "synthetic-shelf-a::dell-md1280-drawer-top-42",
    selectedStorageViewRuntimeId: "",
    mappingFormScopeKey: "synthetic|drawer||7",
  };
  let fetchedUrl = null;
  const context = loadFunctions(
    APP_SOURCE,
    ["buildSelectionParams", "buildScopedUrl", "fetchJson", "sendScopedRequest", "clearMapping"],
    {
      state,
      URL,
      URLSearchParams,
      currentLiveEnclosureId: () => state.selectedEnclosureId,
      window: {
        location: { origin: "https://synthetic.example" },
      },
      clearMappingButton: null,
      confirmActionDialog: async () => true,
      getSlotById() {
        return {
          slot: 7,
          slot_label: "08",
          mapping_clear_revision: revision,
        };
      },
      readUiAuthenticatedHeaders(_url, headers) { return headers; },
      async fetch(url) {
        fetchedUrl = url;
        return {
          ok: true,
          status: 200,
          async json() { return { snapshot: { marker: "cleared" } }; },
        };
      },
      setStatus() {},
      writeBlockedByPolicy: () => false,
      handleWriteRejection: () => false,
      applySnapshot() {},
      invalidateHistoryCaches() {},
      renderAll() {},
      scheduleSmartPrefetch() {},
    },
  );

  await context.clearMapping();

  assert.equal(fetchedUrl.split("?").length, 2);
  const parsed = new URL(fetchedUrl, "https://synthetic.example");
  assert.equal(parsed.pathname, "/api/slots/7/mapping");
  assert.deepEqual(parsed.searchParams.getAll("expected_revision"), [revision]);
  assert.deepEqual(parsed.searchParams.getAll("system_id"), ["synthetic-system-a"]);
  assert.deepEqual(parsed.searchParams.getAll("enclosure_id"), [
    "synthetic-shelf-a::dell-md1280-drawer-top-42",
  ]);
  assert.ok([...parsed.searchParams.values()].every((value) => !value.includes("?")));
});

for (const cleared of [true, false]) {
  test(`mapping clear says that the bay ${cleared ? "was cleared" : "had no saved assignment"}`, async () => {
    const statuses = [];
    let applied = null;
    const context = loadFunctions(APP_SOURCE, ["buildSelectionParams", "buildScopedUrl", "fetchJson", "sendScopedRequest", "clearMapping"], {
      state: { snapshotMode: false, selectedSlot: 7 },
      URL,
      URLSearchParams,
      currentLiveEnclosureId: () => "synthetic-shelf-a",
      window: { location: { origin: "https://synthetic.example" } },
      clearMappingButton: null,
      confirmActionDialog: async () => true,
      getSlotById: () => ({ slot: 7, slot_label: "08", mapping_clear_revision: "b".repeat(64) }),
      readUiAuthenticatedHeaders: (_url, headers) => headers,
      fetch: async () => ({
        ok: true,
        status: 200,
        json: async () => ({ ok: true, cleared, snapshot: { marker: "after" } }),
      }),
      setStatus(message, tone) { statuses.push([message, tone || "info"]); },
      writeBlockedByPolicy: () => false,
      handleWriteRejection: () => false,
      applySnapshot(snapshot) { applied = snapshot.marker; },
      invalidateHistoryCaches() {},
      renderAll() {},
      scheduleSmartPrefetch() {},
    });

    await context.clearMapping();

    assert.equal(applied, "after");
    assert.deepEqual(statuses.at(-1), [
      cleared ? "Cleared mapping for slot 08." : "Bay 08 had no saved assignment.",
      "info",
    ]);
  });
}

function mappingConflictHarness(conflict) {
  const statuses = [];
  const refreshes = [];
  const state = {
    snapshotMode: false,
    selectedSystemId: "synthetic-system-a",
    selectedEnclosureId: "synthetic-shelf-a",
    selectedStorageViewRuntimeId: "",
    selectedSlot: 7,
    mappingFormScopeKey: "system|enc||7",
    mappingFormValuesKey: "[\"SANITIZED-SN-0400\",\"\",\"\",\"\"]",
    mappingFormBaseRevision: "a".repeat(64),
    mappingFormDirty: true,
  };
  class FakeFormData {
    get(name) { return name === "notes" ? "edited against disk A" : null; }
  }
  const context = loadFunctions(
    APP_SOURCE,
    [
      "buildSelectionParams", "buildScopedUrl", "fetchJson", "sendScopedRequest",
      "reloadAfterMappingDiskChange", "saveMapping", "clearMapping",
    ],
    {
      state,
      URL,
      URLSearchParams,
      FormData: FakeFormData,
      mappingForm: {},
      currentLiveEnclosureId: () => state.selectedEnclosureId,
      mappingFormScopeKey: () => "system|enc||7",
      window: { location: { origin: "https://synthetic.example" } },
      clearMappingButton: null,
      confirmActionDialog: async () => true,
      getSlotById() {
        return {
          slot: 7, slot_label: "07", mapping_revision: "a".repeat(64), mapping_clear_revision: "b".repeat(64),
        };
      },
      readUiAuthenticatedHeaders(_url, headers) { return headers; },
      async fetch() {
        return { ok: false, status: 409, async json() { return { ok: false, ...conflict }; } };
      },
      setStatus(message, tone) { statuses.push([message, tone]); },
      writeBlockedByPolicy: () => false,
      handleWriteRejection: () => false,
      async refreshSnapshot(force, reason) {
        refreshes.push([force, reason, state.mappingFormScopeKey, state.mappingFormDirty]);
      },
      applySnapshot() { assert.fail("a refused write has no snapshot to apply"); },
      invalidateHistoryCaches() {},
      renderAll() {},
      scheduleSmartPrefetch() {},
    },
  );
  return { context, state, statuses, refreshes };
}

const DISK_CHANGED = {
  error: "mapping_disk_changed",
  current_revision: "c".repeat(64),
};

for (const [action, detail] of [
  ["saveMapping", "The disk in this bay changed. Reload to see it, then save again."],
  ["clearMapping", "The disk in this bay changed. Reload to see it, then clear again."],
]) {
  test(`${action} refused because the bay's disk changed drops the draft, reloads the bay and says why`, async () => {
    const { context, state, statuses, refreshes } = mappingConflictHarness({ ...DISK_CHANGED, detail });

    await context[action]({ preventDefault() {} });

    // The draft was written against the old disk, so the reload replaces it
    // with the new disk's values instead of keeping the stale revision (#1141).
    assert.deepEqual(refreshes, [[false, "mapping-disk-changed", null, false]]);
    assert.equal(state.mappingFormBaseRevision, null);
    assert.equal(state.mappingFormValuesKey, null);
    assert.deepEqual(statuses.at(-1), [detail, "error"]);
    assert.ok(statuses.every(([message]) => !/failed/i.test(message)), JSON.stringify(statuses));
  });
}

test("a mapping save refused for another assignment change keeps the generic error and the draft", async () => {
  const { context, state, statuses, refreshes } = mappingConflictHarness({
    error: "mapping_revision_conflict",
    detail: "Mapping scope revision changed before this write.",
    current_revision: "c".repeat(64),
  });

  await context.saveMapping({ preventDefault() {} });

  assert.deepEqual(refreshes, []);
  assert.equal(state.mappingFormDirty, true);
  assert.equal(state.mappingFormBaseRevision, "a".repeat(64));
  assert.deepEqual(statuses.at(-1), [
    "Save mapping failed: Mapping scope revision changed before this write.", "error",
  ]);
});

test("mapping mutations without a scope revision fail closed before any request", async () => {
  const state = { snapshotMode: false, selectedSlot: 7 };
  const { fn: mappingFormScopeKey } = loadFunction(APP_SOURCE, "mappingFormScopeKey", {state});
  const statuses = [];
  let requestCount = 0;
  let confirmCount = 0;
  class FakeFormData {
    get() { return null; }
  }
  const context = {
    state,
    FormData: FakeFormData,
    mappingForm: {},
    clearMappingButton: null,
    confirmActionDialog: async () => { confirmCount += 1; return true; },
    mappingFormScopeKey,
    getSlotById() { return { slot: 7, slot_label: "07" }; },
    setStatus(message) { statuses.push(message); },
    writeBlockedByPolicy: () => false,
    handleWriteRejection: () => false,
    async sendScopedRequest() { requestCount += 1; return { snapshot: {} }; },
    applySnapshot() {},
    renderAll() {},
    scheduleSmartPrefetch() {},
  };
  const { fn: saveMapping } = loadFunction(APP_SOURCE, "saveMapping", context);
  const { fn: clearMapping } = loadFunction(APP_SOURCE, "clearMapping", context);

  await saveMapping({ preventDefault() {} });
  await clearMapping();

  assert.equal(requestCount, 0);
  assert.equal(confirmCount, 0);
  assert.equal(statuses.length, 2);
  assert.ok(statuses.every((message) => message.includes("Refresh inventory")));
});

test("virtual slot mapping editor is hidden with a truthful reason", () => {
  const reason = "Manual mapping is unavailable because this system disk has no identified physical enclosure or stable physical location.";
  const classes = new Set();
  const mappingForm = {
    classList: {
      toggle(name, force) {
        if (force) classes.add(name);
        else classes.delete(name);
      },
    },
  };
  const emptyClasses = new Set(["hidden"]);
  const mappingEmpty = {
    textContent: "",
    classList: {
      toggle(name, force) {
        if (force) emptyClasses.add(name);
        else emptyClasses.delete(name);
      },
    },
  };
  const enabledStates = [];
  const { fn: renderMappingEditorForSlot } = loadFunction(APP_SOURCE, "renderMappingEditorForSlot", {
    state: { snapshotMode: false },
    mappingForm,
    mappingEmpty,
    setMappingFormEnabled(enabled) { enabledStates.push(enabled); },
  });

  renderMappingEditorForSlot({ mapping_supported: false, mapping_reason: reason });

  assert.equal(classes.has("hidden"), true);
  assert.equal(emptyClasses.has("hidden"), false);
  assert.equal(mappingEmpty.textContent, reason);
  assert.deepEqual(enabledStates, [false]);

  renderMappingEditorForSlot({ mapping_supported: true });

  assert.equal(classes.has("hidden"), false);
  assert.equal(emptyClasses.has("hidden"), true);
  assert.deepEqual(enabledStates, [false, true]);
});

test("virtual slot mapping save and clear handlers fail closed before any request", async () => {
  const reason = "Manual mapping is unavailable because this system disk has no identified physical enclosure or stable physical location.";
  const state = { snapshotMode: false, selectedSlot: 0 };
  const statuses = [];
  let requestCount = 0;
  let confirmCount = 0;
  let prevented = false;
  class FakeFormData {
    get() { return "untrusted"; }
  }
  const context = {
    state,
    FormData: FakeFormData,
    mappingForm: {},
    writeBlockedByPolicy: () => false,
    clearMappingButton: null,
    confirmActionDialog: async () => { confirmCount += 1; return true; },
    getSlotById() {
      return {
        slot: 0,
        slot_label: "Disk 1",
        physical_location_known: false,
        mapping_supported: false,
        mapping_reason: reason,
        mapping_revision: "a".repeat(64),
        mapping_clear_revision: "b".repeat(64),
      };
    },
    setStatus(message) { statuses.push(message); },
    async sendScopedRequest() { requestCount += 1; return { snapshot: {} }; },
    applySnapshot() {},
    invalidateHistoryCaches() {},
    renderAll() {},
    scheduleSmartPrefetch() {},
  };
  const { fn: saveMapping } = loadFunction(APP_SOURCE, "saveMapping", context);
  const { fn: clearMapping } = loadFunction(APP_SOURCE, "clearMapping", context);

  await saveMapping({ preventDefault() { prevented = true; } });
  await clearMapping();

  assert.equal(prevented, true);
  assert.equal(requestCount, 0);
  assert.equal(confirmCount, 0);
  assert.deepEqual(statuses, [reason, reason]);
  assert.ok(statuses.every((message) => !/\b(?:slot|bay)\b/i.test(message)));
});

test("mapping import is disabled with a reason for the active virtual inventory", async () => {
  const reasonView = { textContent: "", classList: { toggle(_name, hidden) { this.hidden = hidden; } } };
  const button = { disabled: false, title: "" };
  const selected = { id: "virtual-system:system-a", kind: "virtual" };
  const { fn: mappingImportUnavailableReason } = loadFunction(APP_SOURCE, "mappingImportUnavailableReason", {
    state: { snapshotMode: false },
    getSelectedEnclosureOption: () => selected,
  });
  const reason = mappingImportUnavailableReason();
  const { fn: renderMappingImportControl } = loadFunction(APP_SOURCE, "renderMappingImportControl", {
    importMappingsButton: button,
    mappingImportUnavailable: reasonView,
    mappingImportUnavailableReason: () => reason,
  });

  renderMappingImportControl();

  assert.match(reason, /no physical enclosure/i);
  assert.equal(button.disabled, true);
  assert.equal(button.title, reason);
  assert.equal(reasonView.textContent, reason);
  assert.equal(reasonView.classList.hidden, false);

  let requests = 0;
  const statuses = [];
  const mappingImportFile = { value: "selected-file" };
  const { fn: importMappingsFromFile } = loadFunction(APP_SOURCE, "importMappingsFromFile", {
    state: { snapshotMode: false },
    mappingImportFile,
    writeBlockedByPolicy: () => false,
    mappingImportUnavailableReason: () => reason,
    setStatus(message) { statuses.push(message); },
    async sendScopedRequest() { requests += 1; },
  });

  await importMappingsFromFile({ name: "mappings.json", async text() { return "{}"; } });

  assert.equal(requests, 0);
  assert.deepEqual(statuses, [reason]);
  assert.equal(mappingImportFile.value, "");
});

test("virtual detail and aria location copy says disk while physical copy says slot", () => {
  const { fn: slotLocationLabel } = loadFunction(APP_SOURCE, "slotLocationLabel", {});

  assert.equal(
    slotLocationLabel({ slot_label: "Disk 1", physical_location_known: false }),
    "Disk 1",
  );
  assert.equal(
    slotLocationLabel({ slot_label: "07", physical_location_known: true }),
    "Slot 07",
  );
  assert.match(functionSource(APP_SOURCE, "renderLiveSlotDetail"), /slotLocationLabel\(slot\)/);
  assert.match(functionSource(APP_SOURCE, "buildTooltipLines"), /slotLocationLabel\(slot\)/);
});

test("mapping import preview lists every exact scope and slot classification", () => {
  const { fn: mappingImportPreviewMessage } = loadFunction(APP_SOURCE, "mappingImportPreviewMessage", { formatSlotLabel: (slot) => String(slot).padStart(2, "0") });
  const message = mappingImportPreviewMessage({
    additions: [{ enclosure_id: "enc-a", slot: 1, incoming: { serial: "ADD" } }],
    updates: [{
      enclosure_id: "enc-a",
      slot: 2,
      changes: { serial: { from: "OLD", to: "NEW" } },
    }],
    removals: [{ enclosure_id: "enc-b", slot: 3, current: { serial: "REMOVE" } }],
    unchanged: [{ enclosure_id: null, slot: 4 }],
  });

  assert.match(message, /Add \(1\): enc-a slot 1.*Serial ADD/);
  assert.match(message, /Update \(1\): enc-a slot 2.*Serial: OLD → NEW/);
  assert.match(message, /Remove \(1\): enc-b slot 3.*Serial REMOVE/);
  assert.match(message, /Unchanged \(1\): default enclosure slot 4/);
  assert.match(message, /^Restore these bay assignments\?/);
  assert.match(message, /inventory changes before you confirm/i);
  assert.doesNotMatch(message, /different disk/i);
});

test("mapping import preview warns about bays that now hold a different disk (#1141)", () => {
  const { fn: mappingImportPreviewMessage } = loadFunction(APP_SOURCE, "mappingImportPreviewMessage", { formatSlotLabel: (slot) => String(slot).padStart(2, "0") });
  const message = mappingImportPreviewMessage({
    additions: [{ enclosure_id: "enc-a", slot: 1, incoming: { serial: "SANITIZED-A" } }],
    updates: [],
    removals: [],
    unchanged: [],
    disk_warnings: [
      { enclosure_id: "enc-a", slot: 1, field: "serial", backup: "SANITIZED-A", current: "SANITIZED-B" },
      { enclosure_id: "enc-a", slot: 2, field: "gptid", backup: "SANITIZED-ID", current: null },
    ],
  });

  assert.match(
    message,
    /This bay now holds a different disk \(2\): enc-a slot 1 \[backup Serial SANITIZED-A, bay now Serial SANITIZED-B\], enc-a slot 2 \[backup Persistent ID SANITIZED-ID, bay now empty\]/,
  );
  assert.match(message, /Confirming restores the backup's assignments to these bays anyway\./);
});

test("the restore question names bays by their printed number (#2061)", () => {
  const ask = (slots) => {
    const { mappingImportPreviewMessage } = loadFunctions(APP_SOURCE, ["mappingImportPreviewMessage", "formatSlotLabel"], {
      state: { snapshot: { slots } }, getSlotById: (number) => slots.find((slot) => slot.slot === number) || null,
    });
    return mappingImportPreviewMessage({ additions: [0, 7].map((slot) => ({ enclosure_id: "enc-a", slot, incoming: { serial: "SANITIZED-A" } })) });
  };
  // Bay 7 of the file isn't on this shelf. It counts like the bays that are.
  assert.match(ask([{ slot: 0, slot_label: "01" }]), /Add \(2\): enc-a slot 1 \[.*enc-a slot 8 \[/);
  assert.match(ask([{ slot: 0, slot_label: "00" }]), /Add \(2\): enc-a slot 0 \[.*enc-a slot 7 \[/);
});

test("mapping import previews and confirms the exact diff before rendering imported state", async () => {
  const state = { snapshotMode: false, mappingFormScopeKey: "system|enc||7" };
  let renderedScopeKey = "not-rendered";
  let appliedSnapshot = null;
  const events = [];
  let confirmationText = null;
  const requests = [];
  const mappingImportFile = { value: "selected-file" };
  const { fn: importMappingsFromFile } = loadFunction(APP_SOURCE, "importMappingsFromFile", {
    state,
    mappingImportFile,
    importMappingsButton: null,
    confirmActionDialog: async (_title, message) => {
      confirmationText = message;
      return true;
    },
    setStatus() {},
    writeBlockedByPolicy: () => false,
    handleWriteRejection: () => false,
    mappingImportUnavailableReason: () => null,
    mappingImportPreviewMessage(preview) {
      return `Add ${preview.additions.length}; update ${preview.updates.length}; remove ${preview.removals.length}; unchanged ${preview.unchanged.length}`;
    },
    async sendScopedRequest(url, options) {
      requests.push({ url, body: JSON.parse(options.body) });
      if (url.endsWith("/preview")) {
        return {
          revision: "a".repeat(64),
          import_digest: "b".repeat(64),
          additions: [{ slot: 1 }],
          updates: [{ slot: 2 }],
          removals: [{ slot: 3 }],
          unchanged: [{ slot: 4 }],
        };
      }
      return { snapshot: { marker: "imported" }, imported: 1 };
    },
    applySnapshot(snapshot) { appliedSnapshot = snapshot; events.push("apply"); },
    invalidateHistoryCaches() { events.push("invalidate"); },
    renderAll() { renderedScopeKey = state.mappingFormScopeKey; events.push("render"); },
    scheduleSmartPrefetch() {},
  });

  await importMappingsFromFile({
    name: "mappings.json",
    async text() { return '{"schema_version":1,"mappings":[]}'; },
  });

  assert.deepEqual(requests[0], {
    url: "/api/mappings/import/preview",
    body: { schema_version: 1, mappings: [] },
  });
  assert.deepEqual(requests[1], {
    url: "/api/mappings/import",
    body: {
      bundle: { schema_version: 1, mappings: [] },
      expected_revision: "a".repeat(64),
      import_digest: "b".repeat(64),
      confirmed: true,
    },
  });
  assert.match(confirmationText, /Add 1; update 1; remove 1; unchanged 1/);
  assert.deepEqual(appliedSnapshot, { marker: "imported" });
  assert.equal(state.mappingFormScopeKey, null);
  assert.equal(renderedScopeKey, null);
  assert.equal(mappingImportFile.value, "");
  assert.deepEqual(events, ["apply", "invalidate", "render"]);
});

test("a restore refused because a bay's disk changed since the preview reloads the bays and says why", async () => {
  const state = { snapshotMode: false, mappingFormScopeKey: "system|enc||7" };
  const statuses = [];
  const refreshes = [];
  const mappingImportFile = { value: "selected-file" };
  const detail = "Bays changed since the preview. Preview the import again.";
  const { fn: importMappingsFromFile } = loadFunction(APP_SOURCE, "importMappingsFromFile", {
    state,
    mappingImportFile,
    importMappingsButton: null,
    confirmActionDialog: async () => true,
    mappingImportUnavailableReason: () => null,
    mappingImportPreviewMessage: () => "preview",
    setStatus(message, tone) { statuses.push([message, tone]); },
    writeBlockedByPolicy: () => false,
    handleWriteRejection: () => assert.fail("a disk change is not a write-policy rejection"),
    async sendScopedRequest(url) {
      if (url.endsWith("/preview")) {
        return { revision: "a".repeat(64), import_digest: "b".repeat(64), additions: [], updates: [], removals: [], unchanged: [] };
      }
      throw Object.assign(new Error(detail), { status: 409, code: "mapping_import_bays_changed", detail });
    },
    async refreshSnapshot(force, reason) { refreshes.push([force, reason]); },
    applySnapshot() { assert.fail("a refused restore has no snapshot to apply"); },
    renderAll() {},
    scheduleSmartPrefetch() {},
  });

  await importMappingsFromFile({ name: "mappings.json", async text() { return '{"mappings":[]}'; } });

  assert.deepEqual(refreshes, [[false, "mapping-import-bays-changed"]]);
  assert.deepEqual(statuses.at(-1), [detail, "error"]);
  assert.ok(statuses.every(([message]) => !/failed/i.test(message)), JSON.stringify(statuses));
  assert.equal(mappingImportFile.value, "");
});

test("canceling a mapping import preview performs no write and clears the file input", async () => {
  const state = { snapshotMode: false, mappingFormScopeKey: "system|enc||7" };
  const requests = [];
  const statuses = [];
  let applied = false;
  const mappingImportFile = { value: "selected-file" };
  const { fn: importMappingsFromFile } = loadFunction(APP_SOURCE, "importMappingsFromFile", {
    state,
    mappingImportFile,
    importMappingsButton: null,
    confirmActionDialog: async () => false,
    mappingImportUnavailableReason: () => null,
    mappingImportPreviewMessage: () => "preview",
    setStatus(message) { statuses.push(message); },
    writeBlockedByPolicy: () => false,
    handleWriteRejection: () => false,
    async sendScopedRequest(url) {
      requests.push(url);
      if (url.endsWith("/preview")) {
        return {
          revision: "a".repeat(64),
          import_digest: "b".repeat(64),
          additions: [],
          updates: [],
          removals: [],
          unchanged: [],
        };
      }
      return { snapshot: {}, imported: 0 };
    },
    applySnapshot() { applied = true; },
    renderAll() {},
    scheduleSmartPrefetch() {},
  });

  await importMappingsFromFile({
    name: "mappings.json",
    async text() { return '{"mappings":[]}'; },
  });

  assert.deepEqual(requests, ["/api/mappings/import/preview"]);
  assert.equal(applied, false);
  assert.equal(statuses.at(-1), "Mapping import canceled after preview.");
  assert.equal(mappingImportFile.value, "");
});

test("stale history failure cannot clear the newer request state", async () => {
  const oldRequest = deferred();
  const newRequest = deferred();
  let activeTarget = { slot: { slot: 1 }, cacheKey: "slot-1", fetchUrl: "/history/1" };
  const state = {
    snapshotMode: false,
    history: {
      panelLoading: false,
      panelError: null,
      panelRequestToken: 0,
      panelFreshness: null,
      generation: 0,
      inFlight: {},
      slotCache: {},
    },
  };
  const { fn: loadHistoryForSelectedSlot } = loadFunction(APP_SOURCE, "loadHistoryForSelectedSlot", {
    state,
    getSelectedHistoryTarget() { return activeTarget; },
    isHistoryAvailable() { return true; },
    getLiveHistoryCacheEntry() { return null; },
    renderHistoryPanel() {},
    async fetchLiveHistoryPayload(target) {
      const payload = await (target.fetchUrl === "/history/1" ? oldRequest.promise : newRequest.promise);
      state.history.slotCache[target.cacheKey] = {
        payload,
        fetchedAt: 1,
        lastAccessedAt: 1,
        generation: state.history.generation,
      };
      return payload;
    },
  });

  const oldLoad = loadHistoryForSelectedSlot(true);
  activeTarget = { slot: { slot: 2 }, cacheKey: "slot-2", fetchUrl: "/history/2" };
  const newLoad = loadHistoryForSelectedSlot(true);

  oldRequest.reject(new Error("stale history failure"));
  await oldLoad;
  assert.equal(state.history.panelError, null);
  assert.equal(state.history.panelLoading, true);

  newRequest.resolve({ samples: ["new"] });
  await newLoad;
  assert.equal(state.history.panelError, null);
  assert.equal(state.history.panelLoading, false);
  assert.deepEqual(state.history.slotCache["slot-2"].payload, { samples: ["new"] });
});

test("cached history selection invalidates an older in-flight request", async () => {
  const oldRequest = deferred();
  let activeTarget = { slot: { slot: 1 }, cacheKey: "slot-1", fetchUrl: "/history/1" };
  const state = {
    snapshotMode: false,
    history: {
      panelLoading: false,
      panelError: null,
      panelRequestToken: 0,
      panelFreshness: null,
      generation: 0,
      inFlight: {},
      slotCache: {
        "slot-2": {
          payload: { samples: ["cached"] },
          fetchedAt: 1,
          lastAccessedAt: 1,
          generation: 0,
        },
      },
    },
  };
  const { fn: loadHistoryForSelectedSlot } = loadFunction(APP_SOURCE, "loadHistoryForSelectedSlot", {
    state,
    getSelectedHistoryTarget() { return activeTarget; },
    isHistoryAvailable() { return true; },
    getLiveHistoryCacheEntry(target) {
      const entry = state.history.slotCache[target];
      return entry ? { ...entry, freshness: "fresh" } : null;
    },
    renderHistoryPanel() {},
    fetchLiveHistoryPayload() { return oldRequest.promise; },
  });

  const oldLoad = loadHistoryForSelectedSlot(true);
  activeTarget = { slot: { slot: 2 }, cacheKey: "slot-2", fetchUrl: "/history/2" };
  await loadHistoryForSelectedSlot(false);
  oldRequest.reject(new Error("stale history failure"));
  await oldLoad;

  assert.equal(state.history.panelError, null);
  assert.equal(state.history.panelLoading, false);
});

test("dedicated fabric refresh ignores a response for an older selection", async () => {
  const requests = [];
  const state = {
    selectedSystemId: "system-a",
    selectedEnclosureId: null,
    loading: false,
    error: null,
    snapshot: {},
    fabric: null,
    smartSummaries: {},
    smartSummaryTimes: {},
    refreshRequestToken: 0,
  };
  function scopedUrl(endpoint, { force = false } = {}) {
    return `${endpoint}?system_id=${state.selectedSystemId}&force=${force}`;
  }
  function fetchJson(url) {
    const request = deferred();
    requests.push({ url, ...request });
    return request.promise;
  }
  function requestFor(fragment) {
    return requests.find((request) => request.url.includes(fragment));
  }
  const { fn: refreshFabric } = loadFunction(FABRIC_SOURCE, "refreshFabric", {
    state,
    render() {},
    scopedUrl,
    fetchJson,
    applySnapshot(snapshot) {
      state.snapshot = snapshot;
      state.selectedSystemId = snapshot.selected_system_id || state.selectedSystemId;
    },
    applyFabric(fabric) { state.fabric = fabric; },
    // #1158 stale-hit revalidation collaborators; these payloads are not stale.
    cancelStaleRefetch() {},
    fabricHasStaleHit: () => false,
    scheduleStaleRefetch() { throw new Error("no stale-hit refetch expected"); },
  });

  const oldRefresh = refreshFabric(false);
  state.selectedSystemId = "system-b";
  const newRefresh = refreshFabric(false);

  requestFor("/api/inventory?system_id=system-b").resolve({ selected_system_id: "system-b" });
  await flushPromises();
  requestFor("/api/sas-fabric?system_id=system-b").resolve({ system_id: "system-b", marker: "new" });
  await newRefresh;

  requestFor("/api/inventory?system_id=system-a").resolve({ selected_system_id: "system-a" });
  await flushPromises();
  const staleFabricRequest = requestFor("/api/sas-fabric?system_id=system-a");
  if (staleFabricRequest) {
    staleFabricRequest.resolve({ system_id: "system-a", marker: "stale" });
  }
  await oldRefresh;

  assert.equal(state.selectedSystemId, "system-b");
  assert.deepEqual(state.fabric, { system_id: "system-b", marker: "new" });
});

test("storage-view SMART completion cannot mutate a different active view", async () => {
  const request = deferred();
  const presentationEvents = [];
  const view = { id: "view-a" };
  const slot = { slot_index: 5 };
  const state = {
    snapshotMode: false,
    selectedStorageViewRuntimeId: "view-a",
    selectedSlot: null,
    hoveredSlot: null,
    smartSummaries: {},
    smartSummaryGeneration: 0,
    heatmap: { enabled: true },
  };
  const cacheKey = `${view.id}:${slot.slot_index}`;
  const { fn: ensureStorageViewSmartSummary } = loadFunction(
    APP_SOURCE,
    "ensureStorageViewSmartSummary",
    {
      state,
      AbortSignal,
      SMART_PREFETCH_STALE_MS: 15000,
      getStorageViewSmartCacheKey: () => cacheKey,
      isSmartEntryCurrent: () => false,
      isSmartEntryInFlight: () => false,
      refreshHoveredTooltip() { presentationEvents.push("tooltip"); },
      buildSelectionParams: () => new URLSearchParams(),
      URLSearchParams,
      encodeURIComponent,
      fetchJson: () => request.promise,
      // The #1144 busy-read retry is covered in refreshing_read_retry.test.js.
      retryBusyRead: (read) => read(),
      busyReadRetryDelayMs: () => null,
      renderDetail() { presentationEvents.push("detail"); },
      getLiveBackedStorageViewSlot: () => null,
      getStorageViewSmartSummaryEntry: () => state.smartSummaries[cacheKey]?.data || null,
      getSmartSummaryEntry: () => null,
      slotAccessibleName: () => "live label",
      buildStorageViewRuntimeTooltip: (_slot, activeView) => `${activeView.id}:slot-5`,
      refreshGridTileAriaLabel(slotIndex, label) {
        presentationEvents.push(`aria:${slotIndex}:${label}:${state.selectedStorageViewRuntimeId}`);
      },
      refreshHeatmapTileOverlays() { presentationEvents.push("heatmap"); },
    }
  );

  const load = ensureStorageViewSmartSummary(view, slot);
  state.selectedStorageViewRuntimeId = "view-b";
  request.resolve({ available: true, temperature_c: 31 });
  await load;

  assert.deepEqual(presentationEvents, []);
  assert.equal(state.smartSummaries[cacheKey].data.temperature_c, 31);
});

test("storage-view SMART completion cannot mutate the same view ID in a different system", async () => {
  const request = deferred();
  const presentationEvents = [];
  const view = { id: "shared-view" };
  const slot = { slot_index: 5 };
  const state = {
    snapshotMode: false,
    selectedSystemId: "system-a",
    selectedStorageViewRuntimeId: "shared-view",
    selectedSlot: 5,
    hoveredSlot: 5,
    smartSummaries: {},
    smartSummaryGeneration: 0,
    heatmap: { enabled: true },
  };
  const cacheKey = "system-a:shared-view:5";
  const { fn: ensureStorageViewSmartSummary } = loadFunction(
    APP_SOURCE,
    "ensureStorageViewSmartSummary",
    {
      state,
      AbortSignal,
      SMART_PREFETCH_STALE_MS: 15000,
      getStorageViewSmartCacheKey: () => cacheKey,
      isSmartEntryCurrent: () => false,
      isSmartEntryInFlight: () => false,
      refreshHoveredTooltip() { presentationEvents.push("tooltip"); },
      buildSelectionParams() {
        return new URLSearchParams({ system_id: state.selectedSystemId });
      },
      URLSearchParams,
      encodeURIComponent,
      fetchJson: () => request.promise,
      // The #1144 busy-read retry is covered in refreshing_read_retry.test.js.
      retryBusyRead: (read) => read(),
      busyReadRetryDelayMs: () => null,
      renderDetail() { presentationEvents.push("detail"); },
      getLiveBackedStorageViewSlot: () => null,
      getStorageViewSmartSummaryEntry: () => state.smartSummaries[cacheKey]?.data || null,
      getSmartSummaryEntry: () => null,
      slotAccessibleName: () => "live label",
      buildStorageViewRuntimeTooltip: () => "stale system-a label",
      refreshGridTileAriaLabel() { presentationEvents.push("aria"); },
      refreshHeatmapTileOverlays() { presentationEvents.push("heatmap"); },
    }
  );

  const load = ensureStorageViewSmartSummary(view, slot);
  presentationEvents.length = 0;
  state.selectedSystemId = "system-b";
  request.resolve({ available: true, temperature_c: 32 });
  await load;

  assert.deepEqual(presentationEvents, []);
  assert.equal(state.smartSummaries[cacheKey].data.temperature_c, 32);
});

for (const [label, source] of [["main UI", APP_SOURCE], ["dedicated fabric", FABRIC_SOURCE]]) {
  test(`${label} fetchJson reports HTTP status for a non-JSON error body`, async () => {
    const { fn: fetchJson } = loadFunction(source, "fetchJson", {
      fetch: async () => ({
        ok: false,
        status: 502,
        async json() { throw new SyntaxError("Unexpected token <"); },
      }),
    });

    await assert.rejects(() => fetchJson("/api/example"), /Request failed with 502/);
  });
}
